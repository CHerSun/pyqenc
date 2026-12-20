"""Unit tests for mkvmerge integration in MergePhase.

Observable-behavior only: the two module-level pure helpers
(``_build_mkvmerge_options`` / ``_write_mkvmerge_options_file``) are exercised
directly as public functions, and the phase-level behaviors (options-file
lifecycle, timestamps-required guard) are driven through a REAL ``MergePhase``
built via its real constructor and a real phase registry whose Job / Extraction
/ Probe / Encoding / Audio dependencies carry pre-set COMPLETED typed results,
then run through the public ``merge.run(dry_run=False)`` entry point. Only the
external shell-outs are mocked: mkvmerge (``subprocess.run``) and the
frame-count check (``get_frame_count``) — boundaries, never phase internals. No
``__new__``, no private ``_execute`` / ``_collect_encoded_chunks`` calls,
no private-attr poking.

Covers:
- _build_mkvmerge_options: single chunk, multiple chunks, timestamps placement
- _build_mkvpropedit_args: exact default-duration ns conversion, argv pin
- _write_mkvmerge_options_file: JSON written atomically
- Options file deleted on success, retained on failure (via run())
- mkvpropedit failure fails the strategy without writing a sidecar (via run())
- Merge fails with a clear message when timestamps_path is None / missing (via run())
- Output atomicity: mkvmerge writes the ``.tmp`` twin, propedit patches it,
  then the rename promotes it — the final name appears only after propedit
  succeeded; a failed merge leaves nothing at the final path (via run())
- PARTIAL outputs (final present, sidecar missing) are salvaged by
  re-measuring the existing file — no re-concatenation, encoded chunks not
  required (via run())
- Stale ``.tmp`` twins are swept at recovery (remove_stale_tmp_files)
"""

import json
import os
import tempfile
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest

from pyqenc.app_config import load_app_config
from pyqenc.app_metrics import NoOpAppMetricsCollector
from pyqenc.constants import EXTRACTED_DIR, MERGED_OUTPUT_DIR, TIMESTAMPS_FILENAME
from pyqenc.models import (
    ArtifactState,
    CleanupLevel,
    PhaseOutcome,
    QualityTarget,
    SizedFingerprint,
    Strategy,
)
from pyqenc.phase import Artifact, PhaseRegistry
from pyqenc.phases.audio import AudioPhase, AudioPhaseResult
from pyqenc.phases.encoding import (
    EncodingPhase,
    EncodingPhaseResult,
    WinnerTally,
)
from pyqenc.phases.extraction import ExtractionPhase, ExtractionPhaseResult
from pyqenc.phases.job import JobPhase, JobPhaseResult
from pyqenc.phases.merge import MergePhase
from pyqenc.phases.optimization import OptimizationPhase, OptimizationPhaseResult
from pyqenc.phases.probe import ProbePhase, ProbePhaseResult
from pyqenc.quality import QualityVerdict
from pyqenc.quality_metrics import MeasuredMetrics, MetricStatKey, TargetedMetrics
from pyqenc.stream_model import (
    ExtendedVideoStream,
    MergedVideo,
    ProbedFile,
    VideoStream,
    VideoStreamInfo,
)
from pyqenc.utils.fs import remove_stale_tmp_files
from pyqenc.utils.long_path import LongPath
from pyqenc.utils.yaml_utils import load_model


def _tm(**pairs: float) -> TargetedMetrics:
    """Build a targeted map from sidecar-form keys (``_tm(vmaf-min=96.0)``)."""
    return TargetedMetrics({MetricStatKey.parse(key): value for key, value in pairs.items()})


def _mm(**pairs: float) -> MeasuredMetrics:
    """Build a measured map from sidecar-form keys (``_mm(vmaf-min=96.0)``)."""
    return MeasuredMetrics({MetricStatKey.parse(key): value for key, value in pairs.items()})


def _extended_stream(path: Path, frame_count: int) -> ExtendedVideoStream:
    """An ExtendedVideoStream for the source (fast facet + frame count)."""
    return ExtendedVideoStream(
        stream=VideoStream(
            file=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=path),
            info=VideoStreamInfo(
                track_id=0, codec_name="hevc", fps=24.0,
                fps_fraction=Fraction(24, 1), resolution="1920x1080",
                duration_seconds=3600.0,
            ),
        ),
        frame_count=frame_count,
        crop=__import__("pyqenc.models", fromlist=["CropParams"]).CropParams(),
    )

_APP_CONFIG = load_app_config(default_only=True)

# The single strategy under test and its filesystem-safe form.
_STRATEGY  = "h265+slow"
_SAFE_NAME = _STRATEGY.replace(":", "_")


# ---------------------------------------------------------------------------
# Real-construction helper
# ---------------------------------------------------------------------------

def _by_strategy_name(encoded) -> dict:
    """Key an EncodedChunk by its own strategy name (as encoding.py does)."""
    return {encoded.strategy.display_name(): encoded}


def _encoded_chunk(path: Path, chunk_id: str, strategy_name: str):
    """A minimal EncodedChunk fixture for merge consumption."""
    from decimal import Decimal

    from pyqenc.models import CodecConfig, CropParams, Strategy
    from pyqenc.stream_model import (
        EncodedChunk,
        ExtendedVideoStream,
        ProbedFile,
        VideoStream,
        VideoStreamInfo,
    )

    codec = CodecConfig(
        name="h265-10bit", default_quality=Decimal("20"), default_preset="slow",
        quality_label="CRF", quality_granularity=Decimal("0.5"),
        quality_range=(Decimal("0"), Decimal("51")), presets=["slow"],
    )
    profile, _, preset = strategy_name.partition("+")
    strategy = Strategy(preset=preset or "slow", profile=profile or "h265", codec=codec, profile_args=[])
    return EncodedChunk(
        stream = ExtendedVideoStream(
            stream = VideoStream(
                file = ProbedFile(fingerprint=_STUB_SOURCE_FP, path=path),
                info = VideoStreamInfo(track_id=0, resolution="1920x1080"),
            ),
            frame_count = 24,
            crop        = CropParams(),
        ),
        chunk    = _make_chunk_window(path.parent / "source.mkv"),
        strategy = strategy,
    )


def _make_chunk_window(source):
    """A minimal VideoStreamChunk for the fixture — a 0.0-1.0 s window."""
    from pyqenc.models import CropParams
    from pyqenc.stream_model import (
        ExtendedVideoStream,
        ProbedFile,
        VideoStream,
        VideoStreamChunk,
        VideoStreamInfo,
    )

    return VideoStreamChunk(
        stream = ExtendedVideoStream(
            stream = VideoStream(
                file = ProbedFile(fingerprint=_STUB_SOURCE_FP, path=source),
                info = VideoStreamInfo(track_id=0, resolution="1920x1080"),
            ),
            frame_count = 24,
            crop        = CropParams(),
        ),
        start_timestamp = 0.0,
        end_timestamp   = 1.0,
        frame_count     = 24,
    )



def _make_merge_phase(
    work_dir:        Path,
    source:          Path,
    chunk:           Path,
    *,
    timestamps_path: Path | None,
    frame_count:     int = 100,
) -> MergePhase:
    """Build a REAL ``MergePhase`` via its real constructor and a real registry.

    Every dependency (Job / Extraction / Probe / Encoding / Audio) is a real
    phase instance whose public ``result`` is pre-set to a COMPLETED typed
    result, so the shared dependency walk is a no-op and ``merge.run()`` reaches
    its own recovery + merge work without any internal mocking. The encoding
    result carries a real COMPLETE ``EncodedArtifact`` for ``chunk`` so the real
    ``_collect_encoded_chunks`` reads it. ``resolved_targets`` is empty (default
    config) so quality measurement is skipped — no extra shell-out.

    Args:
        work_dir:        Pipeline work directory.
        source:          Source video path.
        chunk:           A real encoded chunk file on disk.
        timestamps_path: The index location the extraction result reports;
                         ``None`` reports the video component absent, a missing
                         path exercises the merge guard's existence check.
        frame_count:     Source frame count recorded by the ProbePhase result.
    """
    collector = NoOpAppMetricsCollector()
    config    = _APP_CONFIG.model_copy(deep=True)
    plan      = config.build_encoding_plan(optimize=True, measure=True)

    job = JobPhase(
        config, {},
        source = source,
        work_dir   = work_dir,
        force      = False,
        cleanup    = CleanupLevel.NONE,
        no_metrics = True,
        collector  = collector,
    )
    job.result = JobPhaseResult(
        outcome    = PhaseOutcome.COMPLETED,
        message    = "job complete",
        file       = Artifact(payload=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=source), state=ArtifactState.COMPLETE),
        force      = False,
        cleanup    = CleanupLevel.NONE,
        no_metrics = True,
        config     = config,
        work_dir   = work_dir,
    )

    registry: PhaseRegistry = {JobPhase: job}

    extraction = ExtractionPhase(config, registry, video_required=True, collector=collector)
    video_row = Artifact(
        payload = VideoStream(
            file = ProbedFile(fingerprint=_STUB_SOURCE_FP, path=source),
            info = VideoStreamInfo(track_id=0, resolution="1920x1080"),
        ),
        state   = (
            ArtifactState.COMPLETE
            if timestamps_path is not None
            else ArtifactState.ABSENT
        ),
    )
    extraction.result = ExtractionPhaseResult(
        outcome      = PhaseOutcome.COMPLETED,
        message      = "extraction complete",
        video_stream = video_row,
        work_dir     = work_dir,
    )
    registry[ExtractionPhase] = extraction

    probe = ProbePhase(config, registry, collector=collector, crop_params=None, plan=plan)
    probe.result = ProbePhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "probe complete",
        plan      = plan,
        stream    = Artifact(
            payload = _extended_stream(source, frame_count),
            state   = ArtifactState.COMPLETE,
        ),
    )
    registry[ProbePhase] = probe

    encoding = EncodingPhase(config, registry, collector=collector)
    winner   = Artifact(
        payload = _encoded_chunk(chunk, "chunk1", _STRATEGY),
        state   = ArtifactState.COMPLETE,
    )
    encoding.result = EncodingPhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "encoding complete",
        winners   = [winner],
    )
    registry[EncodingPhase] = encoding

    audio = AudioPhase(config, registry, collector=collector)
    audio.result = AudioPhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "audio complete",
    )
    registry[AudioPhase] = audio

    optimization = OptimizationPhase(config, registry, collector=collector)
    optimization.result = OptimizationPhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "optimization complete",
    )
    registry[OptimizationPhase] = optimization

    return MergePhase(config, registry, collector=collector)


