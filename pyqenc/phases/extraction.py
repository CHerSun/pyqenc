"""Extraction phase — enumerates source streams and extracts container artifacts.

Direct-from-source model (spec ``2026-09-25 file-stream-model``): the phase
enumerates every stream once per run via ffprobe into the typed composition
family (:class:`~pyqenc.stream_model.Stream` objects composed with the job's
:class:`~pyqenc.stream_model.File`), persists the inventory to
``extraction.yaml``, and extracts **only** container artifacts —
``timestamps.txt`` (unconditional), chapters, subtitles and attachments
(per include/exclude filters). Video and audio tracks are never copied to
``extracted/``; downstream phases read them from the source through the
stream objects.

Recovery loads ``extraction.yaml`` instead of re-probing whenever the sidecar
is present and its identity key matches the live source; a missing sidecar is
the unknown-currency condition (conservative wipe + re-extract), and an
identity mismatch is catastrophic (fatal without ``--force``, wipe with it).
"""
# CHerSun 2026

import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Collection
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, ClassVar, TypeIs, assert_never

from pydantic import BaseModel

from pyqenc.app_config import AppConfig
from pyqenc.app_metrics import AppMetricKey, AppMetricsCollector
from pyqenc.constants import (
    CHAPTERS_FILENAME,
    EXTRACTED_DIR,
    FAILURE_SYMBOL_MINOR,
    FFMPEG_CODEC_COPY,
    FFMPEG_MUXER_DATA,
    SUCCESS_SYMBOL_MINOR,
    TEMP_SUFFIX,
    TIMESTAMPS_FILENAME,
)
from pyqenc.models import ArtifactState, PhaseOutcome, SizedFingerprintYaml
from pyqenc.phase import (
    Artifact,
    FinalizeContext,
    Phase,
    PhaseRegistry,
    PhaseResult,
    Recovery,
    RecoveryError,
    claim_expected_name,
)
from pyqenc.phases.job import JobPhase
from pyqenc.stream_model import (
    AttachmentStream,
    AttachmentStreamInfo,
    AudioStream,
    AudioStreamInfo,
    Chapters,
    File,
    ProbedFile,
    StreamInfo,
    SubtitleStream,
    SubtitleStreamInfo,
    VideoStream,
    VideoStreamInfo,
)
from pyqenc.utils.disk_space import InsufficientSpaceError, SpaceGuard
from pyqenc.utils.ffmpeg_runner import FFmpegInput, FFmpegRequest, run_ffmpeg
from pyqenc.utils.fs import remove_stale_tmp_files
from pyqenc.utils.log_format import fmt_size_mb
from pyqenc.utils.yaml_utils import load_model, save_model

# ---------------------------------------------------------------------------
# extraction.yaml — the stream inventory sidecar (re-homed, Req 21)
# ---------------------------------------------------------------------------

class StreamsInventory(BaseModel):
    """The per-type stream inventory of :class:`ExtractionSidecar`.

    Each entry is the stream's own info slice — the composed :class:`File` is
    never part of a dump.

    Attributes:
        video:       The (first) video stream info, or ``None`` when absent.
        audio:       Audio stream infos in track order.
        subtitles:   Subtitle stream infos in track order.
        attachments: Attachment stream infos in track order.
    """

    video:       VideoStreamInfo | None    = None
    audio:       list[AudioStreamInfo]     = []
    subtitles:   list[SubtitleStreamInfo]  = []
    attachments: list[AttachmentStreamInfo] = []


class ExtractionSidecar(BaseModel):
    """The ``extraction.yaml`` slice: stream inventory, chapters presence,
    source identity.

    Owned by ExtractionPhase; a reuse run loads it instead of re-probing.
    ``source`` is the identity key (the fingerprint pair, no path — Req 31):
    a mismatch against the live source is the phase's catastrophic condition.
    Required: a sidecar missing it fails validation, loads as absent, and
    the inventory re-probes (Req 32 amended 2026-10-10).

    Attributes:
        source:   The source identity key (fingerprint only).
        chapters: Whether the source carries a chapter edition (the extracted
                  location is the fixed ``chapters.xml`` convention — nothing
                  per-run to record).
        streams:  The per-type stream inventory (info slices).
    """

    source:   SizedFingerprintYaml
    chapters: bool = False
    streams:  StreamsInventory


logger = logging.getLogger(__name__)


_SUBTITLE_FFMPEG_FORMAT: dict[str, str] = {
    "srt": "srt",
    "ssa": "ass",
    "ass": "ass",
}
"""Text subtitle codecs that require an explicit ``-f`` muxer for their ``.tmp``
output. Bitmap subtitle codecs (pgs, sub) are self-describing and stay on the
runner's Matroska default."""


# ---------------------------------------------------------------------------
# ffprobe enumeration → typed stream objects
# ---------------------------------------------------------------------------

def _probe_streams_json(source: Path) -> dict:
    """Run ffprobe on the source and return the parsed streams/chapters JSON.

    Args:
        source: Path to the source media file.

    Returns:
        Parsed ffprobe JSON output.

    Raises:
        RuntimeError: When ffprobe fails or its output is unparseable.
    """
    cmd: list[str | os.PathLike] = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-show_chapters",
        source,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"FFprobe error: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Failed to parse FFprobe output: {exc}") from exc


