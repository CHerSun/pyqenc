"""
Encoding phase for the quality-based encoding pipeline.

This module handles chunk encoding with iterative quality adjustment to meet
quality targets, including parallel execution and artifact-based resumption.
"""
# CHerSun 2026

import asyncio
import logging
import os
import shutil
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from dataclasses import replace as _dc_replace
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from pydantic import ConfigDict, Field

from pyqenc.app_config import AppConfig
from pyqenc.app_metrics import AppMetricKey, AppMetricsCollector, ConvergenceUpdate
from pyqenc.base_model import Model
from pyqenc.constants import (
    APP_METRIC_KEY_MEASURE,
    APPROXIMATE_INDICATOR_SYMBOL,
    ATTEMPT_RESERVE_BYTES,
    BRACKET_LEFT,
    BRACKET_RIGHT,
    ENCODED_OUTPUT_DIR,
    ENCODING_WORKSPACE_DIR,
    FAILURE_SYMBOL_MAJOR,
    FAILURE_SYMBOL_MINOR,
    NEUTRAL_INDICATOR_SYMBOL,
    SUCCESS_SYMBOL_MINOR,
    TEMP_SUFFIX,
    THRESHOLD_ATTEMPTS_WARNING,
)
from pyqenc.models import (
    ArtifactState,
    AttemptMetadata,
    CleanupLevel,
    CropParams,
    EncodingPlan,
    Fingerprint,
    FingerprintYaml,
    FundingPolicy,
    PhaseOutcome,
    QualityTarget,
    ResolvedScale,
    Strategy,
    comparison_scale,
    join_filter_chain,
)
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
from pyqenc.phases.chunking import ChunkingPhase
from pyqenc.phases.job import JobPhase
from pyqenc.phases.optimization import OptimizationPhase, OptimizationPhaseResult
from pyqenc.phases.probe import ProbePhase
from pyqenc.quality import QualitySearch, QualityVerdict, effective_sampling
from pyqenc.quality_metrics import (
    MeasuredMetrics,
    MeasuredMetricsYaml,
    MetricStatKey,
    MetricStatKeyYaml,
    TargetedMetrics,
    TargetedMetricsYaml,
)
from pyqenc.stream_model import (
    DecimalYaml,
    EncodedChunk,
    ExtendedVideoStream,
    VideoStream,
    VideoStreamChunk,
    VideoStreamInfo,
)
from pyqenc.stream_model import (
    File as StreamFile,
)
from pyqenc.summary_tables import ANCHOR_GLYPH, CONVENTION_SEPARATOR
from pyqenc.utils.alive import AdvanceState, ProgressBar
from pyqenc.utils.concurrency import run_bounded
from pyqenc.utils.disk_space import InsufficientSpaceError, SpaceGuard
from pyqenc.utils.ffmpeg_runner import FFmpegRequest, FFmpegRunResult, run_ffmpeg
from pyqenc.utils.fs import remove_stale_tmp_files, safe_stat_size
from pyqenc.utils.log_format import (
    fmt_chunk,
    fmt_chunk_attempt_result,
    fmt_chunk_attempt_start,
    fmt_chunk_final,
    fmt_chunk_start,
    fmt_key_value_table,
    fmt_metric_summary,
)
from pyqenc.utils.yaml_utils import load_model, save_model
lazy from pyqenc.utils.visualization import QualityMeasurer

# ---------------------------------------------------------------------------
# Per-attempt / winner sidecars (re-homed, Req 21)
# ---------------------------------------------------------------------------

class AttemptSidecar(Model):
    """Per-attempt sidecar (``<chunk>.q<quality>.yaml`` — the attempt stem swap).

    The INTERNAL intermediate record — the main investment: an encoding
    attempt in the workspace, storing ALL measured metric values (not
    filtered to current targets). Facts of the attempt only: pass/fail
    against quality targets is a comparison with foreign state (which
    targets, which sampling) and is always re-evaluated from ``metrics``
    where it is decided — never stored here (the WINNING attempt's
    conclusion is recorded on :class:`WinnerSidecar`). This is the
    re-judging substrate: cache-hits re-judge under new targets without
    re-encoding.

    ``sampling`` records the effective frame subsampling factor the metrics
    were measured at — LOAD-BEARING: attempts survive a sampling change
    (winners are wholesale-wiped by the optimization band key) and are
    lazily re-measured at pick-up when this differs from the chunk's
    current expected value (``effective_sampling`` of the chunk's frame
    count and the run-level config factor). REQUIRED — every write path
    carries it; a sidecar missing it fails validation → absent → re-measure.

    ``frame_count`` is a fact of the attempt file, from whoever last
    decoded it whole: the encode run that produced it, or the measure run
    on a re-measured attempt (the metric run reads the attempt whole, so
    its progress count IS the file's count — found live 2026-10-09, when
    re-measured sidecars carried 0 and darkened the frame-preservation
    chain).  ``0`` is the sentinel for "could not be determined" (no valid
    video has zero frames) and marks the sidecar incomplete at pick-up
    (Req 9a) — the next re-measure heals it.

    The ``metrics`` field is the full measured set (the role instance in
    memory; ``vmaf-min`` / ``ssim-median`` display-name keys on disk).

    The attempt's output resolution is deliberately NOT a field: it is
    derivable (source dimensions − crop, by construction of the crop
    filter) and was never read — the legacy per-attempt ffprobe and the
    sidecar fact were relics of resolution-in-filename days (removed
    2026-10-09; the human-facing derivation lives on ``probe.yaml``).

    ``quality`` is likewise deliberately NOT a field (dropped 2026-10-09):
    the quality is the attempt's ADDRESS — the file name is the cache
    key, the search's proposed q rides the pick-up metadata, and no
    consumer ever read the persisted value back.

    ``probe`` records which probe facts (frame count / crop / resolved
    scale) produced the attempt — the substrate for a future
    preserve-where-meaningful invalidation revision (TODO §159); today
    the optimization ladder wipes the shared namespace wholesale on a
    probe-facts change, so the recorded value never differs at read
    time. REQUIRED: a sidecar missing it is a pre-scale-format attempt
    and re-encodes.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    sampling:    int                # effective subsampling factor the metrics were measured at
    frame_count: int                # frames of the attempt file (0 = unknown)
    probe:       FingerprintYaml    # probe-facts key the attempt was produced under
    metrics:     MeasuredMetricsYaml = Field(default_factory=MeasuredMetrics)


class WinnerSidecar(Model):
    """Winner result sidecar (``<chunk_id>.yaml`` — the winner stem swap).

    The EXTERNAL artifact record: written when the quality search for a
    ``(chunk_id, strategy)`` pair concludes and the winning attempt is
    promoted to the static winner name.  Its presence means the pair is
    ``COMPLETE``.  ``chunk_id`` and ``strategy`` are derived from the file
    name and directory — not stored here; the winning attempt's identity
    is fully derivable from the pair, so no back-pointer to the attempt
    is persisted (Req 25).

    Quality-target tracking is owned exclusively by ``OptimizationPhase`` via
    ``optimization.yaml``.  ``OptimizationPhase`` deletes stale result sidecars
    before ``EncodingPhase`` runs, so ``EncodingPhase._recover()`` simply sees
    ``PARTIAL`` pairs naturally when targets change.

    ``metrics`` carries the TARGETED subset only, mode-aware: search runs
    persist the judging targets' identities; fixed runs persist the fixed
    comparison pairs (``p10``/``median`` of every measured metric — the
    anchor targets derive FROM these, so without them the fixed chain runs
    dataless). Full measured sets live on attempt sidecars (the re-judging
    substrate) and on merged-output sidecars; phase-sidecar summaries carry
    targeted metrics as well.

    ``frame_count`` is the winning attempt's frame count carried over from
    its attempt sidecar at finalize — the durable per-pair record the
    end-of-run scan sums into the frame-preservation invariant.  ``0`` is
    the "could not be determined" sentinel (the winner was accepted from a
    re-measured attempt with no count on record).

    ``sampling`` is deliberately NOT a field (challenged out 2026-10-10):
    the optimization band key already holds sampling run-level and wipes
    ALL winners wholesale on a change — a readable winner was necessarily
    produced under the current sampling, and any reader can consult the
    co-existing ``optimization.yaml`` (a winner never outlives a matching
    one — §99). Attempts DO carry it: they survive the wipe and re-measure
    lazily.

    ``quality`` is a fact of this winner; recovery-time classification and
    composition never read it — only processing-path consumers (the re-merge
    quality graph, the winner scan, the fixed anchor targets) may. The
    winner's output resolution is deliberately NOT a field: derivable
    (source − crop) and never read (removed 2026-10-09).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    quality:         DecimalYaml   # exact string round-trip (no float drift)
    frame_count:     int           # frames of the winning attempt (0 = unknown)
    metrics:         TargetedMetricsYaml = Field(default_factory=TargetedMetrics)


logger = logging.getLogger(__name__)

_ATTEMPT_MARKS: dict[QualityVerdict, str] = {
    QualityVerdict.PASS:   NEUTRAL_INDICATOR_SYMBOL,
    QualityVerdict.FUNDED: APPROXIMATE_INDICATOR_SYMBOL,
    QualityVerdict.MISS:   FAILURE_SYMBOL_MINOR,
}
"""The mark of the worst target on an attempt line: the attempt's own verdict
carries it — the least surplus on a pass, the funded miss, the worst deficit
on a miss."""


# ---------------------------------------------------------------------------
# encoding.yaml — the replay aggregate (no keys; Req 24/61)
# ---------------------------------------------------------------------------

class LimiterSummaryRow(Model):
    """One winning-limiter row of the encoding summary table (persisted form).

    Purely presentational data for ``encoding.yaml`` — rebuilt from the
    winner sidecars on every concluded encoding pass, shown verbatim on
    fully-reused runs.

    Attributes:
        limiter:          The worst target's identity of the row's chunks (the
                          typed pair in memory, its display name on disk).
        passed:           Chunks strictly passing.
        missed:           Chunks missing.
        funded:           Winners passing via soft-target funding.
        med_deficit:      Median deficit among the misses.
        med_surplus:      Median surplus among the passes (worst-target surplus).
        med_fund_deficit: Median shortfall among the funded (worst-target deficit).
        med_quality:      Median winning quality of the row's chunks.
    """

    limiter:          MetricStatKeyYaml
    passed:           int
    missed:           int
    funded:           int          = 0
    med_deficit:      float | None = None
    med_surplus:      float | None = None
    med_fund_deficit: float | None = None
    med_quality:      DecimalYaml


class LimiterSummary(Model):
    """One strategy group of the encoding summary table (persisted form)."""

    strategy: str
    chunks:   int
    rows:     list[LimiterSummaryRow]


class EncodingSidecar(Model):
    """``encoding.yaml`` — the replay aggregate (aggregates only, no keys).

    ``summary`` is the winning-limiter table (presentational — target-gated;
    empty = not rendered: the run carried no judging targets, e.g. an
    uncompared fixed run); ``frames`` is the per-strategy Σ winner frame
    totals backing the frame-preservation re-assertion on fully-reused
    runs — only positive totals are held, empty (``{}``) marks
    unknown/skip semantics. Both keys always persist on the single
    post-success write; a file missing either fails validation and costs
    replay aggregates only (Req 24: no invalidation power).

    Freshness is guaranteed by the pending gate — any invalidated pair
    routes the run through the processing path, which rebuilds and
    re-saves the aggregate.
    """

    frames:  dict[str, int]         # per-strategy Σ winner frame totals
    summary: list[LimiterSummary]   # winning-limiter rows ([] = no table)


def _encoded_dir(work_dir: Path, strategy: Strategy) -> Path:
    """Finalized winners directory for *strategy*.

    Hard-linked winning attempts, result sidecars, and quality graphs live
    here; the presence of a result sidecar marks a pair as ``COMPLETE``.
    """
    return work_dir / ENCODED_OUTPUT_DIR / strategy.safe_name()


def _attempts_dir(work_dir: Path, strategy: Strategy) -> Path:
    """The quality-search workspace directory for *strategy*.

    Attempt files (intermediate — the investment) are written here during
    the search; on convergence the winning attempt is hard-linked into
    :func:`_encoded_dir`. The twin composition of the two owned directories,
    module-level like its sibling (the workspace has no module consumers
    today but the pair reads symmetrically).
    """
    return work_dir / ENCODING_WORKSPACE_DIR / strategy.safe_name()


def read_winner_sidecar(work_dir: Path, winner: EncodedChunk) -> WinnerSidecar | None:
    """Read a winner's result sidecar by its static name (processing paths).

    The single sanctioned composition site for consumers that need a
    winner's facts (quality, targeted metrics, frame count) — recovery
    never calls this (Req 3); processing paths
    (the winner scan, the merge quality graph, the fixed anchor targets) do.
    Typed like every sidecar: an unparseable/invalid file loads as ``None``.

    Args:
        work_dir: The run's work dir (locates ``encoded/<strategy>/``).
        winner:   The winner payload whose sidecar to read.

    Returns:
        The parsed :class:`WinnerSidecar`, or ``None`` when absent
        or unparseable.
    """
    return load_model(
        _encoded_dir(work_dir, winner.strategy)
        / EncodedChunk.format_winner_sidecar_name(winner.chunk.safe_name()),
        WinnerSidecar,
    )