# ---------------------------------------------------------------------------
# _build_mkvmerge_options
# ---------------------------------------------------------------------------

class TestBuildMkvmergeOptions:
    """_build_mkvmerge_options returns the correct argument list."""

    def test_single_chunk_no_plus_prefix(self, tmp_path: Path) -> None:
        """One chunk → no '+' prefix on the chunk path."""
        chunk   = tmp_path / "chunk1.mkv"
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options([chunk], output, ts_path)

        # The chunk path must appear without a '+' prefix
        assert str(chunk) in args
        assert f"+{chunk}" not in args

    def test_multiple_chunks_first_no_prefix(self, tmp_path: Path) -> None:
        """N chunks → first chunk has no '+' prefix."""
        chunks  = [tmp_path / f"chunk{i}.mkv" for i in range(3)]
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options(chunks, output, ts_path)

        assert str(chunks[0]) in args
        assert f"+{chunks[0]}" not in args

    def test_multiple_chunks_subsequent_have_plus_prefix(self, tmp_path: Path) -> None:
        """N chunks → all chunks after the first are preceded by '+'."""
        chunks  = [tmp_path / f"chunk{i}.mkv" for i in range(3)]
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options(chunks, output, ts_path)

        for chunk in chunks[1:]:
            assert f"+{os.fspath(chunk)}" in args, (
                f"Expected '+{chunk}' in args, got: {args}"
            )

    def test_output_flag_present(self, tmp_path: Path) -> None:
        """'-o' and the output path must be in the args."""
        chunk   = tmp_path / "chunk1.mkv"
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options([chunk], output, ts_path)

        assert "-o" in args
        o_index = args.index("-o")
        assert args[o_index + 1] == os.fspath(output)

    def test_timestamps_placement_before_first_chunk(self, tmp_path: Path) -> None:
        """'--timestamps 0:<path>' must appear before the first chunk."""
        chunks  = [tmp_path / f"chunk{i}.mkv" for i in range(2)]
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options(chunks, output, ts_path)

        assert "--timestamps" in args
        ts_index    = args.index("--timestamps")
        ts_value    = args[ts_index + 1]
        chunk0_index = args.index(os.fspath(chunks[0]))

        assert ts_value == f"0:{ts_path}", (
            f"Expected '0:{ts_path}', got {ts_value!r}"
        )
        assert ts_index < chunk0_index, (
            "--timestamps must appear before the first chunk"
        )

    def test_timestamps_not_applied_to_subsequent_chunks(self, tmp_path: Path) -> None:
        """'--timestamps' must appear exactly once (only for the first chunk)."""
        chunks  = [tmp_path / f"chunk{i}.mkv" for i in range(3)]
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options(chunks, output, ts_path)

        assert args.count("--timestamps") == 1, (
            f"Expected exactly 1 '--timestamps', got {args.count('--timestamps')}"
        )

    def test_no_default_duration_flag(self, tmp_path: Path) -> None:
        """Bug guarded: ``--default-duration`` is an mkvmerge *input-track*
        reinterpretation option — it never reaches the output header, so its
        presence would imply a false guarantee while mkvmerge keeps deriving
        DefaultDuration from the ms-rounded restored timestamps. The header is
        restored by the post-merge mkvpropedit step instead."""
        chunk   = tmp_path / "chunk1.mkv"
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options([chunk], output, ts_path)

        assert "--default-duration" not in args

    def test_returns_list_of_strings(self, tmp_path: Path) -> None:
        """Return type must be list[str]."""
        chunk   = tmp_path / "chunk1.mkv"
        output  = tmp_path / "output.mkv"
        ts_path = tmp_path / "timestamps.txt"

        args = MergePhase._build_mkvmerge_options([chunk], output, ts_path)

        assert isinstance(args, list)
        assert all(isinstance(a, str) for a in args)


# ---------------------------------------------------------------------------
# _build_mkvpropedit_args — default-duration ns conversion
# ---------------------------------------------------------------------------

class TestDefaultDurationNs:
    """fps → nanosecond DefaultDuration conversion is exact at NTSC rates."""

    def test_ntsc_rate_rounds_exactly(self) -> None:
        """Bug guarded: float math drifts at NTSC rates — the exact rational
        path must produce the canonical 24000/1001 duration of 41 708 333 ns
        (the value the source container itself carries)."""
        args = MergePhase._build_mkvpropedit_args(Path("output.mkv"), Fraction(24000, 1001))
        assert "default-duration=41708333" in args

    def test_integer_rate(self) -> None:
        """24 fps → 1e9/24 ns rounded to the nearest integer."""
        args = MergePhase._build_mkvpropedit_args(Path("output.mkv"), Fraction(24, 1))
        assert "default-duration=41666667" in args

    def test_common_rates_stay_exact(self) -> None:
        """25/50/60 fps divide 1e9 exactly — no rounding may occur."""
        for fps, expected in ((Fraction(25), 40_000_000),
                              (Fraction(50), 20_000_000),
                              (Fraction(60), 16_666_667)):
            args = MergePhase._build_mkvpropedit_args(Path("output.mkv"), fps)
            assert f"default-duration={expected}" in args


class TestBuildMkvpropeditArgs:
    """The post-merge header patch command shape."""

    def test_full_command_pinned(self, tmp_path: Path) -> None:
        """Bug guarded: mkvpropedit rejects suffixed values ('41708333ns' is
        not an unsigned integer) — the value must be a bare integer, applied
        to the first video track of the merged file. The output is passed as
        a path-like (str(Path) in command building is forbidden — it can drop
        the extended-length prefix)."""
        output = tmp_path / "output.mkv"

        args = MergePhase._build_mkvpropedit_args(output, Fraction(24000, 1001))

        assert args == [
            "mkvpropedit", output,
            "--edit", "track:v1",
            "--set", "default-duration=41708333",
        ]
        assert all(isinstance(a, (str, Path)) for a in args)


# ---------------------------------------------------------------------------
# _tmp_output_path — the pre-rename twin name
# ---------------------------------------------------------------------------

class TestTmpOutputPath:
    """The merge temp destination takes the standard ``<stem>.tmp`` spelling.

    Verified against mkvmerge v102: it writes partial output directly at its
    destination name, and an unrecognized extension defaults to Matroska —
    so the plain temp name is a valid target and the standard ``*.tmp``
    sweep owns the remnant.
    """

    def test_derivation_pinned(self) -> None:
        output = Path("merged/movie h265_slow.mkv")

        assert MergePhase._tmp_output_path(output) == Path("merged/movie h265_slow.tmp")

    def test_long_path_type_preserved(self) -> None:
        """LongPath must survive the derivation — the twin participates in
        the same subprocess and file I/O as the final output."""
        output = LongPath("merged/movie h265_slow.mkv")

        assert isinstance(MergePhase._tmp_output_path(output), LongPath)


# ---------------------------------------------------------------------------
# _write_mkvmerge_options_file
# ---------------------------------------------------------------------------

class TestWriteMkvmergeOptionsFile:
    """_write_mkvmerge_options_file writes a valid JSON array atomically."""

    def test_file_is_created(self, tmp_path: Path) -> None:
        path = tmp_path / "options.json"
        MergePhase._write_mkvmerge_options_file(path, ["-o", "out.mkv", "chunk.mkv"])
        assert path.exists()

    def test_content_is_valid_json_array(self, tmp_path: Path) -> None:
        args = ["-o", "out.mkv", "--timestamps", "0:/ts.txt", "chunk.mkv"]
        path = tmp_path / "options.json"
        MergePhase._write_mkvmerge_options_file(path, args)

        loaded = json.loads(path.read_text(encoding="utf-8"))
        assert loaded == args

    def test_tmp_file_not_left_behind(self, tmp_path: Path) -> None:
        path = tmp_path / "options.json"
        MergePhase._write_mkvmerge_options_file(path, ["-o", "out.mkv"])

        tmp_file = tmp_path / "options.tmp"
        assert not tmp_file.exists()

    def test_unicode_paths_preserved(self, tmp_path: Path) -> None:
        """Non-ASCII characters in paths must be preserved (ensure_ascii=False)."""
        unicode_path = "/path/to/movie.mkv"
        args = ["-o", unicode_path]
        path = tmp_path / "options.json"
        MergePhase._write_mkvmerge_options_file(path, args)

        loaded = json.loads(path.read_text(encoding="utf-8"))
        assert loaded[1] == unicode_path


# ---------------------------------------------------------------------------
# Options-file lifecycle (driven through run())
# ---------------------------------------------------------------------------

