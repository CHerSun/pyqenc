"""Unit tests for chain resolution and the generic combined-``-af`` executor.

Each test names the concrete bug it guards against and checks observable
behaviour — the ffmpeg invocations the executor issues (count, the ``-af``
strings, the ``output_file``) and the resolved chain's encode target — never
internal loop state. A **spy runner** replaces ``run_ffmpeg_async`` so no real
ffmpeg runs; it records every ``(cmd, output_file)`` and returns a canned,
successful :class:`FFmpegRunResult`.

Bugs guarded:

- Wrong invocation count for K measuring filters (must be K+1).
- A measurement pass measuring the wrong signal (must include all already-frozen
  fragments).
- ``last_output`` leaking from a finished filter to the next one.
- Wrong output extension (FLAC default / last-encode-wins).
- A downmix no-op producing a stray/doubled comma in ``-af``.
- An all-empty chain still emitting ``-af``.
- The stream left in whatever rate or format its filters produced (the restore
  closes the application pass: rate alone behind a named codec, rate and format
  behind the FLAC default).
- Filter-type logic leaking into the loop (K+1 invocation counts must follow
  purely from the resolve/FilterStep contract across the real two-pass types).
"""
# CHerSun 2026

import asyncio
import tempfile
from collections.abc import Mapping
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pyqenc.app_config import ChainSpec
from pyqenc.audio.chain import (
    FLAC_DEFAULT,
    AudioOutput,
    ResolvedChain,
    _scale_bitrate,
    chain_output_path,
    execute_chain,
    resolve_chain,
)
from pyqenc.audio.filters import (
    DownmixInstance,
    DynAudNormInstance,
    EncodeInstance,
    FilterInstance,
    LoudNormInstance,
    PeakNormInstance,
)
from pyqenc.audio.layout import ChannelLayout
from pyqenc.constants import CHAIN_FILENAME_SUFFIX, FFMPEG_ARG_AF
from pyqenc.stream_model import AudioStream, AudioStreamInfo, File
from pyqenc.utils.ffmpeg_runner import (
    _PROGRESS_FLAGS,
    FFmpegRequest,
    FFmpegRunResult,
    compose_command,
)
from pyqenc.utils.long_path import LongPath

_STEREO = ChannelLayout.parse("2.0")
_51     = ChannelLayout.parse("5.1")

# Canned stderr that the built-in two-pass filters can scrape, so a chain that
# includes real peaknorm/loudnorm resolves to its final fragment on pass 2.
_ASTATS_STDERR = ["[Parsed_astats_0 @ 0x55e] Overall", "[Parsed_astats_0 @ 0x55e] Peak level dB: -6.0"]
# The report of digital silence: no finite peak, so peaknorm applies no filter.
_SILENT_ASTATS_STDERR = ["[Parsed_astats_0 @ 0x55e] Overall", "[Parsed_astats_0 @ 0x55e] Peak level dB: -inf"]
_LOUDNORM_STDERR = [
    '[Parsed_loudnorm] {',
    '  "input_i" : "-18.0",',
    '  "input_tp" : "-2.0",',
    '  "input_lra" : "5.0",',
    '  "input_thresh" : "-28.0",',
    '  "target_offset" : "0.5"',
    "}",
]


class _SpyRunner:
    """Records every ffmpeg invocation and returns a canned result.

    Signature-compatible with ``run_ffmpeg_async``: the executor passes the
    :class:`FFmpegRequest` positionally.

    Attributes:
        calls: One recorded :class:`FFmpegRequest` per invocation, in order.
    """

    def __init__(self, stderr_per_call: list[list[str]] | None = None) -> None:
        self.calls: list[FFmpegRequest] = []
        self._stderr_per_call = stderr_per_call or []

    async def __call__(self, request: FFmpegRequest, **_kwargs) -> FFmpegRunResult:
        idx = len(self.calls)
        self.calls.append(request)
        stderr = self._stderr_per_call[idx] if idx < len(self._stderr_per_call) else []
        return FFmpegRunResult(returncode=0, success=True, stderr_lines=stderr)

    def argv_of(self, call_index: int) -> list[str]:
        """The composed launch argv of the recorded call, as plain strings."""
        return [str(a) for a in compose_command(self.calls[call_index])[0]]

    def af_of(self, call_index: int) -> str | None:
        """Return the ``-af`` value of the recorded call, or ``None`` if absent."""
        argv = self.argv_of(call_index)
        for i, arg in enumerate(argv):
            if arg == FFMPEG_ARG_AF:
                return argv[i + 1]
        return None


