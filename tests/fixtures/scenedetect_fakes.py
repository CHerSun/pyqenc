"""Stands-in for PySceneDetect at the chunking phase's decode boundary.

The phase imports ``StatsManager``, ``SceneManager`` and ``VideoStreamCv2``
from ``scenedetect``.  :func:`fake_decode` replaces them for the duration of
a ``with`` block: a test hands the phase a content score per frame instead of
a video, and reads back how many decodes the phase asked for and whether it
released the decoder's capture afterwards.

The stand-in keeps the two facts of the real backend the phase's frame axis
depends on: the manager asks the stream for each frame's position and stores
the frame's score under that number, and the backend's own stream numbers a
frame from its timestamp — so a phase relying on those numbers sees the same
gaps the real decode gives it on an unevenly timed source.
"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import ClassVar
from unittest.mock import patch

_PHASE_IMPORT = "pyqenc.phases.chunking.{}"

_EVEN_FPS = 24.0
"""The frame rate of a default decode: evenly timed frames, numbered 0, 1, 2…"""


class FakeFrameTimecode:
    """scenedetect's ``FrameTimecode`` as the phase's decode uses it: a frame number."""

    def __init__(self, frame_num: int) -> None:
        self.frame_num = frame_num


class FakeStatsManager:
    """scenedetect's ``StatsManager``: the content scores under the frame
    numbers the manager stored them."""

    def __init__(self) -> None:
        self.scores: dict[int, float] = {}

    def metrics_exist(self, frame: int, keys: list[str]) -> bool:
        return frame in self.scores

    def get_metrics(self, frame: int, keys: list[str]) -> list[float]:
        return [self.scores[frame]]


class FakeSceneManager:
    """scenedetect's ``SceneManager``: a decode walks the armed trace frame by
    frame, storing each score under the number its stream reports."""

    trace: ClassVar[list[float]] = []
    """The content scores the next decode returns; entry 0 is the first frame's."""
    decodes: ClassVar[int] = 0
    """Decodes asked for since :func:`fake_decode` was entered."""

    def __init__(self, stats_manager: FakeStatsManager) -> None:
        self._stats = stats_manager

    def add_detector(self, detector: object) -> None:
        return None

    def detect_scenes(self, video: FakeVideoStream, show_progress: bool = False) -> None:
        FakeSceneManager.decodes += 1
        self._stats.scores = {}
        for score in FakeSceneManager.trace:
            video.grabbed += 1
            if video.grabbed > 1:
                # The first frame has no predecessor: no content score for it.
                self._stats.scores[video.position.frame_num] = score


class FakeCapture:
    """The OpenCV capture behind scenedetect's video stream: the file handle
    the phase must hand back once the decode is over."""

    releases: ClassVar[int] = 0
    """``release`` calls since :func:`fake_decode` was entered."""

    def release(self) -> None:
        FakeCapture.releases += 1


class FakeVideoStream:
    """scenedetect's ``VideoStreamCv2``: constructible without a file, its
    capture exposed the way the backend exposes it, and numbering a frame the
    way the backend does — its timestamp times the frame rate the stream
    reports (OpenCV's: the source's average)."""

    frame_times_ms: ClassVar[list[float]] = []
    """The timestamp of every frame the next decode reads."""
    frame_rate: ClassVar[float] = _EVEN_FPS
    """The frame rate the next decode's stream reports."""

    def __init__(self, path: str) -> None:
        self.path     = path
        self.capture = FakeCapture()
        self.grabbed = 0

    @property
    def frame_number(self) -> int:
        """Frames grabbed so far — the backend's counter."""
        return self.grabbed

    @property
    def position(self) -> FakeFrameTimecode:
        """The backend's own frame number: the frame's time at the stream's rate."""
        return FakeFrameTimecode(round(self.frame_times_ms[self.grabbed - 1] * self.frame_rate / 1000.0))


@contextmanager
def fake_decode(
    trace:          list[float],
    frame_times_ms: list[float] | None = None,
    *,
    frame_rate:     float = _EVEN_FPS,
) -> Generator[None]:
    """Arm the fake decoder with ``trace`` — the content score of every frame
    of the source, its entry 0 the first frame's (never read: the first frame
    has no predecessor). ``frame_times_ms`` is each frame's timestamp; left
    out, the frames are evenly timed at ``frame_rate``. The decode and
    release counts restart at 0 on entry.

    Args:
        trace:          The content scores the phase's decode returns.
        frame_times_ms: The timestamp of every frame; ``None`` is even timing.
        frame_rate:     The frame rate the decode's stream reports.
    """
    FakeSceneManager.trace   = trace
    FakeSceneManager.decodes = 0
    FakeCapture.releases     = 0
    FakeVideoStream.frame_times_ms = (
        [1000.0 * frame / frame_rate for frame in range(len(trace))]
        if frame_times_ms is None else frame_times_ms
    )
    FakeVideoStream.frame_rate = frame_rate
    with (
        patch(_PHASE_IMPORT.format("StatsManager"), FakeStatsManager),
        patch(_PHASE_IMPORT.format("SceneManager"), FakeSceneManager),
        patch(_PHASE_IMPORT.format("VideoStreamCv2"), FakeVideoStream),
    ):
        yield
