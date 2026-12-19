"""Black border crop detection utility."""
# CHerSun 2026

import logging
import re
from collections import Counter
from dataclasses import replace

from pyqenc.constants import (
    FFMPEG_ARG_FRAMES,
    FFMPEG_ARG_NOACCURATE_SEEK,
    FFMPEG_ARG_SKIP_FRAME,
    FFMPEG_ARG_VF,
    FFMPEG_SKIP_FRAME_KEYFRAMES,
)
from pyqenc.models import CropParams, Resolution
from pyqenc.stream_model import VideoStream
from pyqenc.utils.alive import AdvanceState, ProgressBar
from pyqenc.utils.ffmpeg_runner import FFmpegRequest, run_ffmpeg

logger = logging.getLogger(__name__)

_KEYFRAME_COUNT = 50
"""Keyframes one detection examines, evenly spread over the film."""

_SPAN_START = 0.1
"""Where the examined span begins, as a fraction of the film's duration."""

_SPAN_LENGTH = 0.8
"""Length of the examined span as a fraction of the duration — the head and the
tail stay out: opening logos and closing credits are no guide to the film's
picture area."""

_KEYFRAME_SEEK_ARGS = (FFMPEG_ARG_NOACCURATE_SEEK, FFMPEG_ARG_SKIP_FRAME, FFMPEG_SKIP_FRAME_KEYFRAMES)
"""Per-input tokens decoding only the keyframe the seek lands on — one frame per
seek instead of every frame up to the target."""

_CROPDETECT_FILTER = "cropdetect=round=2:reset_count=1:skip=0"
"""One frame's own border report. ``reset_count=1`` restarts the measurement
every frame (the default ``0`` accumulates a running union over all frames seen)
and ``skip=0`` reports the first frame too (the default skips two). The black
threshold stays at ffmpeg's default — a fraction of the pixel range that follows
the bit depth; a plain number would be taken in the source's own units and sit
below video black on 10-bit sources. ``round=2`` keeps offsets even for chroma."""

_SAMPLE_OUTPUT_ARGS = (FFMPEG_ARG_VF, _CROPDETECT_FILTER, FFMPEG_ARG_FRAMES, "1")
"""Output stage of one keyframe seek: the border report of a single frame,
written nowhere."""

_PICTURE_BOX = re.compile(r"w:(-?\d+) h:(-?\d+) x:(\d+) y:(\d+)")
"""The picture box in a ``cropdetect`` report line: ``w h x y``. A fully black
frame reports an empty box with a negative size."""

type _Borders = tuple[int, int, int, int]
"""A frame's black borders: ``(top, bottom, left, right)`` in pixels."""


def _picture_box(stderr_lines: list[str]) -> tuple[int, int, int, int] | None:
    """The picture box of the first frame ffmpeg's ``cropdetect`` reported.

    Args:
        stderr_lines: One ffmpeg run's stderr lines.

    Returns:
        ``(width, height, x, y)`` as reported — negative when the frame is fully
        black and holds no picture — or ``None`` when no frame was reported.
    """
    for line in stderr_lines:
        if "cropdetect" in line and (match := _PICTURE_BOX.search(line)) is not None:
            return int(match[1]), int(match[2]), int(match[3]), int(match[4])
    return None


def _frame_borders(picture_box: tuple[int, int, int, int], frame: Resolution) -> _Borders:
    """The black borders around a picture box.

    Args:
        picture_box: ``(width, height, x, y)`` of the picture inside the frame.
        frame:       The frame's dimensions.

    Returns:
        ``(top, bottom, left, right)`` border widths in pixels.
    """
    width, height, x, y = picture_box
    return y, frame.height - y - height, x, frame.width - x - width


def _most_frequent(crops: list[_Borders]) -> tuple[_Borders, int]:
    """The crop most frames showed, and how many showed it.

    A tie resolves to the crop with the fewest border pixels overall and —
    should those totals match as well — to the smaller ``(top, bottom, left,
    right)`` tuple: the outcome never depends on which frame was sought first.

    Args:
        crops: The borders of every examined frame that held a picture.

    Returns:
        The winning borders and their vote count.
    """
    votes = Counter(crops)
    best = max(votes.values())
    winner = min(
        (crop for crop, count in votes.items() if count == best),
        key=lambda crop: (sum(crop), crop),
    )
    return winner, best


def detect_crop_parameters(stream: VideoStream) -> CropParams:
    """Detect the source's black borders with ffmpeg's ``cropdetect`` filter.

    Examines evenly spread keyframes of the film — one short seek each, through
    the stream's own input selector — and returns the crop most of them show;
    fully black frames carry no border information and stay out of the vote.
    The start line and the count-based progress bar report the examination,
    the result line its vote.

    Always returns a ``CropParams`` instance — all-zero when the frames fill the
    picture area, when no examined frame held a picture, or when detection
    fails; each case is logged here.

    Args:
        stream: The source's video stream (file + fast-facet info).

    Returns:
        CropParams with the detected border offsets; all-zero if no cropping is needed.
    """
    logger.debug("Detecting black borders in %s...", stream.file.path)

    frame = stream.info.resolution_dims()
    duration = stream.info.duration_seconds
    if frame is None or not duration:
        logger.warning("Frame size or duration is not available, skipping crop detection")
        return CropParams()

    logger.info("Starting crop detection: %s — %d keyframes", stream.file.path.name, _KEYFRAME_COUNT)
    crops: list[_Borders] = []
    try:
        with ProgressBar(_KEYFRAME_COUNT, title="Crop detection", total_count=_KEYFRAME_COUNT) as advance:
            for position in range(_KEYFRAME_COUNT):
                # The span's endpoints included: first keyframe at 10 %, last at 90 %.
                seek = duration * (_SPAN_START + _SPAN_LENGTH * position / (_KEYFRAME_COUNT - 1))
                request = FFmpegRequest(
                    inputs = [
                        replace(
                            stream.as_input(),
                            start_seconds  = seek,
                            pre_input_args = _KEYFRAME_SEEK_ARGS,
                        ),
                    ],
                    output_args = _SAMPLE_OUTPUT_ARGS,
                )
                picture_box = _picture_box(run_ffmpeg(request).stderr_lines)
                if picture_box is None:
                    logger.debug("Crop detection: no frame decoded at %.1f s", seek)
                    advance(1, AdvanceState.FAILED)
                    continue
                if picture_box[0] > 0:
                    crops.append(_frame_borders(picture_box, frame))
                else:
                    logger.debug("Crop detection: fully black frame at %.1f s", seek)
                advance(1, AdvanceState.SUCCESS)
            advance(0, AdvanceState.COMPLETE)
    except OSError as exc:
        logger.error("Failed to detect crop parameters: %s", exc)
        return CropParams()

    if not crops:
        logger.warning("Crop detection found no frame with a picture — no crop applied")
        return CropParams()

    borders, votes = _most_frequent(crops)
    top, bottom, left, right = borders
    crop = CropParams(top=top, bottom=bottom, left=left, right=right)
    logger.info("Crop: %s (detected from %d of %d keyframes)", crop.display(), votes, _KEYFRAME_COUNT)
    return crop