class TestMkvmergeOptionsFileLifecycle:
    """The concat options file is deleted on success and retained on failure.

    Driven through the public ``merge.run(dry_run=False)`` surface against a
    real MergePhase; only the external shell-outs (mkvmerge + mkvpropedit via
    ``subprocess.run``) and ``get_frame_count`` are mocked.
    """

    def test_options_file_deleted_on_success(self) -> None:
        """Bug guarded: a leftover ``concat_*.json`` after a SUCCESSFUL merge
        would pollute ``final/`` and mislead recovery into thinking a merge is
        mid-flight. On success the options file must be gone, and the output
        must have been promoted from its ``.tmp.mkv`` twin to the final name.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            source = tmp_path / "source.mkv"
            source.write_bytes(b"\x00" * 64)

            ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
            ts_file.parent.mkdir(parents=True, exist_ok=True)
            ts_file.write_text("# timestamp format v2\n0\n42\n", encoding="utf-8")

            chunk = work_dir / "chunk1.mkv"
            chunk.write_bytes(b"\x00" * 64)

            merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=ts_file)

            merged_dir   = work_dir / MERGED_OUTPUT_DIR
            output_file  = merged_dir / f"{source.stem} {_SAFE_NAME}.mkv"
            tmp_output   = merged_dir / f"{source.stem} {_SAFE_NAME}.tmp"
            options_file = merged_dir / f"concat_{_SAFE_NAME}.json"

            def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
                if cmd[0] == "mkvpropedit":
                    # Header patch runs on the tmp twin, after the options
                    # file is cleaned up and before the promotion rename.
                    assert tmp_output.exists(), "Tmp twin must exist when mkvpropedit is called"
                    assert not output_file.exists(), "Final name must not exist before the rename"
                    result = MagicMock()
                    result.returncode = 0
                    result.stderr = ""
                    return result
                # Options file must exist at the moment mkvmerge is invoked.
                assert options_file.exists(), "Options file must exist when mkvmerge is called"
                tmp_output.write_bytes(b"\x00" * 128)
                result = MagicMock()
                result.returncode = 0
                result.stderr = ""
                return result

            with (
                patch("pyqenc.phases.merge.subprocess.run", side_effect=fake_subprocess_run),
                patch("pyqenc.phases.merge.get_frame_count", return_value=100),
            ):
                result = merge.run(dry_run=False)

            assert result.outcome == PhaseOutcome.COMPLETED, (
                f"Expected COMPLETED, got {result.outcome} (message={result.message!r})"
            )
            assert not options_file.exists(), (
                "Options file must be deleted after a successful merge"
            )
            assert output_file.exists(), "Verified output must be promoted to the final name"
            assert not tmp_output.exists(), "Tmp twin must be gone after the promotion rename"

    def test_options_file_retained_on_failure(self) -> None:
        """Bug guarded: discarding the ``concat_*.json`` when mkvmerge FAILS
        would destroy the exact argument list needed to reproduce/debug the
        failure. On failure the options file must remain on disk.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            source = tmp_path / "source.mkv"
            source.write_bytes(b"\x00" * 64)

            ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
            ts_file.parent.mkdir(parents=True, exist_ok=True)
            ts_file.write_text("# timestamp format v2\n0\n42\n", encoding="utf-8")

            chunk = work_dir / "chunk1.mkv"
            chunk.write_bytes(b"\x00" * 64)

            merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=ts_file)

            merged_dir   = work_dir / MERGED_OUTPUT_DIR
            options_file = merged_dir / f"concat_{_SAFE_NAME}.json"

            def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
                result = MagicMock()
                result.returncode = 1
                result.stderr = "error: something went wrong"
                return result

            with patch("pyqenc.phases.merge.subprocess.run", side_effect=fake_subprocess_run):
                result = merge.run(dry_run=False)

            assert result.outcome == PhaseOutcome.FAILED, (
                f"Expected FAILED, got {result.outcome}"
            )
            assert options_file.exists(), (
                "Options file must be retained after a failed merge"
            )
            output_file = merged_dir / f"{source.stem} {_SAFE_NAME}.mkv"
            assert not output_file.exists(), (
                "A failed merge must leave nothing at the final path"
            )

    def test_propedit_failure_fails_strategy(self) -> None:
        """Bug guarded: silently swallowing a mkvpropedit failure would
        deliver a final whose header misdeclares the frame rate and reads as
        VFR — the exact defect the patch step exists to fix. A non-zero exit
        must fail the strategy merge (no sidecar → output stays PARTIAL for
        recovery to re-merge) and must not promote the tmp twin.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            source = tmp_path / "source.mkv"
            source.write_bytes(b"\x00" * 64)

            ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
            ts_file.parent.mkdir(parents=True, exist_ok=True)
            ts_file.write_text("# timestamp format v2\n0\n42\n", encoding="utf-8")

            chunk = work_dir / "chunk1.mkv"
            chunk.write_bytes(b"\x00" * 64)

            merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=ts_file)

            merged_dir  = work_dir / MERGED_OUTPUT_DIR
            output_file = merged_dir / f"{source.stem} {_SAFE_NAME}.mkv"
            tmp_output  = merged_dir / f"{source.stem} {_SAFE_NAME}.tmp"

            def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
                result = MagicMock()
                if cmd[0] == "mkvpropedit":
                    result.returncode = 2
                    result.stderr = "Error: The changes could not be written."
                else:
                    tmp_output.write_bytes(b"\x00" * 128)
                    result.returncode = 0
                    result.stderr = ""
                return result

            with patch("pyqenc.phases.merge.subprocess.run", side_effect=fake_subprocess_run):
                result = merge.run(dry_run=False)

            assert result.outcome == PhaseOutcome.FAILED, (
                f"Expected FAILED, got {result.outcome}"
            )
            sidecar = output_file.with_suffix(".yaml")
            assert not output_file.exists(), (
                "Final path must stay empty when the header patch fails — "
                "the artifact must stay ABSENT so recovery re-merges"
            )
            assert tmp_output.exists(), "Concatenated tmp twin stays on disk for debugging"
            assert not sidecar.exists(), "No sidecar may be written when the header patch fails"


# ---------------------------------------------------------------------------
# Stale tmp twins (recovery sweep)
# ---------------------------------------------------------------------------

class TestStaleTmpTwinSwept:
    """A crash mid-merge leaves only the ``.tmp`` twin on disk; the
    recovery-time stale sweep must remove it so it can never be mistaken
    for — or block — the real output."""

    def test_sweep_removes_tmp_twin(self, tmp_path: Path) -> None:
        twin = tmp_path / "movie h265_slow.tmp"
        twin.write_bytes(b"\x00" * 16)

        remove_stale_tmp_files(tmp_path)

        assert not twin.exists()

    def test_sweep_keeps_real_outputs(self, tmp_path: Path) -> None:
        """Only temp spellings are removed — a real merged output (no
        ``.tmp``) must survive the sweep."""
        output = tmp_path / "movie h265_slow.mkv"
        output.write_bytes(b"\x00" * 16)

        remove_stale_tmp_files(tmp_path)

        assert output.exists()


# ---------------------------------------------------------------------------
# PARTIAL salvage (driven through run())
# ---------------------------------------------------------------------------

class TestPartialSalvage:
    """A PARTIAL output (final present, sidecar missing) is UNVERIFIABLE —
    nothing vouches for what produced the file, so it is RE-MERGED in place
    (Req 49/50; the 2026-10-08 audit's F3: the old rename-first re-measure
    accepted a stale concat as current after an input change between crash
    and rerun). The old file stays present until the promotion rename.

    The sampling-ONLY difference keeps the concat and re-measures — that
    case is pinned in TestPerFileAcceptance.
    """

    def test_partial_is_remerged_with_concat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            source = tmp_path / "source.mkv"
            source.write_bytes(b"\x00" * 64)

            ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
            ts_file.parent.mkdir(parents=True, exist_ok=True)
            ts_file.write_text("# timestamp format v2\n0\n42\n", encoding="utf-8")

            chunk = work_dir / "chunk1.mkv"
            chunk.write_bytes(b"\x00" * 64)

            merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=ts_file)

            # The PARTIAL state: finished output at the final name, no sidecar.
            merged_dir  = work_dir / MERGED_OUTPUT_DIR
            merged_dir.mkdir(parents=True, exist_ok=True)
            output_file = merged_dir / f"{source.stem} {_SAFE_NAME}.mkv"
            output_file.write_bytes(b"\x00" * 128)

            def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
                result = MagicMock()
                result.returncode = 0
                result.stderr = ""
                if cmd[0] == "mkvmerge":
                    # mkvmerge reads its args from the options file —
                    # materialize the tmp twin it names.
                    import json as _json

                    options_path = Path(str(cmd[1])[1:])
                    args = _json.loads(options_path.read_text(encoding="utf-8"))
                    tmp_out = Path(args[args.index("-o") + 1])
                    tmp_out.parent.mkdir(parents=True, exist_ok=True)
                    tmp_out.write_bytes(b"\x00" * 128)
                return result

            with (
                patch(
                    "pyqenc.phases.merge.subprocess.run",
                    side_effect=fake_subprocess_run,
                ) as mock_subprocess,
                patch("pyqenc.phases.merge.get_frame_count", return_value=100),
            ):
                result = merge.run(dry_run=False)

            mock_subprocess.assert_called(), "unverifiable sidecar must re-merge"
            assert result.outcome == PhaseOutcome.COMPLETED, (
                f"Expected COMPLETED, got {result.outcome} (message={result.message!r})"
            )
            assert output_file.exists(), "re-merge promotes to the same final name"
            assert output_file.with_suffix(".yaml").exists(), (
                "Sidecar must be written — the artifact completes"
            )
            complete = [a for a in result.merged if a.state == ArtifactState.COMPLETE]
            assert len(complete) == 1
            assert complete[0].payload.frame_count == 100


# ---------------------------------------------------------------------------
# Timestamps required (driven through run())
# ---------------------------------------------------------------------------

class TestMergeFailsWithoutTimestamps:
    """When ``timestamps_path`` is None or points to a missing file, the merge
    must fail rather than silently producing output without PTS restoration.

    Driven through the public ``merge.run(dry_run=False)`` surface.
    """

    def test_merge_fails_when_timestamps_path_is_none(self) -> None:
        """Bug guarded: merging without timestamps would drop PTS restoration,
        breaking source-fidelity for VFR content. A ``None`` timestamps path
        must yield a FAILED result.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            source = tmp_path / "source.mkv"
            source.write_bytes(b"\x00" * 64)

            chunk = work_dir / "chunk1.mkv"
            chunk.write_bytes(b"\x00" * 64)

            merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=None)

            with patch("pyqenc.phases.merge.subprocess.run") as mock_run:
                result = merge.run(dry_run=False)
                mock_run.assert_not_called()

            assert result.outcome == PhaseOutcome.FAILED, (
                f"Expected FAILED when timestamps_path is None, got {result.outcome}"
            )

    def test_merge_fails_when_timestamps_file_missing(self) -> None:
        """Bug guarded: a stale timestamps path that no longer exists on disk
        must not be trusted — merging would fail at the mkvmerge boundary or
        drop PTS. A missing timestamps file must yield a FAILED result.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            source = tmp_path / "source.mkv"
            source.write_bytes(b"\x00" * 64)

            # Path that does NOT exist on disk.
            missing_ts = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME

            chunk = work_dir / "chunk1.mkv"
            chunk.write_bytes(b"\x00" * 64)

            merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=missing_ts)

            with patch("pyqenc.phases.merge.subprocess.run") as mock_run:
                result = merge.run(dry_run=False)
                mock_run.assert_not_called()

            assert result.outcome == PhaseOutcome.FAILED, (
                f"Expected FAILED when timestamps file is missing, got {result.outcome}"
            )

    def test_merge_fails_message_mentions_failure(self) -> None:
        """Bug guarded: a silent/empty failure message would leave the user with
        no signal about WHY the merge failed. The failure result must carry a
        message or error mentioning the failure/timestamps.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            source = tmp_path / "source.mkv"
            source.write_bytes(b"\x00" * 64)

            chunk = work_dir / "chunk1.mkv"
            chunk.write_bytes(b"\x00" * 64)

            merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=None)

            with patch("pyqenc.phases.merge.subprocess.run"):
                result = merge.run(dry_run=False)

            combined = result.message
            assert "fail" in combined.lower() or "timestamps" in combined.lower(), (
                f"Expected failure message to mention 'fail' or 'timestamps', got: {combined!r}"
            )