def _write_attempt_sidecar(
    attempt_path:     Path,
    metrics:          MeasuredMetrics,
    sampling: int,
    frame_count:      int,
    probe_fingerprint: Fingerprint,
) -> None:
    """Atomically write a per-attempt sidecar alongside an encoded attempt.

    Uses ``write_yaml_atomic`` so a crash during writing never leaves a partial
    sidecar.  Stores ALL measured metric values (not filtered to current targets)
    so the quality history is reusable when quality targets change — facts of the
    attempt only; pass/fail is re-evaluated from ``metrics`` where decided.
    No ``quality`` fact: the quality is the attempt's ADDRESS (the file name is
    the cache key), and no consumer ever read it back (dropped 2026-10-09).

    Args:
        attempt_path:     The encoded attempt ``.mkv`` file.
        metrics:          ALL measured quality metrics (not filtered to targets).
        sampling: Frame subsampling factor used when metrics were measured.
        frame_count:      Frames of the attempt file — a fact of the file from
                          whoever last decoded it whole (encode or measure run);
                          ``0`` = could not be determined.
        probe_fingerprint: The probe-facts key the attempt was produced under.
    """
    sidecar = attempt_path.with_suffix(".yaml")
    save_model(sidecar, AttemptSidecar(
        metrics     = metrics,
        sampling    = sampling,
        frame_count = frame_count,
        probe       = probe_fingerprint,
    ))


def _hardlink_or_copy(src: Path, dst: Path) -> None:
    """Hard-link *src* to *dst*, falling back to copy if cross-device.

    Creates parent directories as needed.

    Args:
        src: Source file path (the winning attempt ``.mkv``).
        dst: Destination path in ``encoded/<strategy>/``.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
        logger.debug("Hard-linked %s → %s", src.name, dst)
    except OSError:
        # Cross-device link or other OS restriction — fall back to copy
        shutil.copy2(src, dst)
        logger.debug("Copied (cross-device fallback) %s → %s", src.name, dst)


def _write_winner_sidecar(
    output_dir:      Path,
    chunk_id:        str,
    quality:         Decimal,
    metrics:         TargetedMetrics,
    frame_count:     int,
) -> None:
    """Atomically write the winner result sidecar when the search converges.

    Written as ``<chunk_id>.yaml`` (the winner stem swap) in the strategy
    output directory.  Its presence marks the ``(chunk_id, strategy)`` pair
    as ``COMPLETE``.  ``metrics`` must be the TARGETED subset (the caller
    narrows through the plan's mode-aware front; full sets live on attempt
    sidecars); no ``sampling`` fact — the optimization band key guarantees
    winner/sampling consistency run-level (see the model docstring). Facts
    only: the verdict is re-derived live from ``metrics`` by whoever needs
    it — never stored here.

    Args:
        output_dir:      Strategy output directory.
        chunk_id:        Chunk identifier.
        quality:         Winning quality value.
        metrics:         The targeted metric subset for the winning attempt.
        frame_count:     Frames of the winning attempt (``0`` = could not be
                         determined).
    """
    sidecar_path = output_dir / EncodedChunk.format_winner_sidecar_name(chunk_id)
    save_model(sidecar_path, WinnerSidecar(
        quality         = quality,
        metrics     = metrics,
        frame_count = frame_count,
    ))
    logger.debug(
        "Wrote winner result sidecar: %s (quality=%s)",
        sidecar_path.name, quality,
    )


# ---------------------------------------------------------------------------
# Recovery — winner presence classification (the winners layer only)
# ---------------------------------------------------------------------------

@dataclass
class _PairRecovery:
    """Recovery state for one ``(chunk, strategy)`` pair: is its winner there?

    The pair identity lives in the owning map's key
    (``pairs[(chunk, strategy)]``) — never repeated as fields.
    """

    state:        ArtifactState
    winning_file: Path | None = None


@dataclass
class _PhaseRecovery:
    """Recovery result for an entire optimization or encoding phase."""

    pairs:   dict[tuple[VideoStreamChunk, Strategy], _PairRecovery] = field(default_factory=dict)
    pending: list[tuple[VideoStreamChunk, Strategy]]                = field(default_factory=list)


def _recover_pairs(
    work_dir:  Path,
    chunks:    list[VideoStreamChunk],
    strategies: list[Strategy],
    *,
    require_winner_sidecar: bool,
) -> _PhaseRecovery:
    """Classify all ``(chunk, strategy)`` pairs by WINNER presence — a
    single directory scan per strategy.

    Phase recovery is winners-only and presence-only: for each strategy, it
    lists ``encoded/<strategy>/`` once and consumes the STATIC expected
    names — a pair is ``COMPLETE`` iff ``<chunk_id>.mkv`` (the winner file,
    composed by :class:`EncodedChunk`) is present, plus ``<chunk_id>.yaml``
    (the winner result sidecar) when attempts are measured — a run with
    unmeasured attempts writes no winner sidecars, so its video-only winners
    are complete as they are. No name parsing, no per-pair globs, no file
    reads. The attempts workspace (``encoding/``) is NEVER scanned here:
    attempts are re-production state — each proposed attempt is checked
    against its exact address (file presence + sidecar contents) when the
    processing path picks the pair up, so replaying an unchanged pair
    re-runs the search without re-encoding (``[reused]`` cache hits).

    Args:
        work_dir:   Pipeline working directory.
        chunks:     Chunks to recover.
        strategies: Strategies to recover.
        require_winner_sidecar: Whether completeness requires the winner
            result sidecar — ``True`` when attempts are measured (the
            sidecar carries the judging facts), ``False`` for runs with
            unmeasured attempts (video-only winners).

    Returns:
        ``_PhaseRecovery`` with per-pair recovery state and pending list.
    """
    pairs:   dict[tuple[VideoStreamChunk, Strategy], _PairRecovery] = {}
    pending: list[tuple[VideoStreamChunk, Strategy]]                = []

    complete_count = absent_count = 0

    for strategy in strategies:
        name = strategy.display_name()
        # The finalized output directory for this strategy under encoded/.
        encoded_dir = _encoded_dir(work_dir, strategy)

        # Static-name membership over one listing. Layout in encoded/<strategy>/:
        #   <chunk_id>.mkv     — the promoted winner (pure chunk identity)
        #   <chunk_id>.yaml    — the winner result sidecar (stem swap)
        #   <chunk_id>.png     — the winner quality graph (optional)
        present_names: set[str] = set()
        if encoded_dir.exists():
            present_names = {f.name for f in encoded_dir.iterdir() if f.is_file()}

        claimed: dict[str, str] = {}
        """This strategy dir's claim registry — the Req 5 collision guard."""
        for chunk in chunks:
            chunk_id = chunk.safe_name()
            claim_expected_name(
                claimed, EncodedChunk.format_winner_file_name(chunk_id),
                f"pair {chunk_id}/{name}",
            )
            complete = (
                EncodedChunk.format_winner_file_name(chunk_id) in present_names
                and (
                    not require_winner_sidecar
                    or EncodedChunk.format_winner_sidecar_name(chunk_id) in present_names
                )
            )
            if complete:
                pairs[(chunk, strategy)] = _PairRecovery(
                    state        = ArtifactState.COMPLETE,
                    winning_file = encoded_dir / EncodedChunk.format_winner_file_name(chunk_id),
                )
                complete_count += 1
            else:
                pairs[(chunk, strategy)] = _PairRecovery(
                    state    = ArtifactState.PARTIAL
                    if EncodedChunk.format_winner_file_name(chunk_id) in present_names
                    else ArtifactState.ABSENT,
                )
                absent_count += 1
                pending.append((chunk, strategy))

    logger.debug(
        "Attempts recovery: %d pair(s) total — %d COMPLETE, %d not-complete",
        len(pairs), complete_count, absent_count,
    )
    return _PhaseRecovery(pairs=pairs, pending=pending)


# ---------------------------------------------------------------------------
# The per-pair ledger — one Artifact[EncodedChunk] per (chunk, strategy)
# ---------------------------------------------------------------------------

def _pair_placeholder(work_dir: Path, chunk: VideoStreamChunk, strategy: Strategy) -> EncodedChunk:
    """A placeholder payload for a pair row with no winner on disk.

    The pair identity (chunk + strategy) is real; the attempt-specific facts
    (the file) are unknown until a winner exists — the row's
    ``ABSENT``/``PARTIAL`` state says so. Consumers read attempt facts from
    ``COMPLETE`` rows only. The placeholder file path uses the static winner
    name (the identity-derived destination the promotion writes to).
    """
    source_info = chunk.stream.stream.info
    winner = (
        work_dir / ENCODED_OUTPUT_DIR / strategy.safe_name()
        / EncodedChunk.format_winner_file_name(chunk.safe_name())
    )
    return EncodedChunk(
        stream = ExtendedVideoStream(
            stream      = VideoStream(
                file = StreamFile(path=winner),
                info = VideoStreamInfo(
                    track_id     = source_info.track_id,
                    resolution   = source_info.resolution,
                    fps          = source_info.fps,
                    fps_fraction = source_info.fps_fraction,
                ),
            ),
            frame_count = 0,
            crop        = CropParams(),
        ),
        chunk    = chunk,
        strategy = strategy,
    )


def _pair_rows(
    work_dir:   Path,
    chunks:     list[VideoStreamChunk],
    strategies: list[Strategy],
    *,
    require_winner_sidecar: bool,
) -> list[Artifact[EncodedChunk]]:
    """Build the per-pair ledger: one row per (chunk, strategy) pair.

    States come from the shared attempt-recovery machinery — a row is
    ``COMPLETE`` only when that pair's winner actually exists on disk
    (per the attempt-aware rule: the winning file, plus the result
    sidecar when attempts are measured); such rows carry the composed
    winner payload.  Rows without a winner carry the placeholder pair
    payload. Shared by OptimizationPhase (test pairs) and EncodingPhase
    (full set).
    """
    pair_recovery = _recover_pairs(
        work_dir, chunks, strategies,
        require_winner_sidecar = require_winner_sidecar,
    )
    return _pair_rows_from(work_dir, pair_recovery, chunks, strategies)


def _pair_rows_from(
    work_dir:      Path,
    pair_recovery: _PhaseRecovery,
    chunks:        list[VideoStreamChunk],
    strategies:    list[Strategy],
) -> list[Artifact[EncodedChunk]]:
    """Ledger rows over an ALREADY-classified :class:`_PhaseRecovery`.

    The row-composition half of :func:`_pair_rows` for callers that
    classified once and reuse the result (``EncodingPhase`` — recovery
    classifies, execute consumes).
    """
    rows: list[Artifact[EncodedChunk]] = []
    for chunk in chunks:
        for strategy in strategies:
            # Every (chunk, strategy) pair has a row — direct index.
            pair = pair_recovery.pairs[(chunk, strategy)]
            if pair.state == ArtifactState.COMPLETE and pair.winning_file is not None:
                rows.append(Artifact(
                    payload = _build_encoded_chunk(
                        chunk       = chunk,
                        strategy    = strategy,
                        path        = pair.winning_file,
                        frame_count = 0,     # unknown on recovery
                    ),
                    state   = ArtifactState.COMPLETE,
                ))
            else:
                rows.append(Artifact(
                    payload = _pair_placeholder(work_dir, chunk, strategy),
                    state   = pair.state,
                ))
    return rows


def _orphaned_strategy_dirs(work_dir: Path, strategies: list[Strategy]) -> list[Path]:
    """``encoded/`` subdirectories no selected strategy owns, in sorted order.

    A strategy directory absent from the current plan has no reconstructible
    entity (its Strategy object is gone) — the on-disk product itself is the
    only identity left. Shared by the two orphan consumers: optimization's
    ledger rows (reporting) and encoding's winner-layer curation (deletion,
    Req 17).
    """
    out_dir = work_dir / ENCODED_OUTPUT_DIR
    if not out_dir.exists():
        return []
    expected = {s.safe_name() for s in strategies}
    return sorted(
        d for d in out_dir.iterdir() if d.is_dir() and d.name not in expected
    )