def _enumerate_streams(
    data:    dict,
    source_file: File,
) -> tuple[list[VideoStream], list[AudioStream], list[SubtitleStream], list[AttachmentStream], bool]:
    """Build the typed stream inventory from parsed ffprobe JSON.

    Every stream is instantiated exactly once, composed with the job's
    :class:`File`. Data streams are skipped (not ``-map``-selectable payload);
    chapters are reported separately via the returned flag.

    Args:
        data:        Parsed ffprobe JSON (``streams`` + ``chapters``).
        source_file: The job's source :class:`File` to compose with.

    Returns:
        ``(video, audio, subtitles, attachments, has_chapters)``.
    """
    video:       list[VideoStream]       = []
    audio:       list[AudioStream]       = []
    subtitles:   list[SubtitleStream]    = []
    attachments: list[AttachmentStream]  = []

    for raw in data.get("streams", []):
        codec_type = raw.get("codec_type", "")
        # Attachment (attached picture, font, any attached file): the
        # disposition flag, the dedicated codec_type, or an image/* mimetype.
        if (raw.get("disposition") or {}).get("attached_pic", 0) == 1 \
                or codec_type == "attachment" \
                or str(StreamInfo._tags_of(raw).get("mimetype", "")).startswith("image/"):
            attachments.append(AttachmentStream(
                file = source_file,
                # mkvextract/mkvmerge key attachments by their own 1-based
                # positional IDs; ffprobe preserves the file order, so the
                # append position is that ID.
                info = AttachmentStreamInfo.from_ffprobe_attachment(raw, len(attachments) + 1),
            ))
        elif codec_type == "video":
            video.append(VideoStream(file=source_file, info=VideoStreamInfo.from_ffprobe(raw)))
        elif codec_type == "audio":
            audio.append(AudioStream(file=source_file, info=AudioStreamInfo.from_ffprobe(raw)))
        elif codec_type == "subtitle":
            subtitles.append(SubtitleStream(file=source_file, info=SubtitleStreamInfo.from_ffprobe(raw)))
        # Data and unknown streams are not consumable payload — skipped.

    if len(video) > 1:
        logger.warning(
            "Source contains %d video streams — scene detection and default-selector "
            "external consumers operate on the FIRST video stream (%s).",
            len(video), video[0].display_name(),
        )

    return video, audio, subtitles, attachments, bool(data.get("chapters"))


def streams_filter_plain_regex(
    tracks: list[Any],
    include_pattern: str | None = None,
    exclude_pattern: str | None = None,
    case_sensitive: bool = False,
) -> list[Any]:
    """Filter streams using include/exclude regex patterns on display names.

    Generic over the stream family: every :class:`~pyqenc.stream_model.Stream`
    provides ``display_name()``, and the matched identity fields (codec,
    language, title) sit on the info base so the filter never reaches into
    type specifics.

    Args:
        tracks: List of stream objects to filter.
        include_pattern: Python regex; only matching tracks are kept.
        exclude_pattern: Python regex; matching tracks are removed.
        case_sensitive: If False (default), matching is case-insensitive.

    Returns:
        Filtered list of stream objects.
    """
    filtered = list(tracks)
    flags = re.NOFLAG if case_sensitive else re.IGNORECASE
    if include_pattern:
        include_re = re.compile(include_pattern, flags)
        filtered = [t for t in filtered if include_re.search(t.display_name())]
    if exclude_pattern:
        exclude_re = re.compile(exclude_pattern, flags)
        filtered = [t for t in filtered if not exclude_re.search(t.display_name())]
    return filtered


# ---------------------------------------------------------------------------
# Per-frame PTS index — the video artifact's material component
# (mkvextract first, ffprobe fallback — tmp-then-rename)
# ---------------------------------------------------------------------------

_FFPROBE_DISCARD_FLAG = "D"
"""ffprobe's packet-flag letter for a packet outside the movie's presentation —
never decoded, so never a frame of the per-frame PTS index."""

_FFPROBE_NOT_AVAILABLE = "N/A"
"""ffprobe's text for a fact the container does not declare."""


def _expected_index_path(work_dir: Path) -> Path:
    """The per-frame PTS index location — the single owning site."""
    return work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME


def _expected_chapters_path(work_dir: Path) -> Path:
    """The extracted chapter edition location (fixed-constant name)."""
    return work_dir / EXTRACTED_DIR / CHAPTERS_FILENAME


