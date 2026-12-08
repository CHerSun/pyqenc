"""Real-tools tests for the per-frame PTS index's ffprobe fallback.

A source outside Matroska gets its per-frame index from ffprobe. These run
the real extraction phase over real ffmpeg, ffprobe and mkvextract on small
generated ``.mov`` files and hold that index to what every reader relies on:
whole milliseconds counted from the file's start, never later than their
frame, one line per decoded frame — and within a millisecond of what
mkvextract writes for the same frames in Matroska.

The reader that used to be fooled here is the fake one: a stand-in ffprobe
returning what the writer expects cannot tell ticks from milliseconds, so
these tests ask the real ffprobe what the frames' times are.
"""

import json
import shutil
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pyqenc.constants import EXTRACTED_DIR, TIMESTAMPS_FILENAME
from pyqenc.models import PhaseOutcome
from pyqenc.utils.timestamps import count_frames, parse_frame_timestamps, parse_timestamps
from tests.fixtures.extraction_fixtures import run_extraction

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
        reason="ffmpeg not on PATH",
    ),
]

_FRAMES = 12
_FPS = 30


def _build_sample(tmp_path: Path, frames: int, rate: float) -> Path:
    """A small h264 ``.mov`` — not Matroska, so its index comes from the
    ffprobe fallback."""
    sample = tmp_path / f"sample-{frames}-{rate}.mov"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=64x64:rate={rate}",
         "-frames:v", str(frames), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(sample)],
        capture_output=True, check=True,
    )
    return sample


def _frame_times(source: Path) -> tuple[Decimal, list[Decimal]]:
    """What the real ffprobe says about the first video stream: the file's
    start time and every presented packet's time, in seconds, in presentation
    order (ffprobe lists packets as they sit in the file — decode order for
    B-frame content)."""
    report = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "0", "-show_packets", "-show_format",
         "-show_entries", "packet=pts_time,flags:format=start_time", "-print_format", "json", str(source)],
        capture_output=True, text=True, check=True,
    ).stdout)
    start = Decimal(report["format"]["start_time"])
    times = sorted(
        Decimal(packet["pts_time"])
        for packet in report["packets"]
        if "D" not in packet.get("flags", "")
    )
    return start, times


def lines_of(index: Path) -> list[float]:
    """The index's frame lines (ms)."""
    return parse_frame_timestamps(index)


def _extracted_index(source: Path, work_dir: Path) -> Path:
    """The per-frame index the real extraction phase writes for ``source``."""
    result = run_extraction(source, work_dir)
    index = result.timestamps_path
    assert index is not None, f"extraction produced no per-frame index: {result.message}"
    return index


def _assert_index_holds_the_frames(index: Path, start: Decimal, times: list[Decimal]) -> None:
    """One line per presented frame; each line is the whole millisecond its
    frame's time from the file's start lies in — so never later than it."""
    lines = lines_of(index)
    assert lines == sorted(lines)
    assert len(lines) == len(times)
    for line, time in zip(lines, times):
        assert line <= (time - start) * 1000 < line + 1


def test_happy_path_index_holds_each_frame_as_whole_milliseconds_from_the_files_start(tmp_path):
    """Bug prevented (TODO §192): the fallback stored ffprobe's raw ``pts`` —
    ticks of the stream's time base — under a header that promises
    milliseconds, so every reader scaled a non-Matroska source's timeline by
    its time base. On a real 1/15360 s file each index line must be the whole
    millisecond its frame starts in, counted from the file's start."""
    source = _build_sample(tmp_path, _FRAMES, _FPS)

    index = _extracted_index(source, tmp_path / "work")

    start, times = _frame_times(source)
    _assert_index_holds_the_frames(index, start, times)
    assert lines_of(index)[0] == 0, "a file that starts on its first frame indexes it at 0"


@settings(max_examples=25, deadline=None)
@given(
    frames=st.integers(min_value=4, max_value=40),
    rate=st.sampled_from([23.976, 24.0, 29.97, 30.0, 59.94, 60.0]),
)
def test_index_tracks_the_frames_for_any_timing(frames: int, rate: float):
    """Property: for any frame count and frame rate of a generated source,
    the ffprobe fallback's index holds one line per decoded frame, each the
    whole millisecond its frame starts in, counted from the file's start.

    **Validates: pts-preservation Requirement 6.3 — the merged timeline is the
    source's within the format's millisecond**
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        source = _build_sample(tmp_path, frames, rate)
        index = _extracted_index(source, tmp_path / "work")
        start, times = _frame_times(source)
        _assert_index_holds_the_frames(index, start, times)
        assert count_frames(index) == frames


def test_index_agrees_with_mkvextract_within_a_millisecond(tmp_path):
    """The fallback describes the same frames mkvextract does: on the same
    media in Matroska, each line lies within a millisecond of mkvextract's
    timecode for its frame (the fallback cuts the millisecond, a remux
    rounds it), and both count the same frames."""
    if shutil.which("mkvextract") is None:
        pytest.skip("mkvextract not on PATH")
    source = _build_sample(tmp_path, _FRAMES, _FPS)

    index = _extracted_index(source, tmp_path / "work")

    matroska = tmp_path / "same-frames.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-c", "copy", str(matroska)],
        capture_output=True, check=True,
    )
    reference = tmp_path / "mkvextract.txt"
    subprocess.run(
        ["mkvextract", str(matroska), "timecodes_v2", f"0:{reference}"],
        capture_output=True, check=True,
    )
    lines = lines_of(index)
    timecodes = parse_timestamps(reference)   # the trailing stream-end entry included
    assert len(timecodes) in (len(lines), len(lines) + 1)
    for line, timecode in zip(lines, timecodes):
        assert abs(line - timecode) <= 1


def test_an_unreadable_source_fails_the_phase_without_an_index(tmp_path):
    """A file ffprobe cannot read must not yield an index: the phase reports
    a failure and writes no ``timestamps.txt`` — a reader must never find
    invented times."""
    source = tmp_path / "broken.mov"
    source.write_bytes(b"")

    result = run_extraction(source, tmp_path / "work")

    assert result.outcome == PhaseOutcome.FAILED
    assert result.timestamps_path is None
    assert not (tmp_path / "work" / EXTRACTED_DIR / TIMESTAMPS_FILENAME).exists()