def _resolved(name: str, palette: Mapping[str, FilterInstance], order: list[str]) -> ResolvedChain:
    """Resolve a chain from a palette and an ordered list of filter names."""
    return resolve_chain(ChainSpec(name=name, filters=order), palette)


@pytest.fixture
def source(tmp_path) -> AudioStream:
    """A dummy source audio stream (never actually read — the runner is a spy)."""
    from pyqenc.audio.layout import ChannelLayout
    from pyqenc.stream_model import AudioStream, AudioStreamInfo, File

    return AudioStream(
        file = File(path=tmp_path / "movie.mkv"),
        info = AudioStreamInfo(
            track_id=2, codec_name="flac", language="eng",
            layout=ChannelLayout.parse("stereo"),
        ),
    )


@pytest.fixture
def source_51(tmp_path) -> AudioStream:
    """A 5.1(side)-layout source stream (drives downmix/bitrate-scaling paths)."""
    from pyqenc.audio.layout import ChannelLayout
    from pyqenc.stream_model import AudioStream, AudioStreamInfo, File

    return AudioStream(
        file = File(path=tmp_path / "movie.mkv"),
        info = AudioStreamInfo(
            track_id=2, codec_name="flac", language="eng",
            layout=ChannelLayout.parse("5.1(side)"),
        ),
    )


@pytest.fixture
def source_stereo(tmp_path) -> AudioStream:
    """A stereo-layout source stream (downmix no-op)."""
    from pyqenc.audio.layout import ChannelLayout
    from pyqenc.stream_model import AudioStream, AudioStreamInfo, File

    return AudioStream(
        file = File(path=tmp_path / "movie.mkv"),
        info = AudioStreamInfo(
            track_id=1, codec_name="flac", language="eng",
            layout=ChannelLayout.parse("stereo"),
        ),
    )


@pytest.fixture
def source_16_44(tmp_path) -> AudioStream:
    """A stereo source stream that declares its stream facts: 16-bit, 44.1 kHz."""
    from pyqenc.audio.layout import ChannelLayout
    from pyqenc.stream_model import AudioStream, AudioStreamInfo, File

    return AudioStream(
        file = File(path=tmp_path / "movie.mkv"),
        info = AudioStreamInfo(
            track_id=1, codec_name="flac", language="eng",
            layout=ChannelLayout.parse("stereo"),
            sample_rate=44100, sample_format="s16",
        ),
    )


@pytest.fixture
def out_dir(tmp_path) -> Path:
    """The dedicated audio output directory the executor writes into."""
    return LongPath(tmp_path) / "audio"


