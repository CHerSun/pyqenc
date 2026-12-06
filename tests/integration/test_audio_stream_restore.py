"""Real-ffmpeg tests for the audio chain's stream restore.

A chain hands the stream back at the sample rate of its source track — and,
through the FLAC output, at its sample format too. These run the real executor
against real ffmpeg on generated tracks: a 16-bit 44.1 kHz track must come out
16-bit 44.1 kHz through the FLAC default, and loudnorm — whose dynamic mode
runs at 192 kHz — must be brought back to the source rate behind FLAC and AAC
alike, while AAC keeps the sample format it negotiates. The stream facts are
read the way the extraction phase reads them (``AudioStreamInfo.from_ffprobe``
over an ffprobe report).
"""

import asyncio
import json
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pyqenc.app_config import ChainSpec
from pyqenc.audio.chain import execute_chain, resolve_chain
from pyqenc.audio.filters import (
    DynAudNormInstance,
    EncodeInstance,
    FilterInstance,
    LoudNormInstance,
    PeakNormInstance,
)
from pyqenc.stream_model import AudioStream, AudioStreamInfo, File

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not on PATH"),
]

_DURATION_S = 6
_AAC = EncodeInstance(codec="aac", bitrate_per_channel="96k", extension="m4a")


def _ffprobe(path: Path) -> dict:
    """The first audio stream's ffprobe report."""
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(p.stdout)["streams"][0]


def _decoded_samples(path: Path) -> int:
    """Per-channel sample count of the decoded stream."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-f", "f32le", "-"],
        capture_output=True, check=True,
    )
    return len(p.stdout) // 4 // int(_ffprobe(path)["channels"])


def _source(tmp: Path, sample_format: str, rate: int) -> AudioStream:
    """A generated stereo track and its stream, built the way the extraction phase builds one."""
    path = tmp / f"source_{sample_format}_{rate}.flac"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
         f"sine=frequency=440:sample_rate={rate}:duration={_DURATION_S}", "-ac", "2", "-c:a", "flac",
         "-sample_fmt", sample_format, str(path)],
        check=True,
    )
    return AudioStream(file=File(path=path), info=AudioStreamInfo.from_ffprobe(_ffprobe(path)))


def _run(stream: AudioStream, palette: Mapping[str, FilterInstance], order: list[str], tmp: Path) -> Path:
    """Execute one chain for real and return the produced file."""
    out_dir = tmp / "audio"
    out_dir.mkdir(parents=True, exist_ok=True)
    return asyncio.run(execute_chain(resolve_chain(ChainSpec(name="probe", filters=order), palette), stream, out_dir))


def _assert_stream_matches_source(out: Path, stream: AudioStream) -> None:
    """Rate, depth and sample count equal the source's."""
    produced, source = _ffprobe(out), _ffprobe(stream.file.path)
    assert int(produced["sample_rate"]) == int(source["sample_rate"])
    assert produced["bits_per_raw_sample"] == source["bits_per_raw_sample"]
    assert _decoded_samples(out) == _decoded_samples(stream.file.path)


class TestStreamRestore:
    def test_16bit_track_comes_out_16bit_through_the_flac_default(self, tmp_path: Path) -> None:
        # Bug: the chain's float steps handed the FLAC encoder a float signal,
        # which it writes as 24-bit — a 16-bit track came out 24-bit.
        stream = _source(tmp_path, "s16", 44100)

        out = _run(stream, {"peak": PeakNormInstance(target_dbfs=-1.0)}, ["peak"], tmp_path)

        assert out.suffix == ".flac"
        _assert_stream_matches_source(out, stream)

    def test_loudnorm_comes_back_to_the_source_rate_through_flac(self, tmp_path: Path) -> None:
        # Bug: loudnorm's dynamic mode outputs 192 kHz — four times the samples
        # of a 48 kHz track — whatever the source rate was.
        stream = _source(tmp_path, "s16", 44100)

        out = _run(stream, {"loud": LoudNormInstance(i=-23.0, tp=-1.0)}, ["loud"], tmp_path)

        _assert_stream_matches_source(out, stream)

    def test_loudnorm_comes_back_to_the_source_rate_through_aac(self, tmp_path: Path) -> None:
        # Bug: the same 192 kHz reached AAC, which wrote it as 96 kHz whatever
        # the source rate was.
        stream = _source(tmp_path, "s16", 44100)

        out = _run(stream, {"loud": LoudNormInstance(i=-23.0, tp=-1.0), "aac": _AAC}, ["loud", "aac"], tmp_path)

        assert out.suffix == ".m4a"
        assert int(_ffprobe(out)["sample_rate"]) == 44100

    @settings(max_examples=25, deadline=None)
    @given(
        rate=st.sampled_from([44100, 48000, 96000]),
        sample_format=st.sampled_from(["s16", "s32"]),
        order=st.lists(st.sampled_from(["peak", "loud", "dyn"]), min_size=1, max_size=3, unique=True),
        target=st.sampled_from(["flac", "aac"]),
    )
    def test_properties_output_keeps_the_source_stream(
        self, rate: int, sample_format: str, order: list[str], target: str,
    ) -> None:
        """Property: whatever the source's rate and format, whichever normalisers run
        and whichever of the two outputs the chain names, the output comes back at
        the source's rate — and through FLAC with the source's depth and sample
        count too."""
        palette = {
            "peak": PeakNormInstance(target_dbfs=-1.0),
            "loud": LoudNormInstance(i=-23.0, tp=-1.0),
            "dyn":  DynAudNormInstance(maxgain=3.0),
            "aac":  _AAC,
        }
        with tempfile.TemporaryDirectory() as tmp:
            stream = _source(Path(tmp), sample_format, rate)
            # FLAC is the implicit default — it is not a filter the chain lists.
            out = _run(stream, palette, [*order, target] if target == "aac" else order, Path(tmp))
            if target == "flac":
                _assert_stream_matches_source(out, stream)
            else:
                assert int(_ffprobe(out)["sample_rate"]) == rate