# ---------------------------------------------------------------------------
# Missed-targets warning (completion-line escalation)
# ---------------------------------------------------------------------------

def _make_phase() -> MergePhase:
    """A minimal MergePhase (real config, empty registry) for the warning tests."""
    from pyqenc.app_metrics import NoOpAppMetricsCollector

    return MergePhase(
        _APP_CONFIG, {}, collector=NoOpAppMetricsCollector(),
    )


def _targets_phase(targets: list[str], tallies: dict[str, WinnerTally]) -> MergePhase:
    """A MergePhase whose probe carries *targets* and whose encoding result
    carries the winner *tallies*; every other dependency is absent."""
    plan      = _APP_CONFIG.build_encoding_plan(
        optimize=True, measure=True, strategies=["h265-aq+slow"], targets=targets,
    )
    collector = NoOpAppMetricsCollector()
    registry: dict = {}
    probe = ProbePhase(_APP_CONFIG, registry, collector=collector, crop_params=None, plan=plan)
    probe.result = ProbePhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="probe complete", plan=plan,
    )
    registry[ProbePhase] = probe
    encoding = EncodingPhase(_APP_CONFIG, registry, collector=collector)
    encoding.result = EncodingPhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="encoding complete", tallies=tallies,
    )
    registry[EncodingPhase] = encoding
    return MergePhase(_APP_CONFIG, registry, collector=collector)


class TestTargetsStateReport:
    """The merged strategy's outcome is stated where the merge happened (spec
    2026-12-20 budget-shifted-soft-targets, Req 8.4).

    Bug guarded: the merge phase judged the whole video by the funding rule
    and reported every soft target below its bar as "unfunded at merge
    level" — a whole-video statistic has no budget, so the note could never
    read otherwise, and a strategy that met every target through funding
    read like a miss.
    """

    TARGETS: ClassVar[list[QualityTarget]] = [
        QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=93.0, soft=True),
        QualityTarget(identity=MetricStatKey.parse("psnr-min"), value=43.0),
    ]
    ALL_MET:     ClassVar[WinnerTally] = WinnerTally(passed=73, funded=43)
    SOME_MISSED: ClassVar[WinnerTally] = WinnerTally(passed=70, funded=43, missed=3)

    @staticmethod
    def _report(caplog, targets, metrics, tally, *, fixed_quality: bool = False):
        """Log the report and return its records."""
        import logging as _logging

        caplog.clear()
        with caplog.at_level(_logging.INFO, logger="pyqenc.phases.merge"):
            _make_phase()._report_targets_state(
                targets, fixed_quality=fixed_quality,
                strategy_name="h265+slow", metrics_dict=metrics, tally=tally,
            )
        return caplog.records

    @staticmethod
    def _messages(records, level: int) -> list[str]:
        """The messages logged at *level*."""
        return [record.getMessage() for record in records if record.levelno == level]

    def test_hard_miss_is_a_warning_naming_the_missed_metrics(self, caplog) -> None:
        """The warning is WARNING level, names the strategy and each missed
        metric with its measured AND target value; met metrics stay out."""
        import logging as _logging

        records = self._report(caplog, self.TARGETS, _mm(vmaf_min=96.5, psnr_min=42.8), None)
        warnings = self._messages(records, _logging.WARNING)
        assert len(warnings) == 1, "exactly one warning expected"
        msg = warnings[0]
        assert "h265+slow" in msg and "missed quality targets" in msg
        assert "psnr-min" in msg and "42.8" in msg and "43.0" in msg
        assert "vmaf-min" not in msg, "met metrics must not appear in the warning"

    def test_nothing_is_reported_when_every_target_is_met(self, caplog) -> None:
        """A strategy that meets every target strictly says nothing — the
        completion line and the summary table already carry it."""
        assert self._report(caplog, self.TARGETS, _mm(vmaf_min=93.5, psnr_min=43.5), self.ALL_MET) == []

    def test_report_suppressed_on_fixed_quality_runs(self, caplog) -> None:
        """Config targets are search-tuned vocabulary — at a fixed knob they
        would read as all-miss noise, so nothing is reported (Req 9.6)."""
        assert self._report(
            caplog, self.TARGETS, _mm(vmaf_min=88.3, psnr_min=42.8), self.SOME_MISSED,
            fixed_quality=True,
        ) == []

    def test_funded_soft_targets_are_a_note_naming_the_funding(self, caplog) -> None:
        """A soft target below its bar with every winner meeting its targets
        is a note, never a warning: it states that the targets are met, how
        many chunks by funding, and the merged shortfall."""
        import logging as _logging

        records = self._report(
            caplog, self.TARGETS, _mm(vmaf_min=91.6, psnr_min=44.5), self.ALL_MET,
        )
        assert self._messages(records, _logging.WARNING) == []
        notes = self._messages(records, _logging.INFO)
        assert len(notes) == 1, "exactly one note expected"
        msg = notes[0]
        assert "h265+slow" in msg and "targets met" in msg
        assert "43 of 116 chunk(s) by soft-target funding" in msg
        assert "vmaf-min" in msg and "91.6" in msg and "vmaf-min:~93.0" in msg and "short 1.4" in msg
        assert "psnr-min" not in msg, "met metrics must not appear"

    def test_note_without_a_tally_states_no_counts(self, caplog) -> None:
        """Without the encoding phase's record the note states the shortfall
        only — it claims nothing about the chunks."""
        import logging as _logging

        records = self._report(caplog, self.TARGETS, _mm(vmaf_min=91.6, psnr_min=44.5), None)
        notes = self._messages(records, _logging.INFO)
        assert len(notes) == 1
        assert "vmaf-min:~93.0" in notes[0] and "chunk(s)" not in notes[0]

    def test_winner_below_targets_is_a_warning_naming_the_chunks(self, caplog) -> None:
        """A chunk whose winner is below its targets fails the strategy: a
        warning with the count and the merged shortfalls."""
        import logging as _logging

        records = self._report(
            caplog, self.TARGETS, _mm(vmaf_min=91.0, psnr_min=44.5), self.SOME_MISSED,
        )
        warnings = self._messages(records, _logging.WARNING)
        assert len(warnings) == 1
        msg = warnings[0]
        assert "missed quality targets" in msg and "3 of 116 chunk(s) missed their targets" in msg
        assert "vmaf-min:~93.0" in msg and "short 2.0" in msg
        assert "psnr-min" not in msg, "met metrics must not appear"

    def test_winner_below_targets_fails_a_clean_merged_output(self, caplog) -> None:
        """The merged output can read above every bar while a chunk's winner
        does not: the strategy still failed."""
        import logging as _logging

        records = self._report(
            caplog, self.TARGETS, _mm(vmaf_min=96.0, psnr_min=44.5), self.SOME_MISSED,
        )
        assert self._messages(records, _logging.WARNING) == [
            "⚠ h265+slow missed quality targets — 3 of 116 chunk(s) missed their targets",
        ]

    def test_hard_miss_escalates_with_chunks_and_soft_shortfalls_listed(self, caplog) -> None:
        """A hard miss keeps the WARNING; the chunks below targets and the
        soft shortfalls ride along, the soft one named by its typed target."""
        import logging as _logging

        records = self._report(
            caplog, self.TARGETS, _mm(vmaf_min=91.6, psnr_min=42.8), self.SOME_MISSED,
        )
        warnings = self._messages(records, _logging.WARNING)
        assert len(warnings) == 1
        msg = warnings[0]
        assert "missed quality targets" in msg and "3 of 116 chunk(s) missed their targets" in msg
        assert "(target psnr-min:43.0)" in msg
        assert "vmaf-min:~93.0" in msg, "soft entry keeps its ~ marker"