class TestInvocationCount:
    """K measuring filters ⇒ exactly K+1 ffmpeg invocations (Req 6.2, 6.4)."""

    @pytest.mark.asyncio
    async def test_k0_single_application_pass(self, source: AudioStream, out_dir: Path) -> None:
        """No measuring filter ⇒ one application invocation (bug: needless passes)."""
        palette = {"dyn": DynAudNormInstance(framelen=150, gausssize=15, peak=0.9, maxgain=9.0, targetrms=0.0)}
        resolved = _resolved("normal", palette, ["dyn"])
        spy = _SpyRunner()

        await execute_chain(resolved, source, out_dir, runner=spy)

        assert len(spy.calls) == 1

    @pytest.mark.asyncio
    async def test_k1_two_invocations(self, source: AudioStream, out_dir: Path) -> None:
        """One two-pass filter ⇒ 1 measurement + 1 application (bug: wrong count)."""
        palette = {"peak": PeakNormInstance(target_dbfs=-1.0)}
        resolved = _resolved("peak", palette, ["peak"])
        spy = _SpyRunner(stderr_per_call=[_ASTATS_STDERR])

        await execute_chain(resolved, source, out_dir, runner=spy)

        assert len(spy.calls) == 2
        # First call is a measurement (no output file), second is the application.
        assert spy.calls[0].output is None
        assert spy.calls[1].output is not None

    @pytest.mark.asyncio
    async def test_k2_three_invocations(self, source: AudioStream, out_dir: Path) -> None:
        """Two two-pass filters ⇒ K+1 = 3 invocations (bug: wrong count on stacking)."""
        palette = {
            "peak": PeakNormInstance(target_dbfs=-1.0),
            "loud": LoudNormInstance(i=-16.0, tp=-1.5, lra=11.0),
        }
        resolved = _resolved("both", palette, ["peak", "loud"])
        spy = _SpyRunner(stderr_per_call=[_ASTATS_STDERR, _LOUDNORM_STDERR])

        await execute_chain(resolved, source, out_dir, runner=spy)

        assert len(spy.calls) == 3
        assert [c.output for c in spy.calls] == [None, None, spy.calls[2].output]


class TestMeasurementAfIncludesFrozenFragments:
    """Each measurement pass carries all already-finalized fragments (Req 6.2)."""

    @pytest.mark.asyncio
    async def test_second_filters_measurement_includes_first(self, source: AudioStream, out_dir: Path) -> None:
        """peaknorm frozen fragment must precede loudnorm's analysis in the 2nd measure.

        Bug: measuring loudnorm on the raw signal instead of on the already-peak-
        normalised signal, giving a wrong measurement.
        """
        palette = {
            "peak": PeakNormInstance(target_dbfs=-1.0),
            "loud": LoudNormInstance(i=-16.0, tp=-1.5, lra=11.0),
        }
        resolved = _resolved("both", palette, ["peak", "loud"])
        spy = _SpyRunner(stderr_per_call=[_ASTATS_STDERR, _LOUDNORM_STDERR])

        await execute_chain(resolved, source, out_dir, runner=spy)

        # Call 0: peaknorm measurement — just "astats".
        assert spy.af_of(0) == "astats"
        # Call 1: loudnorm measurement — the FROZEN peaknorm fragment, then loudnorm.
        loud_measure_af = spy.af_of(1)
        assert loud_measure_af is not None
        assert loud_measure_af.startswith("volume=")           # frozen peaknorm result
        assert ",loudnorm=" in loud_measure_af                  # then loudnorm analysis
        assert "print_format=json" in loud_measure_af

    @pytest.mark.asyncio
    async def test_last_output_cleared_between_filters(self, source: AudioStream, out_dir: Path) -> None:
        """A finished filter's measurement must not drive the next filter.

        loudnorm's pass-1 ``resolve`` gets ``last_output=None`` (fresh), not
        peaknorm's astats result. If the executor leaked ``last_output``,
        loudnorm would wrongly try to scrape astats stderr as its JSON and
        the loudnorm analysis pass would never be issued — we would see only 2
        calls, and the loudnorm measurement pass (call 1) would be missing its
        ``print_format=json`` analysis fragment.

        Bug: ``last_output`` accumulated/leaked across filters (Req 6.3).
        """
        palette = {
            "peak": PeakNormInstance(target_dbfs=-1.0),
            "loud": LoudNormInstance(i=-16.0, tp=-1.5, lra=11.0),
        }
        resolved = _resolved("both", palette, ["peak", "loud"])
        spy = _SpyRunner(stderr_per_call=[_ASTATS_STDERR, _LOUDNORM_STDERR])

        await execute_chain(resolved, source, out_dir, runner=spy)

        # Exactly K+1 = 3 calls proves loudnorm ran its own analysis pass with a
        # cleared last_output (it did not consume peaknorm's result).
        assert len(spy.calls) == 3
        assert "print_format=json" in (spy.af_of(1) or "")
        # The final application af has BOTH final fragments, neither an analysis one.
        final_af = spy.af_of(2) or ""
        assert final_af.startswith("volume=")
        assert ":linear=true" in final_af
        assert "print_format=json" not in final_af


