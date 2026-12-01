"""Stands-in for PySceneDetect at the chunking phase's decode boundary.

The phase imports ``StatsManager``, ``SceneManager`` and ``VideoStreamCv2``
from ``scenedetect``.  :func:`fake_decode` replaces them for the duration of
a ``with`` block: a test hands the phase a content score per frame instead of
a video, and reads back how many decodes the phase asked for and whether it
released the decoder's capture afterwards.
"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import ClassVar
from unittest.mock import patch

_PHASE_IMPORT = "pyqenc.phases.chunking.{}"


class FakeStatsManager:
    """scenedetect's ``StatsManager`` holding one score per frame."""

    def __init__(self) -> None:
        self.trace: list[float] = []

    def metrics_exist(self, frame: int, keys: list[str]) -> bool:
        return 1 <= frame < len(self.trace)

    def get_metrics(self, frame: int, keys: list[str]) -> list[float]:
        return [self.trace[frame]]


class FakeSceneManager:
    """scenedetect's ``SceneManager``: a decode loads the armed trace."""

    trace: ClassVar[list[float]] = []
    """The content scores the next decode returns."""
    decodes: ClassVar[int] = 0
    """Decodes asked for since :func:`fake_decode` was entered."""

    def __init__(self, stats_manager: FakeStatsManager) -> None:
        self._stats = stats_manager

    def add_detector(self, detector: object) -> None:
        return None

    def detect_scenes(self, video: object, show_progress: bool = False) -> None:
        FakeSceneManager.decodes += 1
        self._stats.trace = FakeSceneManager.trace


class FakeCapture:
    """The OpenCV capture behind scenedetect's video stream: the file handle
    the phase must hand back once the decode is over."""

    releases: ClassVar[int] = 0
    """``release`` calls since :func:`fake_decode` was entered."""

    def release(self) -> None:
        FakeCapture.releases += 1


class FakeVideoStream:
    """scenedetect's ``VideoStreamCv2``: constructible without a file, its
    capture exposed the way the backend exposes it."""

    def __init__(self, path: str) -> None:
        self.path    = path
        self.capture = FakeCapture()


@contextmanager
def fake_decode(trace: list[float]) -> Generator[None]:
    """Arm the fake decoder with ``trace`` — the content score of every frame
    of the source; its entry 0 is never read (the first frame has no
    predecessor).  The decode and release counts restart at 0 on entry.

    Args:
        trace: The content scores the phase's decode returns.
    """
    FakeSceneManager.trace   = trace
    FakeSceneManager.decodes = 0
    FakeCapture.releases     = 0
    with (
        patch(_PHASE_IMPORT.format("StatsManager"), FakeStatsManager),
        patch(_PHASE_IMPORT.format("SceneManager"), FakeSceneManager),
        patch(_PHASE_IMPORT.format("VideoStreamCv2"), FakeVideoStream),
    ):
        yield