class TestLiveVerdict:
    """The merged strategy's verdict behind the summary table's mark (spec
    2026-12-20 budget-shifted-soft-targets, Req 8.2–8.3).

    Bug guarded: the merge phase applied the funding rule to the whole video —
    a whole-video statistic has no budget, so a strategy that met every
    target through funding carried the miss mark.
    """

    STRATEGY  = "h265-aq+slow"
    TARGETS: ClassVar[list[str]] = ["vmaf-min:~93.0", "psnr-min:43.0"]

    def test_funded_soft_targets_do_not_fail_the_strategy(self) -> None:
        """A soft target below its bar on the merged output passes while every
        winner met its targets."""
        phase = _targets_phase(self.TARGETS, {self.STRATEGY: WinnerTally(passed=73, funded=43)})
        assert phase._live_verdict(_mm(vmaf_min=91.6, psnr_min=44.5), self.STRATEGY) is QualityVerdict.PASS

    def test_hard_target_missed_on_the_merged_output_fails(self) -> None:
        """Hard targets are judged on the merged output."""
        phase = _targets_phase(self.TARGETS, {self.STRATEGY: WinnerTally(passed=116)})
        assert phase._live_verdict(_mm(vmaf_min=96.0, psnr_min=42.8), self.STRATEGY) is QualityVerdict.MISS

    def test_winner_below_targets_fails_the_strategy(self) -> None:
        """A chunk whose winner is below its targets fails the strategy even
        where the merged output reads above every bar."""
        phase = _targets_phase(self.TARGETS, {self.STRATEGY: WinnerTally(passed=113, missed=3)})
        assert phase._live_verdict(_mm(vmaf_min=96.0, psnr_min=44.5), self.STRATEGY) is QualityVerdict.MISS

    def test_no_budget_is_applied_to_the_merged_output(self) -> None:
        """A set of soft targets alone is not judged by a merge-level budget:
        with the winners' record clean the strategy passes."""
        phase = _targets_phase(["vmaf-min:~93.0"], {self.STRATEGY: WinnerTally(funded=116)})
        assert phase._live_verdict(_mm(vmaf_min=91.6), self.STRATEGY) is QualityVerdict.PASS


class TestInlineMetricMarks:
    """The completion line's per-target marks (spec 2026-12-20
    budget-shifted-soft-targets, Req 8.5)."""

    TARGETS:  ClassVar[list[str]] = ["vmaf-min:~93.0", "psnr-min:43.0"]
    STRATEGY  = "h265-aq+slow"

    def test_funded_soft_target_below_its_bar_carries_the_approximate_mark(self) -> None:
        """A soft target below its bar under funding reads ``≈``, never
        ``✘``; a target above its bar keeps ``✔``."""
        phase = _targets_phase(self.TARGETS, {self.STRATEGY: WinnerTally(passed=73, funded=43)})
        line  = phase._fmt_inline_metrics(_mm(vmaf_min=91.6, psnr_min=44.5), chunks_missed=False)
        assert "vmaf-min=91.6 ≈" in line and "psnr-min=44.5 ✔" in line
        assert "✘" not in line

    def test_truly_missed_targets_carry_the_miss_mark(self) -> None:
        """A soft target below its bar on a strategy with a winner below its
        targets, and a hard target below its bar, read ``✘``."""
        phase = _targets_phase(self.TARGETS, {self.STRATEGY: WinnerTally(passed=113, missed=3)})
        line  = phase._fmt_inline_metrics(_mm(vmaf_min=91.6, psnr_min=42.8), chunks_missed=True)
        assert "vmaf-min=91.6 ✘" in line and "psnr-min=42.8 ✘" in line


# ---------------------------------------------------------------------------
# Fixed-run merged-output naming (TODO §86 quick fix)
# ---------------------------------------------------------------------------

def _fixed_strategy_fixture(fixed: str, granularity: str = "0.5", label: str = "CRF") -> Strategy:
    """A strategy whose codec range is collapsed at the *fixed* value."""
    from decimal import Decimal

    from pyqenc.models import CodecConfig

    codec = CodecConfig(
        name="h265-10bit", default_quality=Decimal(fixed), default_preset="slow",
        quality_range=(Decimal(fixed), Decimal(fixed)),
        quality_granularity=Decimal(granularity),
        quality_label=label, presets=["slow"],
    )
    return Strategy(preset="slow", profile="h265-aq", codec=codec, profile_args=[])


class TestPinnedQualitySuffix:
    """The per-strategy rendering: sanitized label + granularity-quantized value.

    The uniformity gate is gone (M-2b): the suffix is per-strategy whenever
    that strategy's own range is a single point."""

    def test_quantized_to_strategy_granularity(self) -> None:
        """-q 18 at 0.5 granularity renders 18.0 — uniform with 17.5-style
        siblings, never 'CRF=18' next to 'CRF=17.5'."""
        assert MergedVideo.fixed_quality_suffix(_fixed_strategy_fixture("18")) == " CRF=18.0"
        assert MergedVideo.fixed_quality_suffix(_fixed_strategy_fixture("17.5")) == " CRF=17.5"

    def test_integer_granularity_stays_integral(self) -> None:
        strategy = _fixed_strategy_fixture("18", granularity="1", label="QP")
        assert MergedVideo.fixed_quality_suffix(strategy) == " QP=18"

    def test_spelling_independent(self) -> None:
        """CLI '18' and profile '18.0' quantize to the identical name form."""
        assert MergedVideo.fixed_quality_suffix(_fixed_strategy_fixture("18")) == " CRF=18.0"
        assert MergedVideo.fixed_quality_suffix(_fixed_strategy_fixture("18.0")) == " CRF=18.0"

    def test_label_sanitized_filesystem_safe(self) -> None:
        """VBR labels like Mbit/s land filesystem-safe in the name."""
        strategy = _fixed_strategy_fixture("20", granularity="0.5", label="Mbit/s")
        assert MergedVideo.fixed_quality_suffix(strategy) == " Mbit_s=20.0"

    def test_ranged_strategy_carries_no_suffix(self) -> None:
        """Search-mode outputs get no quality distinguisher (Req 7)."""
        from decimal import Decimal

        from pyqenc.models import CodecConfig

        codec = CodecConfig(
            name="h265-10bit", default_quality=Decimal("18"), default_preset="slow",
            quality_label="CRF", quality_granularity=Decimal("0.5"),
            quality_range=(Decimal("6"), Decimal("30")), presets=["slow"],
        )
        strategy = Strategy(preset="slow", profile="h265-aq", codec=codec, profile_args=[])
        assert MergedVideo.fixed_quality_suffix(strategy) == ""
        assert MergedVideo.output_file_name("test", strategy) == "test h265-aq+slow.mkv"

    def test_non_uniform_fixed_run_each_output_suffixed(self, tmp_path: Path) -> None:
        """M-2b: two collapsed strategies of DIFFERENT values each name their
        own output — the old uniformity gate silently dropped both suffixes
        and a stale same-name reuse became possible."""
        a = _fixed_strategy_fixture("18")
        b = _fixed_strategy_fixture("20")
        assert MergedVideo.output_file_name("test", a) == "test h265-aq+slow CRF=18.0.mkv"
        assert MergedVideo.output_file_name("test", b) == "test h265-aq+slow CRF=20.0.mkv"


class TestFixedMergeRecoveryNaming:
    """Recovery classifies fixed-run outputs under the q-suffixed name."""

    def test_fixed_run_expects_suffixed_output_and_surplus_kept(
        self, tmp_path: Path,
    ) -> None:
        """A uniform fixed run expects ``<stem> <strategy> q18.0.mkv``; a
        pre-existing plain-name output (search-mode era) is surplus, kept in
        place — never silently reused as this run's product."""
        from decimal import Decimal

        from pyqenc.phases.encoding import EncodingPhase, EncodingPhaseResult

        source = tmp_path / "test.mkv"
        source.write_bytes(b"\x00" * 64)
        chunk = tmp_path / "chunk1.q18.0.mkv"
        chunk.write_bytes(b"\x00" * 128)
        work_dir = tmp_path / "work"
        timestamps = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
        timestamps.parent.mkdir(parents=True, exist_ok=True)
        timestamps.write_text("0\n", encoding="utf-8")

        phase = _make_merge_phase(
            work_dir, source, chunk, timestamps_path=timestamps, frame_count=24,
        )
        config = phase._config
        probe_result = phase._phases[ProbePhase].result
        assert probe_result is not None
        probe_result.plan = config.build_encoding_plan(optimize=True, measure=True,
            strategies = ["h265-aq+slow"],
            quality    = (Decimal("18"), Decimal("18")),
        )
        fixed_strategy = probe_result.plan.strategies[0]

        encoding = phase._phases[EncodingPhase]
        winner = Artifact(
            payload=_encoded_chunk(chunk, "chunk1", "h265-aq").model_copy(
                deep=True, update={"strategy": fixed_strategy},
            ),
            state=ArtifactState.COMPLETE,
        )
        encoding.result = EncodingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="encoding complete",
            winners=[winner],
        )

        # A stale search-mode output under the plain name.
        merged_dir = work_dir / MERGED_OUTPUT_DIR
        merged_dir.mkdir(parents=True, exist_ok=True)
        stale = merged_dir / "test h265-aq+slow.mkv"
        stale.write_bytes(b"\x00" * 32)

        recovery = phase._recover()
        wanted_rows = [r for r in recovery.artifacts if r.wanted]
        assert [r.payload.output_path.name for r in wanted_rows] == [
            "test h265-aq+slow CRF=18.0.mkv",
        ]
        assert wanted_rows[0].state is ArtifactState.ABSENT  # suffixed output not yet produced
        surplus = [r for r in recovery.artifacts if not r.wanted]
        assert [r.payload.path.name for r in surplus] == ["test h265-aq+slow.mkv"]
        assert stale.exists()  # kept in place — no blind deletion

