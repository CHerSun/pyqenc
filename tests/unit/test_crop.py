"""Unit tests for pyqenc/utils/crop.py — crop detection over sampled keyframes.

The ffmpeg runner is replaced at the process seam (the module's ``run_ffmpeg``
binding): every call stands for one keyframe seek and is answered with the
cropdetect report of that frame. The terminal bar is swapped for a silent one
that records its advances — rendering is covered by ``test_progress_bar.py``;
here only what the detection reports to the bar is read.
"""

import itertools
import logging
import random
from pathlib import Path
from typing import Self
from unittest.mock import patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pyqenc.constants import FAILURE_SYMBOL_MINOR, SUCCESS_SYMBOL_MINOR
from pyqenc.models import CropParams, Resolution
from pyqenc.stream_model import File, VideoStream, VideoStreamInfo
from pyqenc.utils.crop import detect_crop_parameters
from pyqenc.utils.ffmpeg_runner import (
    FFmpegRequest,
    FFmpegRunResult,
    ProgressCallback,
    compose_command,
)

_FRAME = Resolution(width=1920, height=1080)

type _Crop = tuple[int, int, int, int]
"""A frame's black borders: ``(top, bottom, left, right)`` in pixels."""


class _SilentBar:
    """Stand-in for an ``alive_bar`` instance: records every advance, draws nothing."""

    text: str = ""
    """The caption the progress bar writes after an advance."""

    def __init__(self) -> None:
        self.fractions: list[float] = []

    def __call__(self, fraction: float) -> None:
        self.fractions.append(fraction)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass


_bars: list[_SilentBar] = []