def _curate_winner_layer(
    work_dir:   Path,
    strategies: list[Strategy],
    chunks:     list[VideoStreamChunk],
) -> list[Artifact]:
    """Winner-layer curation: delete what no pair consumed (Req 13/17).

    Two leftovers classes, both deleted automatically (the winner layer
    re-derives from the attempt substrate):

    - orphan strategy directories (a strategy removed from the
      selection — its attempts stay in ``encoding/``);
    - names inside selected strategy dirs that no expected pair
      consumed (old-chunk-id winners after a re-chunk, stray sidecars).

    Curation rows (``wanted=False``) surface what was deleted for the
    recovery line; nothing is retained in place — that policy belongs
    to the deliverable layer.
    """
    curated: list[Artifact] = []
    chunk_ids = {c.safe_name() for c in chunks}

    out_dir = work_dir / ENCODED_OUTPUT_DIR
    if not out_dir.exists():
        return curated

    orphaned = {d.name for d in _orphaned_strategy_dirs(work_dir, strategies)}
    for strategy_dir in sorted(out_dir.iterdir()):
        if not strategy_dir.is_dir():
            continue
        if strategy_dir.name in orphaned:
            logger.info(
                "encoded/%s is orphaned (strategy is no longer selected) — "
                "pruning its winners.",
                strategy_dir.name,
            )
            shutil.rmtree(strategy_dir, ignore_errors=True)
            curated.append(Artifact(
                payload = StreamFile(path=strategy_dir),
                state   = ArtifactState.ABSENT,
                wanted  = False,
            ))
            continue

        expected_names = set()
        for chunk_id in chunk_ids:
            expected_names.add(EncodedChunk.format_winner_file_name(chunk_id))
            expected_names.add(EncodedChunk.format_winner_sidecar_name(chunk_id))
            expected_names.add(f"{chunk_id}.png")
        for path in sorted(strategy_dir.iterdir()):
            if path.name.endswith(TEMP_SUFFIX) or path.name in expected_names:
                continue
            try:
                path.unlink()
                logger.debug("Deleted unconsumed winner-layer name: %s", path.name)
                curated.append(Artifact(
                    payload = StreamFile(path=path),
                    state   = ArtifactState.ABSENT,
                    wanted  = False,
                ))
            except OSError as exc:
                logger.warning("Could not delete %s: %s", path, exc)
    return curated


@dataclass
class _ChunkEncodingResult:
    """Result of encoding a single chunk.

    Attributes:
        chunk_id:     Chunk identifier.
        strategy:     Strategy used.
        success:      Whether encoding succeeded.
        final_quality:    Final quality value used.
        attempts:     Number of encoding attempts.
        encoded_file: Metadata for the final encoded attempt artifact.
        frame_count:  Frames of the winning attempt's file when known — from
                      the fresh encode run, or carried from the attempt
                      sidecar on a cache hit; 0 when unknown.  Feeds the
                      winner composition; the preservation invariant sums the
                      winner result sidecars instead.
        reused:       Whether existing encoding was reused.
        error:        Error message if failed.
    """

    chunk_id:     str
    strategy:     str
    success:      bool
    final_quality:    Decimal        | None = None
    attempts:     int                   = 0
    encoded_file: AttemptMetadata | None = None
    frame_count:  int                     = 0
    reused:       bool                  = False
    error:        str            | None = None


@dataclass
class _EncodingResult:
    """Result of encoding all chunks.

    Attributes:
        encoded_chunks: Winners grouped by their strategy (insertion order
                        is completion order — consumers sort explicitly;
                        the payload carries its own chunk + strategy identity).
        reused_count:   Number of chunks reused from previous runs.
        encoded_count:  Number of chunks newly encoded.
        failed_chunks:  Failed ``(chunk, strategy)`` pairs — pair-keyed: a
                        chunk may fail under one strategy and win under another.
    """

    encoded_chunks: dict[Strategy, list[EncodedChunk]]         = field(default_factory=dict)
    reused_count:   int                                         = 0
    encoded_count:  int                                         = 0
    failed_chunks:  list[tuple[VideoStreamChunk, Strategy]]    = field(default_factory=list)


def _build_encoded_chunk(
    chunk:        VideoStreamChunk,
    strategy:     Strategy,
    path:         Path,
    frame_count:  int,
) -> EncodedChunk:
    """Compose the winning attempt as an :class:`EncodedChunk`.

    The attempt's own video stream: crop empty by construction (applied
    during the encode), frame count from the encode run, fps from the
    source — path and size are read through ``stream.file``, never
    duplicated. The winning quality is deliberately NOT composed: it lives
    on the winner sidecar as a fact for processing-path consumers only
    (Req 4). The output resolution is likewise not composed — derivable
    (source − crop, by construction of the crop filter) and never carried.

    Args:
        chunk:        The source window the attempt encodes.
        strategy:     The strategy used.
        path:         The winner file.
        frame_count:  Frames from the winning encode run (0 = unknown).

    Returns:
        The composed :class:`~pyqenc.stream_model.EncodedChunk`.
    """
    source_info = chunk.stream.stream.info
    attempt_info = VideoStreamInfo(
        track_id     = source_info.track_id,
        fps          = source_info.fps,
        fps_fraction = source_info.fps_fraction,
    )
    return EncodedChunk(
        stream = ExtendedVideoStream(
            stream      = VideoStream(
                file = StreamFile(path=path),
                info = attempt_info,
            ),
            frame_count = frame_count,
            crop        = CropParams(),
        ),
        chunk    = chunk,
        strategy = strategy,
    )