# ---------------------------------------------------------------------------
# Per-output acceptance records + merge.yaml replay aggregate (G8)
# ---------------------------------------------------------------------------

_STUB_SOURCE_FP = SizedFingerprint(token="0" * 32, size=64)
"""Stub source identity — phases read the job File's fingerprint."""


def _wire_fixed_merge(
    merge: MergePhase, chunk: Path, anchor: str | None, *, measure: bool = True,
) -> None:
    """Wire a fixed-mode plan + encoding/optimization results on *merge*.

    The wiring half of :func:`_run_full_merge`, reusable for a FRESH phase
    instance over an existing work dir (the second-run/replay shape —
    ``run()`` memoizes its result, so replays need a new instance).
    """
    from pyqenc.phases.encoding import EncodingPhase as _EncodingPhase
    from pyqenc.phases.optimization import OptimizationPhase as _OptPhase

    config = merge._config
    probe_result = merge._phases[ProbePhase].result
    assert probe_result is not None
    probe_result.plan = config.build_encoding_plan(optimize=True, measure=measure,
        strategies = ["h265-aq+slow"],
        quality    = (Decimal("18"), Decimal("18")),
    )
    fixed_strategy = probe_result.plan.strategies[0]

    encoding = merge._phases[_EncodingPhase]
    winner = Artifact(
        payload=_encoded_chunk(chunk, "chunk1", "h265-aq").model_copy(
            deep=True, update={"strategy": fixed_strategy},
        ),
        state=ArtifactState.COMPLETE,
    )
    encoding.result = EncodingPhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="encoding complete",
        winners=[winner],
    )

    optimization = merge._phases[_OptPhase]
    optimization.result = OptimizationPhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="optimization complete",
        anchor=anchor,
    )


def _run_full_merge(
    tmp_path: Path,
    *,
    fixed: bool,
    anchor: str | None = None,
    measure: bool = True,
):
    """Drive MergePhase through run() with external shells mocked.

    Returns ``(merge_phase, merged_dir)``. One strategy's output is produced
    with measurement mocked to a full metric dict, so both sidecars land
    on disk. ``measure=False`` wires the opt-out plan (fixed delegates to
    :func:`_wire_fixed_merge`; search re-wires the probe plan, whose default
    make carries ``measure=True``).
    """
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "test.mkv"
    source.write_bytes(b"\x00" * 64)

    ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
    ts_file.parent.mkdir(parents=True, exist_ok=True)
    ts_file.write_text("# timestamp format v2\n0\n42\n", encoding="utf-8")

    chunk = work_dir / "chunk1.mkv"
    chunk.write_bytes(b"\x00" * 64)

    merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=ts_file)
    if fixed:
        _wire_fixed_merge(merge, chunk, anchor, measure=measure)
    elif not measure:
        probe_result = merge._phases[ProbePhase].result
        assert probe_result is not None
        probe_result.plan = merge._config.build_encoding_plan(optimize=True, measure=False)

    merged_dir = work_dir / MERGED_OUTPUT_DIR

    def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        if cmd[0] == "mkvmerge":
            # mkvmerge reads its args from the options file — materialize the
            # tmp twin it names via the "-o" entry.
            import json as _json

            options_path = Path(str(cmd[1])[1:])
            args = _json.loads(options_path.read_text(encoding="utf-8"))
            tmp_out = Path(args[args.index("-o") + 1])
            tmp_out.parent.mkdir(parents=True, exist_ok=True)
            tmp_out.write_bytes(b"\x00" * 128)
        return result

    measured = _mm(
        vmaf_min=94.5, vmaf_p10=95.0, vmaf_median=96.5, vmaf_max=99.0,
        vmaf_std=1.2, ssim_median=98.2, psnr_median=46.0,
    )

    with (
        patch("pyqenc.phases.merge.subprocess.run", side_effect=fake_subprocess_run),
        patch("pyqenc.phases.merge.get_frame_count", return_value=100),
        patch.object(MergePhase, "_measure_quality", return_value=(measured, None)),
    ):
        result = merge.run(dry_run=False)
    assert result.outcome == PhaseOutcome.COMPLETED, result.message
    return merge, merged_dir


class TestPerOutputSidecarShape:
    """The acceptance record: facts + identity, no verdict (Req 27)."""

    def test_fixed_record_round_trips_via_the_mode_union(self, tmp_path: Path) -> None:
        """Save → load dispatches to the FIXED variant with its quality, and
        the full measured set is retained (stats outside any target set)."""
        from pyqenc.phases.merge import FixedMergedOutputSidecar, load_merged_output_sidecar

        _merge, merged_dir = _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")

        record = load_merged_output_sidecar(next(merged_dir.glob("*.yaml")))
        assert isinstance(record, FixedMergedOutputSidecar)
        assert record.quality == Decimal("18.0")
        assert record.winners.size == 1
        assert record.strategy.token, "strategy IS the args fingerprint (Req 61)"
        # Retention: the FULL measured set (incl. stats outside any target set).
        assert record.metrics[MetricStatKey.parse("vmaf-std")] == 1.2
        assert record.metrics[MetricStatKey.parse("vmaf-max")] == 99.0

    def test_search_record_round_trips_via_the_mode_union(self, tmp_path: Path) -> None:
        """Save → load dispatches to the SEARCH variant carrying the targets
        basis (targets steer the search — a change re-searches and re-merges)."""
        from pyqenc.phases.merge import SearchMergedOutputSidecar, load_merged_output_sidecar

        _merge, merged_dir = _run_full_merge(tmp_path, fixed=False)
        record = load_merged_output_sidecar(next(merged_dir.glob("*.yaml")))
        assert isinstance(record, SearchMergedOutputSidecar)
        assert record.targets, "search runs carry the targets basis"


