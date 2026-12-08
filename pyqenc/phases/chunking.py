"""ChunkingPhase — scene boundaries → timestamp-window chunks.

Statistical chunking (spec ``2026-11-21 chunking-rework``): one decode
scores every frame's content, the Hampel descent
(:meth:`ChunkingPhase.split_boundaries`) selects boundaries from the
content-score trace, and the phase persists the result. Direct-from-source
model (spec ``2026-09-25 file-stream-model``): chunks are
:class:`~pyqenc.stream_model.VideoStreamChunk` windows over the source's
extended video stream — no files are produced, no per-chunk sidecars are
written. ``chunking.yaml`` persists the boundary records
(``{timestamp_seconds, frame}``); chunk windows derive from the boundaries
plus the stream duration at load time, and each chunk's frame count derives
from the boundary frames (the last chunk closes against the source total) —
Σ chunk counts telescope to the source count by construction.
"""
# CHerSun 2026

import logging
import os
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel
lazy from scenedetect import ContentDetector, SceneManager, StatsManager
lazy from scenedetect.backends.opencv import VideoStreamCv2
lazy from scenedetect.common import FrameTimecode

from pyqenc.app_config import AppConfig
from pyqenc.app_metrics import AppMetricKey, AppMetricsCollector
from pyqenc.constants import HAMPEL_LOOKBACK
from pyqenc.models import (
    ArtifactState,
    PhaseOutcome,
    SceneBoundary,
    SizedFingerprintYaml,
)
from pyqenc.phase import (
    Artifact,
    Phase,
    PhaseRegistry,
    PhaseResult,
    Recovery,
    RecoveryError,
)
from pyqenc.phases.extraction import ExtractionPhase
from pyqenc.phases.job import JobPhase
from pyqenc.phases.probe import ProbePhase
from pyqenc.stream_model import (
    ExtendedVideoStream,
    VideoStreamChunk,
)
from pyqenc.utils.log_format import fmt_key_value_table
from pyqenc.utils.timestamps import parse_frame_timestamps
from pyqenc.utils.yaml_utils import load_model, save_model
lazy from pyqenc.utils.alive import alive_bar

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sidecar models
# ---------------------------------------------------------------------------

class SceneRecord(BaseModel):
    """One persisted scene boundary.

    Attributes:
        timestamp_seconds: The boundary's timestamp on the source timeline —
                           the frame's real PTS from the extraction index,
                           never an idealized grid time.
        frame:             The boundary's frame index. Consecutive index
                           differences ARE the chunk frame counts (telescoping
                           to the source total by construction) —
                           load-bearing on the reload path, not informational.
    """

    timestamp_seconds: float
    frame:             int


class ChunkingSidecar(BaseModel):
    """The ``chunking.yaml`` slice: scene boundaries + the detection key.

    Chunk windows are derived from these boundaries plus the stream duration
    at load time — no per-chunk records, no per-chunk sidecars.

    Keys (spec 2026-10-07, Req 26/31; reworked 2026-11-21): the source
    identity (fingerprint only) and the detection parameter — a change in
    either re-detects (identity: catastrophic per Req 33; the parameter:
    automatic re-detect, Req 45). An absent key (legacy sidecar) is unknown,
    never a mismatch (Req 32).

    Attributes:
        source:                The source identity key (fingerprint only) —
                               required; a sidecar missing it fails
                               validation → absent → re-detection (Req 32
                               amended 2026-10-10).
        min_scene_length: The hard minimum segment length (frames) in
                          force at detection.
        scenes:           Scene boundaries in order; the first is the
                          stream start.
    """

    source:           SizedFingerprintYaml
    min_scene_length: int
    scenes:           list[SceneRecord]


# ---------------------------------------------------------------------------
# ChunkingPhaseResult
# ---------------------------------------------------------------------------