def _extract_timestamps(
    source:         Path,
    video_track_id: int,
    output:         Path,
) -> None:
    """Extract per-frame PTS values from source and write the index file.

    Tries ``mkvextract timecodes_v2`` first (the container's own millisecond
    timecodes, already sorted, plus a trailing end-of-stream entry at full
    precision — the entry the frame-count parser leaves out as the
    end-of-stream marker). Falls back to ``ffprobe`` for non-MKV containers or
    when mkvextract is unavailable: each frame's time is read as seconds and
    written as whole milliseconds, truncated so the value is never later than
    its frame, and counted from the file's start time — the timeline ffmpeg's
    input-side ``-ss`` seeks in, which opens every chunk window. A packet
    ffprobe flags as discarded lies outside the movie's presentation and is
    never decoded, so it takes no line. The fallback writes frame lines only.

    Both paths use the ``.tmp``-then-rename protocol for atomicity.

    Args:
        source:         Path to the source video file.
        video_track_id: The ffprobe stream index of the video track.
        output:         Destination path (the expected index location).

    Raises:
        subprocess.CalledProcessError: If both mkvextract and ffprobe fail.
        ValueError: If ffprobe's output is unreadable or holds no frame.
        OSError: If the output file cannot be written.
    """
    tmp = output.parent / f"{output.stem}{TEMP_SUFFIX}"
    output.parent.mkdir(parents=True, exist_ok=True)

    # --- Attempt 1: mkvextract timecodes_v2 ---
    mkvextract_cmd: list[str | os.PathLike] = [
        "mkvextract", source,
        # "0:<file>" is a track spec sub-string mkvextract parses itself —
        # plain form only, no extended-length prefix.
        "timecodes_v2", f"0:{tmp}",
    ]
    logger.debug("Extracting timestamps via mkvextract: %s", source.name)
    try:
        subprocess.run(mkvextract_cmd, capture_output=True, check=True)
        if tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(output)
            logger.debug("Timestamps written via mkvextract → %s", output.name)
            return
        tmp.unlink(missing_ok=True)
        raise subprocess.CalledProcessError(1, mkvextract_cmd)
    except (subprocess.CalledProcessError, OSError) as exc:
        logger.debug("mkvextract timecodes_v2 failed (%s), falling back to ffprobe", exc)
        tmp.unlink(missing_ok=True)

    # --- Attempt 2: ffprobe fallback ---
    # The section options come first: ffprobe applies -show_entries only to the
    # sections enabled before it.
    ffprobe_cmd: list[str | os.PathLike] = [
        "ffprobe", "-v", "error",
        "-select_streams", str(video_track_id),
        "-show_packets",
        "-show_format",
        "-show_entries", "packet=pts_time,flags:format=start_time",
        "-print_format", "json",
        source,
    ]
    logger.debug("Extracting timestamps via ffprobe: %s", source.name)
    try:
        result = subprocess.run(ffprobe_cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        logger.critical(
            "ffprobe failed extracting timestamps (exit %d): %s",
            exc.returncode, (exc.stderr or "").strip(),
        )
        raise

    # Exact text arithmetic: the cut to whole milliseconds never depends on
    # float rounding at the millisecond boundary.
    try:
        report     = json.loads(result.stdout)
        start_time = report.get("format", {}).get("start_time", _FFPROBE_NOT_AVAILABLE)
        start      = Decimal(0) if start_time == _FFPROBE_NOT_AVAILABLE else Decimal(start_time)
        pts_ms     = sorted(
            int((Decimal(packet["pts_time"]) - start) * 1000)
            for packet in report["packets"]
            if _FFPROBE_DISCARD_FLAG not in packet.get("flags", "")
        )
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        msg = f"ffprobe reported no usable frame times for {source.name}: {exc}"
        logger.critical(msg)
        raise ValueError(msg) from exc
    if not pts_ms:
        msg = f"ffprobe returned no video frames for timestamps from {source.name}"
        logger.critical(msg)
        raise ValueError(msg)

    with tmp.open("w", encoding="utf-8") as fh:
        fh.write("# timestamp format v2\n")
        for ms in pts_ms:
            fh.write(f"{ms}\n")
    tmp.replace(output)
    logger.debug("Timestamps written via ffprobe fallback: %d frames → %s", len(pts_ms), output.name)


# ---------------------------------------------------------------------------
# Result — typed artifact fields as the external contract
# ---------------------------------------------------------------------------

type _ExtractionRow = (
    Artifact[VideoStream] | Artifact[AudioStream] | Artifact[SubtitleStream]
    | Artifact[AttachmentStream] | Artifact[Chapters]
)
"""One ledger row of the extraction phase — a union of the concrete artifact
instantiations (rows are always built per-kind, with a concrete payload)."""


# Payload-driven row narrowing. A row's runtime kind lives on its payload,
# and only a monomorphic TypeIs signature can carry that correlation: an
# inline isinstance on the payload narrows nothing, and a generic
# ``TypeIs[Artifact[R]]`` is rejected under Artifact's invariance.
# Each predicate has 2-3 consumers (result assembly + the dispatch loop).

def _is_video_row(row: _ExtractionRow) -> TypeIs[Artifact[VideoStream]]:
    return isinstance(row.payload, VideoStream)

def _is_audio_row(row: _ExtractionRow) -> TypeIs[Artifact[AudioStream]]:
    return isinstance(row.payload, AudioStream)

def _is_subtitle_row(row: _ExtractionRow) -> TypeIs[Artifact[SubtitleStream]]:
    return isinstance(row.payload, SubtitleStream)

def _is_attachment_row(row: _ExtractionRow) -> TypeIs[Artifact[AttachmentStream]]:
    return isinstance(row.payload, AttachmentStream)

def _is_chapters_row(row: _ExtractionRow) -> TypeIs[Artifact[Chapters]]:
    return isinstance(row.payload, Chapters)


def _on_disk_file_names(extracted_dir: Path) -> set[str]:
    """Final (non-``.tmp``) file names under *extracted_dir*; empty when absent."""
    if not extracted_dir.exists():
        return set()
    return {
        f.name for f in extracted_dir.iterdir()
        if f.is_file() and not f.name.endswith(TEMP_SUFFIX)
    }


def _row_state(expected: Collection[str], on_disk: Collection[str]) -> ArtifactState:
    """Presence-based row completeness over the expected material file names.

    Every producer writes through ``.tmp``-then-rename, so a name's presence
    implies a complete write of that component. A row with several expected
    components is ``PARTIAL`` when only some are present.
    """
    expected_names = set(expected)
    if not expected_names:
        return ArtifactState.COMPLETE
    present = expected_names & set(on_disk)
    if present == expected_names:
        return ArtifactState.COMPLETE
    return ArtifactState.PARTIAL if present else ArtifactState.ABSENT


@dataclass
class ExtractionPhaseResult(PhaseResult):
    """``PhaseResult`` subclass carrying extraction's typed artifact contract.

    Attributes:
        video_stream:       The video artifact — the virtual stream whose
                            single expected material component is the
                            per-frame PTS index (``COMPLETE`` iff the index
                            is present); ``None`` when the source has no
                            video track.
        audio_streams:      Virtual audio stream rows (``COMPLETE`` by
                            construction).
        subtitle_streams:   File-backed subtitle stream rows.
        attachment_streams: File-backed attachment stream rows.
        chapters:           The chapter-edition row, when the source has one.
        work_dir:           Run parameter feeding the derived component-path
                            properties below.
    """

    video_stream:       Artifact[VideoStream] | None      = None
    audio_streams:      list[Artifact[AudioStream]]       = field(default_factory=list)
    subtitle_streams:   list[Artifact[SubtitleStream]]    = field(default_factory=list)
    attachment_streams: list[Artifact[AttachmentStream]]  = field(default_factory=list)
    chapters:           Artifact[Chapters] | None         = None
    work_dir:           Path | None                       = None

    @property
    def timestamps_path(self) -> Path | None:
        """The per-frame PTS index path — derived; ``None`` when absent."""
        if self.video_stream is None or self.video_stream.state != ArtifactState.COMPLETE:
            return None
        assert self.work_dir is not None, "work_dir set on every phase-built result"
        return _expected_index_path(self.work_dir)


# ---------------------------------------------------------------------------
# ExtractionPhase
# ---------------------------------------------------------------------------

class ExtractionPhase(Phase[ExtractionPhaseResult]):
    """Phase object for stream enumeration and container-artifact extraction.

    Owns the source's stream inventory: enumeration (or sidecar load),
    recovery, invalidation, extraction of timestamps/chapters/subtitles/
    attachments, and the disk-space estimate. The uniform run footprint is
    inherited from :class:`Phase`.

    Args:
        config: Full pipeline configuration.
        phases: Phase registry; used to resolve typed dependency references.
        video_required: When ``True`` (default), the video artifact row is
                        wanted in processing runs (audio-only closures
                        derive ``False`` and produce neither of its
                        components).
        materialize: When ``True``, the video and audio streams are wanted
                        as materialized files additionally (the `extract`
                        command) — the video row's container joins the
                        always-wanted PTS index as a second component, and
                        the rows' wanted becomes filter-driven like every
                        other kind.
        collector: Metrics collector for timing instrumentation.
    """

    name:        str       = "extraction"
    SIDECAR_NAME = "extraction.yaml"
    DEPENDS_ON:  ClassVar[tuple[type[Phase], ...]] = (JobPhase,)
    _METRIC_KEY: AppMetricKey = AppMetricKey.EXTRACTION

    def __init__(
        self,
        config:         AppConfig,
        phases:         PhaseRegistry,
        *,
        video_required: bool              = True,
        materialize:    bool              = False,
        collector:      AppMetricsCollector,
    ) -> None:
        super().__init__(config, phases, collector=collector)

        self._video_required: bool = video_required
        # Materialization mode (the `extract` command): the pass-through
        # video and audio streams are wanted as real files under extracted/
        # instead of being consumed virtually from the source.
        self._materialize: bool = materialize
        self._space_guard = SpaceGuard(config.min_free_space)

        # Recovery stash — the run's stream inventory and sidecar currency.
        self._source_file: ProbedFile | None       = None
        self._video:       VideoStream | None      = None
        self._audio:       list[AudioStream]       = []
        self._subtitles:   list[SubtitleStream]    = []
        self._attachments: list[AttachmentStream]  = []
        self._has_chapters: bool                   = False
        self._sidecar_dirty: bool                  = False

    # ------------------------------------------------------------------
    # Phase hooks
    # ------------------------------------------------------------------

    def _log_key_params(self) -> None:
        """Log the extraction phase key input params."""
        extraction_cfg = self._deps[JobPhase].config.extraction
        if extraction_cfg.include or extraction_cfg.exclude:
            logger.info("Filter:")
            if extraction_cfg.include:
                logger.info("  Include:  %s", extraction_cfg.include)
            if extraction_cfg.exclude:
                logger.info("  Exclude:  %s", extraction_cfg.exclude)

    def _invalidate(self) -> None:
        """Key-triggered effects over ``extraction.yaml`` and ``extracted/``.

        Disk effects only (Req 33/47): an identity-key mismatch against the
        live source is catastrophic — fatal without the ``--force``
        permission; with it, wipe ``extracted/`` and the sidecar. A MISSING
        sidecar is the unknown-currency condition (X-1): the artifacts'
        currency is unknown, so they are conservatively wiped (the wipe is
        vacuous when nothing exists — no existence probe) — automatic, no
        permission (everything here re-derives from the source).

        Raises:
            RecoveryError: On an identity mismatch without permission.
        """
        job_result    = self._deps[JobPhase]
        extracted_dir = job_result.work_dir / EXTRACTED_DIR
        sidecar_path  = job_result.work_dir / ExtractionPhase.SIDECAR_NAME

        sidecar = load_model(sidecar_path, ExtractionSidecar)
        if sidecar is not None and sidecar.source != job_result.file.payload.fingerprint:
            if not job_result.force:
                raise RecoveryError(
                    "Source content identity mismatch (extraction.yaml) — this "
                    "workdir's extracted artifacts belong to a different source.  "
                    "Re-run with --force to grant permission to wipe extracted/ "
                    "and re-extract from the new source."
                )
            logger.warning(
                "Source identity mismatch (--force granted — wiping extracted/ "
                "and re-extracting)"
            )
            self._wipe_extracted(extracted_dir, sidecar_path)
        elif sidecar is None:
            # Unknown currency (Req 47): no record of what produced the
            # files; everything here re-derives from the source itself, so
            # the conservative treatment is automatic.
            if extracted_dir.exists():
                logger.info(
                    "extraction.yaml missing — extracted/ currency unknown; "
                    "wiping and re-extracting"
                )
            shutil.rmtree(extracted_dir, ignore_errors=True)

    def _recover(self) -> Recovery:
        """Build the stream inventory and classify the extractable artifacts.

        Runs after :meth:`_invalidate` settled the sidecar on disk. Steps:

        1. Clean up leftover ``.tmp`` files.
        2. Resolve the inventory: load ``extraction.yaml`` when present (its
           identity was verified by the invalidation — no re-probe);
           otherwise enumerate via ffprobe and mark the sidecar dirty.
        3. Produce one artifact per subtitle/attachment (name owned by the
           stream class), plus chapters and timestamps artifacts. ``wanted``
           comes from the current include/exclude filter and ``video_required``;
           ``state`` from the single on-disk listing — the two are orthogonal,
           and a filter change never needs a STALE state.

        Returns:
            The :class:`Recovery` single source of truth; the artifact list
            contains every extractable component (including ``wanted=False``).

        Raises:
            RecoveryError: When the source cannot be analysed at all.
        """
        job_result    = self._deps[JobPhase]
        work_dir      = job_result.work_dir
        extracted_dir = work_dir / EXTRACTED_DIR
        sidecar_path  = work_dir / ExtractionPhase.SIDECAR_NAME

        # Step 1: clean up .tmp files.
        remove_stale_tmp_files(extracted_dir)

        # Step 2: resolve the stream inventory (sidecar first, no re-probe).
        self._source_file = job_result.file.payload
        sidecar = load_model(sidecar_path, ExtractionSidecar)
        self._load_or_enumerate(job_result.file.payload, sidecar)
        self._normalize_extracted_paths(work_dir)

        # The filter selects extractable streams only — the video row's wanted
        # is the pipeline mode, never the filter.
        selected = streams_filter_plain_regex(
            [
                *self._audio,
                *self._subtitles,
                *self._attachments,
            ],
            include_pattern = job_result.config.extraction.include,
            exclude_pattern = job_result.config.extraction.exclude,
        )

        # Single on-disk listing shared by every artifact's completeness check.
        on_disk_names = _on_disk_file_names(extracted_dir)

        rows: list[_ExtractionRow] = []
        claimed: dict[str, str] = {}
        """The listing's claim registry — the Req 5 collision guard."""

        if self._video is not None:
            # The video artifact's material components: the per-frame PTS
            # index always; the materialized container additionally in
            # extract runs. `wanted` governs BOTH components — filter-driven
            # in materialization runs, the pipeline mode (video-need)
            # otherwise. The stream's existence in the source is a
            # precondition of the row, not a state.
            expected_video_files: set[str] = {TIMESTAMPS_FILENAME}
            if self._materialize:
                container = self._video.info.extracted_path
                assert container is not None, "materialization sets the expected location"
                expected_video_files.add(container.name)
            for name in expected_video_files:
                claim_expected_name(claimed, name, self._video.display_name())
            rows.append(Artifact(
                payload = self._video,
                state   = _row_state(expected_video_files, on_disk_names),
                wanted  = (
                    self._video in streams_filter_plain_regex(
                        [self._video],
                        job_result.config.extraction.include,
                        job_result.config.extraction.exclude,
                    )
                    if self._materialize
                    else self._video_required
                ),
            ))
        for stream in self._audio:
            if self._materialize:
                assert stream.info.extracted_path is not None, "materialization sets the expected location"
                claim_expected_name(
                    claimed, stream.info.extracted_path.name, stream.display_name(),
                )
                audio_state: ArtifactState = _row_state(
                    {stream.info.extracted_path.name}, on_disk_names,
                )
            else:
                audio_state = ArtifactState.COMPLETE  # virtual — exists in the source
            rows.append(Artifact(
                payload = stream,
                state   = audio_state,
                wanted  = stream in selected,
            ))
        for stream in self._subtitles:
            assert stream.info.extracted_path is not None
            claim_expected_name(
                claimed, stream.info.extracted_path.name, stream.display_name(),
            )
            rows.append(Artifact(
                payload = stream,
                state   = _row_state({stream.info.extracted_path.name}, on_disk_names),
                wanted  = stream in selected,
            ))
        for stream in self._attachments:
            assert stream.info.extracted_path is not None
            claim_expected_name(
                claimed, stream.info.extracted_path.name, stream.display_name(),
            )
            rows.append(Artifact(
                payload = stream,
                state   = _row_state({stream.info.extracted_path.name}, on_disk_names),
                wanted  = stream in selected,
            ))

        if self._has_chapters:
            assert self._source_file is not None, "inventory resolution sets the File before rows are built"
            claim_expected_name(claimed, CHAPTERS_FILENAME, CHAPTERS_FILENAME)
            rows.append(Artifact(
                payload = Chapters(file=self._source_file),
                state   = _row_state({CHAPTERS_FILENAME}, on_disk_names),
                wanted  = bool(streams_filter_plain_regex(
                    [_ChaptersProxy()], job_result.config.extraction.include, job_result.config.extraction.exclude,
                )),
            ))

        _log_stream_table(rows)
        if self._materialize:
            self._log_materialization_plan(rows)
        return Recovery.from_artifacts(rows)

    def _log_materialization_plan(self, rows: list[_ExtractionRow]) -> None:
        """Log the planned destinations and the size bound (extract command).

        Per-stream sizes are not cheaply available (they need a packet-level
        scan); the source's own size bounds the materialization — video and
        audio dominate it, the container-artifact kinds are negligible. The
        plan prints on dry-runs (the whole cost picture before anything is
        written) and on execute runs alike.
        """
        file_size = self._source_file.fingerprint.size if self._source_file else 0
        logger.info("Materialization plan:")
        for row in rows:
            if not row.wanted:
                continue
            if _is_chapters_row(row):
                name, dest = "Chapters", CHAPTERS_FILENAME
            else:
                extracted = row.payload.info.extracted_path
                if extracted is None:
                    continue
                name, dest = row.payload.display_name(), extracted.name
                if _is_video_row(row):
                    dest = f"{dest} + {TIMESTAMPS_FILENAME}"
            logger.info("  %s -> %s", name, dest)
        logger.info(
            "Planned total: up to ~%s (bounded by the source size; exact per-stream sizes need a packet scan)",
            fmt_size_mb(file_size),
        )

    def _normalize_extracted_paths(self, work_dir: Path) -> None:
        """Set each file-backed stream's expected extracted location eagerly.

        The location is a pure function of the stream's identity (safe name +
        codec-derived extension for subtitles; safe name as-is for
        attachments) — set once here, never reconciled with artifact states.
        In materialization mode the pass-through video and audio streams get
        the same treatment: safe name + codec-derived elementary-stream
        extension, recorded on the info slice so the sidecar persists the
        materialization facts.

        Args:
            work_dir: The run's work directory (``extracted/`` lives below it).
        """
        extracted_dir = work_dir / EXTRACTED_DIR
        self._subtitles = [
            s.model_copy(update={"info": s.info.model_copy(update={
                "extracted_path": extracted_dir / f"{s.safe_name()}.{s.file_extension}",
            })})
            for s in self._subtitles
        ]
        self._attachments = [
            s.model_copy(update={"info": s.info.model_copy(update={
                "extracted_path": extracted_dir / s.safe_name(),
            })})
            for s in self._attachments
        ]
        if self._materialize:
            # Containers, not elementary streams: Matroska accepts any codec,
            # keeps the stream's timestamps, and needs no codec knowledge to
            # name the file — video lands as .mkv, audio as .mka.
            self._audio = [
                s.model_copy(update={"info": s.info.model_copy(update={
                    "extracted_path": extracted_dir / f"{s.safe_name()}.mka",
                })})
                for s in self._audio
            ]
            if self._video is not None:
                self._video = self._video.model_copy(update={"info": self._video.info.model_copy(update={
                    "extracted_path": extracted_dir / f"{self._video.safe_name()}.mkv",
                })})

    def _load_or_enumerate(
        self,
        source_file: File,
        sidecar:     ExtractionSidecar | None,
    ) -> None:
        """Resolve the run's stream inventory from the verified sidecar or ffprobe.

        The caller has already settled the sidecar's currency (identity key
        verified, or wiped): a non-``None`` sidecar is loaded as-is; ``None``
        means enumerate fresh via ffprobe (dirty — persisted by ``_execute``).

        Args:
            source_file: The job's live ``File`` (composes every stream).
            sidecar:     The verified sidecar, or ``None`` to enumerate.

        Raises:
            RecoveryError: When ffprobe enumeration fails.
        """
        if sidecar is not None:
            inv = sidecar.streams
            self._video = (
                VideoStream(file=source_file, info=inv.video)
                if inv.video is not None else None
            )
            self._audio       = [AudioStream(file=source_file, info=i) for i in inv.audio]
            self._subtitles   = [SubtitleStream(file=source_file, info=i) for i in inv.subtitles]
            self._attachments = [AttachmentStream(file=source_file, info=i) for i in inv.attachments]
            self._has_chapters = sidecar.chapters
            return

        try:
            data = _probe_streams_json(source_file.path)
            video, audio, subtitles, attachments, has_chapters = _enumerate_streams(data, source_file)
        except Exception as exc:
            raise RecoveryError(f"Failed to analyse source video: {exc}") from exc
        self._video, self._audio = video[0] if video else None, audio
        self._subtitles, self._attachments, self._has_chapters = subtitles, attachments, has_chapters
        self._sidecar_dirty = True

    def _wipe_extracted(self, extracted_dir: Path, sidecar_path: Path) -> None:
        """Delete ``extracted/`` and the sidecar (the catastrophic effect)."""
        shutil.rmtree(extracted_dir, ignore_errors=True)
        sidecar_path.unlink(missing_ok=True)

    def _persist_sidecar(self, sidecar_path: Path) -> None:
        """Write the inventory to ``extraction.yaml`` (the unique info slices)."""
        # The identity key — the live source fingerprint (carried by the
        # job's File; verified against the previous key during recovery).
        assert self._source_file is not None, "inventory resolution sets the File first"
        sidecar = ExtractionSidecar(
            source          = self._source_file.fingerprint,
            streams         = StreamsInventory(
                video       = self._video.info if self._video is not None else None,
                audio       = [s.info for s in self._audio],
                subtitles   = [s.info for s in self._subtitles],
                attachments = [s.info for s in self._attachments],
            ),
            chapters = self._has_chapters,
        )
        save_model(sidecar_path, sidecar)
        self._sidecar_dirty = False
        logger.debug("Wrote stream inventory: %s", sidecar_path.name)

    # ------------------------------------------------------------------
    # Result / finalize
    # ------------------------------------------------------------------

    def _make_result(
        self,
        outcome:   PhaseOutcome,
        artifacts: list[_ExtractionRow],
        message:   str,
    ) -> ExtractionPhaseResult:
        """Assemble an ``ExtractionPhaseResult`` by sorting rows into fields.

        Wanted rows are placed into the declared fields by payload type — the
        payload's ``extracted_path`` is already the expected location (a pure
        function of identity); completeness is read from the row's ``state``.

        Args:
            outcome:   The phase outcome.
            artifacts: The wanted artifact list.
            message:   Human-readable summary — on ``FAILED``, the error
                       description.

        Returns:
            The populated result.
        """
        return ExtractionPhaseResult(
            outcome            = outcome,
            message            = message,
            video_stream       = next((r for r in artifacts if _is_video_row(r)), None),
            audio_streams      = [r for r in artifacts if _is_audio_row(r)],
            subtitle_streams   = [r for r in artifacts if _is_subtitle_row(r)],
            attachment_streams = [r for r in artifacts if _is_attachment_row(r)],
            chapters           = next((r for r in artifacts if _is_chapters_row(r)), None),
            work_dir           = self._deps[JobPhase].work_dir,
        )

    def _execute(
        self,
        wanted:  list[_ExtractionRow],
        dry_run: bool,
    ) -> ExtractionPhaseResult:
        """Extract the ``ABSENT`` rows among the given wanted rows.

        Pure executor: ``_recover()`` already enumerated the inventory and
        decided what is wanted. Persists ``extraction.yaml`` first (the
        freshly enumerated inventory), runs the disk-space estimate on the
        real video stream data, then produces each ``ABSENT`` row's component
        by payload type — the video row's extractor path IS the per-frame PTS
        index path. ``dry_run`` is never ``True`` here (extraction is not a readonly-execute phase; the
        template previews instead).

        Args:
            wanted:  Wanted artifacts from ``_recover()`` (``wanted=True``).
            dry_run: Unused for this phase (template guarantees ``False``).

        Returns:
            ``ExtractionPhaseResult`` built directly from the updated rows.
        """
        artifacts = wanted
        job_result = self._deps[JobPhase]
        work_dir      = job_result.work_dir
        extracted_dir = work_dir / EXTRACTED_DIR
        extracted_dir.mkdir(parents=True, exist_ok=True)

        if self._sidecar_dirty or self._materialize:
            self._persist_sidecar(work_dir / ExtractionPhase.SIDECAR_NAME)

        source = job_result.file.payload.path
        if not source.exists():
            err = f"Source video not found: {source}"
            logger.critical(err)
            return self._make_result(PhaseOutcome.FAILED, artifacts, err)

        errors: list[str] = []

        try:
            # Attachments extract as one mkvextract batch (their own numbering
            # space, one call for every pair) before the per-row loop.
            attachment_rows = [
                a for a in artifacts
                if a.state == ArtifactState.ABSENT and _is_attachment_row(a)
            ]
            if attachment_rows:
                self._extract_attachments(attachment_rows, source, errors)

            # Materialized audio tracks remux to containers before the per-row
            # loop (the video row's components are handled per-row — it can be
            # PARTIAL, carrying some components already).
            track_rows: list[Artifact[AudioStream]] = []
            if self._materialize:
                track_rows = [
                    a for a in artifacts
                    if a.state != ArtifactState.COMPLETE and _is_audio_row(a)
                ]
                for artifact in track_rows:
                    self._materialize_track(artifact, source, errors)

            for artifact in artifacts:
                if artifact.state == ArtifactState.COMPLETE:
                    continue
                if _is_video_row(artifact):
                    self._produce_video_components(artifact, work_dir, source, errors)
                elif _is_subtitle_row(artifact):
                    self._extract_subtitle(artifact, source, errors)
                elif _is_chapters_row(artifact):
                    self._extract_chapters(artifact, work_dir, source, errors)
                elif _is_audio_row(artifact):
                    pass  # virtual in processing runs; materialized as one batch above
                elif _is_attachment_row(artifact):
                    pass  # extracted as one batch before this loop
                else:
                    assert_never(artifact)
        except InsufficientSpaceError as exc:
            # The loud stop: one line and a FAILED phase; artifacts already
            # complete stay valid for the recovery on a re-run.
            logger.error("%s %s", FAILURE_SYMBOL_MINOR, exc.message)
            return self._make_result(PhaseOutcome.FAILED, artifacts, exc.message)

        if errors:
            failed_count = sum(1 for a in artifacts if a.state != ArtifactState.COMPLETE)
            err_summary  = f"{len(errors)} extraction error(s): {'; '.join(errors)}"
            logger.error(err_summary)
            outcome = PhaseOutcome.FAILED if failed_count > 0 else PhaseOutcome.COMPLETED
            return self._make_result(outcome, artifacts, err_summary)

        complete_count = sum(1 for a in artifacts if a.state == ArtifactState.COMPLETE)

        return self._make_result(
            PhaseOutcome.COMPLETED, artifacts,
            f"extracted {complete_count} artifact(s)",
        )

    # ------------------------------------------------------------------
    # Per-artifact extractors — pure "how to extract" helpers
    # ------------------------------------------------------------------

    def _extract_index(
        self,
        artifact:  Artifact[VideoStream],
        work_dir:  Path,
        errors:    list[str],
    ) -> None:
        """Produce the video row's PTS-index component: the per-frame timestamps.

        Flips the row to ``COMPLETE`` on success (the writer follows the
        ``.tmp``-then-rename protocol, so presence implies a complete
        write); in materialization runs the caller re-derives the state over
        both of the row's components afterwards.
        """
        video = artifact.payload
        try:
            _extract_timestamps(
                video.file.path, video.info.track_id,
                _expected_index_path(work_dir),
            )
            artifact.state = ArtifactState.COMPLETE
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            err = f"Failed to extract timestamps: {exc}"
            logger.critical(err)
            errors.append(err)

    def _extract_subtitle(
        self,
        artifact:  Artifact[SubtitleStream],
        source:    Path,
        errors:    list[str],
    ) -> None:
        """Copy one subtitle stream to its expected location via the runner."""
        stream = artifact.payload
        target = stream.info.extracted_path
        assert target is not None, "expected location set by _normalize_extracted_paths"
        fmt = _SUBTITLE_FFMPEG_FORMAT.get(stream.file_extension)
        request = FFmpegRequest(
            inputs       = [stream.as_input()],
            output_args  = ("-c", FFMPEG_CODEC_COPY),
            output       = target,
            output_format = fmt,
        )
        logger.debug("Extracting subtitle track %d: %s", stream.info.track_id, target.name)
        res = run_ffmpeg(request)
        if res.success and target.exists():
            artifact.state = ArtifactState.COMPLETE
        else:
            err = f"ffmpeg failed extracting subtitle track {stream.info.track_id}"
            logger.error(err)
            errors.append(err)

    def _extract_attachments(
        self,
        artifacts: list[Artifact[AttachmentStream]],
        source:    Path,
        errors:    list[str],
    ) -> None:
        """Dump every absent attachment — one mkvextract call, ffmpeg fallback.

        mkvextract is the primary: one call dumps every pair
        ``attachment_id:<tmp>`` (the mkv numbering space — see
        :meth:`AttachmentStreamInfo.from_ffprobe_attachment`). Exit 0 means every pair
        was written, so each ``.tmp`` sibling is renamed straight to its
        final name — a pair that never materialized surfaces as ``OSError``
        at the rename. On any failure the tmps are wiped (mkvextract writes
        the pairs it can before failing) and every row goes to the per-kind
        ffmpeg fallback.
        """
        rows: list[tuple[Artifact[AttachmentStream], Path, Path]] = []
        for artifact in artifacts:
            final = artifact.payload.info.extracted_path
            assert final is not None, "expected location set by _normalize_extracted_paths"
            rows.append((artifact, final, final.parent / f"{final.stem}{TEMP_SUFFIX}"))

        mkvextract_cmd: list[str | os.PathLike] = [
            "mkvextract", source, "attachments",
            # "N:<file>" is a track spec sub-string mkvextract parses itself —
            # plain form only, no extended-length prefix.
            *(f"{a.payload.info.attachment_id}:{tmp}" for a, _, tmp in rows),
        ]
        logger.debug("Extracting %d attachment(s) via mkvextract", len(rows))
        try:
            subprocess.run(mkvextract_cmd, capture_output=True, check=True)
            for _, final, tmp in rows:
                tmp.replace(final)
            for artifact, _, _ in rows:
                artifact.state = ArtifactState.COMPLETE
            return
        except (subprocess.CalledProcessError, OSError) as exc:
            logger.debug("mkvextract attachments failed (%s), falling back to ffmpeg", exc)
            for _, _, tmp in rows:
                tmp.unlink(missing_ok=True)

        for artifact, _, _ in rows:
            self._dump_attachment_ffmpeg(artifact, source, errors)

    def _produce_video_components(
        self,
        artifact:  Artifact[VideoStream],
        work_dir:  Path,
        source:    Path,
        errors:    list[str],
    ) -> None:
        """Produce the video row's missing material components.

        The per-frame PTS index whenever absent — in every mode; the
        materialized container additionally in extract runs. The row's state
        is re-derived from disk truth afterwards: the per-component producers
        flip states for their own success, and only the full expected set on
        disk makes the row COMPLETE (a succeeded component plus a failed one
        leaves it PARTIAL, honestly).
        """
        if not _expected_index_path(work_dir).exists():
            self._extract_index(artifact, work_dir, errors)
        container = artifact.payload.info.extracted_path if self._materialize else None
        if container is not None and not container.exists():
            self._materialize_track(artifact, source, errors)
        expected: set[str] = {TIMESTAMPS_FILENAME}
        if container is not None:
            expected.add(container.name)
        artifact.state = _row_state(expected, _on_disk_file_names(work_dir / EXTRACTED_DIR))

    def _materialize_track(
        self,
        artifact: Artifact[VideoStream] | Artifact[AudioStream],
        source:   Path,
        errors:   list[str],
    ) -> None:
        """Remux one pass-through track into a Matroska container.

        Video lands as ``.mkv``, audio as ``.mka`` — containers accept any
        codec (no codec knowledge needed to name or write the file) and keep
        the stream's container timestamps, unlike elementary streams. A plain
        stream copy through the runner (``-map`` selector via ``as_input()``,
        `.tmp`-then-rename promotion). mkvextract cannot produce containers,
        so there is no mkv-first variant for this path — ffmpeg is the single
        mechanism.
        """
        stream = artifact.payload
        final  = stream.info.extracted_path
        assert final is not None, "materialization sets the expected location"
        request = FFmpegRequest(
            inputs      = [stream.as_input()],
            output_args = ("-c", FFMPEG_CODEC_COPY),
            output      = final,
        )
        logger.debug("Materializing track %d: %s", stream.info.track_id, final.name)
        # The free-space floor gates the remux. The materialized video
        # container is bounded by the whole source size (a stream copy of
        # one stream can only be smaller); an audio track's container is
        # bounded by that track alone — small and unknowable without new
        # probing, so it takes the plain floor check.
        need = source.stat().st_size if isinstance(stream, VideoStream) else 0
        with self._space_guard.ensure(final.parent, need=need):
            res = run_ffmpeg(request)
        if res.success and final.exists():
            artifact.state = ArtifactState.COMPLETE
        else:
            err = f"ffmpeg failed materializing track {stream.info.track_id} ({final.name})"
            logger.error(err)
            errors.append(err)

    def _dump_attachment_ffmpeg(
        self,
        artifact: Artifact[AttachmentStream],
        source:   Path,
        errors:   list[str],
    ) -> None:
        """Dump one attachment through ffmpeg — the ffprobe kind picks the path.

        Attached pictures are ``video``-codec streams that never materialize
        via ``-dump_attachment`` on this ffmpeg line ("No extradata to
        dump", exit 0, no file) — a ``-c copy -f data`` stream copy is
        byte-faithful instead. True ``attachment``-codec streams (fonts) are
        the exact inverse: the dump option works while stream copy produces
        an empty file (again exit 0). Every failure mode exits 0, so each
        path verifies its own artifact through the file-trust rule.
        """
        stream = artifact.payload
        final  = stream.info.extracted_path
        assert final is not None, "expected location set by _normalize_extracted_paths"

        if stream.info.codec_type == "video":
            request = FFmpegRequest(
                inputs        = [stream.as_input()],
                output_args   = ("-c", FFMPEG_CODEC_COPY),
                output        = final,
                output_format = FFMPEG_MUXER_DATA,
            )
            logger.debug("Stream-copying attachment track %d: %s", stream.info.track_id, final.name)
            res = run_ffmpeg(request)
            if res.success:  # the runner verified the .tmp write and renamed
                artifact.state = ArtifactState.COMPLETE
            else:
                err = f"ffmpeg failed stream-copying attachment track {stream.info.track_id}"
                logger.error(err)
                errors.append(err)
            return

        # True attachment: -dump_attachment is an INPUT-side per-stream
        # option — it must precede -i. The dump writes directly (not a muxer
        # output), so the phase verifies the .tmp sibling and renames only
        # on verified success.
        tmp = final.parent / f"{final.stem}{TEMP_SUFFIX}"
        request = FFmpegRequest(
            inputs = [FFmpegInput(
                path           = source,
                pre_input_args = (f"-dump_attachment:{stream.info.track_id}", tmp),
            )],
            output_args = (),
        )
        logger.debug("Dumping attachment track %d: %s", stream.info.track_id, final.name)
        res = run_ffmpeg(request)
        if res.success and tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(final)
            artifact.state = ArtifactState.COMPLETE
        else:
            tmp.unlink(missing_ok=True)
            err = f"ffmpeg failed dumping attachment track {stream.info.track_id}"
            logger.error(err)
            errors.append(err)

    def _extract_chapters(
        self,
        artifact:  Artifact[Chapters],
        work_dir:  Path,
        source:    Path,
        errors:    list[str],
    ) -> None:
        """Extract chapters (mkvextract first, ffprobe-xml fallback).

        Both paths already follow the ``.tmp``-then-rename protocol.
        """
        output_file = _expected_chapters_path(work_dir)
        tmp = output_file.parent / f"{output_file.stem}{TEMP_SUFFIX}"
        logger.debug("Extracting chapters: %s", output_file.name)

        mkvextract_cmd: list[str | os.PathLike] = [
            "mkvextract", source, "chapters", tmp,
        ]
        try:
            subprocess.run(mkvextract_cmd, capture_output=True, check=True)
            if tmp.exists() and tmp.stat().st_size > 0:
                tmp.replace(output_file)
                artifact.state = ArtifactState.COMPLETE
                logger.debug("Chapters extracted via mkvextract")
                return
            raise subprocess.CalledProcessError(1, mkvextract_cmd)
        except (subprocess.CalledProcessError, OSError) as exc:
            logger.debug(
                "mkvextract chapters failed (%s), falling back to ffprobe", exc,
            )
            output_file.unlink(missing_ok=True)
            tmp.unlink(missing_ok=True)

            ffprobe_cmd: list[str | os.PathLike] = [
                "ffprobe", "-v", "error",
                "-show_chapters",
                "-print_format", "xml",
                source,
            ]
            try:
                ffprobe_result = subprocess.run(
                    ffprobe_cmd, capture_output=True, text=True, check=True,
                )
            except subprocess.CalledProcessError as ffprobe_exc:
                err = f"ffprobe failed extracting chapters (exit {ffprobe_exc.returncode}): {(ffprobe_exc.stderr or '').strip()}"
                logger.error(err)
                errors.append(err)
                return
            comment = "<!-- Extracted by ffprobe -show_chapters -print_format xml (mkvextract not available or not applicable) -->\n"
            tmp.write_text(comment + ffprobe_result.stdout, encoding="utf-8")
            tmp.replace(output_file)
            artifact.state = ArtifactState.COMPLETE
            logger.debug("Chapters extracted via ffprobe fallback")

    def finalize(self, ctx: FinalizeContext) -> None:
        """Perform end-of-run housekeeping for the extraction phase.

        No-op: ``extracted/`` content (timestamps, chapters, subtitles,
        attachments) survives deep cleanup — the atomic write protocol
        guarantees reproducibility, and the artifacts are cheap to keep.

        Args:
            ctx: Pre-resolved end-of-run decisions from the runner.
        """
        return


    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

class _ChaptersProxy:
    """Filter stand-in exposing the chapters artifact's display name."""

    def display_name(self) -> str:
        return CHAPTERS_FILENAME


def _log_stream_table(
    rows: list[_ExtractionRow],
) -> None:
    """Log a 3-column table over the ledger: wanted, present, row name.

    Columns (orthogonal — neither influences the other):
    - Want:    ``✔`` if ``row.wanted`` else ``✘`` (selection only).
    - Present: ``✔`` if ``row.state`` is ``COMPLETE`` else ``✘``
               (completeness only; ``ABSENT`` and ``PARTIAL`` both show ``✘``).
    - Name:    The payload's ``display_name()`` — no per-artifact-type
               dispatch; the chapters row shows its fixed-constant
               file name (nothing generated to pair).

    Stream-table asymmetry is honest: the video row's "Present" means
    "index extracted" (real work); audio rows are pure virtual.

    Args:
        rows: Internal ledger produced by ``_recover()`` (includes both
              wanted and unwanted entries).
    """
    logger.info("Streams:")
    logger.info("Want  Present      Name")
    if not rows:
        logger.warning("NO extractable artifacts found.")
        return

    for row in rows:
        w_sym = SUCCESS_SYMBOL_MINOR if row.wanted else FAILURE_SYMBOL_MINOR
        p_sym = (
            SUCCESS_SYMBOL_MINOR
            if row.state == ArtifactState.COMPLETE
            else FAILURE_SYMBOL_MINOR
        )
        payload = row.payload
        name = (
            CHAPTERS_FILENAME
            if isinstance(payload, Chapters)
            else payload.display_name()
        )
        logger.info("   %s  %s  \"%s\"", w_sym, p_sym, name)