class TestMeasureOptOut:
    """``--no-measure`` at merge: merged outputs are produced unmeasured."""

    def test_merged_outputs_unmeasured(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The measurer is never invoked; the acceptance record persists with
        empty metrics (size-vs-source run); the advice line points at
        ``pyqenc measure``."""
        import logging

        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        source = tmp_path / "test.mkv"
        source.write_bytes(b"\x00" * 64)
        ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        ts_file.write_text("# timestamp format v2\n0\n42\n", encoding="utf-8")
        chunk = work_dir / "chunk1.mkv"
        chunk.write_bytes(b"\x00" * 64)

        merge = _make_merge_phase(work_dir, source, chunk, timestamps_path=ts_file)
        _wire_fixed_merge(merge, chunk, anchor=None, measure=False)

        def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
            result = MagicMock()
            result.returncode = 0
            result.stderr = ""
            if cmd[0] == "mkvmerge":
                import json as _json

                options_path = Path(str(cmd[1])[1:])
                args = _json.loads(options_path.read_text(encoding="utf-8"))
                tmp_out = Path(args[args.index("-o") + 1])
                tmp_out.parent.mkdir(parents=True, exist_ok=True)
                tmp_out.write_bytes(b"\x00" * 128)
            return result

        measurer = MagicMock(return_value=({}, None))
        with (
            caplog.at_level(logging.INFO, logger="pyqenc.phases.merge"),
            patch("pyqenc.phases.merge.subprocess.run", side_effect=fake_subprocess_run),
            patch("pyqenc.phases.merge.get_frame_count", return_value=100),
            patch.object(MergePhase, "_measure_quality", measurer),
        ):
            result = merge.run(dry_run=False)
        assert result.outcome == PhaseOutcome.COMPLETED, result.message
        measurer.assert_not_called()
        assert "pyqenc measure" in caplog.text
        # No measurement lead-in line either — nothing measurement-shaped runs.
        assert "starting quality measurement" not in caplog.text

        from pyqenc.phases.merge import FixedMergedOutputSidecar, load_merged_output_sidecar

        record = load_merged_output_sidecar(
            next((work_dir / MERGED_OUTPUT_DIR).glob("*.yaml")),
        )
        assert isinstance(record, FixedMergedOutputSidecar)
        assert record.metrics == MeasuredMetrics()

    def test_search_opt_out_renders_no_verdict(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Search + ``--no-measure``: unmeasured strategy rows carry NO
        verdict mark — not a miss (nothing was measured to miss)."""
        import logging

        with caplog.at_level(logging.INFO, logger="pyqenc.phases.merge"):
            _merge, _merged_dir = _run_full_merge(tmp_path, fixed=False, measure=False)

        block = _summary_block(caplog.text)
        strategy_rows = [
            ln for ln in block.splitlines()
            if ln.startswith("INFO") and "h265" in ln and "test" not in ln
        ]
        assert strategy_rows, "the search table renders strategy rows"
        assert all("✘" not in ln and "✔" not in ln for ln in strategy_rows)


class TestMergeYamlReplayAggregate:
    """merge.yaml = the summary replay rows only (Req 28/61)."""

    def test_summary_only_no_basis(self, tmp_path: Path) -> None:
        """No basis marker exists: replay re-renders the basis and marks live from
        the rows, so nothing downstream needs the rendering basis. The rows
        are the shared StrategyRow shape (sizes recorded at merge time — no
        output paths on rows; the outputs' directory persists once)."""

        from pyqenc.phases.merge import MergeSidecar

        merge, merged_dir = _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")
        persisted = load_model(merge._deps[JobPhase].work_dir / "merge.yaml", MergeSidecar)
        assert persisted is not None
        assert not hasattr(persisted, "basis")
        assert [row.strategy for row in persisted.summary] == ["h265-aq+slow"]
        assert persisted.output_dir == merged_dir
        assert "output_path" not in persisted.summary[0].model_dump()
        # No verdict on the replay rows (marks render live).
        assert "targets_met" not in persisted.summary[0].model_dump()

    def test_search_summary_rows_persist(self, tmp_path: Path) -> None:
        from pyqenc.phases.merge import MergeSidecar

        merge, _ = _run_full_merge(tmp_path, fixed=False)
        persisted = load_model(merge._deps[JobPhase].work_dir / "merge.yaml", MergeSidecar)
        assert persisted is not None
        assert persisted.summary, "search runs persist their summary rows"


def _summary_block(caplog_text: str) -> str:
    """The rendered summary block: from the basis convention line to the
    output-location line (the table + the below-table audit line).

    The anchor is the ``targets: ◎`` / ``anchor: ◎`` basis declaration — a bare
    ``"targets:"`` substring also matches the key-params ``Hard targets:`` /
    ``Soft targets:`` lines, which start the block too early."""
    lines = caplog_text.splitlines()
    start = next(i for i, ln in enumerate(lines) if "anchor: ◎" in ln or "targets: ◎" in ln)
    end = next(i for i, ln in enumerate(lines) if "Merged video files Location:" in ln)
    return "\n".join(ln for ln in lines[start:end] if ln.strip())


class TestUnifiedMergeSummary:
    """The unified comparison table at merge (Req 1-4, 8.7 — §109 closure)."""

    def test_fixed_table_rules_by_merge_anchor_and_holds(
        self, tmp_path: Path, caplog,
    ) -> None:
        """Fixed mode: the basis is the MERGE anchor row; the audit line
        reports the two elections agreeing; the inline completion line shows
        the comparison values WITHOUT verdicts (no interim reference exists)."""
        import logging as _logging

        with caplog.at_level(_logging.INFO, logger="pyqenc.phases.merge"):
            _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")

        text = caplog.text
        lines = text.splitlines()
        block = _summary_block(text)
        rows = [ln for ln in block.splitlines() if ln.strip()]

        # The fixed basis is declared naming the merge anchor strategy.
        assert any("anchor" in ln and "h265-aq+slow" in ln for ln in lines)
        # The source renders as its own row, identified by the source name.
        assert any("test" in ln and "(src)" in ln for ln in rows)
        # The anchor row carries the full-movie measured absolutes.
        anchor_row = next(ln for ln in rows if "(anchor)" in ln)
        assert all(value in anchor_row for value in ("95.0", "96.5", "98.2", "46.0"))
        # Inline completion: the comparison values, no verdict tokens.
        completion = next(ln for ln in lines if "vmaf-p10=95.0" in ln)
        assert "vmaf-median=96.5" in completion and "targets" not in completion
        # The audit reports the two elections agreeing (the same anchor).
        assert any("h265-aq+slow" in ln and "same" in ln for ln in lines)
        # Fixed mode renders no target thresholds and no miss block.
        assert "≥" not in block
        assert "miss" not in text.lower()

    def test_search_table_targets_ride_the_source_row(
        self, tmp_path: Path, caplog,
    ) -> None:
        """Search mode: the configured targets are the basis, riding the
        source row; strategy rows carry live verdicts (all-targets-pass —
        the vif target is unmeasured here, so the row misses)."""
        import logging as _logging

        with caplog.at_level(_logging.INFO, logger="pyqenc.phases.merge"):
            _run_full_merge(tmp_path, fixed=False)

        text = caplog.text
        block = _summary_block(text)
        rows = [ln for ln in block.splitlines() if ln.strip()]

        # Search mode declares the configured-targets basis.
        assert "targets" in rows[0]
        # The targets ride the source row as the row's absolute values —
        # every configured target value appears on the source row.
        source_row = next(ln for ln in rows if "test" in ln and "(src)" in ln)
        for target in _APP_CONFIG.build_encoding_plan(optimize=True, measure=True).targets:
            assert str(target.value) in source_row
        # Strategy table rows carry live verdicts; the vif target is
        # unmeasured here, so the strategy row shows the miss verdict.
        # (INFO-level lines only — the missed-targets warning names the
        # strategy too but is not a table row.)
        strategy_rows = [
            ln for ln in rows
            if ln.startswith("INFO") and "h265" in ln and "test" not in ln
        ]
        assert strategy_rows and "✘" in strategy_rows[0]

    def test_replay_is_byte_identical_to_the_processing_table(
        self, tmp_path: Path, caplog,
    ) -> None:
        """Fast-exit replay renders from the persisted rows — byte-identical
        to the producing run's block (Req 6.7). ``run()`` memoizes, so the
        second run is a FRESH phase instance over the same work dir."""
        import logging as _logging

        with caplog.at_level(_logging.INFO, logger="pyqenc.phases.merge"):
            _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")
        first = _summary_block(caplog.text)

        work_dir = tmp_path / "work"
        second = _make_merge_phase(
            work_dir, tmp_path / "test.mkv", work_dir / "chunk1.mkv",
            timestamps_path=work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME,
        )
        _wire_fixed_merge(second, work_dir / "chunk1.mkv", "h265-aq+slow")

        caplog.clear()
        with caplog.at_level(_logging.INFO, logger="pyqenc.phases.merge"):
            result = second.run(dry_run=False)
        assert result.outcome is PhaseOutcome.REUSED
        assert _summary_block(caplog.text) == first

    def test_anchor_shift_audits_with_both_names(
        self, tmp_path: Path, caplog,
    ) -> None:
        """When the full-movie election differs from the test-subset one, the
        audit line escalates to WARNING naming both — driven through the
        replay path over a persisted row population."""
        import logging as _logging

        from pyqenc.phases.merge import MergeSidecar
        from pyqenc.summary_tables import StrategyRow
        from pyqenc.utils.yaml_utils import save_model

        merge, _merged = _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")
        merge_yaml = merge._deps[JobPhase].work_dir / "merge.yaml"
        persisted = load_model(merge_yaml, MergeSidecar)
        assert persisted is not None
        # A smaller full-movie row that survives pruning elects as the merge
        # anchor — the test-subset anchor stays only as the audit reference.
        shift_row = StrategyRow.model_validate(
            {"strategy": "h264+ultrafast", "size_bytes": 100,
             "metrics": _tm(vmaf_p10=92.0, vmaf_median=93.0)},
        )
        save_model(merge_yaml, persisted.model_copy(
            update={"summary": [shift_row, *persisted.summary]},
        ))

        work_dir = merge._deps[JobPhase].work_dir
        second = _make_merge_phase(
            work_dir, tmp_path / "test.mkv", work_dir / "chunk1.mkv",
            timestamps_path=work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME,
        )
        _wire_fixed_merge(second, work_dir / "chunk1.mkv", "h265-aq+slow")
        with caplog.at_level(_logging.WARNING, logger="pyqenc.phases.merge"):
            result = second.run(dry_run=False)
        assert result.outcome is PhaseOutcome.REUSED
        audits = [rec.getMessage() for rec in caplog.records if rec.levelno >= _logging.WARNING]
        assert any(
            "h265-aq+slow" in msg and "h264+ultrafast" in msg for msg in audits
        )


class TestPerFileAcceptance:
    """Per-file record compare decides COMPLETE vs re-merge (Req 49)."""

    def _recover_state(self, merge, strategy_name: str):
        recovery = merge._recover()
        row = next(
            r for r in recovery.artifacts
            if r.wanted and r.payload.strategy.display_name() == strategy_name
        )
        return recovery, row

    def test_matching_record_accepts(self, tmp_path: Path) -> None:
        merge, _ = _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")
        _recovery, row = self._recover_state(merge, "h265-aq+slow")
        assert row.state is ArtifactState.COMPLETE

    def test_fixed_config_target_change_does_not_invalidate(self, tmp_path: Path) -> None:
        """Config targets drive nothing in fixed mode (Req 40 lineage): a
        change between fixed runs must NOT reject the output — the record
        carries the quality only, never config targets."""
        merge, merged_dir = _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")
        sidecar = next(merged_dir.glob("*.yaml"))
        sidecar_before = sidecar.read_text(encoding="utf-8")

        config = merge._config
        probe_result = merge._phases[ProbePhase].result
        assert probe_result is not None
        # The config-side target change a user would make between fixed runs:
        # edit the default profile's entries (explicit targets cannot ride a
        # fixed run — the plan-build guard rejects bar plus pinned knob).
        default = config.encoding.default_target_profile
        config.encoding.target_profiles[default] = ["vmaf-min:99.0"]
        probe_result.plan = config.build_encoding_plan(optimize=True, measure=True,
            strategies = ["h265-aq+slow"],
            quality    = (Decimal("18"), Decimal("18")),
        )

        _recovery, row = self._recover_state(merge, "h265-aq+slow")
        assert row.state is ArtifactState.COMPLETE
        assert sidecar.read_text(encoding="utf-8") == sidecar_before

    def test_anchor_change_does_not_remerge(self, tmp_path: Path) -> None:
        """§112 resolved (2026-10-09): the anchor is a runtime-elected
        presentation basis, never a record dimension — its re-election
        must accept an output whose winner-set fingerprint (the actual
        input identity) matches. The old behavior re-merged provably
        identical outputs (~50 min each) on every anchor re-election."""
        merge, merged_dir = _run_full_merge(tmp_path, fixed=True, anchor="h265-aq+slow")
        sidecar = next(merged_dir.glob("*.yaml"))
        sidecar_before = sidecar.read_text(encoding="utf-8")

        from pyqenc.phases.optimization import OptimizationPhase as _OptPhase

        optimization = merge._phases[_OptPhase]
        optimization.result = OptimizationPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="optimization complete",
            anchor="h264+ultrafast",
        )

        _recovery, row = self._recover_state(merge, "h265-aq+slow")
        assert row.state is ArtifactState.COMPLETE, (
            "anchor re-election must not reject an input-identical output"
        )
        assert sidecar.read_text(encoding="utf-8") == sidecar_before

    def test_search_targets_change_means_remerge(self, tmp_path: Path) -> None:
        merge, _ = _run_full_merge(tmp_path, fixed=False)
        config = merge._config
        probe_result = merge._phases[ProbePhase].result
        assert probe_result is not None
        probe_result.plan = config.build_encoding_plan(optimize=True, measure=True,
            strategies = ["h265-aq+slow"],
            targets    = ["vmaf-min:99.0"],
        )

        _recovery, row = self._recover_state(merge, "h265+slow")
        assert row.state is not ArtifactState.COMPLETE, "targets mismatch must not accept"

    def test_winner_set_change_means_remerge(self, tmp_path: Path) -> None:
        """M-2/§86: re-searched winners under identical static names must
        reject the stale output — only the winner-set fingerprint catches it."""
        from pyqenc.phases.encoding import EncodingPhase as _EncodingPhase

        merge, _ = _run_full_merge(tmp_path, fixed=False)
        work_dir = merge._deps[JobPhase].work_dir
        extra_chunk = work_dir / "chunk2.q18.0.mkv"
        extra_chunk.write_bytes(b"\x00" * 64)
        encoding = merge._phases[_EncodingPhase]
        assert encoding.result is not None
        strategy = encoding.result.winners[0].payload.strategy
        encoding.result = EncodingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="encoding complete",
            winners=list(encoding.result.winners) + [Artifact(
                payload=_encoded_chunk(extra_chunk, "chunk2", "h265-aq").model_copy(
                    deep=True, update={"strategy": strategy},
                ),
                state=ArtifactState.COMPLETE,
            )],
        )

        _recovery, row = self._recover_state(merge, "h265+slow")
        assert row.state is not ArtifactState.COMPLETE, "winner-set drift must not accept"

    def test_fixed_sampling_only_difference_remeasures_in_place(self, tmp_path: Path) -> None:
        """Req 49: in a FIXED run a sampling-only difference keeps the concat —
        the row is pending with the re-measure reason (never re-merged); the
        recorded quality fully determines the file."""
        merge, _ = _run_full_merge(tmp_path, fixed=True)
        merge._config.measurement.sampling = 5

        _recovery, row = self._recover_state(merge, "h265-aq+slow")
        assert row.state is ArtifactState.PARTIAL, "file present, not accepted"
        assert merge._pending_reasons["h265-aq+slow"] == "sampling"

    def test_search_sampling_difference_means_remerge(self, tmp_path: Path) -> None:
        """A sampling-only difference in a SEARCH run re-merges: the metrics
        steer the quality search, so winners picked under the old sampling
        may differ from the concatenated ones — the concat is potentially
        stale (M-8). Driven through run(): mkvmerge must run."""
        merge, _merged_dir = _run_full_merge(tmp_path, fixed=False)
        work_dir = merge._deps[JobPhase].work_dir

        # The second-run shape: a FRESH phase over the same work dir (run()
        # memoizes its result), configured at a different sampling.
        replay = _make_merge_phase(
            work_dir, tmp_path / "test.mkv", work_dir / "chunk1.mkv",
            timestamps_path = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME,
        )
        replay._config.measurement.sampling = 5

        def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
            result = MagicMock()
            result.returncode = 0
            result.stderr = ""
            if cmd[0] == "mkvmerge":
                import json as _json

                options_path = Path(str(cmd[1])[1:])
                args = _json.loads(options_path.read_text(encoding="utf-8"))
                tmp_out = Path(args[args.index("-o") + 1])
                tmp_out.parent.mkdir(parents=True, exist_ok=True)
                tmp_out.write_bytes(b"\x00" * 128)
            return result

        measured = _mm(
            vmaf_min=94.5, vmaf_p10=95.0, vmaf_median=96.5, vmaf_max=99.0,
            vmaf_std=1.2, ssim_median=98.2, psnr_median=46.0,
        )
        with (
            patch(
                "pyqenc.phases.merge.subprocess.run",
                side_effect=fake_subprocess_run,
            ) as mock_subprocess,
            patch("pyqenc.phases.merge.get_frame_count", return_value=100),
            patch.object(MergePhase, "_measure_quality", return_value=(measured, None)),
        ):
            result = replay.run(dry_run=False)

        assert any(
            call.args and call.args[0][0] == "mkvmerge"
            for call in mock_subprocess.call_args_list
        ), "search-mode sampling change must re-merge the concat"
        assert result.outcome == PhaseOutcome.COMPLETED, result.message

    def test_fixed_sampling_difference_remeasures_without_concat(self, tmp_path: Path) -> None:
        """The fixed-mode counterpart: a sampling-only difference never runs
        mkvmerge — the concat stays, only the measurement (and its sidecar
        record) is redone."""
        merge, _ = _run_full_merge(tmp_path, fixed=True)
        work_dir = merge._deps[JobPhase].work_dir
        chunk = work_dir / "chunk1.mkv"

        replay = _make_merge_phase(
            work_dir, tmp_path / "test.mkv", chunk,
            timestamps_path = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME,
        )
        _wire_fixed_merge(replay, chunk, None)
        replay._config.measurement.sampling = 5

        measured = _mm(
            vmaf_min=94.5, vmaf_p10=95.0, vmaf_median=96.5, vmaf_max=99.0,
            vmaf_std=1.2, ssim_median=98.2, psnr_median=46.0,
        )
        with (
            patch("pyqenc.phases.merge.subprocess.run") as mock_subprocess,
            patch("pyqenc.phases.merge.get_frame_count", return_value=100),
            patch.object(MergePhase, "_measure_quality", return_value=(measured, None)),
        ):
            result = replay.run(dry_run=False)

        assert not any(
            call.args and call.args[0] and call.args[0][0] == "mkvmerge"
            for call in mock_subprocess.call_args_list
        ), "fixed-mode sampling change re-measures in place — no concatenation"
        assert result.outcome == PhaseOutcome.COMPLETED, result.message

    def test_missing_merge_yaml_still_decides_via_per_output_records(self, tmp_path: Path) -> None:
        """M-7: merge.yaml is replay-only — its absence never skips the
        per-file acceptance checks."""
        merge, _ = _run_full_merge(tmp_path, fixed=False)
        (merge._deps[JobPhase].work_dir / "merge.yaml").unlink()

        _recovery, row = self._recover_state(merge, "h265+slow")
        assert row.state is ArtifactState.COMPLETE, "per-output records decide"

    def test_identity_mismatch_fatal_without_permission(self, tmp_path: Path) -> None:
        merge, _ = _run_full_merge(tmp_path, fixed=False)
        merge.result = None  # clear the memoized result for the rerun
        job = merge._phases[JobPhase]
        assert job.result is not None
        job.result.file = Artifact(
            payload=ProbedFile(
                fingerprint=SizedFingerprint(token="f" * 32, size=64),
                path=job.result.file.payload.path,
            ),
            state=ArtifactState.COMPLETE,
        )

        result = merge.run(dry_run=False)
        assert result.outcome is PhaseOutcome.FAILED
        assert "identity mismatch" in result.message.lower()
        assert "--force" in result.message