class ChunkEncoder:
    """Handles encoding of individual chunks with quality adjustment.

    This class manages the iterative encoding process for a single chunk,
    adjusting quality values until quality targets are met.
    """

    def __init__(
        self,
        quality_measurer: QualityMeasurer,
        work_dir:          Path,
        plan:              EncodingPlan,
        collector:         AppMetricsCollector,
        crop_params:       CropParams,
        scale:             ResolvedScale,
        probe_fingerprint: Fingerprint,
        cleanup_level:     CleanupLevel,
        visual_hash:       bool,
        sampling:  int,
        metric_prefix:     AppMetricKey,
        measure_attempts:  bool,
        space_guard:       SpaceGuard,
    ):
        """Initialize chunk encoder.

        Every parameter is required and passed explicitly — run truth comes
        from the caller (config / plan / job), never from a default here.

        Args:
            quality_measurer: Quality measurer for metric calculation.
            work_dir:          Working directory for artifacts.
            plan:              The run's encoding plan — owns the mode-aware
                              full→targeted narrowing front the winner write
                              consumes.
            collector:         Metrics collector for per-attempt timing.
            crop_params:       The committed crop applied to every chunk
                              attempt — concrete past the probe (empty means
                              no crop; ``None``/"auto" exists only pre-probe).
            scale:             The probe-resolved output scale applied after
                              the crop on every chunk attempt (``OFF`` = none).
            probe_fingerprint: The probe-facts key the attempt sidecars record
                              (which pixel-shaping inputs produced them).
            cleanup_level:     Controls deletion of intermediate attempt files after
                              a pair converges.
            visual_hash:       When ``True``, prepend a deterministic emoji to every
                              chunk log line for visual distinction in parallel output.
            sampling:  The run-level frame subsampling factor
                              (``measurement.sampling``). Each chunk's effective
                              factor is derived from it and the chunk's frame
                              count via :func:`pyqenc.quality.effective_sampling`
                              — the attempt sidecar records the effective value.
            metric_prefix:     Top-level key prefixing this encoder's dotted timing
                              keys — ``<prefix>.<strategy>`` per ffmpeg encode and
                              ``<prefix>.measure`` per quality measurement
                              (``optimization`` prefixes its test encodes).
            measure_attempts:  When ``True`` every encoded attempt gets a quality
                              measurement. When ``False``, attempts are encoded
                              and promoted without measurement (TODO §83 owns the
                              metrics-absence tolerance); callers exercising it
                              must run a single-point quality domain where the
                              search never consumes metrics.
            space_guard:       The run's free-space floor. Every fresh encode
                              passes through it before ffmpeg starts, with a
                              flat per-attempt reserve
                              (:data:`ATTEMPT_RESERVE_BYTES`).
        """
        self.quality_measurer = quality_measurer
        self.work_dir          = work_dir
        self._plan             = plan
        self._collector        = collector
        self._crop_params      = crop_params
        self._scale            = scale
        self._probe_fingerprint = probe_fingerprint
        self._cleanup_level    = cleanup_level
        self._visual_hash      = visual_hash
        self._sampling = sampling
        self._metric_prefix    = metric_prefix
        self._measure_attempts = measure_attempts
        self._space_guard      = space_guard

    def _get_attempt_path(
        self,
        chunk_id:   str,
        strategy:   Strategy,
        quality:    Decimal,
    ) -> Path:
        """The attempt path for a (chunk, quality) pair — the exact cache address.

        Naming pattern: ``<chunk_id>.q<quality>.mkv`` — the quality is the
        search's cache key, and the name is fully known before encoding
        begins (no resolution component, no post-encode rename — Req 9/9b).

        Args:
            chunk_id: Chunk identifier (e.g. ``'00꞉00꞉00․000-00꞉05꞉20․000'``).
            strategy: Encoding strategy.
            quality:  Quality value used for this attempt (already quantized
                      to the codec's granularity).

        Returns:
            Path to the attempt file.
        """
        output_dir = _attempts_dir(self.work_dir, strategy)
        return output_dir / EncodedChunk.format_attempt_file_name(chunk_id, quality)


    def _check_existing_encoding(
        self,
        chunk_id:   str,
        strategy:   Strategy,
        quality:    Decimal,
    ) -> AttemptMetadata | None:
        """Check if a complete encoded attempt already exists at the exact address.

        Composes the attempt's static name for the proposed quality and
        checks existence — no globbing, no name parsing (Req 9). Resolution
        matching no longer participates: it is a sidecar fact, verified with
        the rest of the sidecar at pick-up.

        Args:
            chunk_id: Chunk identifier.
            strategy: Encoding strategy.
            quality:  Quality value to look for.

        Returns:
            ``AttemptMetadata`` if the attempt file exists, ``None`` otherwise.
        """
        candidate = self._get_attempt_path(chunk_id, strategy, quality)
        try:
            size = candidate.stat().st_size
        except OSError:
            return None
        if size == 0:
            return None
        return AttemptMetadata(
            path            = candidate,
            chunk_id        = chunk_id,
            strategy        = strategy.display_name(),
            quality         = quality,
            file_size_bytes = size,
        )

    def _finalize_winning_attempt(
        self,
        strategy:        Strategy,
        chunk_id:        str,
        winning_attempt: Path,
        quality:         Decimal,
        metrics:         MeasuredMetrics,
        frame_count:     int,
    ) -> None:
        """Promote the winning attempt to the static winner name and write the sidecar.

        On quality-search convergence:
        1. Hard-link the winning ``.mkv`` from ``encoding/<strategy>/`` into
           ``encoded/<strategy>/<chunk_id>.mkv`` — the statically composed
           winner name (pure chunk identity, no quality/resolution — Req 1/2).
        2. Hard-link the winning ``.png`` quality graph (if present) alongside
           it under the winner stem.
        3. Write the winner result sidecar ``<chunk_id>.yaml`` into
           ``encoded/<strategy>/`` — its presence marks the pair as
           ``COMPLETE``.  Its metrics are the TARGETED subset (the plan's
           mode-aware front narrows here; full sets stay on attempt sidecars).
           Attempts without measurement skip this and step 2 — their winners
           are video-only (completeness is attempt-aware on recovery).

        Args:
            strategy:        Encoding strategy.
            chunk_id:        Chunk identifier.
            winning_attempt: Path to the winning attempt ``.mkv`` in ``encoding/``.
            quality:         Winning quality value.
            metrics:         All measured metric values for the winning attempt.
            frame_count:     Frames of the winning attempt — the winning encode
                             run's count, or the attempt sidecar's count for a
                             cache-hit winner; ``0`` = could not be determined.
        """
        encoded_dir = _encoded_dir(self.work_dir, strategy)
        encoded_dir.mkdir(parents=True, exist_ok=True)

        dst_mkv = encoded_dir / EncodedChunk.format_winner_file_name(chunk_id)
        if not dst_mkv.exists():
            _hardlink_or_copy(winning_attempt, dst_mkv)

        # No measurement facts, no sidecar: attempts without measurement
        # produce video-only winners — the result sidecar exists iff attempts
        # are measured (completeness is attempt-aware on recovery).
        if self._measure_attempts:
            src_graph = winning_attempt.with_suffix(".png")
            if src_graph.exists():
                dst_graph = encoded_dir / f"{chunk_id}.png"
                if not dst_graph.exists():
                    _hardlink_or_copy(src_graph, dst_graph)

            _write_winner_sidecar(
                output_dir  = encoded_dir,
                chunk_id    = chunk_id,
                quality     = quality,
                metrics     = self._plan.targeted(metrics),
                frame_count = frame_count,
            )

        # Intermediate cleanup: delete all attempt files for this pair from
        # encoding/ — only after the promotion and sidecar are safely written.
        if self._cleanup_level >= CleanupLevel.INTERMEDIATE:
            encoding_dir = _attempts_dir(self.work_dir, strategy)
            if encoding_dir.exists():
                # The attempt's exact q values are workspace facts — sweep the
                # pair's attempts by prefix (deletion, not identity parsing).
                for attempt_file in list(encoding_dir.glob(f"{chunk_id}.q*.mkv")):
                    # Delete the attempt .mkv, its per-attempt sidecar, and its graph
                    for related in (
                        attempt_file,
                        attempt_file.with_suffix(".yaml"),
                        attempt_file.with_suffix(".png"),
                    ):
                        if related.exists():
                            try:
                                related.unlink()
                                logger.debug("Intermediate cleanup: deleted %s", related.name)
                            except OSError as exc:
                                logger.warning(
                                    "Intermediate cleanup: could not delete %s: %s",
                                    related.name, exc,
                                )

    def _encode_with_ffmpeg(
        self,
        chunk:       VideoStreamChunk,
        strategy:    Strategy,
        quality:     Decimal,
        output_file: Path,
    ) -> FFmpegRunResult | None:
        """Encode the chunk window from the source via the runner.

        Direct-from-source: the input is ``chunk.as_input()`` (the source
        file + ``-map`` selector + the window's input-side ``-ss``/``-t``),
        merged with the codec's pre-input stage; the output stage comes from
        the strategy template. The runner owns ``-i``, ``-y`` and the
        ``.tmp``-then-rename protocol.

        Args:
            chunk:       The chunk window to encode.
            strategy:    Encoding strategy (provides both argument stages).
            quality:     Quality value to use.
            output_file: Intended final output path.

        Returns:
            The run's ``FFmpegRunResult`` (its ``frame_count`` feeds the
            preservation invariant), or ``None`` on failure.
        """
        output_file.parent.mkdir(parents=True, exist_ok=True)

        # Segments exist iff they change pixels — the crop first, the scale on
        # top of it (the probe-resolved order).
        vf_chain = join_filter_chain([
            self._crop_params.to_ffmpeg_filter(),
            self._scale.to_ffmpeg_filter(),
        ])

        request = FFmpegRequest(
            inputs      = [
                _dc_replace(
                    chunk.as_input(),
                    pre_input_args = tuple(strategy.codec.pre_input_args),
                ),
            ],
            output_args = tuple(strategy.to_output_args(quality, vf_filter=vf_chain or None)),
            output      = output_file,
        )

        try:
            result = run_ffmpeg(request)

            if not result.success:
                logger.error(
                    "FFmpeg encoding failed with code %d for chunk %s",
                    result.returncode, chunk.safe_name(),
                )
                return None

            return result

        except (OSError, RuntimeError) as e:
            logger.error("Exception during encoding: %s", e)
            return None

    def encode_chunk(
        self,
        chunk:            VideoStreamChunk,
        strategy:         Strategy,
        quality_targets:  list[QualityTarget],
    ) -> _ChunkEncodingResult:
        """Encode the chunk window, adjusting quality until targets are met.

        The window reads the source directly (``chunk.as_input()``); quality
        compares the attempt against the same window (per-side crop: empty for
        the attempt, the detected crop for the source window). An existing
        attempt at the proposed address is accepted from its sidecar whenever
        it is complete — attempt reuse is never bypassed (``--force`` is
        wipe permission at JobPhase, not a re-encode command); a
        sidecar-less existing file is re-measured in place on measuring
        runs and accepted as-is when attempts are unmeasured. The search
        starts at the codec's quantized default quality — a predictable
        starting point means a predictable recovery path when parameters
        change. Measurement runs at the chunk's effective sampling
        (:func:`pyqenc.quality.effective_sampling` of the chunk's frame count
        and the run-level factor), which the attempt sidecar records.

        Args:
            chunk:           The chunk window to encode.
            strategy:        Encoding strategy.
            quality_targets: Quality targets to meet.

        Returns:
            ChunkEncodingResult with encoding outcome.
        """
        logger.debug(fmt_chunk_start(strategy.display_name(), chunk.safe_name(), self._visual_hash))

        # The chunk's effective sampling — the run-level factor reduced to keep
        # the VMAF reading floor on short chunks. Recorded on every attempt
        # sidecar of this chunk and recomputed for the reuse check below, so
        # the reuse decision never diverges from what was measured.
        sampling = effective_sampling(chunk.frame_count, self._sampling)
        if sampling != self._sampling:
            readings = -(-chunk.frame_count // sampling)  # scored: indices 0, s, 2s, …
            logger.info(fmt_chunk(strategy.display_name(), chunk.safe_name(),
                f"sampling {self._sampling} → {sampling} ({chunk.frame_count} frame(s) → "
                f"{readings} readings, {readings - 1} after the first-frame skip)",
                self._visual_hash))

        search = QualitySearch(
            quality_better   = strategy.codec.quality_better,
            quality_worse    = strategy.codec.quality_worse,
            quality_targets  = quality_targets,
            granularity      = strategy.codec.quality_granularity,
            funding          = self._plan.funding,
            quality_max_step = strategy.codec.quality_max_step,
        )
        current_q = strategy.codec.default_quality.quantize(
            strategy.codec.quality_granularity
        )
        attempt_number = 0
        final_attempt:     AttemptMetadata | None = None
        best_fail_attempt: AttemptMetadata | None = None
        last_frame_count:  int                    = 0
        _any_real_work:    bool                   = False
        best_metrics:      MeasuredMetrics        = MeasuredMetrics()
        best_frame_count:  int                    = 0
        """Winner snapshots — the best attempt's full measured set (every metric,
        not target-filtered — the same data the attempt sidecar persists) and
        frame count, taken when the best changes; only the winner's facts are
        ever read at finalize."""

        def record_attempt(
            attempt:     AttemptMetadata,
            all_metrics: MeasuredMetrics,
            frame_count: int,
            *,
            reused:      bool,
            remeasured:  bool = False,
        ) -> Decimal | None:
            """Conclude one attempt: judge it, log the attempt line, feed the
            search, and snapshot the best.

            Shared by the cache-hit, re-measured, unmeasured pick-up, and
            fresh-encode paths — the judging and presentation are identical,
            only provenance differs (the ``[reused]`` / ``[re-measured]``
            tags). The verdict is a live decision over the measured facts
            (Req 53) — one :meth:`QualitySearch.verdict` call, consumed here
            and never persisted.

            Args:
                attempt:     The concluded attempt (its quality is the address).
                all_metrics: Every measured metric of the attempt.
                frame_count: Frames of the attempt file (0 = unknown).
                reused:      Whether the attempt was accepted from disk whole
                             (sidecar cache hit, or a sidecar-less file on an
                             unmeasured run — no work performed either way).
                remeasured:  Whether an existing attempt file was re-measured
                             in place (sampling changed / stale sidecar — the
                             encode itself was never re-run).

            Returns:
                The next proposed quality, or ``None`` when the search is done.
            """
            nonlocal final_attempt, best_fail_attempt
            nonlocal best_metrics, best_frame_count
            metrics_dict = all_metrics.narrowed_to(
                t.identity for t in quality_targets
            )
            prev_best = search.best_quality
            next_q    = search.record(attempt.quality, metrics_dict)
            best_string = ""
            if search.best_targets_met and (prev_best is None or search.best_quality != prev_best):
                best_string   = " NEW BEST"
                final_attempt = attempt
                best_metrics, best_frame_count = all_metrics, frame_count
            elif not search.best_targets_met and search.best_quality == attempt.quality:
                best_fail_attempt = attempt
                best_metrics, best_frame_count = all_metrics, frame_count
            verdict = QualitySearch.verdict(all_metrics, quality_targets, self._plan.funding)
            worst   = QualitySearch.find_worst_target(metrics_dict, quality_targets)
            metric_summary = fmt_metric_summary(
                metrics_dict,
                worst_key  = worst[0].identity if worst else None,
                worst_mark = _ATTEMPT_MARKS[verdict],
            )
            if verdict is QualityVerdict.FUNDED:
                pass_fail = f"{APPROXIMATE_INDICATOR_SYMBOL} funded"
            elif verdict is QualityVerdict.PASS:
                pass_fail = f"{SUCCESS_SYMBOL_MINOR} pass"
            else:
                pass_fail = f"{FAILURE_SYMBOL_MINOR} miss"
            summary_suffix = f" ({metric_summary})" if metric_summary else ""
            provenance = (
                " [reused]" if reused
                else " [re-measured]" if remeasured
                else ""
            )
            logger.info(
                fmt_chunk_attempt_result(
                    strategy.display_name(), chunk.safe_name(), attempt_number,
                    f"{pass_fail} with {strategy.codec.quality_label} "
                    f"{str(attempt.quality).rjust(strategy.codec.quality_log_padding)}"
                    f"{summary_suffix}{best_string}{provenance}",
                    self._visual_hash,
                )
            )
            return next_q

        while True:
            attempt_number += 1

            if attempt_number == THRESHOLD_ATTEMPTS_WARNING:
                logger.warning(
                    fmt_chunk(strategy.display_name(), chunk.safe_name(),
                              f"reached {THRESHOLD_ATTEMPTS_WARNING} attempts without meeting targets — "
                              "continuing search",
                              self._visual_hash)
                )

            logger.debug(fmt_chunk_attempt_start(strategy.display_name(), chunk.safe_name(), attempt_number, current_q, strategy.codec.quality_label, self._visual_hash, strategy.codec.quality_log_padding))

            # The attempt's final name is fully known before encoding begins
            # (quality = the cache key; no resolution component — Req 9b), so
            # there is no post-encode rename: the encoded output lands at its
            # final address. The output resolution is derivable (source −
            # crop) and never probed or persisted per attempt.
            output_dir = _attempts_dir(self.work_dir, strategy)
            output_dir.mkdir(parents=True, exist_ok=True)

            # Existing attempt at the exact proposed address (exact-name
            # compose, no scan — Req 9): accepted from its sidecar when the
            # sidecar is complete; a missing/incomplete/stale sidecar
            # re-measures below on measuring runs, and is accepted as-is
            # (no work performed) when attempts are unmeasured.
            existing = self._check_existing_encoding(
                chunk.safe_name(), strategy, current_q
            )
            sidecar = (
                load_model(existing.path.with_suffix(".yaml"), AttemptSidecar)
                if existing is not None
                else None
            )
            if existing is not None and sidecar is not None and (
                sidecar.sampling == sampling
                and sidecar.frame_count > 0
                and sidecar.metrics.covers(t.identity for t in quality_targets)
            ):
                # Full cache hit — no real work performed. The verdict is
                # re-derived live from the sidecar's facts (the re-judging
                # substrate) by record_attempt — the same authority and
                # funding rules as a fresh attempt, never the recording
                # run's strictness.
                all_metrics = sidecar.metrics
                next_q = record_attempt(
                    existing, all_metrics, sidecar.frame_count,
                    reused=True,
                )
                if next_q is None:
                    break
                current_q = next_q
                continue

            if existing is not None:
                # File exists but sidecar is missing, incomplete, or stale.
                # A measuring run re-derives the metrics in place (real
                # work); an unmeasured run accepts the video as-is — no
                # encode, no measure, the attempt stays sidecar-less.
                if self._measure_attempts:
                    reason = (
                        f"sampling changed ({sidecar.sampling if sidecar is not None else '?'} → {sampling})"
                        if sidecar is not None and sidecar.sampling != sampling
                        else "sidecar missing or incomplete"
                    )
                    logger.info(
                        fmt_chunk(strategy.display_name(), chunk.safe_name(),
                            f"existing attempt ({strategy.codec.quality_label.lower()}={str(existing.quality).rjust(strategy.codec.quality_log_padding)}) — re-evaluating metrics ({reason})",
                            self._visual_hash),
                    )
                    _any_real_work = True
                else:
                    logger.info(
                        fmt_chunk(strategy.display_name(), chunk.safe_name(),
                            f"existing attempt ({strategy.codec.quality_label.lower()}={str(existing.quality).rjust(strategy.codec.quality_log_padding)}) — accepted without measurement (measurement opted out)",
                            self._visual_hash),
                    )
                output_file    = existing.path
                # The file's frame count survives regardless of sidecar
                # staleness — re-measure never changes the encoded file
                # (0 = not on record). A 0 count marks the sidecar
                # incomplete (Req 9a: frame count present) — a measuring
                # run re-derives it below from the metric run's
                # whole-file decode.
                attempt_frames = sidecar.frame_count if sidecar is not None else 0
            else:
                # Encode — real work. The free-space floor gates every fresh
                # encode with a flat reserve: attempt sizes vary by orders of
                # magnitude across chunks and prediction was ruled not worth
                # the tracking — the reserve keeps the concurrency accounting
                # honest, min_free_space absorbs a single attempt outrunning it.
                _any_real_work = True
                output_file    = self._get_attempt_path(
                    chunk.safe_name(), strategy, quality=current_q
                )
                with self._space_guard.ensure(
                    output_dir, need=ATTEMPT_RESERVE_BYTES,
                ), self._collector.time(self._metric_prefix, strategy.display_name()):
                    run_result = self._encode_with_ffmpeg(
                        chunk, strategy, current_q, output_file
                    )

                if run_result is None:
                    error_msg = f"Encoding failed for chunk {chunk.safe_name()}"
                    logger.error(error_msg)
                    return _ChunkEncodingResult(
                        chunk_id    = chunk.safe_name(),
                        strategy    = strategy.display_name(),
                        success     = False,
                        attempts    = attempt_number,
                        error       = error_msg,
                    )

                # Preservation invariant: attempts of the same chunk
                # must encode the same frames — a differing count is an error.
                attempt_frames = run_result.frame_count or 0
                if attempt_frames > 0:
                    if last_frame_count > 0 and attempt_frames != last_frame_count:
                        logger.critical(
                            "Frame count disagreement between attempts of chunk %s: "
                            "%d vs %d — the same window must encode the same frames",
                            chunk.safe_name(), last_frame_count, attempt_frames,
                        )
                        return _ChunkEncodingResult(
                            chunk_id    = chunk.safe_name(),
                            strategy    = strategy.display_name(),
                            success     = False,
                            attempts    = attempt_number,
                            error       = f"Attempt frame count mismatch for {chunk.safe_name()}",
                        )
                    last_frame_count = attempt_frames
                    # Vocal cross-check vs the detector-derived chunk count:
                    # ±1 boundary disagreement is an expected
                    # artifact of seek-target rounding, not a lost frame.
                    if chunk.frame_count > 0 and attempt_frames != chunk.frame_count:
                        logger.warning(
                            "Chunk %s: attempt encoded %d frame(s) vs detector-derived %d "
                            "(boundaries [%s, %s)) — seek rounding may shift a boundary frame; "
                            "the invariant sums remain the hard verification",
                            chunk.safe_name(), attempt_frames, chunk.frame_count,
                            chunk.start_timestamp, chunk.end_timestamp,
                        )

            # Measure quality — raw metric logs are transient .tmp files beside the
            # .mkv, deleted once parsed; the plot and YAML sidecar stay next to the
            # .mkv. The measure_attempts seam off-path (TODO §83) skips measurement
            # entirely: no metrics, no verdict — single-point domains accept the
            # attempt unconditionally.
            if self._measure_attempts:
                with self._collector.time(self._metric_prefix, APP_METRIC_KEY_MEASURE):
                    ref_scale, _attempt_scale = comparison_scale(self._scale)
                    measurement = self.quality_measurer.measure_chunk(
                        encoded              = output_file,
                        reference            = chunk.as_input(),
                        ref_crop             = self._crop_params,
                        ref_scale            = ref_scale,
                        output_dir           = output_file.parent,
                        duration_seconds     = chunk.duration_seconds,
                        fps_value            = chunk.stream.stream.info.fps_fraction,
                        sampling             = sampling,
                        plot_path            = output_file.parent / f"{output_file.stem}.png",
                        chunk_start_seconds  = chunk.start_timestamp,
                    )
                all_metrics         = measurement.metrics
                # The metric run decoded the attempt whole — its progress
                # count IS the file's frame count (the most recent authority;
                # subsampling reduces scoring, not the frame flow). Replaces
                # the encode-run / carried-sidecar count on every measured
                # attempt; 0 = the run did not determine it.
                if measurement.frame_count > 0:
                    attempt_frames = measurement.frame_count
                # The verdict is a DECISION after measurement (Req 53),
                # computed inside record_attempt and never persisted (the
                # attempt sidecar stores facts only).
            else:
                all_metrics = MeasuredMetrics()

            # The per-attempt sidecar persists the facts atomically —
            # attempts without measurement have no facts to record
            # (TODO §83: no measurement facts, no sidecars).
            if self._measure_attempts:
                _write_attempt_sidecar(
                    output_file, all_metrics,
                    sampling, attempt_frames,
                    self._probe_fingerprint,
                )

            next_q = record_attempt(
                AttemptMetadata(
                    path            = output_file,
                    chunk_id        = chunk.safe_name(),
                    strategy        = strategy.display_name(),
                    quality         = current_q,
                    file_size_bytes = output_file.stat().st_size,
                ),
                all_metrics, attempt_frames,
                reused      = existing is not None and not self._measure_attempts,
                remeasured  = existing is not None and self._measure_attempts,
            )
            if next_q is None:
                break

            logger.debug("Adjusting %s from %s to %s", strategy.codec.quality_label, current_q, next_q)
            current_q = next_q

        # --- Post-loop: finalize ---

        winner = final_attempt if final_attempt is not None else best_fail_attempt
        if winner is not None:
            assert search.best_quality is not None, "a surviving attempt implies a measured quality"
            worst = (
                QualitySearch.find_worst_target(search.best_metrics, quality_targets)
                if search.best_metrics else None
            )
            limited_by = worst[0].identity if worst is not None else None
            winner_verdict = (
                QualitySearch.verdict(search.best_metrics, quality_targets, self._plan.funding)
                if search.best_metrics is not None else QualityVerdict.MISS
            )
            if winner_verdict is QualityVerdict.FUNDED:
                # A funded winner passes through sponsorship, not strictly —
                # the approximate glyph marks it apart from a clean pass.
                logger.info(fmt_chunk_final(
                    strategy.display_name(), chunk.safe_name(), search.best_quality, attempt_number,
                    quality_label    = strategy.codec.quality_label,
                    use_visual_hash  = self._visual_hash,
                    quality_padding  = strategy.codec.quality_log_padding,
                    limited_by       = limited_by,
                    status           = f"funded {APPROXIMATE_INDICATOR_SYMBOL}",
                ))
            elif winner_verdict is QualityVerdict.PASS:
                logger.info(fmt_chunk_final(
                    strategy.display_name(), chunk.safe_name(), search.best_quality, attempt_number,
                    strategy.codec.quality_label, self._visual_hash, strategy.codec.quality_log_padding,
                    limited_by,
                ))
            else:
                # Every accepted winner logs an acceptance line in the uniform
                # success shape, with severity-carrying symbols: a single-point
                # (fixed) domain misses the anchor targets by construction — a
                # soft ≈ at INFO (the anchor is an approximation, not a user
                # target); a ranged domain that exhausted without passing is a
                # real — if bypassable — problem: ❌ at WARNING, distinct from
                # per-attempt ✘ misses.
                if strategy.codec.quality_better == strategy.codec.quality_worse:
                    status, label, emit = (
                        f"miss {APPROXIMATE_INDICATOR_SYMBOL}",
                        strategy.codec.quality_label, logger.info,
                    )
                else:
                    status, label, emit = (
                        f"exhausted {FAILURE_SYMBOL_MAJOR}",
                        f"best {strategy.codec.quality_label}", logger.warning,
                    )
                emit(fmt_chunk_final(
                    strategy.display_name(), chunk.safe_name(), search.best_quality, attempt_number,
                    quality_label    = label,
                    use_visual_hash  = self._visual_hash,
                    quality_padding  = strategy.codec.quality_log_padding,
                    limited_by       = limited_by,
                    status           = status,
                ))
            self._finalize_winning_attempt(
                strategy        = strategy,
                chunk_id        = chunk.safe_name(),
                winning_attempt = winner.path,
                quality         = search.best_quality,
                metrics         = best_metrics,
                frame_count     = best_frame_count,
            )
            return _ChunkEncodingResult(
                chunk_id      = chunk.safe_name(),
                strategy      = strategy.display_name(),
                success       = True,
                final_quality = search.best_quality,
                attempts      = attempt_number,
                encoded_file  = winner,
                frame_count   = best_frame_count,
                reused        = not _any_real_work,
            )

        # No surviving attempt — the search space was exhausted without a
        # winner to promote.
        logger.warning(
            "%s search space exhausted for chunk %s strategy %s after %d attempts",
            strategy.codec.quality_label, chunk.safe_name(), strategy.display_name(), attempt_number,
        )
        error_msg = f"Failed to meet quality targets after {attempt_number} attempts"
        logger.error("Chunk %s: %s", chunk.safe_name(), error_msg)
        return _ChunkEncodingResult(
            chunk_id    = chunk.safe_name(),
            strategy    = strategy.display_name(),
            success     = False,
            attempts    = attempt_number,
            error       = error_msg,
        )


async def _encode_chunk_async(
    encoder:         ChunkEncoder,
    chunk:           VideoStreamChunk,
    strategy:        Strategy,
    quality_targets: list[QualityTarget],
) -> _ChunkEncodingResult:
    """Async wrapper for chunk encoding.

    Args:
        encoder:         ChunkEncoder instance.
        chunk:           The chunk window to encode.
        strategy:        Encoding strategy.
        quality_targets: Quality targets.

    Returns:
        ChunkEncodingResult
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        None,
        encoder.encode_chunk,
        chunk,
        strategy,
        quality_targets,
    )


async def _encode_pairs(
    encoder:          ChunkEncoder,
    chunks:           list[VideoStreamChunk],
    strategies:       list[Strategy],
    quality_targets:  list[QualityTarget],
    concurrency:      int,
    collector:        AppMetricsCollector,
    phase_recovery:   _PhaseRecovery,
    metric_prefix:    AppMetricKey,
    advance:          Callable[[int | float, AdvanceState], None] | None = None,
) -> _EncodingResult:
    """Encode the pending (chunk, strategy) pairs through the bounded runner.

    ``COMPLETE`` pairs from *phase_recovery* seed the result and are
    skipped; every remaining pair runs as one job — the sync quality search
    in an executor thread (``_encode_chunk_async``), then the pair's
    bookkeeping (result append, counters, bar advance, convergence step).
    A failed pair is recorded and the batch continues
    (per-job error containment).

    No top-level timing span here: the owning phase's template run() wraps
    this under its own top-level key (encoding / optimization). Only the
    dotted sub-action spans are recorded by the encoder machinery.

    Args:
        encoder:        ChunkEncoder instance.
        chunks:         List of chunk windows to encode.
        strategies:     List of strategies to use.
        quality_targets: Quality targets to meet.
        concurrency:    Maximum simultaneous (encode+measure) jobs.
        collector:      Metrics collector for timing and convergence tracking.
                        ``step(metric_prefix, convergence_update=...)`` is
                        called after each chunk/strategy pair converges.
        phase_recovery: The run's pair classification (``COMPLETE`` pairs
                        are seeded and skipped).
        advance:        Optional advance callable from ``ProgressBar``; called
                        once per pair completion with the pair's chunk
                        duration — the bar is duration-weighted (Σ chunk
                        durations × strategies), advanced at item
                        finalization only.
        metric_prefix:  Metric prefix for the encoder's dotted spans.

    Returns:
        EncodingResult with all encoding outcomes.
    """
    result = _EncodingResult()

    # Seed the result with COMPLETE pairs from recovery (skip them in the job list)
    complete_pairs: set[tuple[VideoStreamChunk, Strategy]] = set()
    for chunk in chunks:
        for strategy in strategies:
            pair_recovery = phase_recovery.pairs[(chunk, strategy)]
            if pair_recovery.state == ArtifactState.COMPLETE:
                logger.debug(
                    "Skipping COMPLETE pair %s/%s (encoding result sidecar valid)",
                    chunk.safe_name(), strategy.display_name(),
                )
                # COMPLETE recovery rows always carry their winning file.
                assert pair_recovery.winning_file is not None, (
                    f"winning file guaranteed for COMPLETE pair "
                    f"{chunk.safe_name()}/{strategy.display_name()}"
                )
                result.encoded_chunks.setdefault(strategy, []).append(_build_encoded_chunk(
                    chunk        = chunk,
                    strategy     = strategy,
                    path         = pair_recovery.winning_file,
                    frame_count  = 0,     # unknown on recovery
                ))
                result.reused_count += 1
                complete_pairs.add((chunk, strategy))

    pending = [
        (chunk, strategy)
        for chunk in chunks
        for strategy in strategies
        if (chunk, strategy) not in complete_pairs
    ]

    async def process(pair: tuple[VideoStreamChunk, Strategy]) -> None:
        """One (chunk, strategy) job: the quality search, then bookkeeping."""
        chunk, strategy = pair

        chunk_result = await _encode_chunk_async(
            encoder,
            chunk,
            strategy,
            quality_targets,
        )

        if chunk_result.success:
            # Success implies a built winner (encode_chunk's contract).
            assert chunk_result.encoded_file is not None and chunk_result.final_quality is not None
            result.encoded_chunks.setdefault(strategy, []).append(_build_encoded_chunk(
                chunk        = chunk,
                strategy     = strategy,
                path         = chunk_result.encoded_file.path,
                frame_count  = chunk_result.frame_count,
            ))

            duration = chunk.end_timestamp - chunk.start_timestamp
            if chunk_result.reused:
                result.reused_count += 1
                if advance is not None:
                    advance(duration, AdvanceState.SKIPPED)
            else:
                result.encoded_count += 1
                if advance is not None:
                    advance(duration, AdvanceState.SUCCESS)
                # Record convergence for this chunk/strategy pair
                collector.step(
                    metric_prefix,
                    convergence_update=ConvergenceUpdate(
                        strategy      = strategy.display_name(),
                        attempt_count = chunk_result.attempts,
                    ),
                )
        else:
            result.failed_chunks.append((chunk, strategy))
            if advance is not None:
                advance(0, AdvanceState.FAILED)

    await run_bounded(pending, concurrency, process)

    _assert_one_winner_per_chunk(result, chunks, strategies)

    return result


def _assert_one_winner_per_chunk(
    result:     _EncodingResult,
    chunks:     list[VideoStreamChunk],
    strategies: list[Strategy],
) -> None:
    """Contract guard: every non-failed chunk has exactly one winner per strategy.

    The span ``(start_timestamp, end_timestamp)`` is the compared identity —
    the chunk→winner seam is transitional data between phases, and this is the
    earliest point where a lost, duplicated, or foreign winner is localizable
    (the frame-count invariant at merge fires far too late to point anywhere).
    Two checks per strategy, each catching what the other cannot: the span
    set comparison catches lost and foreign winners (a frozenset would
    silently coalesce duplicates), and the count comparison catches
    same-span duplicates (invisible to set equality). Spans of failed
    PAIRS are excluded per-strategy: a pair may fail while the same chunk
    wins under another strategy (``failed_chunks`` is pair-keyed) — only
    that strategy's expectation drops the chunk.

    Args:
        result:     The concluded encode result.
        chunks:     The chunk set the run was asked to encode.
        strategies: The strategies the run was asked to encode with.

    Raises:
        AssertionError: When any strategy's winner count or spans diverge
            from its non-failed chunks.
    """
    failed = set(result.failed_chunks)
    for strategy in strategies:
        expected = frozenset(
            (c.start_timestamp, c.end_timestamp) for c in chunks
            if (c, strategy) not in failed
        )
        winners = result.encoded_chunks.get(strategy, [])
        actual = frozenset(
            (w.chunk.start_timestamp, w.chunk.end_timestamp) for w in winners
        )
        assert actual == expected, (
            f"Winner spans diverge from chunk spans for strategy "
            f"{strategy.display_name()}: missing={sorted(expected - actual)}, "
            f"unexpected={sorted(actual - expected)}"
        )
        assert len(winners) == len(expected), (
            f"Winner count diverges from chunk count for strategy "
            f"{strategy.display_name()}: {len(winners)} winners for "
            f"{len(expected)} non-failed chunks (duplicate same-span winners?)"
        )


# ---------------------------------------------------------------------------
# Winning-limiter distribution summary
# ---------------------------------------------------------------------------


@dataclass
class _WinnerScan:
    """End-of-run scan over the winner result sidecars.

    One read per winner feeds two consumers: the winning-limiter tallies
    (when targets are configured) and the frame accounting behind the
    frame-preservation invariant and its persisted aggregate.

    Attributes:
        summaries:    Per-strategy limiter summaries, or ``None`` when there
                      is nothing to show (no targets, or no readable sidecars).
        frames_known: Whether every winner contributed a frame count.
        frames:       Strategy display name -> ``[(chunk safe name, frames)]``
                      per winner with a readable sidecar — the violation-detail
                      source; partial when ``frames_known`` is ``False``.
    """

    summaries:    list[LimiterSummary] | None
    frames_known: bool
    frames:       dict[str, list[tuple[str, int]]]

    def frame_totals(self) -> dict[str, int]:
        """Per-strategy Σ winner frame counts (valid only when ``frames_known``)."""
        return {name: sum(n for _, n in pairs) for name, pairs in self.frames.items()}


@dataclass
class _LimiterTally:
    """Accumulation over winning attempts sharing one limiter metric.

    Misses collect deficits (how far the unreachable target was); passes
    collect surpluses (how far above the target the worst one sits — the
    fixed-mode anchor targets make this meaningful, search mode gets
    uniformity); funded winners (passing via soft-target funding) collect
    their worst-target shortfalls; qualities over every winner in the row
    feed the median quality column.
    """

    passed:         int           = 0
    missed:         int           = 0
    funded:         int           = 0
    deficits:       list[float]   = field(default_factory=list)
    surpluses:      list[float]   = field(default_factory=list)
    fund_deficits:  list[float]   = field(default_factory=list)
    qualities:      list[Decimal] = field(default_factory=list)


def _scan_winner_sidecars(
    work_dir:        Path,
    encoded_chunks:  dict[Strategy, list[EncodedChunk]],
    strategy_order:  list[str],
    quality_targets: list[QualityTarget],
    funding:         FundingPolicy,
) -> _WinnerScan:
    """Scan every winner's result sidecar once: limiter tallies + frame counts.

    Derived from the encoding-phase result artifacts
    (``encoded/<strategy>/<chunk_id>.yaml`` — the winner stem swap), written
    for every concluded pair — so the scan is identical on fresh, resumed,
    and recovered runs, and survives intermediate cleanup of the attempt
    workspace.  The pass/fund/miss buckets are re-derived live from each
    sidecar's metrics against *quality_targets* — sidecars carry facts,
    never verdicts.  Winners with a missing
    sidecar, or no persisted frame count are excluded from the affected
    output and mark ``frames_known=False`` (skip semantics).

    Args:
        work_dir:        Work dir root (locates ``encoded/<strategy>/``).
        encoded_chunks:  Winners grouped by their strategy.
        strategy_order:  Strategy display names in pipeline order.
        quality_targets: Targets the winning attempts are judged against
                         (empty → ``summaries`` stays ``None``; frame
                         accounting is target-independent).

    Returns:
        The :class:`_WinnerScan`.
    """
    if not encoded_chunks:
        return _WinnerScan(summaries=None, frames_known=True, frames={})

    tallies:     dict[str, dict[MetricStatKey, _LimiterTally]] = {}
    frames:      dict[str, list[tuple[str, int]]]    = {}
    frames_known = True

    for winners in encoded_chunks.values():
        for winner in winners:
            strategy_name = winner.strategy.display_name()
            chunk_id = winner.chunk.safe_name()
            sidecar = read_winner_sidecar(work_dir, winner)
            if sidecar is None:
                logger.debug(
                    "Winner %s has no result sidecar — excluded from the winner scan",
                    winner.stream.stream.file.path.name,
                )
                frames_known = False
                continue

            frames_value = sidecar.frame_count
            if frames_value > 0:
                frames.setdefault(strategy_name, []).append(
                    (chunk_id, frames_value)
                )
            else:
                frames_known = False

            if not quality_targets:
                continue
            metrics = sidecar.metrics
            verdict = QualitySearch.verdict(metrics, quality_targets, funding)
            worst   = QualitySearch.find_worst_target(metrics, quality_targets)
            if worst is None:
                continue
            tally = tallies.setdefault(strategy_name, {}).setdefault(
                worst[0].identity, _LimiterTally(),
            )
            tally.qualities.append(sidecar.quality)
            if verdict is QualityVerdict.FUNDED:
                tally.funded += 1
                tally.fund_deficits.append(worst[1])
            elif verdict is QualityVerdict.PASS:
                tally.passed += 1
                tally.surpluses.append(worst[1])
            else:
                tally.missed += 1
                tally.deficits.append(worst[1])

    summaries: list[LimiterSummary] | None = None
    if quality_targets:
        ordered = [name for name in strategy_order if name in tallies]
        ordered += sorted(set(tallies) - set(strategy_order))
        if ordered:
            summaries = []
            for strategy_name in ordered:
                rows_map = tallies[strategy_name]
                total    = sum(t.passed + t.missed + t.funded for t in rows_map.values())
                summaries.append(LimiterSummary(
                    strategy = strategy_name,
                    chunks   = total,
                    rows     = [
                        LimiterSummaryRow(
                            limiter          = key,
                            passed           = t.passed,
                            missed           = t.missed,
                            funded           = t.funded,
                            med_deficit      = statistics.median(t.deficits) if t.deficits else None,
                            med_surplus      = statistics.median(t.surpluses) if t.surpluses else None,
                            med_fund_deficit = statistics.median(t.fund_deficits) if t.fund_deficits else None,
                            med_quality      = statistics.median(t.qualities),
                        )
                        for key, t in sorted(
                            rows_map.items(),
                            key=lambda kv: (-kv[1].passed - kv[1].missed - kv[1].funded, kv[0].display_name()),
                        )
                    ],
                ))
    return _WinnerScan(summaries=summaries, frames_known=frames_known, frames=frames)


@dataclass(frozen=True)
class WinnerTally:
    """One strategy's winners by outcome: the encoding phase's record of how
    its chunks ended, for the phases that report on the output.

    Attributes:
        passed: Winners meeting every target strictly.
        funded: Winners meeting their targets only through soft-target funding.
        missed: Winners below their targets — the search ended without a pass.
    """

    passed: int = 0
    funded: int = 0
    missed: int = 0

    @property
    def total(self) -> int:
        """Winners counted."""
        return self.passed + self.funded + self.missed


def _winner_tallies(summaries: list[LimiterSummary] | None) -> dict[str, WinnerTally]:
    """Fold the winning-limiter summaries into one winner tally per strategy.

    Args:
        summaries: The per-strategy limiter summaries, or ``None`` when there
            is nothing to show.

    Returns:
        Strategy display name → its winners by outcome.
    """
    return {
        group.strategy: WinnerTally(
            passed = sum(row.passed for row in group.rows),
            funded = sum(row.funded for row in group.rows),
            missed = sum(row.missed for row in group.rows),
        )
        for group in summaries or []
    }


# ---------------------------------------------------------------------------
# EncodingPhase — Phase object
# ---------------------------------------------------------------------------

@dataclass
class EncodingPhaseResult(PhaseResult):
    """``PhaseResult`` subclass carrying encoding-specific payload.

    Attributes:
        winners:        The winning attempts — one ``Artifact[EncodedChunk]``
                        per (chunk, selected strategy); consumed by Merge.
        tallies:        Strategy display name → its winners by outcome;
                        empty when the run measures no attempts.
        quality_labels: Strategy display name -> quality label (settings —
                        consumed by Merge to label plots).
        presentation_anchor: The fixed-mode presentation anchor's display
                        name (deltas basis) — optimization's due anchor, or
                        the scan-elected fallback on uncompared runs. NEVER
                        a persisted key, a selection input, or merge's
                        anchor basis (Req 59).
    """

    winners:             list[Artifact[EncodedChunk]] = field(default_factory=list)
    tallies:             dict[str, WinnerTally]        = field(default_factory=dict)
    quality_labels:      dict[str, str]               = field(default_factory=dict)
    presentation_anchor: str | None                   = None

    @property
    def encoded_chunks(self) -> dict[Strategy, list[EncodedChunk]]:
        """Derived grouping over the winners: each strategy with the
        composed payloads (path via ``stream.file.path``)."""
        lookup: dict[Strategy, list[EncodedChunk]] = {}
        for row in self.winners:
            payload = row.payload
            lookup.setdefault(payload.strategy, []).append(payload)
        return lookup


class EncodingPhase(Phase[EncodingPhaseResult]):
    """Phase object for quality-search chunk encoding.

    Owns artifact enumeration, recovery, invalidation, execution, and logging
    for the encoding phase. The uniform run footprint is inherited from
    :class:`Phase`.

    Args:
        config: Full pipeline configuration.
        phases: Phase registry; used to resolve typed dependency references.
    """

    name:        str       = "encoding"
    SIDECAR_NAME = "encoding.yaml"
    DEPENDS_ON:  ClassVar[tuple[type[Phase], ...]] = (
        JobPhase, ProbePhase, ChunkingPhase, OptimizationPhase,
    )
    _METRIC_KEY: AppMetricKey = AppMetricKey.ENCODING

    def __init__(
        self,
        config:    AppConfig,
        phases:    PhaseRegistry,
        *,
        collector: AppMetricsCollector,
    ) -> None:
        super().__init__(config, phases, collector=collector)

        self._persisted:    EncodingSidecar | None   = None
        """The replay aggregate loaded from ``encoding.yaml`` during recovery
        (``None`` when absent) — the fast-exit source for the summary."""
        self._pairs:        _PhaseRecovery | None    = None
        """The pair classification produced by the last ``_recover()`` —
        consumed by ``_execute()`` so the run classifies once (nothing
        writes ``encoded/`` between the two hooks within one ``run()``)."""
        self.quality_labels: dict[str, str]           = {}
        """Maps strategy name → quality_label (e.g. ``'CRF'``, ``'CQ'``) for all
        strategies resolved during the last ``run()`` call.  Empty until ``run()``
        completes.  Used by downstream phases (e.g. ``MergePhase``) to label plots."""

    # ------------------------------------------------------------------
    # Phase hooks
    # ------------------------------------------------------------------

    def _recovery_unit(self) -> str:
        """The recovery summary counts (chunk, strategy) pairs."""
        return "pair"

    def _log_key_params(self) -> None:
        """Log the encoding phase key input params."""
        logger.info("Scanning for existing artifacts...")

        crop       = self._deps[ProbePhase].crop
        strategies = self._deps[OptimizationPhase].selected_strategies
        chunks     = self._deps[ChunkingPhase].chunks
        plan       = self._deps[ProbePhase].plan

        kv: dict[str, object] = {
            "Crop:"      : crop,
            "Chunks:"    : len(chunks),
        }
        if self._config.encoding.concurrency > 1:
            kv["Concurrency:"] = self._config.encoding.concurrency

        if plan.fixed_quality:
            kv["Quality:"]    = [f"{strategy.codec.quality_label}={strategy.codec.quality_range[0]} for {strategy.display_name()}" for strategy in strategies]
        else:
            kv["Strategies:"] = [s.display_name() for s in strategies]
            hard_targets = [t.display_name() for t in plan.targets if not t.soft]
            soft_targets = [t.display_name() for t in plan.targets if t.soft]
            if hard_targets:
                kv["Hard targets:"] = hard_targets
            if soft_targets:
                kv["Soft targets:"] = soft_targets

        fmt_key_value_table(kv)


    def _presentation_targets(self) -> list[QualityTarget]:
        """The targets winner presentation is judged against (mode-aware).

        Fixed compared runs judge the anchor targets (config targets are
        search-tuned vocabulary); searched runs judge the configured
        targets.  Uncompared fixed runs carry no basis — the empty set
        extinguishes the winning-limiter table.  Fixed runs with unmeasured
        attempts (``--no-measure``, or ``--no-optimize`` running anchorless)
        judge nothing: no anchor was elected and no attempt metrics exist
        to judge.

        Returns:
            The judging target set.
        """
        plan = self._deps[ProbePhase].plan
        if not plan.measures_attempts:
            return []
        if plan.fixed_quality:
            return self._deps[OptimizationPhase].anchor_targets
        return plan.targets

    def _log_limiter_summary(
        self,
        summaries: list[LimiterSummary],
        targets:   list[QualityTarget],
    ) -> None:
        """Emit the winning-limiter distribution table at INFO.

        The basis line above the table states the absolutes the surplus /
        deficit cells read against, each target in its display name —
        labeled ``anchor targets`` on fixed runs, ``targets`` on searched
        runs, and led by the anchor glyph like the comparison tables' basis
        lines.

        Args:
            summaries: Per-strategy groups (rows sorted by chunk count desc).
            targets:   The judging basis (the presentation targets).
        """
        # Column widths
        LIMIT_WIDTH = 14
        PASS_WIDTH  = 13
        FUND_WIDTH  = 12
        MISS_WIDTH  = 12
        SHARE_WIDTH = 7
        QUALITY_WIDTH = 8

        logger.info("")
        logger.info("Winning-limiter distribution")
        basis = "anchor targets" if self._deps[ProbePhase].plan.fixed_quality else "targets"
        logger.info(
            "  %s: %s  %s",
            basis, ANCHOR_GLYPH,
            CONVENTION_SEPARATOR.join(t.display_name() for t in targets),
        )
        for summary in summaries:
            # The median-quality column is labeled with the group strategy's
            # own knob label (CRF/CQ/QP/…) — never a hardcoded codec name.
            label = self.quality_labels.get(summary.strategy, "quality")
            header = (
                f"  {'Limiter':<{LIMIT_WIDTH}}   {f'pass {NEUTRAL_INDICATOR_SYMBOL}':>{PASS_WIDTH}}   "
                f"{f'fund {APPROXIMATE_INDICATOR_SYMBOL}':>{FUND_WIDTH}}   "
                f"{f'miss {FAILURE_SYMBOL_MINOR}':>{MISS_WIDTH}}   {'share':>{SHARE_WIDTH}}   "
                f"{f'med {label}':>{QUALITY_WIDTH}}"
            )
            logger.info("-"*10)
            logger.info("%s — %d chunks", f"{BRACKET_LEFT}{summary.strategy}{BRACKET_RIGHT}", summary.chunks)
            logger.info(header)
            for row in summary.rows:
                pass_cell = (
                    f"{row.passed} (+{row.med_surplus:.1f})"
                    if row.passed and row.med_surplus is not None
                    else f"{row.passed}"
                )
                fund_cell = (
                    f"{row.funded} ({row.med_fund_deficit:.1f})"
                    if row.funded and row.med_fund_deficit is not None
                    else f"{row.funded}"
                )
                miss_cell = f"{row.missed} ({row.med_deficit:.1f})" if row.missed else "0"
                share     = (
                    100.0 * (row.passed + row.missed + row.funded) / summary.chunks
                    if summary.chunks else 0.0
                )
                logger.info(
                    f"  {row.limiter.display_name():<{LIMIT_WIDTH}}   {pass_cell:>{PASS_WIDTH}}   "
                    f"{fund_cell:>{FUND_WIDTH}}   {miss_cell:>{MISS_WIDTH}}   "
                    f"{share:>{SHARE_WIDTH - 1}.1f}%   {row.med_quality:{QUALITY_WIDTH}.1f}"
                )
            passed_total = sum(r.passed for r in summary.rows)
            funded_total = sum(r.funded for r in summary.rows)
            missed_total = sum(r.missed for r in summary.rows)
            if summary.chunks:
                logger.info(
                    f"  Passed {100.0 * passed_total / summary.chunks:.1f}%"
                    f" · funded {100.0 * funded_total / summary.chunks:.1f}%"
                    f" · missed {100.0 * missed_total / summary.chunks:.1f}%"
                )

    def finalize(self, ctx: FinalizeContext) -> None:
        """Perform end-of-run housekeeping for the encoding phase.

        When ``ctx.deep_cleanup`` is ``True``, deletes this phase's own
        ``encoding/`` (quality-search attempt workspace) and ``encoded/`` (finalized
        winning-attempt) directories. Both are consumables the merge phase has
        already drawn from and are reproducible from the chunks. ``encoding.yaml``
        is a recovery sidecar and is left in place. Each directory is deleted
        independently, guarded by an existence check; any ``OSError`` is caught
        per directory and logged as a warning so a cleanup failure never fails
        the run.

        Args:
            ctx: Pre-resolved end-of-run decisions from the runner.
        """
        if not ctx.deep_cleanup:
            return
        work_dir = self._deps[JobPhase].work_dir
        for target in (work_dir / ENCODING_WORKSPACE_DIR, work_dir / ENCODED_OUTPUT_DIR):
            if target.exists():
                try:
                    shutil.rmtree(target)
                    logger.debug("deep cleanup: deleted %s", target)
                except OSError as exc:
                    logger.warning("deep cleanup: could not delete %s: %s", target, exc)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _invalidate(self) -> None:
        """Deliberately EMPTY — the split's case study (Req 38/54).

        The shared attempt/winner namespace's keys all live at optimization
        (identity, facet, fingerprints, mode, targets/fixed-quality map,
        sampling, chunk-set); winner currency is certified cross-phase by
        ``optimization.yaml``. Encoding carries no key of its own, so this
        hook performs nothing — recovery is classification plus the
        consumption-triggered winner-layer curation.
        """
        return

    def _recover(self) -> Recovery:
        """Classification-only recovery over the shared namespace.

        Steps:
        1. Clean up leftover ``.tmp`` files.
        2. Classify all (chunk, strategy) pairs via the shared pair-ledger
           builders (static-name consumption over one listing per strategy
           dir).
        3. Consumption-triggered curation (winner-layer policy): orphaned
           ``encoded/<strategy>/`` directories (strategy no longer selected)
           and names no pair consumed (old-chunk-id winners, stray sidecars)
           are DELETED automatically — ``encoded/`` stays merge-ready and
           human-clean (Req 13/16/17). The attempt workspace ``encoding/``
           is the investment layer: never classified, never auto-deleted.

        Encoding carries NO invalidation of its own (Req 38): the shared
        namespace's keys all live at optimization; winner currency is
        certified cross-phase by ``optimization.yaml``.

        Returns:
            The :class:`Recovery` single source of truth.

        Raises:
            RecoveryError: When chunking/optimization produced no chunks /
                strategies.
        """
        job_result = self._deps[JobPhase]
        work_dir   = job_result.work_dir
        enc_dir    = work_dir / ENCODING_WORKSPACE_DIR
        yaml_path  = work_dir / EncodingPhase.SIDECAR_NAME

        # The replay aggregate — loaded here for the fast-exit resurface;
        # its absence costs display only, never invalidation (Req 24).
        self._persisted = load_model(yaml_path, EncodingSidecar)

        # Step 1: clean up .tmp files
        remove_stale_tmp_files(enc_dir)

        # Step 2: get chunks and strategies from dependencies
        chunking_result     = self._deps[ChunkingPhase]
        optimization_result = self._deps[OptimizationPhase]

        chunks: list[VideoStreamChunk] = [a.payload for a in chunking_result.chunks]
        strategies = optimization_result.selected_strategies

        if not chunks:
            raise RecoveryError("No chunks available from ChunkingPhase")
        if not strategies:
            raise RecoveryError("No strategies available from OptimizationPhase")

        # Step 3: the per-pair ledger (winning attempt per chunk x strategy,
        # presence-based) plus the winner-layer curation.  Completeness is
        # attempt-aware: video-only winners are complete when the run's
        # attempts are unmeasured.  The classification is stashed for
        # ``_execute`` — one scan per run, not one per hook.
        self._pairs = _recover_pairs(
            work_dir, chunks, strategies,
            require_winner_sidecar = self._deps[ProbePhase].plan.measures_attempts,
        )
        rows = _pair_rows_from(work_dir, self._pairs, chunks, strategies)
        rows += _curate_winner_layer(work_dir, strategies, chunks)
        return Recovery.from_artifacts(rows)

    def _reused_result(self, wanted: list[Artifact], message: str) -> EncodingPhaseResult:
        """Resurface the persisted aggregates on a fully-reused run.

        Mirrors ``OptimizationPhase``: the winning-limiter table is shown from
        the stash loaded during recovery, and the persisted winners frame
        totals are re-asserted against the probe's frame count — no
        winner-sidecar reads on the fast path.  The result carries the
        winners by outcome from the same stash.  Freshness of both is
        guaranteed by the pending gate: any invalidated pair routes the run
        through the processing path, which rebuilds and re-saves them.

        Args:
            wanted:   Wanted artifact rows (COMPLETE pairs carry winners).
            message:  Reuse message from the template.

        Returns:
            The reused ``EncodingPhaseResult``.
        """
        result = super()._reused_result(wanted, message)
        if self._persisted is not None and self._persisted.summary:
            self._log_limiter_summary(
                self._persisted.summary, self._presentation_targets(),
            )
        else:
            logger.debug("No persisted limiter summary — table skipped on reused run")
        self._reassert_frame_preservation(self._persisted)
        result.tallies = _winner_tallies(
            self._persisted.summary if self._persisted is not None else None
        )
        return result

    def _reassert_frame_preservation(self, persisted: EncodingSidecar | None) -> None:
        """Re-assert frame preservation from the persisted aggregate (fast exit).

        Reads the single ``frames`` map — never per-winner sidecars —
        and compares each strategy's total against the probe's in-memory
        frame count.  A disagreement is surfaced as a warning (the hook
        contract keeps the REUSED outcome); the merge-time frame verification
        remains the hard backstop.  Empty totals (unknown) keep the skip
        semantics and stay silent.
        """
        if persisted is None:
            return
        totals = persisted.frames
        if not totals:
            return
        probe_stream = self._deps[ProbePhase].stream
        if probe_stream is None or probe_stream.payload.frame_count <= 0:
            return
        source_total = probe_stream.payload.frame_count
        mismatched = {name: total for name, total in totals.items() if total != source_total}
        if mismatched:
            logger.warning(
                "Persisted winners frame totals disagree with the source frame count "
                "(source=%d): %s — merge-time verification remains the backstop",
                source_total,
                ", ".join(f"{name}={total}" for name, total in mismatched.items()),
            )

    def _make_result(
        self,
        outcome:   PhaseOutcome,
        artifacts: list[Artifact[EncodedChunk]],
        message:   str,
        presentation_anchor: str | None = None,
        tallies:   dict[str, WinnerTally] | None = None,
    ) -> EncodingPhaseResult:
        """Assemble an ``EncodingPhaseResult`` from the pair rows.

        Args:
            outcome:   The phase outcome.
            artifacts: The wanted pair rows (the winners field takes the
                       complete ones).
            message:   Human-readable summary — on ``FAILED``, the error
                       description (count plus identifiers).
            presentation_anchor: The elected presentation anchor (execute
                       path only).
            tallies:   The winners by outcome per strategy (execute and reuse
                       paths).

        Returns:
            The populated result.
        """
        return EncodingPhaseResult(
            outcome             = outcome,
            message             = message,
            winners             = [
                r for r in artifacts
                if isinstance(r.payload, EncodedChunk) and r.state == ArtifactState.COMPLETE
            ],
            tallies             = dict(tallies or {}),
            quality_labels      = dict(self.quality_labels),
            presentation_anchor = presentation_anchor,
        )

    def _execute(
        self,
        wanted:  list[Artifact[EncodedChunk]],
        dry_run: bool,
    ) -> EncodingPhaseResult:
        """Encode all pending ``(chunk, strategy)`` pairs.

        The top-level ``encoding`` span belongs to the template and therefore
        covers everything here — the ``encoding.yaml`` write, the parallel
        encode, and the post-encode re-scan. ``dry_run`` is never ``True``
        here (encoding is not a readonly-execute phase; the template previews
        instead).

        Args:
            wanted:  Wanted artifact list from ``_recover()``.
            dry_run: Unused for this phase (template guarantees ``False``).

        Returns:
            ``EncodingPhaseResult`` after encoding.
        """
        work_dir = self._deps[JobPhase].work_dir
        probe_result = self._deps[ProbePhase]

        # Resolve chunks and strategies from dependencies (non-empty —
        # ``_recover`` already raised RecoveryError otherwise).
        chunking_result     = self._deps[ChunkingPhase]
        optimization_result = self._deps[OptimizationPhase]

        chunks: list[VideoStreamChunk] = [a.payload for a in chunking_result.chunks]
        strategies = optimization_result.selected_strategies

        # Cache quality labels for downstream phases (e.g. MergePhase quality plot)
        self.quality_labels = {s.display_name(): s.codec.quality_label for s in strategies}

        presentation_targets = self._presentation_targets()

        # encoding.yaml carries the replay aggregate ONLY (no keys — Req 24):
        # a single post-success write; there is no crash-safe early write
        # because there is no key to certify mid-run.
        encoding_yaml = work_dir / EncodingPhase.SIDECAR_NAME

        # The classification stashed by ``_recover`` — the run scans
        # ``encoded/`` once; nothing writes it between the two hooks.
        assert self._pairs is not None, "recover() precedes execute() in the template"
        pairs = self._pairs

        encoder = ChunkEncoder(
            quality_measurer = QualityMeasurer(work_dir),
            work_dir          = work_dir,
            plan              = probe_result.plan,
            collector         = self._collector,
            crop_params       = probe_result.crop,
            scale             = probe_result.scale,
            probe_fingerprint = probe_result.probe_fingerprint(),
            cleanup_level     = self._deps[JobPhase].cleanup,
            visual_hash       = self._config.encoding.visual_hash,
            sampling          = self._config.measurement.sampling,
            metric_prefix     = AppMetricKey.ENCODING,
            measure_attempts  = probe_result.plan.measures_attempts,
            space_guard       = SpaceGuard(self._config.min_free_space),
        )

        pending_count  = len(pairs.pending)
        complete_count = len(chunks) * len(strategies) - pending_count
        logger.info(
            "Starting encoding: %d pair(s) to encode, %d already complete",
            pending_count, complete_count,
        )
        logger.debug("Starting bounded encoding with concurrency %d", self._config.encoding.concurrency)
        # Duration-weighted bar (Σ chunk durations × strategies): the fraction
        # and ETA track content duration; progress advances once per completed
        # pair, by that pair's duration (count-based reporting, weighted basis).
        total_seconds   = sum(c.end_timestamp - c.start_timestamp for c in chunks) * len(strategies)
        with ProgressBar(total_seconds, title="Encoding", total_count=len(chunks) * len(strategies)) as advance:
            # Pre-advance the bar for already-complete pairs (their full duration)
            for (chunk, _strategy), r in pairs.pairs.items():
                if r.state == ArtifactState.COMPLETE:
                    advance(chunk.end_timestamp - chunk.start_timestamp, AdvanceState.SKIPPED)

            try:
                enc_result = asyncio.run(
                    _encode_pairs(
                        encoder         = encoder,
                        chunks          = chunks,
                        strategies      = strategies,
                        quality_targets = presentation_targets,
                        concurrency     = self._config.encoding.concurrency,
                        collector       = self._collector,
                        phase_recovery  = pairs,
                        metric_prefix   = AppMetricKey.ENCODING,
                        advance         = advance,
                    )
                )
            except InsufficientSpaceError as exc:
                # The loud stop: one line and a FAILED phase, not one failed
                # pair per remaining chunk. In-flight attempts (executor
                # threads) finish before asyncio.run returns; their outputs
                # stay valid for the recovery on a re-run.
                logger.error("%s %s", FAILURE_SYMBOL_MINOR, exc.message)
                return self._make_result(PhaseOutcome.FAILED, [], exc.message)
            advance(0, AdvanceState.COMPLETE)

        if enc_result.failed_chunks:
            # Pair identities at ERROR severity; the phase-level closer carries
            # the outcome verdict with the counts folded into its message.
            logger.error(
                "Failed pairs: %s",
                ", ".join(
                    f"{chunk.safe_name()}/{strategy.display_name()}"
                    for chunk, strategy in enc_result.failed_chunks
                ),
            )

        # Winners come from the fresh encode result — every complete pair,
        # with freshly measured payloads (frame counts from the run itself).
        # Sorted by (chunk start, strategy) for a deterministic winners order —
        # start timestamps are the quantity itself; sorting on the formatted
        # safe name would depend on zero-padded rendering.
        winners = [
            Artifact(payload=payload, state=ArtifactState.COMPLETE)
            for payload in sorted(
                (p for ps in enc_result.encoded_chunks.values() for p in ps),
                key=lambda p: (p.chunk.start_timestamp, p.strategy.display_name()),
            )
        ]
        # The contract guard upstream guarantees consistency: the failed
        # pairs are exactly the pairs without a winner.
        failed_pairs = [
            f"{chunk.safe_name()}/{strategy.display_name()}"
            for chunk, strategy in enc_result.failed_chunks
        ]

        # Log phase summary
        complete_count = len(winners)

        if failed_pairs:
            final_rows = _pair_rows(
                work_dir, chunks, strategies,
                require_winner_sidecar = probe_result.plan.measures_attempts,
            )
            return self._make_result(
                PhaseOutcome.FAILED,
                [r for r in final_rows if r.wanted],
                f"{len(failed_pairs)} pair(s) failed: {', '.join(failed_pairs[:5])}",
            )

        # Preservation invariant: each strategy's winners tile the source —
        # per-strategy Σ winner frame counts must equal the probe count.  The
        # sums come from the end-of-run winner-sidecar scan (uniform for
        # fresh, seeded, and cache-hit winners — the composition's 0 sentinel
        # for recovered pairs is never consulted here).  A winner without a
        # persisted count (sidecar predates the field, re-measured attempt)
        # skips the check with a warning — the final-merge verification
        # remains the hard backstop.
        # The dependency walk guarantees a completed probe with a resolved stream.
        assert probe_result.stream is not None, "probe guaranteed complete by the dependency walk"
        source_total = probe_result.stream.payload.frame_count
        # No measurement facts, no sidecars — runs with unmeasured attempts
        # have no winner sidecars to scan: the limiter table, the frame-totals
        # check, and encoding.yaml all derive from the scan and stay absent;
        # merge's source-vs-merged frame verification remains the backstop.
        scan = (
            _scan_winner_sidecars(
                work_dir,
                enc_result.encoded_chunks,
                [s.display_name() for s in strategies],
                presentation_targets,
                probe_result.plan.funding,
            )
            if probe_result.plan.measures_attempts
            else None
        )
        if source_total > 0 and scan is not None:
            if not scan.frames_known:
                logger.warning(
                    "Frame-preservation check skipped: some winning attempts have "
                    "no known frame count"
                )
            else:
                violated = [
                    (name, total) for name, total in scan.frame_totals().items()
                    if total != source_total
                ]
                if violated:
                    totals  = ", ".join(f"{name}={total}" for name, total in violated)
                    details = "; ".join(
                        f"{name}: " + ", ".join(f"{cid}={n}" for cid, n in scan.frames[name])
                        for name, _ in violated
                    )
                    err = (
                        f"Frame preservation violated: per-strategy Σ winning attempts "
                        f"({totals}) != source ({source_total}). Per-chunk: {details}"
                    )
                    logger.critical(err)
                    return self._make_result(PhaseOutcome.FAILED, [], err)
                logger.debug(
                    "Frame preservation verified: per-strategy Σ winning attempts "
                    "== source == %d",
                    source_total,
                )

        # Anchor presentation (Req 59): optimization's due anchor is the
        # comparison basis; when NONE was due (the all-strategies path — no
        # test work, no measurements at optimization), the concluded scan
        # elects a presentation anchor here: the smallest-total-size
        # strategy with measured metrics. Presentation-only — never
        # persisted as a key, never a selection input, never merge's anchor
        # basis. When an anchor WAS due but no strategy carried
        # measurements, the optimization error surfaces loudly instead of a
        # silent election. Without a scan (unmeasured attempts) there is no
        # election at all — and no winner-sizes stat sweep either.
        presentation_anchor = (
            self._resolve_presentation_anchor(
                optimization_result, scan, probe_result.plan,
                winner_sizes={
                    strategy.display_name(): sum(
                        safe_stat_size(p.stream.stream.file.path) or 0
                        for p in payloads
                    )
                    for strategy, payloads in enc_result.encoded_chunks.items()
                },
            )
            if scan is not None
            else None
        )

        # The single post-success write: the winning-limiter table and the
        # winners frame totals persist so fully-reused runs resurface both
        # without re-reading every winner sidecar.  Only on full success — a
        # failed pair leaves the phase pending on rerun, which rebuilds them
        # via the processing path.
        if scan is not None:
            if scan.summaries is not None:
                self._log_limiter_summary(scan.summaries, presentation_targets)
            save_model(encoding_yaml, EncodingSidecar(
                summary = scan.summaries if scan.summaries is not None else [],
                frames  = scan.frame_totals() if scan.frames_known else {},
            ))

        # Search-mode suboptimality: every pair won, but at least one winner
        # sits below the targets (the limiter table's miss tallies). Fixed
        # runs never qualify — their anchor-target misses are a matter of
        # fact about an approximate anchor, not unmet user targets.
        tallies        = _winner_tallies(scan.summaries if scan is not None else None)
        missed_winners = sum(tally.missed for tally in tallies.values())
        search_mode    = not probe_result.plan.fixed_quality
        if enc_result.encoded_count > 0:
            outcome = (
                PhaseOutcome.SUBOPTIMAL
                if search_mode and missed_winners > 0
                else PhaseOutcome.COMPLETED
            )
        else:
            outcome = PhaseOutcome.REUSED
        detail = f"{complete_count} pair(s) complete"
        if outcome is PhaseOutcome.SUBOPTIMAL:
            detail += f", {missed_winners} winner(s) below targets"
        return self._make_result(
            outcome, winners, detail,
            presentation_anchor=presentation_anchor,
            tallies=tallies,
        )

    def _resolve_presentation_anchor(
        self,
        optimization_result: OptimizationPhaseResult,
        scan:                _WinnerScan | None,
        plan:                EncodingPlan,
        winner_sizes:        dict[str, int],
    ) -> str | None:
        """The presentation anchor for delta display (Req 59) — never a key.

        Args:
            optimization_result: The optimization phase's result (the due
                                anchor, when one was elected).
            scan:                The concluded winner scan (the measured
                                population for the fallback election).
            plan:                The run's encoding plan (compared-vs-not).
            winner_sizes:        Per-strategy Σ winner file sizes (the
                                election's ordering basis).

        Returns:
            The presentation anchor's display name, or ``None`` (searched
            runs elect nothing — their reference row is the config targets).
        """
        if not plan.fixed_quality:
            return None
        if optimization_result.anchor is not None:
            return optimization_result.anchor

        # No anchor from optimization: DUE only when the run was compared
        # (optimize on, more than one strategy) — then a missing anchor with
        # no measured strategy is an optimization error surfaced loudly,
        # never silently elected around. The uncompared case (all-strategies
        # path — no test work, no measurements at optimization) elects here:
        # the smallest-total-size strategy with measured metrics.
        compared = plan.optimize and len(plan.strategies) > 1
        measured = [
            name for name, rows in (scan.frames if scan is not None else {}).items()
            if rows
        ]
        if not measured:
            if compared:
                logger.error(
                    "An anchor was due (compared fixed run) but no strategy "
                    "carried measurements — the anchor is missing (optimization "
                    "error); no silent election."
                )
            return None
        anchor = min(measured, key=lambda name: winner_sizes.get(name, 0))
        logger.info("Presentation anchor (elected at the winner scan): %s", anchor)
        return anchor

# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------