@pytest.fixture(autouse=True)
def _silent_progress_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the terminal clean and the property tests fast; the bar of the
    latest detection stays readable through :func:`_last_bar`."""
    _bars.clear()

    def _open_bar(**_kwargs: object) -> _SilentBar:
        bar = _SilentBar()
        _bars.append(bar)
        return bar

    monkeypatch.setattr("pyqenc.utils.alive.alive_bar", _open_bar)


def _last_bar() -> _SilentBar:
    """The bar of the latest detection."""
    assert _bars, "a detection opened a progress bar"
    return _bars[-1]


def _video(duration: float = 100.0) -> VideoStream:
    """A 1920x1080 video stream of the given duration."""
    return VideoStream(
        file = File(path="/src/source.mkv"),
        info = VideoStreamInfo(track_id=0, duration_seconds=duration, resolution="1920x1080"),
    )


def _report(crop: _Crop | None) -> str:
    """A cropdetect report line for a 1920x1080 frame with the given borders
    (``top, bottom, left, right``); ``None`` for a fully black frame."""
    if crop is None:
        return (
            "[Parsed_cropdetect_0 @ 0x1] x1:1919 x2:0 y1:1079 y2:0 w:-1918 h:-1078 "
            "x:1920 y:1080 pts:1 t:0.042 limit:0.094118 crop=-1918:-1078:1920:1080"
        )
    top, bottom, left, right = crop
    width, height = _FRAME.width - left - right, _FRAME.height - top - bottom
    return (
        f"[Parsed_cropdetect_0 @ 0x1] x1:{left} x2:{left + width - 1} y1:{top} y2:{top + height - 1} "
        f"w:{width} h:{height} x:{left} y:{top} pts:1 t:0.042 limit:0.094118 "
        f"crop={width}:{height}:{left}:{top}"
    )


class _KeyframeSeeker:
    """Stand-in for the ffmpeg runner at the process seam.

    Every call is one keyframe seek; it is answered with the next prepared
    stderr lines (cycling through the list), and its request is recorded in
    call order.
    """

    def __init__(self, answers: list[list[str]]) -> None:
        self._answers = answers
        self.requests: list[FFmpegRequest] = []

    def __call__(
        self,
        request:           FFmpegRequest,
        progress_callback: ProgressCallback | None = None,
        cwd:               Path | None             = None,
    ) -> FFmpegRunResult:
        self.requests.append(request)
        lines = self._answers[(len(self.requests) - 1) % len(self._answers)]
        return FFmpegRunResult(returncode=0, success=True, stderr_lines=lines)


def _detect(answers: list[list[str]], duration: float = 100.0) -> tuple[CropParams, list[FFmpegRequest]]:
    """Run one detection over the prepared per-seek answers."""
    seeker = _KeyframeSeeker(answers)
    with patch("pyqenc.utils.crop.run_ffmpeg", seeker):
        crop = detect_crop_parameters(_video(duration))
    return crop, seeker.requests


def _seeks(requests: list[FFmpegRequest]) -> list[float]:
    """The seek target of every request; a request without one is dropped and
    shows up as a shorter list."""
    return [seek for request in requests if (seek := request.inputs[0].start_seconds) is not None]


def _crops() -> st.SearchStrategy[_Crop]:
    """Borders that leave a picture: even widths on every side."""
    vertical   = st.integers(min_value=0, max_value=200).map(lambda value: 2 * value)
    horizontal = st.integers(min_value=0, max_value=200).map(lambda value: 2 * value)
    return st.tuples(vertical, vertical, horizontal, horizontal)


class TestCropDetectRequests:
    def test_happy_path_keyframes_spread_over_the_middle_of_the_film(self) -> None:
        """Bug prevented: the spacing clamp kept every sample inside the first
        ~17 minutes of a long film. The seeks now span 10 % to 90 % of any
        duration, one keyframe each, and the most common crop is the result."""
        letterbox = _report((140, 140, 0, 0))
        answers = [[letterbox]] * 3 + [[_report((380, 140, 0, 0))]]

        crop, requests = _detect(answers, duration=7200.0)

        assert crop == CropParams(top=140, bottom=140)
        seeks = _seeks(requests)
        assert len(seeks) == len(requests)
        assert seeks[0] == pytest.approx(720.0)    # a tenth of the two hours
        assert seeks[-1] == pytest.approx(6480.0)  # nine tenths
        assert all(earlier < later for earlier, later in itertools.pairwise(seeks))
        for request in requests:
            assert request.inputs[0].pre_input_args == ("-noaccurate_seek", "-skip_frame", "nokey")
            assert request.inputs[0].selector == "0:0"
            assert request.output_args == ("-vf", "cropdetect=round=2:reset_count=1:skip=0", "-frames:v", "1")

    def test_composed_command_decodes_one_keyframe(self) -> None:
        """The launch command of one seek: keyframe-only decode at the seek
        point, a single frame through a per-frame cropdetect. Bug prevented: an
        explicit cropdetect limit (an absolute 24 lies below video black on
        10-bit sources, hiding their bars) and the filter defaults that skip two
        frames and report a running union instead of the frame's own crop."""
        _, requests = _detect([[_report((140, 140, 0, 0))]])

        argv = [str(arg) for arg in compose_command(requests[0])[0]]
        assert argv == [
            "ffmpeg", "-hide_banner", "-nostats", "-progress", "pipe:1", "-y",
            "-noaccurate_seek", "-skip_frame", "nokey",
            "-ss", "10.0",
            "-i", str(Path("/src/source.mkv")),
            "-map", "0:0",
            "-vf", "cropdetect=round=2:reset_count=1:skip=0",
            "-frames:v", "1",
            "-map_chapters", "-1",
            "-f", "null", "-",
        ]

    def test_start_line_counts_the_keyframes_examined(self, caplog: pytest.LogCaptureFixture) -> None:
        """Bug prevented: a long step that began without a word. The user is told
        beforehand how many keyframes the detection examines — the number of
        seeks that then run."""
        caplog.set_level(logging.INFO, logger="pyqenc.utils.crop")

        _, requests = _detect([[_report((140, 140, 0, 0))]])

        starts = [message for message in caplog.messages if message.startswith("Starting crop detection")]
        assert starts == [f"Starting crop detection: source.mkv — {len(requests)} keyframes"]

    def test_result_line_reports_the_vote(self, caplog: pytest.LogCaptureFixture) -> None:
        """Bug prevented: a crop presented without its support. The result line
        states how many of the examined keyframes asked for it — black or
        undecodable ones included in the total."""
        caplog.set_level(logging.INFO, logger="pyqenc.utils.crop")
        answers = [[_report((140, 140, 0, 0))]] * 3 + [[_report(None)]]

        crop, requests = _detect(answers)

        assert crop == CropParams(top=140, bottom=140)
        assert f"Crop: ↑140 ↓140 ←0 →0 (detected from 38 of {len(requests)} keyframes)" in caplog.messages

    def test_bar_counts_every_seek_and_ends_complete(self) -> None:
        """Bug prevented: a long step with no visible progress. The bar advances
        once per seek however the seek went, counts a fully black frame as
        examined, counts a seek that decoded nothing as failed, and ends complete."""
        letterbox = [_report((140, 140, 0, 0))]
        for answers, failures in (([letterbox], False), ([letterbox, [_report(None)]], False), ([[]], True)):
            _, requests = _detect(answers)
            bar = _last_bar()

            assert len(bar.fractions) == len(requests) + 1  # one advance per seek, then the completion
            assert bar.fractions[-1] == 1.0
            assert f"out of {len(requests)}" in bar.text
            assert (FAILURE_SYMBOL_MINOR in bar.text) is failures
            assert f"{SUCCESS_SYMBOL_MINOR} {0 if failures else len(requests)}" in bar.text