class TestNamingCollisionLoud:
    """Req 5: two artifacts consuming one on-disk name fail loudly — never
    the silent setdefault coalesce the 2026-10-08 audit found."""

    def test_two_distinct_strategies_with_one_safe_name_fail_loudly(
        self, tmp_path: Path,
    ) -> None:
        from decimal import Decimal

        from pyqenc.models import CodecConfig, Strategy
        from pyqenc.phases.encoding import EncodingPhase as _EncodingPhase

        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        chunk = work_dir / "chunk1.mkv"
        chunk.write_bytes(b"\x00" * 64)
        ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        ts_file.write_text("0\n", encoding="utf-8")

        merge = _make_merge_phase(work_dir, tmp_path / "test.mkv", chunk, timestamps_path=ts_file)

        codec = CodecConfig(
            name="h265-10bit", default_quality=Decimal("20"), default_preset="slow",
            quality_label="CRF", quality_granularity=Decimal("0.5"),
            quality_range=(Decimal("0"), Decimal("51")), presets=["slow"],
        )
        same_name = Strategy(preset="slow", profile="h265", codec=codec, profile_args=[])
        other_args = Strategy(
            preset="slow", profile="h265", codec=codec, profile_args=["-tune", "grain"],
        )
        assert same_name.safe_name() == other_args.safe_name()
        assert same_name != other_args

        payload = _encoded_chunk(chunk, "chunk1", "h265+slow")
        encoding = merge._phases[_EncodingPhase]
        encoding.result = EncodingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="encoding complete",
            winners=[
                Artifact(payload=payload.model_copy(update={"strategy": same_name}), state=ArtifactState.COMPLETE),
                Artifact(payload=payload.model_copy(update={"strategy": other_args}), state=ArtifactState.COMPLETE),
            ],
        )

        result = merge.run(dry_run=False)
        assert result.outcome is PhaseOutcome.FAILED
        assert "naming collision" in result.message.lower()

    def test_identical_strategy_twice_is_one_expected_output(self, tmp_path: Path) -> None:
        """The same strategy on two winner rows (duplicate rows) deduplicates
        silently — one identity, one output name, no collision."""
        from pyqenc.phases.encoding import EncodingPhase as _EncodingPhase

        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        chunk = work_dir / "chunk1.mkv"
        chunk.write_bytes(b"\x00" * 64)
        ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        ts_file.write_text("0\n", encoding="utf-8")

        merge = _make_merge_phase(work_dir, tmp_path / "test.mkv", chunk, timestamps_path=ts_file)
        payload = _encoded_chunk(chunk, "chunk1", "h265+slow")
        encoding = merge._phases[_EncodingPhase]
        encoding.result = EncodingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="encoding complete",
            winners=[
                Artifact(payload=payload, state=ArtifactState.COMPLETE),
                Artifact(payload=payload, state=ArtifactState.COMPLETE),
            ],
        )

        recovery = merge._recover()
        wanted = [r for r in recovery.artifacts if r.wanted]
        assert len(wanted) == 1, "identical strategy rows collapse to one output"