class TestExtensionCorrectness:
    """Output extension: FLAC default, else last encode's extension (Req 8.3)."""

    @pytest.mark.asyncio
    async def test_flac_default_when_no_encode(self, source: AudioStream, out_dir: Path) -> None:
        """No encode filter ⇒ .flac and no -b:a (bug: wrong ext / bitrate on FLAC)."""
        palette = {"dyn": DynAudNormInstance(framelen=150, gausssize=15, peak=0.9, maxgain=9.0, targetrms=0.0)}
        resolved = _resolved("normal", palette, ["dyn"])
        assert resolved.encode == FLAC_DEFAULT
        spy = _SpyRunner()

        out = await execute_chain(resolved, source, out_dir, runner=spy)

        assert out.suffix == ".flac"
        assert out.name.endswith(" chain=normal.flac")
        # Output lands in the dedicated audio dir, not next to the source.
        assert out.parent == out_dir
        assert "-b:a" not in spy.argv_of(0)     # FLAC ignores bitrate
        assert "-c:a" in spy.argv_of(0)

    @pytest.mark.asyncio
    async def test_application_cmd_maps_single_stream(self, source: AudioStream, out_dir: Path) -> None:
        """The application cmd maps exactly the one audio stream (bug: stray
        data streams carried through by the muxer).

        The explicit single-stream ``-map 0:<track_id>`` subsumes the old
        ``-vn/-sn/-dn`` drops (Req 7.5) — anything unmapped cannot leak.
        """
        palette = {"aac": EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a")}
        resolved = _resolved("enc_only", palette, ["aac"])
        spy = _SpyRunner()

        await execute_chain(resolved, source, out_dir, runner=spy)

        cmd = spy.argv_of(0)
        maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
        assert maps == ["0:2"], f"Expected the single track selector, got: {maps}"

    @pytest.mark.asyncio
    async def test_last_encode_wins(self, source_51: AudioStream, out_dir: Path) -> None:
        """Two encode filters ⇒ the last one's extension/codec wins (bug: first wins)."""
        palette = {
            "flac_enc": EncodeInstance(codec="flac", bitrate_per_channel="0k", extension="flac"),
            "aac": EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a"),
        }
        resolved = _resolved("dual", palette, ["flac_enc", "aac"])
        assert resolved.encode.extension == "m4a"
        spy = _SpyRunner()

        out = await execute_chain(resolved, source_51, out_dir, runner=spy)

        assert out.name.endswith(" chain=dual.m4a")
        cmd = spy.argv_of(0)
        assert "aac" in cmd
        # Bitrate scaled by the 5.1 channel count: 64k * 6 = 384k.
        assert "-b:a" in cmd
        assert cmd[cmd.index("-b:a") + 1] == "384k"


class TestAfJoining:
    """The -af argument is a clean comma-join; all-empty chains omit it (Req 6.1, 6.6)."""

    @pytest.mark.asyncio
    async def test_downmix_noop_contributes_no_stray_comma(self, source: AudioStream, out_dir: Path) -> None:
        """A no-op downmix (source ≤ target) must not add a comma or empty fragment.

        Bug: a downmix no-op contributing ``""`` produces a leading/doubled comma
        like ``,dynaudnorm=…`` or ``dynaudnorm=…,``.
        """
        palette = {
            "down": DownmixInstance(to="2.0"),   # source is stereo → no-op
            "dyn": DynAudNormInstance(framelen=150, gausssize=15, peak=0.9, maxgain=9.0, targetrms=0.0),
        }
        resolved = _resolved("norm2", palette, ["down", "dyn"])
        spy = _SpyRunner()

        await execute_chain(resolved, source, out_dir, runner=spy)

        af = spy.af_of(0)
        assert af is not None
        assert af.startswith("dynaudnorm=")   # no leading comma
        assert ",," not in af
        assert not af.endswith(",")

    @pytest.mark.asyncio
    async def test_all_empty_chain_omits_af(self, source: AudioStream, out_dir: Path) -> None:
        """A chain whose only filter is an encode (af="") must omit -af entirely.

        Bug: emitting ``-af ""`` (empty filter chain) which ffmpeg rejects.
        """
        palette = {"aac": EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a")}
        resolved = _resolved("enc_only", palette, ["aac"])
        spy = _SpyRunner()

        await execute_chain(resolved, source, out_dir, runner=spy)

        assert len(spy.calls) == 1
        assert "-af" not in spy.argv_of(0)

    @pytest.mark.asyncio
    async def test_silent_peaknorm_omits_af(self, source: AudioStream, out_dir: Path) -> None:
        """A peaknorm that found no finite peak (digital silence) leaves no ``-af``.

        Bug: a silent track must pass through untouched; a leftover empty
        fragment would emit ``-af ""`` or a bare comma, which ffmpeg rejects.
        """
        palette = {"peak": PeakNormInstance(target_dbfs=-1.0)}
        resolved = _resolved("peak", palette, ["peak"])
        spy = _SpyRunner(stderr_per_call=[_SILENT_ASTATS_STDERR])

        await execute_chain(resolved, source, out_dir, runner=spy)

        assert len(spy.calls) == 2                 # measure, then apply
        assert spy.af_of(0) == "astats"
        assert "-af" not in spy.argv_of(1)

    @pytest.mark.asyncio
    async def test_downmix_active_then_dyn_joined_with_single_comma(self, source_51: AudioStream, out_dir: Path) -> None:
        """An active downmix (5.1→2.0) then dynaudnorm join with exactly one comma."""
        palette = {
            "down": DownmixInstance(to="2.0", matrix="std"),
            "dyn": DynAudNormInstance(framelen=150, gausssize=15, peak=0.9, maxgain=9.0, targetrms=0.0),
        }
        resolved = _resolved("down_norm", palette, ["down", "dyn"])
        spy = _SpyRunner()

        await execute_chain(resolved, source_51, out_dir, runner=spy)

        af = spy.af_of(0) or ""
        assert af.startswith("aformat=sample_fmts=flt,pan=stereo|")
        assert af.count(",dynaudnorm=") == 1
        assert ",," not in af


class TestStreamRestore:
    """The application pass closes with the source track's sample rate — and its sample format behind the FLAC output."""

    _RESTORE = "aformat=sample_fmts=s16:sample_rates=44100"
    _RATE_RESTORE = "aresample=44100"

    @pytest.mark.asyncio
    async def test_restore_fragment_closes_the_application_pass(self, source_16_44: AudioStream, out_dir: Path) -> None:
        """The last filter is followed by the stream restore; a measurement pass carries the chain alone.

        Bug: a chain left the stream in whatever format its filters produced —
        loudnorm's dynamic mode at 192 kHz, a 16-bit track widened to 24-bit by
        the float steps.
        """
        palette = {"peak": PeakNormInstance(target_dbfs=-1.0), "dyn": DynAudNormInstance(maxgain=3.0)}
        resolved = _resolved("norm2", palette, ["peak", "dyn"])
        spy = _SpyRunner(stderr_per_call=[_ASTATS_STDERR])

        await execute_chain(resolved, source_16_44, out_dir, runner=spy)

        assert len(spy.calls) == 2
        assert spy.af_of(0) == "astats"                               # the measurement pass: the chain alone
        assert spy.af_of(1) == f"volume=5.0000dB,dynaudnorm=maxgain=3.0,{self._RESTORE}"

    @pytest.mark.asyncio
    async def test_a_named_codec_gets_the_rate_alone(self, source_16_44: AudioStream, out_dir: Path) -> None:
        """A chain naming its codec ends with the bare rate restore.

        Bug: the format restore in front of a lossy encoder quantised the signal
        to the source's depth — a different encode of the same chain.
        """
        palette = {
            "peak": PeakNormInstance(target_dbfs=-1.0),
            "aac":  EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a"),
        }
        spy = _SpyRunner(stderr_per_call=[_ASTATS_STDERR])

        await execute_chain(_resolved("peak_aac", palette, ["peak", "aac"]), source_16_44, out_dir, runner=spy)

        assert len(spy.calls) == 2
        assert spy.af_of(1) == f"volume=5.0000dB,{self._RATE_RESTORE}"

    @pytest.mark.asyncio
    async def test_no_restore_without_filters(self, source_16_44: AudioStream, out_dir: Path) -> None:
        """A chain whose filters all turned out no-ops touched nothing: no ``-af`` at all.

        Bug: a no-op restore would put an ``-af`` on every plain transcode.
        """
        palette = {
            "down": DownmixInstance(to="2.0"),                          # stereo source: no-op
            "aac":  EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a"),
        }
        spy = _SpyRunner()

        await execute_chain(_resolved("enc_only", palette, ["down", "aac"]), source_16_44, out_dir, runner=spy)

        assert len(spy.calls) == 1
        assert "-af" not in spy.argv_of(0)

    @pytest.mark.asyncio
    async def test_no_restore_when_the_stream_facts_are_unknown(self, source_stereo: AudioStream, out_dir: Path) -> None:
        """A source declaring no sample rate gets the chain as it is.

        Bug: a restore fragment naming an unknown rate would break ffmpeg.
        """
        palette = {"dyn": DynAudNormInstance(maxgain=3.0)}
        spy = _SpyRunner()

        await execute_chain(_resolved("dyn", palette, ["dyn"]), source_stereo, out_dir, runner=spy)

        assert spy.af_of(0) == "dynaudnorm=maxgain=3.0"

    @given(order=st.lists(st.sampled_from(["peak", "dyn", "down", "aac"]), min_size=1, max_size=4, unique=True))
    def test_properties_restore_closes_exactly_the_application_pass(self, order: list[str]) -> None:
        """Property: whatever the chain's filters and their order, the restore ends
        the application pass exactly once — the rate alone behind a named codec,
        rate and format behind the FLAC default — never a measurement pass, and
        only when a filter actually ran."""
        palette = {
            "peak": PeakNormInstance(target_dbfs=-1.0),
            "dyn":  DynAudNormInstance(maxgain=3.0),
            "down": DownmixInstance(to="2.0"),                          # stereo source: no-op
            "aac":  EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a"),
        }
        resolved = _resolved("any", palette, order)
        spy = _SpyRunner(stderr_per_call=[_ASTATS_STDERR] * len(order))
        with tempfile.TemporaryDirectory() as tmp:
            stream = AudioStream(
                file = File(path=Path(tmp) / "movie.mkv"),
                info = AudioStreamInfo(
                    track_id=1, codec_name="flac", layout=ChannelLayout.parse("stereo"),
                    sample_rate=44100, sample_format="s16",
                ),
            )
            asyncio.run(execute_chain(resolved, stream, Path(tmp) / "audio", runner=spy))

        expected, other = (self._RATE_RESTORE, self._RESTORE) if "aac" in order else (self._RESTORE, self._RATE_RESTORE)
        afs = [spy.af_of(i) or "" for i in range(len(spy.calls))]
        assert all(other not in af for af in afs)                    # one restore per chain, never both
        assert all(expected not in af for af in afs[:-1])            # never on a measurement pass
        if "peak" in order or "dyn" in order:
            assert afs[-1].endswith(expected)
            assert afs[-1].count(expected) == 1
        else:
            assert afs[-1] == ""


class TestResolveChain:
    """Chain resolution computes the effective encode without a synthetic filter."""

    def test_no_encode_resolves_to_flac_default(self) -> None:
        """A chain with no encode filter resolves ``encode`` to FLAC_DEFAULT."""
        palette = {"dyn": DynAudNormInstance(framelen=150, gausssize=15, peak=0.9, maxgain=9.0, targetrms=0.0)}
        resolved = _resolved("n", palette, ["dyn"])
        assert resolved.encode == FLAC_DEFAULT
        # No synthetic FLAC filter is appended.
        assert len(resolved.filters) == 1
        assert resolved.filters[0].type == "dynaudnorm"

    def test_encode_filter_sets_encode_target(self) -> None:
        """An encode filter's params become the resolved encode target."""
        palette = {"aac": EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a")}
        resolved = _resolved("a", palette, ["aac"])
        assert resolved.encode.codec == "aac"
        assert resolved.encode.extension == "m4a"


class TestScaleBitrate:
    """Bitrate scaling multiplies the per-channel rate by the channel count."""

    def test_k_suffix_scaled(self) -> None:
        assert _scale_bitrate("64k", 2) == "128k"

    def test_k_suffix_scaled_51(self) -> None:
        assert _scale_bitrate("64k", 6) == "384k"

    def test_m_suffix_scaled(self) -> None:
        assert _scale_bitrate("0.5m", 2) == "1000k"


class TestChainOutputPath:
    """Output naming follows ``<stream safe name> chain=<name>.<ext>`` (Req 15.2)."""

    def _stream(self, tmp_path, **info_kwargs) -> AudioStream:
        from pyqenc.stream_model import AudioStreamInfo, File

        defaults: dict = {"track_id": 1, "codec_name": "flac", "language": "eng"}
        defaults.update(info_kwargs)
        return AudioStream(
            file = File(path=LongPath(tmp_path) / "movie.mkv"),
            info = AudioStreamInfo(**defaults),
        )

    def test_name_format(self, tmp_path) -> None:
        """The name carries the full stream identity — the display-name theme
        made filesystem-safe — so a consumer can trace an output to its track."""
        stream = self._stream(tmp_path, title="Surround", layout=ChannelLayout.parse("stereo"))
        output_dir = LongPath(tmp_path) / "audio"
        out = chain_output_path(stream, _resolved("night", {}, []), output_dir)
        assert out.name == "#1 (audio-flac) lang=eng ch=stereo title=Surround chain=night.flac"
        # The output lives in the supplied dedicated dir, NOT next to the source.
        assert out.parent == output_dir

    def test_tracks_do_not_collide(self, tmp_path) -> None:
        """Bug guarded: under virtual streams every track points at the source
        file — naming from the source stem made all tracks' outputs share one
        filename and silently overwrite each other (last-one-wins)."""
        t1 = self._stream(tmp_path, track_id=1, language="rus")
        t2 = self._stream(tmp_path, track_id=2, language="eng")
        output_dir = LongPath(tmp_path) / "audio"

        out1 = chain_output_path(t1, _resolved("night", {}, []), output_dir)
        out2 = chain_output_path(t2, _resolved("night", {}, []), output_dir)

        assert out1 != out2, "outputs of different tracks must never share a filename"

    def test_unsafe_title_sanitized(self, tmp_path) -> None:
        """Bug guarded: a human-defined title may carry filesystem-forbidden
        characters (slashes, colons) — the output name must sanitize them
        while the display name keeps the title verbatim."""
        stream = self._stream(tmp_path, title='Bad: "Title/1?')
        output_dir = LongPath(tmp_path) / "audio"

        out = chain_output_path(stream, _resolved("night", {}, []), output_dir)

        assert stream.display_name() == '#1 (audio-flac) lang=eng title=Bad: "Title/1?'
        assert out.name == "#1 (audio-flac) lang=eng title=Bad_ _Title_1_ chain=night.flac"

    def test_extension_is_the_chain_s_own_encode(self, tmp_path) -> None:
        """Bug guarded: the composer took the extension as an argument of its
        own, so a caller could name an output differently from what its chain
        encodes — recovery would then classify the produced file as absent.
        The extension is the chain's effective ``encode``."""
        stream = self._stream(tmp_path)
        output_dir = LongPath(tmp_path) / "audio"
        palette = {"aac": EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a")}

        lossy = chain_output_path(stream, _resolved("enc_only", palette, ["aac"]), output_dir)
        lossless = chain_output_path(stream, _resolved("night", {}, []), output_dir)

        assert lossy.suffix == ".m4a"
        assert lossless.suffix == ".flac"


class TestAudioOutput:
    """The (track, chain) output entity — the audio phase's payload."""

    def test_composition_round_trip(self, source: AudioStream) -> None:
        """Bug guarded: the (stream, chain) output is an eager frozen model
        whose dump re-validates (the payload-family serialization contract)."""
        out = AudioOutput(
            stream=source,
            chain=_resolved("nightlong", {}, []),
            output_path=LongPath("D:/w/audio/#2 (audio-flac) lang=eng chain=nightlong.flac"),
        )
        assert AudioOutput.model_validate(out.model_dump(exclude_none=True)) == out

    def test_safe_name_matches_the_chain_output_site(self, source: AudioStream) -> None:
        """Bug guarded: AudioOutput's safe name drifting from the chain-output
        materialization site (stream safe name + ``chain=<name>``) — recovery
        would classify existing outputs as absent forever."""
        chain = _resolved("night", {}, [])
        out = AudioOutput(stream=source, chain=chain, output_path=LongPath("D:/w/x.flac"))
        assert out.display_name() == f"{source.display_name()}{CHAIN_FILENAME_SUFFIX}night"
        assert out.safe_name() == f"{source.safe_name()}{CHAIN_FILENAME_SUFFIX}night"
        site = chain_output_path(source, chain, LongPath("D:/w/audio"))
        assert site.stem == out.safe_name(), "materialization site must derive the same stem"


# ---------------------------------------------------------------------------
# Golden composed argv — measurement and application passes
# ---------------------------------------------------------------------------

class TestChainCommandGolden:
    """Pin the composed argv for the chain executor's two ffmpeg call sites.

    Bug prevented: the request-model conversion drifting from the original
    hand-built commands — first-audio selector, audio-only flags, ``-af``
    chain, codec/bitrate stage, muxer override for the ``.tmp`` output.
    """

    @pytest.mark.asyncio
    async def test_measurement_pass_golden_argv(self, source: AudioStream, out_dir: Path) -> None:
        palette = {"peak": PeakNormInstance(target_dbfs=-1.0)}
        resolved = _resolved("peak", palette, ["peak"])
        spy = _SpyRunner(stderr_per_call=[["[Parsed_astats_0 @ 0x1] Overall", "[Parsed_astats_0 @ 0x1] Peak level dB: -6.0"]])

        await execute_chain(resolved, source, out_dir, runner=spy)

        assert spy.argv_of(0) == [
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-i", str(source.file.path),
            "-map", "0:2",
            "-af", "astats",
            "-map_chapters", "-1",
            "-f", "null", "-",
        ]

    @pytest.mark.asyncio
    async def test_application_pass_golden_argv(self, source: AudioStream, out_dir: Path) -> None:
        palette = {"aac": EncodeInstance(codec="aac", bitrate_per_channel="64k", extension="m4a")}
        resolved = _resolved("enc_only", palette, ["aac"])
        spy = _SpyRunner()

        await execute_chain(resolved, source, out_dir, runner=spy)

        out_tmp = chain_output_path(source, resolved, out_dir).with_suffix(".tmp")
        assert spy.argv_of(0) == [
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-i", str(source.file.path),
            "-map", "0:2",
            "-c:a", "aac",
            "-b:a", "128k",
            "-map_chapters", "-1",
            "-f", "ipod", str(out_tmp),
        ]