@dataclass
class ChunkingPhaseResult(PhaseResult):
    """``PhaseResult`` subclass carrying chunking-specific payload.

    Attributes:
        chunks: The chunk-window artifacts in scene order (virtual windows —
                ``COMPLETE`` together once the persisted boundaries are
                current; empty while detection is still pending).
    """

    chunks: list[Artifact[VideoStreamChunk]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# ChunkingPhase
# ---------------------------------------------------------------------------

class ChunkingPhase(Phase[ChunkingPhaseResult]):
    """Phase object turning scene boundaries into timestamp-window chunks.

    Owns the whole method — the content scoring, the Hampel descent that
    selects boundaries from the content-score trace, and the chunk windows
    derived from them — and the ``chunking.yaml`` boundary sidecar. The
    ledger emits one ``Artifact[VideoStreamChunk]`` row per chunk window — a
    virtual entity with no per-chunk on-disk presence, so all rows share one
    state (set-flip): ``COMPLETE`` once the persisted boundaries are current,
    and while boundaries are absent the chunk set itself is unknown — the
    ledger is empty and detection must run. The uniform run footprint is
    inherited from :class:`Phase`.

    Args:
        config: Full pipeline configuration.
        phases: Phase registry; used to resolve typed dependency references.
    """

    name:        str       = "chunking"
    SIDECAR_NAME = "chunking.yaml"
    DEPENDS_ON:  ClassVar[tuple[type[Phase], ...]] = (
        JobPhase, ExtractionPhase, ProbePhase,
    )
    _METRIC_KEY: AppMetricKey = AppMetricKey.CHUNKING

    _SCORER_ONLY_THRESHOLD: float = 1e9
    """The decode-side detector threshold: impossibly high, so the detector's
    own cut logic never fires — the library is used purely as a scorer via its
    stats manager. No detector threshold exists anywhere in the pipeline."""

    _CONTENT_SCORE_METRIC: str = "content_val"
    """PySceneDetect's stats-manager key for the per-frame content score."""

    _SENSITIVITY: float = 4.2
    """The significance bar (dimensionless z units, algorithm constant — not
    config). A candidate fires when the LARGER of its two Hampel z's is
    greater than this. Each z is measured against a frame's own neighborhood
    on one side, so a real cut bordered by motion on that side scores low
    there; the other side's z is what carries it."""

    _HAMPEL_SCALE: float = 1.4826
    """MAD-to-sigma conversion for Gaussian-like noise (1/Φ⁻¹(¾))."""

    _SCALE_FLOOR: float = 1e-9
    """Lower clamp on the local robust scale — a constant neighborhood makes
    any nonzero deviation maximal rather than undefined."""

    _MIN_CONTENT_SCORE: float = 15.0
    """Raw content-score floor a candidate must clear. A guard, not a ruler:
    it bounds which frames may even be considered, in the scorer's own
    units."""

    _JUMP_HALF_WIDTH: int = 3
    """Half-width of the centered average for the jump guard (the current
    frame ±3 — a 7-frame window)."""

    _MIN_JUMP: float = 10.0
    """Minimum |score − centered average| for a candidate — the anti-panning
    guard. A true cut towers over both neighbors; a ramp's neighbors are
    already climbing, so the centered average absorbs its peak and the jump
    collapses."""

    def __init__(
        self,
        config:    AppConfig,
        phases:    PhaseRegistry,
        *,
        collector: AppMetricsCollector,
    ) -> None:
        super().__init__(config, phases, collector=collector)

        # Recovery stash — the boundaries loaded from chunking.yaml.
        self._recovered_scenes: list[SceneBoundary] = []

    # ------------------------------------------------------------------
    # Phase hooks
    # ------------------------------------------------------------------

    def _log_key_params(self) -> None:
        """Log the chunking phase key input params."""
        fmt_key_value_table({
            "Min scene length:":    f"{self._config.chunking.min_scene_length} frames",
        })

    def _invalidate(self) -> None:
        """Key-triggered effects over ``chunking.yaml`` (disk effects only).

        Identity key (Req 33, C-2): a persisted identity contradicting the
        live source is catastrophic — fatal without the ``--force``
        permission; with it the sidecar is wiped (boundaries of the old
        source's timeline are never current). Detection parameter (Req
        26/45, C-1): a ``min_scene_length`` change discards the persisted
        boundaries — automatic re-detect (user-initiated config edit,
        non-destructive: chunking owns no artifacts; the sidecar is
        overwritten in place). Absent keys are unknown, never a mismatch
        (Req 32).

        Raises:
            RecoveryError: On an identity mismatch without permission.
        """
        job_result = self._deps[JobPhase]
        yaml_path  = job_result.work_dir / ChunkingPhase.SIDECAR_NAME

        sidecar = load_model(yaml_path, ChunkingSidecar)
        if sidecar is not None and sidecar.source != job_result.file.payload.fingerprint:
            if not job_result.force:
                raise RecoveryError(
                    "Source content identity mismatch (chunking.yaml) — the "
                    "persisted boundaries belong to a different source's timeline.  "
                    "Re-run with --force to grant permission to discard them "
                    "and re-detect on the new source."
                )
            logger.warning(
                "Source identity mismatch (--force granted — discarding "
                "chunking.yaml and re-detecting)"
            )
            yaml_path.unlink(missing_ok=True)
            sidecar = None

        if sidecar is not None and self._params_changed(sidecar):
            logger.info(
                "Chunking minimum scene length changed (%s→%s frames) "
                "— re-detecting boundaries",
                sidecar.min_scene_length, self._config.chunking.min_scene_length,
            )
            yaml_path.unlink(missing_ok=True)

    def _recover(self) -> Recovery:
        """Classify the persisted boundaries (the set-flip ledger).

        Runs after :meth:`_invalidate` settled the sidecar on disk. With
        current boundaries the chunk windows are fully derivable and every
        row is ``COMPLETE`` (the set flips together — chunks derive wholly
        from the sidecar); with absent boundaries the chunk set is
        unknowable, so the ledger is empty.

        Returns:
            The :class:`Recovery` single source of truth.
        """
        work_dir = self._deps[JobPhase].work_dir
        yaml_path = work_dir / ChunkingPhase.SIDECAR_NAME

        sidecar = load_model(yaml_path, ChunkingSidecar)
        if sidecar is not None and sidecar.scenes:
            self._recovered_scenes = [
                SceneBoundary(frame=record.frame, timestamp_seconds=record.timestamp_seconds)
                for record in sidecar.scenes
            ]
            stream = self._deps[ProbePhase].stream
            assert stream is not None, "probe guaranteed complete by the dependency walk"
            # RecoveryError (unknown duration) propagates — the template
            # converts it to the typed FAILED result.
            chunks = self._build_chunks(self._recovered_scenes, stream.payload)
            rows = [Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks]
            return Recovery.from_artifacts(rows)

        logger.debug("Chunking recovery: chunking.yaml absent or empty — scoring needed")
        return Recovery(pending=True)

    def _params_changed(self, sidecar: ChunkingSidecar) -> bool:
        """Whether a detection parameter differs from the persisted key.

        The detection parameter is required on the loaded sidecar (a
        missing key never loaded — the sidecar is absent and re-detected).
        """
        return sidecar.min_scene_length != self._config.chunking.min_scene_length

    def _execute(
        self,
        wanted:  list,
        dry_run: bool,
    ) -> ChunkingPhaseResult:
        """Score and split (when no boundaries are cached) and emit chunk rows.

        ``dry_run`` is never ``True`` here (chunking is not a readonly-execute
        phase; the template previews instead).

        Args:
            wanted:  The wanted row list (empty until boundaries exist).
            dry_run: Unused for this phase (template guarantees ``False``).

        Returns:
            ``ChunkingPhaseResult`` with the chunk-window rows.
        """
        job_result = self._deps[JobPhase]
        work_dir   = job_result.work_dir
        stream     = self._deps[ProbePhase].stream
        assert stream is not None, "probe guaranteed complete by the dependency walk"
        extended = stream.payload

        boundaries = self._recovered_scenes
        if boundaries:
            logger.info(
                "Scene boundaries already in chunking.yaml (%d) — skipping detection.",
                len(boundaries),
            )
        else:
            try:
                with self._collector.time(AppMetricKey.CHUNKING, "score_and_split"):
                    boundaries = self._detect_boundaries(extended)
            except RecoveryError as exc:
                # An expected failure (unknown duration, missing PTS index,
                # decoder off the pipeline's frame axis) — the phase's closing
                # status line carries the message, no traceback.
                return self._make_result(PhaseOutcome.FAILED, [], str(exc))
            except Exception as exc:
                logger.exception("Scene detection failed")
                return self._make_result(PhaseOutcome.FAILED, [], str(exc))
            sidecar_path = work_dir / ChunkingPhase.SIDECAR_NAME
            sidecar = ChunkingSidecar(
                scenes = [
                    SceneRecord(timestamp_seconds=b.timestamp_seconds, frame=b.frame)
                    for b in boundaries
                ],
                source           = job_result.file.payload.fingerprint,
                min_scene_length = self._config.chunking.min_scene_length,
            )
            save_model(sidecar_path, sidecar)
            logger.debug("Wrote scene boundaries: %s", sidecar_path.name)

        try:
            chunks = self._build_chunks(boundaries, extended)
        except RecoveryError as exc:
            return self._make_result(PhaseOutcome.FAILED, [], str(exc))

        rows = [Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks]
        return self._make_result(
            PhaseOutcome.COMPLETED, [],
            f"{len(chunks)} window(s)",
            chunks=rows,
        )

    def _detect_boundaries(self, extended: ExtendedVideoStream) -> list[SceneBoundary]:
        """Run the content scoring and the splitter.

        The stream-start boundary (frame 0, carrying that frame's PTS — a
        stream need not start at time zero) is prepended to the splitter's
        interior boundaries — the first chunk window opens at the source
        start regardless of what the trace says. With no interior
        boundaries the whole video is one chunk.

        Args:
            extended: The source's extended video stream.

        Returns:
            The full boundary list, the first at the stream start.

        Raises:
            RecoveryError: When the source duration is unknown (checked
                           before the decode — the last chunk window cannot
                           be closed without it) or the PTS index is missing.
        """
        duration = extended.stream.info.duration_seconds
        if duration is None:
            raise RecoveryError(
                "Source video duration is unknown — cannot derive chunk windows. "
                "Re-run extraction to re-enumerate the stream inventory."
            )
        pts_seconds = self._load_pts_seconds()
        frame_count = len(pts_seconds)

        trace = self._content_scoring(extended, frame_count)
        interior = self.split_boundaries(
            trace, pts_seconds,
            self._config.chunking.min_scene_length,
        )
        logger.info(
            "Statistical chunking: %d boundary(ies) from the content trace "
            "(min scene %d frames)",
            len(interior),
            self._config.chunking.min_scene_length,
        )
        if not interior:
            logger.warning(
                "Scene detection found 0 boundaries in '%s' -- treating entire "
                "video as one chunk.",
                extended.stream.file.path.name,
            )
        return [SceneBoundary(frame=0, timestamp_seconds=pts_seconds[0]), *interior]

    def _load_pts_seconds(self) -> list[float]:
        """Load the source's per-frame PTS axis from the extraction index.

        The anchoring authority: every boundary timestamp comes from this
        index exactly (the frame-preservation invariant's basis), and its
        frame lines are the pipeline's frame count — the same lines
        :func:`pyqenc.utils.timestamps.count_frames` counts for the probe.

        Returns:
            The per-frame presentation timestamps in seconds (the index's
            frame lines; its end-of-stream entry is not a frame).

        Raises:
            RecoveryError: When the index is absent — extraction owns it
                           unconditionally, so its absence is a broken run
                           state, not a chunking decision.
        """
        timestamps_path = self._deps[ExtractionPhase].timestamps_path
        if timestamps_path is None or not timestamps_path.exists():
            raise RecoveryError(
                "The per-frame PTS index (extracted/timestamps.txt) is missing "
                "— boundaries cannot be anchored. Re-run extraction."
            )
        values = parse_frame_timestamps(timestamps_path)
        if len(values) < 2:
            raise RecoveryError(
                "The per-frame PTS index (extracted/timestamps.txt) carries "
                "fewer than 2 frame entries — boundaries cannot be derived."
            )
        return [value / 1000.0 for value in values]

    def _reused_result(self, wanted: list, message: str) -> ChunkingPhaseResult:
        """Build the reused result from the cached boundaries."""
        stream = self._deps[ProbePhase].stream
        assert stream is not None, "probe guaranteed complete by the dependency walk"
        try:
            chunks = self._build_chunks(self._recovered_scenes, stream.payload)
        except RecoveryError as exc:
            return self._make_result(PhaseOutcome.FAILED, [], str(exc))
        return self._make_result(
            PhaseOutcome.REUSED, [],
            "chunking.yaml reused",
            chunks=[Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks],
        )

    def _make_result(
        self,
        outcome:   PhaseOutcome,
        artifacts: list,
        message:   str,
        chunks:    list[Artifact[VideoStreamChunk]] | None = None,
    ) -> ChunkingPhaseResult:
        """Assemble a ``ChunkingPhaseResult``.

        Args:
            outcome:   The phase outcome.
            artifacts: The wanted row list (transitional population).
            message:   Human-readable summary — on ``FAILED``, the error
                       description.
            chunks:    The chunk-window rows (empty on failure paths).

        Returns:
            The populated result.
        """
        return ChunkingPhaseResult(
            outcome   = outcome,
            message   = message,
            chunks    = chunks or [],
        )

    # ------------------------------------------------------------------
    # Mechanics — content scoring, the split, and the chunk windows
    # ------------------------------------------------------------------

    @staticmethod
    def _open_scorer_stream(source: Path) -> VideoStreamCv2:
        """Open the source for the content scoring with frame numbers in decode order.

        The library's stream numbers a frame from its timestamp, which on a
        source whose frames are not evenly timed drifts from the decode: two
        frames land under one number and another number is never used. The
        trace needs one score per decoded frame, so this stream hands the
        library the decoded-frame counter instead — the numbering the library
        itself falls back to when it has no timestamp. The subclass is built
        here, at call time, to keep the OpenCV import deferred to the scoring.

        Args:
            source: The source video file to open.

        Returns:
            The opened stream; the caller releases its ``capture``.
        """
        class _DecodeOrderedStream(VideoStreamCv2):
            """``VideoStreamCv2`` whose frame numbers follow the decode order."""

            @property
            def position(self) -> FrameTimecode:
                """The frame's position: its 0-based index in the decode."""
                return FrameTimecode(max(self.frame_number - 1, 0), self.frame_rate)

        return _DecodeOrderedStream(str(source))

    @staticmethod
    def _content_scoring(
        stream:     ExtendedVideoStream,
        frame_count: int,
    ) -> list[float]:
        """The content-score trace: one decode scores every frame of the source.

        The content score is an EVENT signal (a spike at each cut); the
        descent's Hampel significance consumes it directly. The detector runs
        purely as a scorer — its threshold is impossibly high, its cut logic
        never fires — and the per-frame score from its stats manager is the
        trace. Frame 0 has no predecessor and scores 0.

        The frame axis is the pipeline's own: ``frame_count`` is the source's
        frame count as the extraction PTS index records it, and the decoder
        must deliver a score for every one of those frames — boundaries are
        indices into that index. The decoder's own frame count is deliberately
        not consulted: the OpenCV backend estimates it from the container
        duration (the longest stream's, which can outlast the video), so on
        some sources it differs from the frames actually decoded. Frame
        numbers follow the decode itself: the stream is opened through
        :meth:`_open_scorer_stream`, so a source's uneven frame timing never
        puts two frames under one number or leaves a number unused.

        Args:
            stream:      The source's extended video stream (reads the file).
            frame_count: The source's frame count (the extraction PTS index's
                         frame lines); the trace carries one entry per frame.

        Returns:
            The per-frame content score.

        Raises:
            RecoveryError: When the decoder has no score for one of the frames
                           or scored past them: its frames and the pipeline's
                           cannot be matched up, so boundaries cannot be
                           anchored.
            Exception: Whatever PySceneDetect raises on decode failure — the
                       phase converts it to a typed FAILED result.
        """
        source = stream.stream.file.path
        assert frame_count >= 1, "the PTS index carries at least the frame the phase requires"
        logger.info("Content scoring: analyzing %s", source.name)
        stats   = StatsManager()
        manager = SceneManager(stats_manager=stats)
        manager.add_detector(
            ContentDetector(threshold=ChunkingPhase._SCORER_ONLY_THRESHOLD),
        )
        with alive_bar(title="Content scoring", monitor=False, stats=False) as bar:
            # PySceneDetect invokes ffmpeg internally; redirect its stderr to
            # suppress noise like "[matroska,webm @ ...] Unsupported encoding type".
            devnull_fd = os.open(os.devnull, os.O_WRONLY)
            old_stderr_fd = os.dup(2)
            os.dup2(devnull_fd, 2)
            os.close(devnull_fd)
            try:
                # scenedetect's streams are no context managers and expose no
                # close; the OpenCV backend's capture is released explicitly.
                video = ChunkingPhase._open_scorer_stream(source)
                try:
                    manager.detect_scenes(video, show_progress=False)
                finally:
                    video.capture.release()
            finally:
                os.dup2(old_stderr_fd, 2)
                os.close(old_stderr_fd)
            bar()

        keys  = [ChunkingPhase._CONTENT_SCORE_METRIC]
        trace = [0.0]
        for frame_num in range(1, frame_count):
            if not stats.metrics_exist(frame_num, keys):
                raise RecoveryError(
                    f"The content decoder scored no frame {frame_num} of the "
                    f"{frame_count} frames in the PTS index — its frames and the "
                    "pipeline's cannot be matched up, so boundaries cannot be "
                    "anchored."
                )
            trace.append(float(stats.get_metrics(frame_num, keys)[0]))
        if stats.metrics_exist(frame_count, keys):
            raise RecoveryError(
                f"The content decoder scored frame {frame_count} and beyond — "
                f"more frames than the {frame_count} in the PTS index, so "
                "boundaries cannot be anchored."
            )
        logger.info("Content scoring: %d frame(s) scored", len(trace))
        return trace

    @staticmethod
    def split_boundaries(
        content_trace:    list[float],
        pts_seconds:      list[float],
        min_scene_length: int,
    ) -> list[SceneBoundary]:
        """Select scene boundaries by Hampel descent over the content trace.

        Top-down: each chunk is offered its frames in descending raw content
        score; the first candidate at least ``min_scene_length`` frames from
        both chunk edges that clears the raw content guards and exceeds
        ``_SENSITIVITY`` on the larger of its two Hampel z's splits the
        chunk, and both children repeat — a boundary frame opens the right
        child, so a chunk of exactly ``2 * min_scene_length`` frames splits
        into two of the minimum. A chunk with no qualifying candidate is
        statistically uniform and stays whole at any length. Every boundary
        is the exact frame that fired, carrying that frame's real PTS.

        The significance is computed once for the whole trace. That is exact
        for every legal candidate: ``min_scene_length`` exceeds the lookback,
        and a candidate at least that far from both chunk edges has both of
        its windows entirely inside the chunk.

        Args:
            content_trace:    Per-frame content scores — the offer order and
                              the raw guards are defined in their units (frame
                              0 scores 0; the scorer has no predecessor).
            pts_seconds:      Per-frame presentation timestamps in seconds,
                              ascending — boundary timestamps are taken from
                              them exactly, never from an idealized frame
                              grid. One entry per content score.
            min_scene_length: Hard minimum segment length in FRAMES — the only
                              length ruler; must exceed ``HAMPEL_LOOKBACK``.

        Returns:
            Interior boundaries in frame order — the stream-start boundary
            (frame 0) is deliberately absent; the caller owns it. A trace
            shorter than ``2 * min_scene_length`` yields none.
        """
        assert min_scene_length > HAMPEL_LOOKBACK, (
            "the config bounds min_scene_length above the lookback: a shorter "
            "minimum lets a candidate's windows reach into a neighboring chunk, "
            "and a non-positive one never leaves a split's right child"
        )
        n = len(content_trace)
        if n < 2 * min_scene_length or n != len(pts_seconds):
            return []

        backward = ChunkingPhase._hampel_z(content_trace)
        forward = ChunkingPhase._hampel_z(content_trace[::-1])[::-1]
        jumps = ChunkingPhase._centered_jump(content_trace)
        significance = [
            max(backward[i], forward[i])
            if value >= ChunkingPhase._MIN_CONTENT_SCORE
            and jumps[i] >= ChunkingPhase._MIN_JUMP else 0.0
            for i, value in enumerate(content_trace)
        ]

        boundaries: list[int] = []
        pending: deque[tuple[int, int]] = deque([(0, n)])  # [start, end) frames
        while pending:
            start, end = pending.popleft()
            offset = ChunkingPhase._split_offset(
                content_trace[start:end], significance[start:end], min_scene_length,
            )
            if offset is None:
                continue
            frame = start + offset
            boundaries.append(frame)
            pending.append((start, frame))
            pending.append((frame, end))

        return [
            SceneBoundary(frame=frame, timestamp_seconds=pts_seconds[frame])
            for frame in sorted(boundaries)
        ]

    @staticmethod
    def _hampel_z(values: list[float]) -> list[float]:
        """Per-frame Hampel z against the frames strictly before each frame.

        Generic: the same call on a reversed trace, reversed back, gives the
        z against the frames strictly after each frame. The backward window
        sees a cut out of calm; the forward window sees a cut into calm,
        which the backward one misses when active movement precedes it (a
        busy neighborhood keeps every content score high, so the cut is no
        outlier of it). The scale is re-estimated per neighborhood: quiet
        regions auto-sensitize, busy ones auto-desensitize. Frames with
        fewer than two predecessors score 0.

        Args:
            values: Per-frame values of one feature.

        Returns:
            The z trace, aligned with ``values`` by frame index.
        """
        z: list[float] = []
        for i, value in enumerate(values):
            window = values[max(0, i - HAMPEL_LOOKBACK):i]
            if len(window) < 2:
                z.append(0.0)
                continue
            ordered = sorted(window)
            median = ordered[len(ordered) // 2]
            devs = sorted(abs(v - median) for v in window)
            mad = devs[len(devs) // 2]
            scale = max(ChunkingPhase._HAMPEL_SCALE * mad, ChunkingPhase._SCALE_FLOOR)
            z.append(abs(value - median) / scale)
        return z

    @staticmethod
    def _centered_jump(values: list[float]) -> list[float]:
        """Per-frame |value − mean(centered window)| in the feature's raw units.

        The window is the current frame plus its neighbors on both sides, so
        the guard sees a departure from a context that already includes what
        comes next: on a ramp the following frames are climbing too and
        absorb the peak, while a cut — including a fast blend of a few
        frames — still stands out of it.

        Args:
            values: Per-frame values.

        Returns:
            The absolute departure from the centered average, aligned by frame.
        """
        half = ChunkingPhase._JUMP_HALF_WIDTH
        jumps: list[float] = []
        for i in range(len(values)):
            window = values[max(0, i - half): i + half + 1]
            jumps.append(abs(values[i] - sum(window) / len(window)))
        return jumps

    @staticmethod
    def _split_offset(
        chunk_content:    list[float],
        significance:     list[float],
        min_scene_length: int,
    ) -> int | None:
        """The first qualifying split offset of a chunk, or ``None``.

        Frames are offered in descending raw content score; the first one at
        least ``min_scene_length`` frames from both edges — the offset is the
        boundary frame, which belongs to the right child, so the right edge
        is inclusive — whose significance is greater than ``_SENSITIVITY``
        wins.

        Args:
            chunk_content:    The chunk's content scores.
            significance:     The chunk's significance (aligned).
            min_scene_length: Hard minimum segment length in frames.

        Returns:
            The winning 0-based offset into the chunk, or ``None`` when the
            chunk is statistically uniform.
        """
        length = len(chunk_content)
        order = sorted(range(length), key=lambda o: -chunk_content[o])
        for offset in order:
            if not (min_scene_length <= offset <= length - min_scene_length):
                continue
            if significance[offset] > ChunkingPhase._SENSITIVITY:
                return offset
        return None

    @staticmethod
    def _build_chunks(
        boundaries: list[SceneBoundary],
        stream:     ExtendedVideoStream,
    ) -> list[VideoStreamChunk]:
        """Expand scene boundaries into chunk windows with boundary-derived counts.

        Every boundary opens a ``[start, end)`` window; each window's frame count
        is the difference of consecutive boundary frames, the last closing
        against the source total. The counts telescope, so
        ``Σ chunk.frame_count == stream.frame_count`` by construction.

        Args:
            boundaries: Scene boundaries in order (the first at the stream start).
            stream:     The source's extended video stream.

        Returns:
            The chunk windows in scene order.

        Raises:
            RecoveryError: When the stream duration is unknown — the last window
                           cannot be closed.
        """
        duration = stream.stream.info.duration_seconds
        if duration is None:
            raise RecoveryError(
                "Source video duration is unknown — cannot close the last chunk window. "
                "Re-run extraction to re-enumerate the stream inventory."
            )

        source_total = stream.frame_count
        chunks: list[VideoStreamChunk] = []
        for i, boundary in enumerate(boundaries):
            start = boundary.timestamp_seconds
            if i + 1 < len(boundaries):
                end        = boundaries[i + 1].timestamp_seconds
                frame_count = boundaries[i + 1].frame - boundary.frame
            else:
                end         = duration
                frame_count = source_total - boundary.frame if source_total > 0 else 0
            chunks.append(VideoStreamChunk(
                stream          = stream,
                start_timestamp = start,
                end_timestamp   = end,
                frame_count     = max(frame_count, 0),
            ))
        return chunks
