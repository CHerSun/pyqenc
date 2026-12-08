"""Real-ffmpeg tests for the quality measurement's frame pairing.

``run_metrics`` re-times both inputs onto one frame grid ahead of the metric
filters, so that framesync scores each encoded frame against its own source
frame.  An attempt is Matroska; a source outside Matroska decodes on its
container's own time base, where the same frame index lands on another
instant.  These run the real measurement on small generated sources — every
frame a flat gray one step brighter than the last, so a frame scored against
a neighbour scores far below one scored against itself — and hold every
metric log to one reading per frame, each frame scored against itself.

A stand-in for ffmpeg cannot tell a frame from its neighbour here: the tests
ask the real filters what they scored.
"""

import asyncio
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pyqenc.models import CropParams
from pyqenc.quality import run_metrics
from pyqenc.quality_metrics import MetricType
from pyqenc.utils.ffmpeg_runner import FFmpegInput, FFmpegRunResult

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None,
        reason="ffmpeg not on PATH",
    ),
]

_FRAMES = 16
_FPS = 30
_STEP = 14
"""Luma levels each frame gains on the previous one."""
_PSNR_KEY = "psnr_avg:"
_SSIM_KEY = "All:"
_PAIRED_PSNR = 40.0
"""PSNR of a frame against its own re-encode; against a neighbour of the sources
here the difference alone keeps it below 31 dB."""
_PREFIX = "pair"
_WINDOW_START = 0.21
"""Between two frames of every rate here — a window never opens on a frame boundary."""
_WINDOW_DURATION = 0.2


def _build_source(dest: Path, frames: int, rate: float, step: int) -> Path:
    """A source whose every frame is a flat gray ``step`` levels brighter than the last."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=black:s=160x90:r={rate}:d=2",
         "-frames:v", str(frames), "-vf", f"geq=lum='16+{step}*N':cb=128:cr=128",
         "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", str(dest)],
        capture_output=True, check=True,
    )
    return dest


def _encode_chunk(source: Path, dest: Path, window: tuple[float, float] | None = None) -> Path:
    """The source — or its ``window`` (start, duration in seconds) — encoded once
    more into Matroska, as an attempt is."""
    seek: tuple[str, ...] = () if window is None else ("-ss", repr(window[0]), "-t", repr(window[1]))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *seek, "-i", str(source), "-map", "0:v:0",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", str(dest)],
        capture_output=True, check=True,
    )
    return dest


def _frames_of(video: Path) -> int:
    """The frames the file presents — what a measurement of it must read, no more."""
    listed = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "0", "-show_packets", "-show_entries", "packet=flags",
         "-of", "csv=print_section=0", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    return sum(1 for flags in listed if "D" not in flags)


def _measure(
    chunk:    Path,
    source:   Path,
    cwd:      Path,
    metrics:  set[MetricType],
    *,
    window:   tuple[float, float] | None = None,
    fps:      float | None              = None,
) -> FFmpegRunResult:
    """The real ``run_metrics`` over ``chunk`` against ``source`` — the whole
    file, or the ``window`` the pipeline binds to a chunk's reference input."""
    reference = FFmpegInput(path=source) if window is None else FFmpegInput(
        path=source, start_seconds=window[0], duration_seconds=window[1],
    )
    return asyncio.run(run_metrics(
        metrics         = metrics,
        distorted       = FFmpegInput(path=chunk),
        reference       = reference,
        crop_distorted  = CropParams(),
        crop_reference  = CropParams(),
        scale_distorted = None,
        scale_reference = None,
        use_gpu         = False,
        sampling        = 1,
        output_prefix   = _PREFIX,
        cwd             = cwd,
        fps             = fps,
    ))


def _readings(log: Path, key: str) -> list[float]:
    """The value stored under ``key`` on each scored frame, in frame order."""
    return [
        float(token.removeprefix(key))
        for line in log.read_text(encoding="utf-8").splitlines()
        for token in line.split()
        if token.startswith(key)
    ]


def _vmaf_readings(log: Path) -> list[float]:
    """The VMAF of each scored frame, in frame order."""
    return [frame["metrics"]["vmaf"] for frame in json.loads(log.read_text(encoding="utf-8"))["frames"]]