class TestCropDetectFailures:
    def test_missing_duration_or_frame_size_skips_detection(self) -> None:
        """A stream whose duration or frame size is unknown cannot be sampled:
        no ffmpeg runs and no crop is applied."""
        infos = [
            VideoStreamInfo(track_id=0, resolution="1920x1080"),
            VideoStreamInfo(track_id=0, duration_seconds=100.0),
        ]
        for info in infos:
            stream = VideoStream(file=File(path="/src/source.mkv"), info=info)
            with patch("pyqenc.utils.crop.run_ffmpeg") as runner:
                assert detect_crop_parameters(stream) == CropParams()
            runner.assert_not_called()

    def test_runner_error_yields_no_crop(self, caplog: pytest.LogCaptureFixture) -> None:
        """The ffmpeg runner failing (it cannot be started) ends the detection
        with no crop applied and the error logged — the pipeline survives."""
        caplog.set_level(logging.ERROR, logger="pyqenc.utils.crop")

        with patch("pyqenc.utils.crop.run_ffmpeg", side_effect=OSError("ffmpeg not found")):
            crop = detect_crop_parameters(_video())

        assert crop == CropParams()
        assert any("ffmpeg not found" in message for message in caplog.messages)

    def test_no_frame_with_a_picture_yields_no_crop(self, caplog: pytest.LogCaptureFixture) -> None:
        """Seeks that decode nothing, or only fully black frames, leave no vote:
        no crop is applied and the user is warned."""
        for answers in ([[]], [[_report(None)]]):
            caplog.clear()
            caplog.set_level(logging.WARNING, logger="pyqenc.utils.crop")

            crop, _ = _detect(answers)

            assert crop == CropParams()
            assert any("no frame with a picture" in message for message in caplog.messages)


class TestCropDetectDecision:
    def test_dark_scenes_and_black_frames_do_not_outvote_the_film(self) -> None:
        """Bug prevented: the running union — the smallest border on each edge —
        that one dark-edge frame could shrink. The crop most keyframes show is
        the result; black frames are no vote at all."""
        letterbox = _report((140, 140, 0, 0))
        answers = (
            [[letterbox]] * 3
            + [[_report((140, 142, 0, 0))], [_report(None)], [_report((408, 140, 6, 448))]]
        )

        crop, _ = _detect(answers)

        assert crop == CropParams(top=140, bottom=140)

    def test_only_the_first_frame_of_a_seek_decides(self) -> None:
        """ffmpeg may report a second keyframe before it stops; the frame at the
        seek point — the first report — is the sample."""
        crop, _ = _detect([[_report((140, 140, 0, 0)), _report((0, 0, 0, 0))]])

        assert crop == CropParams(top=140, bottom=140)

    def test_borders_surround_the_reported_picture_box(self) -> None:
        """Bug prevented: borders read off the wrong axis, or the picture's
        offsets taken for its margins. Each border is what the frame loses on
        that side of cropdetect's picture box."""
        crop, _ = _detect([[_report((138, 140, 8, 10))]])

        assert crop == CropParams(top=138, bottom=140, left=8, right=10)

    def test_tie_resolves_to_the_smaller_crop(self) -> None:
        """Two crops shown by equally many keyframes: the one with fewer border
        pixels wins — whichever was sought first."""
        pair = (_report((140, 140, 0, 0)), _report((0, 140, 0, 0)))
        for answers in ([[pair[0]], [pair[1]]], [[pair[1]], [pair[0]]]):
            crop, _ = _detect(answers)
            assert crop == CropParams(bottom=140)


class TestCropDetectProperties:
    @given(st.lists(_crops(), min_size=1, max_size=12))
    def test_properties_result_is_a_crop_a_keyframe_showed(self, crops: list[_Crop]) -> None:
        """The detection never composes borders no examined frame had — a
        per-edge mix would."""
        crop, _ = _detect([[_report(frame_crop)] for frame_crop in crops])

        assert (crop.top, crop.bottom, crop.left, crop.right) in crops

    @given(st.lists(_crops(), max_size=12), _crops())
    def test_properties_the_majority_crop_wins(self, others: list[_Crop], winner: _Crop) -> None:
        """A crop shown by more keyframes than all others together is the
        result, whatever they show."""
        sequence = [winner] * (len(others) + 1) + others

        crop, _ = _detect([[_report(frame_crop)] for frame_crop in sequence])

        assert crop == CropParams(top=winner[0], bottom=winner[1], left=winner[2], right=winner[3])

    @given(st.lists(_crops(), min_size=2, max_size=12), st.integers(min_value=0, max_value=2**32 - 1))
    def test_properties_frame_order_never_changes_the_decision(self, crops: list[_Crop], seed: int) -> None:
        """The same frames in another order give the same crop: a tie is never
        settled by which frame was sought first."""
        crop, requests = _detect([[_report(frame_crop)] for frame_crop in crops])
        count = len(requests)
        ordered = (crops * (count // len(crops) + 1))[:count]
        shuffled = list(ordered)
        random.Random(seed).shuffle(shuffled)

        again, _ = _detect([[_report(frame_crop)] for frame_crop in shuffled])

        assert again == crop

    @given(st.floats(min_value=1.0, max_value=100_000.0, allow_nan=False, allow_infinity=False))
    def test_properties_seeks_span_a_tenth_to_nine_tenths_of_any_duration(self, duration: float) -> None:
        """First seek at a tenth of the film, last at nine tenths, strictly
        increasing in between — whatever the film's length."""
        _, requests = _detect([[_report((0, 0, 0, 0))]], duration=duration)

        seeks = _seeks(requests)
        assert len(seeks) == len(requests)
        assert seeks[0] == pytest.approx(duration * 0.1)
        assert seeks[-1] == pytest.approx(duration * 0.9)
        assert all(earlier < later for earlier, later in itertools.pairwise(seeks))