def _assert_scored_against_themselves(psnr: list[float], frames: int) -> None:
    """Exactly the chunk's frames were read, and each scored against itself."""
    assert len(psnr) == frames
    assert min(psnr) >= _PAIRED_PSNR


def test_happy_path_each_frame_of_a_source_outside_matroska_is_scored_against_itself(tmp_path):
    """Bug prevented (TODO §194): the frame-grid rewrite ran in each input's
    own time base — milliseconds for the Matroska attempt, the container's
    for a ``.mov`` or ``.mp4`` source — so the same frame index landed on
    different instants, every frame was scored against a neighbour's and one
    frame was invented at the end. On a source outside Matroska the
    measurement must read exactly the attempt's frames, each against itself."""
    source = _build_source(tmp_path / "stairs.mov", _FRAMES, _FPS, _STEP)
    chunk = _encode_chunk(source, tmp_path / "chunk.mkv")

    result = _measure(chunk, source, tmp_path, {MetricType.PSNR})

    assert result.success, " ".join(result.stderr_lines[-5:])
    _assert_scored_against_themselves(_readings(tmp_path / f"{_PREFIX}psnr.log", _PSNR_KEY), _frames_of(chunk))


def test_happy_path_every_metric_reads_a_windowed_source_frame_for_frame(tmp_path):
    """The pipeline's own shape: all three metric branches over a chunk and
    the reference window it was cut from, at the caller-known frame rate.
    Each metric reads exactly the chunk's frames, each scored against itself."""
    source = _build_source(tmp_path / "stairs.mp4", _FRAMES, _FPS, _STEP)
    chunk = _encode_chunk(source, tmp_path / "chunk.mkv", (_WINDOW_START, _WINDOW_DURATION))

    result = _measure(
        chunk, source, tmp_path, {MetricType.VMAF, MetricType.SSIM, MetricType.PSNR},
        window=(_WINDOW_START, _WINDOW_DURATION), fps=_FPS,
    )

    assert result.success, " ".join(result.stderr_lines[-5:])
    frames = _frames_of(chunk)
    assert frames > 1, "the window must span frames for the pairing to mean anything"
    psnr = _readings(tmp_path / f"{_PREFIX}psnr.log", _PSNR_KEY)
    ssim = _readings(tmp_path / f"{_PREFIX}ssim.log", _SSIM_KEY)
    vmaf = _vmaf_readings(tmp_path / f"{_PREFIX}vmaf.json")
    assert [len(psnr), len(ssim), len(vmaf)] == [frames] * 3
    _assert_scored_against_themselves(psnr, frames)


@settings(max_examples=10, deadline=None)
@given(
    frames=st.integers(min_value=6, max_value=11),
    step=st.integers(min_value=8, max_value=20),
    rate=st.sampled_from([23.976, 24.0, 29.97, 30.0, 59.94, 60.0]),
    container=st.sampled_from(["mov", "mp4", "mkv"]),
)
def test_properties_every_source_timing_scores_each_frame_against_itself(
    frames: int, step: int, rate: float, container: str,
):
    """Property: for any frame count, brightness step, frame rate and
    container of the generated source, the measurement reads exactly the
    source's frames and each is scored against itself — Matroska sources
    included, whose two sides already shared a time base.

    **Validates: measurement Requirement — every attempt is judged on its own
    frames, whatever container the source came in**
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        source = _build_source(tmp_path / f"stairs.{container}", frames, rate, step)
        chunk = _encode_chunk(source, tmp_path / "chunk.mkv")

        result = _measure(chunk, source, tmp_path, {MetricType.PSNR})

        assert result.success, " ".join(result.stderr_lines[-5:])
        _assert_scored_against_themselves(
            _readings(tmp_path / f"{_PREFIX}psnr.log", _PSNR_KEY), frames,
        )


def test_error_handling_an_undecodable_attempt_fails_the_run_instead_of_raising(tmp_path):
    """An attempt ffmpeg cannot decode makes the measurement report a failed
    run rather than raise: the caller decides what a failed measurement means."""
    source = _build_source(tmp_path / "stairs.mov", _FRAMES, _FPS, _STEP)
    chunk = tmp_path / "broken.mkv"
    chunk.write_bytes(b"")

    result = _measure(chunk, source, tmp_path, {MetricType.PSNR})

    assert not result.success
    assert result.returncode != 0
