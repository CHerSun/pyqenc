"""Public API for the quality-based encoding pipeline.

This module provides the main entry points for programmatic access to the pipeline.
All functions accept a fully assembled ``AppConfig`` together with the volatile
per-run parameters (``source``, ``work_dir``, ``force``, ``cleanup``,
``no_metrics``, ``dry_run``).  Config assembly — including CLI overrides — is
always the caller's responsibility; this module never loads or patches config
internally.

Each public function drives exactly one *target* phase via the :class:`Runner`
and returns a uniform :class:`RunResult`.  The runner runs only the target
phase; dependency execution happens inside the phases — each phase's
``_ensure_dependencies`` calls ``dep.run()`` on every upstream phase that has
not yet produced a result, so the full dependency chain is executed
automatically (not merely scanned).

Run-level concerns — the metrics collector lifecycle (incremental flush during
the run, final flush on success, flush on failure) and ``finalize`` broadcast —
are owned by the :class:`Runner`.  This module never flushes metrics or
registers collectors itself; it only builds the run-scoped collector and hands
it to the runner.
"""
# CHerSun 2026

import asyncio
import logging
from pathlib import Path

from pyqenc.app_config import AppConfig
from pyqenc.app_metrics import AppMetricsCollector, NoOpAppMetricsCollector, YamlAppMetricsCollector
from pyqenc.constants import DEFAULT_SCREENSHOT_COUNT
from pyqenc.models import CleanupLevel, CropParams, EncodingPlan, ScaleSpec
from pyqenc.phase import Phase, PhaseRegistry, dependency_closure
from pyqenc.phases.audio import AudioPhase
from pyqenc.phases.chunking import ChunkingPhase
from pyqenc.phases.encoding import EncodingPhase
from pyqenc.phases.extraction import ExtractionPhase
from pyqenc.phases.job import JobPhase
from pyqenc.phases.measure import MeasureResult, _parse_duration, run_measure
from pyqenc.phases.merge import MergePhase
from pyqenc.phases.optimization import OptimizationPhase
from pyqenc.phases.probe import ProbePhase
from pyqenc.runner import Runner, RunResult
from pyqenc.utils.long_path import LongPath

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal shared driver
# ---------------------------------------------------------------------------

def _validate_run_configuration(plan: EncodingPlan | None, cleanup: CleanupLevel) -> None:
    """Plan-boundary construction validation: run-configuration contradictions.

    A fixed-quality run under ``--cleanup`` is a contradiction, not a phase
    skip (Req 55): the attempts in ``encoding/`` are the re-derivation
    substrate for fixed re-runs — cleanup deletes them, and winners alone
    cannot re-derive after a value change or interruption, so an interrupted
    run resumed under cleanup would re-encode completed chunks. Stopped at
    the run boundary, before any work.

    Args:
        plan:    The run's resolved encoding plan (``None`` for audio-only
                 closures — no fixed run exists there).
        cleanup: The requested artifact retention policy.

    Raises:
        ValueError: On a contradicting (plan, cleanup) combination.
    """
    if plan is not None and plan.fixed_quality and cleanup >= CleanupLevel.INTERMEDIATE:
        raise ValueError(
            f"Fixed-quality run refuses cleanup level {cleanup.name} "
            f"(>= INTERMEDIATE): attempts in encoding/ are the re-derivation "
            f"substrate for fixed re-runs — cleanup deletes them, and winners "
            f"alone cannot re-derive after a value change or interruption, so "
            f"an interrupted run resumed under cleanup would re-encode "
            f"completed chunks. Re-run without --cleanup."
        )


def _build_registry(
    config:      AppConfig,
    plan:        EncodingPlan | None,
    source:      Path,
    work_dir:    Path,
    force:       bool,
    cleanup:     CleanupLevel,
    no_metrics:  bool,
    collector:   AppMetricsCollector,
    crop_params: CropParams | None = None,
    materialize: bool              = False,
    *,
    terminals:   tuple[type[Phase], ...],
) -> PhaseRegistry:
    """Construct the phase objects for a run and wire their dependencies.

    The registry contains exactly ``dependency_closure(terminals)`` — the
    static ``DEPENDS_ON`` declarations alone decide membership and
    construction order; there is no hand-curated phase list and no omission
    special case. ``video_required`` is not a parameter: it is DERIVED here
    (the closure reaching the video chain) and forwarded to
    ``ExtractionPhase``, which uses it for the timestamps artifact and the
    video artifact row's want — the video stream's material components that
    audio-only runs must not touch.

    ``JobPhase`` receives all volatile per-run parameters (``source``,
    ``work_dir``, ``force``, ``cleanup``, ``no_metrics``) as plain kwargs and
    stores them on ``JobPhaseResult`` so all downstream phases can read them
    via ``self._deps[JobPhase]``.  ``ProbePhase`` — constructed only
    when the closure reaches it — additionally receives the run's ``plan``,
    carrying it on its result as the video chain's entry context; an
    audio-only closure contains no Probe and needs no plan at all.  All other
    phases are constructed with only ``(config, registry,
    collector=collector)`` — they never receive volatile args directly.

    The registry is a plain ``dict`` keyed by phase *class* (not instance),
    preserving insertion order (Python 3.7+).

    Args:
        config:      Full validated application configuration.
        plan:        The run's resolved encoding plan
                     (:meth:`AppConfig.build_encoding_plan` output); may be
                     ``None`` only when the closure contains no Probe.
        source:      Resolved path to the source video file.
        work_dir:    Working directory for all pipeline artifacts.
        force:       When ``True``, wipe existing artifacts before running.
        cleanup:     Artifact retention policy applied after encoding.
        no_metrics:  When ``True``, skip writing ``metrics.yaml`` files.
        collector:   Metrics collector injected into every phase constructor.
        crop_params: Optional manual crop override forwarded to ``ProbePhase``
                     (video chain only); ``None`` falls back to cached value
                     in ``probe.yaml``, then auto-detection.
        terminals:   The run's terminal phase classes, in drive order — the
                     closure input that defines the registry.

    Returns:
        A ``PhaseRegistry`` (ordered dict) mapping each phase class to its
        constructed instance. Iterating the values yields phases in
        topological (construction) order.
    """
    # The video chain: everything downstream of extraction that consumes
    # video-derived materials. A closure reaching any of these means the run
    # requires the video stream's material components.
    video_chain: frozenset[type[Phase]] = frozenset(
        {ProbePhase, ChunkingPhase, OptimizationPhase, EncodingPhase, MergePhase},
    )
    order = dependency_closure(terminals)
    video_required = not video_chain.isdisjoint(order)

    registry: PhaseRegistry = {}
    for cls in order:
        if cls is JobPhase:
            # JobPhase receives all volatile kwargs — it stores them on
            # JobPhaseResult so downstream phases can access them via
            # _deps[JobPhase].
            registry[cls] = JobPhase(
                config,
                registry,
                source    = source,
                work_dir  = work_dir,
                force     = force,
                cleanup   = cleanup,
                no_metrics = no_metrics,
                collector = collector,
            )
        elif cls is ExtractionPhase:
            registry[cls] = ExtractionPhase(
                config,
                registry,
                video_required = video_required,
                materialize    = materialize,
                collector      = collector,
            )
        elif cls is ProbePhase:
            # crop_params is forwarded here (not to JobPhase) so ProbePhase
            # owns crop detection and manual overrides. The plan is the video
            # chain's entry context; a registry containing Probe always
            # carries it.
            assert plan is not None, "video registry carries the plan"
            registry[cls] = ProbePhase(
                config,
                registry,
                crop_params = crop_params,
                collector   = collector,
                plan        = plan,
            )
        else:
            registry[cls] = cls(config, registry, collector=collector)
    return registry


def _drive(
    config:   AppConfig,
    plan:     EncodingPlan | None,
    source:   Path,
    work_dir: Path,
    targets:  tuple[type[Phase], ...],
    *,
    force:          bool,
    cleanup:        CleanupLevel,
    no_metrics:     bool,
    dry_run:        bool,
    crop_params:    CropParams | None = None,
    materialize:    bool              = False,
) -> RunResult:
    """Build the registry and drive the terminal phases via the :class:`Runner`.

    Constructs the run-scoped metrics collector and phase registry, then hands
    both to a :class:`Runner` that runs the ``targets`` in order.  The registry
    is the dependency closure of the terminals; the video-need flag is derived
    from that closure inside ``_build_registry`` (never hand-set here).
    Dependency execution happens inside the phases — a shared dependency
    reached by several terminals runs once; the metrics lifecycle and
    ``finalize`` broadcast are owned by the runner.

    Args:
        config:         Fully assembled application configuration.
        source:         Resolved path to the source video file.
        work_dir:       Working directory for all pipeline artifacts.
        targets:        The terminal phase classes to run, in drive order.
        force: Permission for destructive invalidation effects this
               run when ``True`` (Req 35a: the flag alone wipes nothing;
               each phase's own fatal-band condition consumes it).
        cleanup:        Artifact retention policy for intermediate files.
        no_metrics:     When ``True``, use a no-op collector (no ``metrics.yaml``).
        dry_run:        Report only — no files written.
        crop_params:    Optional manual crop override; ``None`` falls back to
                        cached value in ``probe.yaml``, then auto-detection.

    Returns:
        ``RunResult`` summarising the run.

    Raises:
        FileNotFoundError: If source video does not exist.
    """
    if not source.exists():
        raise FileNotFoundError(f"Source video not found: {source}")

    _validate_run_configuration(plan, cleanup)

    work_dir = LongPath(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    collector = (
        NoOpAppMetricsCollector()
        if no_metrics
        else YamlAppMetricsCollector(work_dir=work_dir, force_wipe=force)
    )

    registry = _build_registry(
        config,
        plan,
        source,
        work_dir,
        force,
        cleanup,
        no_metrics,
        collector,
        crop_params,
        materialize,
        terminals=targets,
    )

    runner = Runner(
        registry         = registry,
        targets          = targets,
        collector        = collector,
        work_dir         = work_dir,
        cleanup          = cleanup,
        no_metrics       = no_metrics,
    )
    return runner.run(dry_run=dry_run)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run_pipeline(
    config:   AppConfig,
    plan:     EncodingPlan,
    source:   Path,
    work_dir: Path,
    *,
    force:       bool             = False,
    cleanup:     CleanupLevel     = CleanupLevel.NONE,
    no_metrics:  bool             = False,
    dry_run:     bool             = True,
    crop_params: CropParams | None = None,
) -> RunResult:
    """Execute the complete end-to-end pipeline (all phases) up to ``MergePhase``.

    Drives the terminals ``(AudioPhase, MergePhase)`` in that order — the
    fast audio work completes before the slow encode chain begins — and every
    upstream phase is executed as a dependency inside the phases.

    Args:
        config:      Fully assembled application configuration.
        plan:        The run's resolved encoding plan
                     (:meth:`AppConfig.build_encoding_plan` output).
        source:      Resolved path to the source video file.
        work_dir:    Working directory for all pipeline artifacts.
        force: Permission for destructive invalidation effects this
               run when ``True`` (Req 35a: the flag alone wipes nothing;
               each phase's own fatal-band condition consumes it).
        cleanup:     Artifact retention policy for intermediate files.
        no_metrics:  When ``True``, skip writing ``metrics.yaml``.
        dry_run:     If ``True``, only report what would be done (default: ``True``).
        crop_params: Optional manual crop override; ``None`` falls back to
                     cached value in ``probe.yaml``, then auto-detection.

    Returns:
        ``RunResult`` with the run summary.

    Raises:
        FileNotFoundError: If source video does not exist.
        ValueError:        If configuration is invalid.
        PermissionError:   If working directory is not writable.
    """
    return _drive(
        config,
        plan,
        source,
        work_dir,
        (AudioPhase, MergePhase),
        force          = force,
        cleanup        = cleanup,
        no_metrics     = no_metrics,
        dry_run        = dry_run,
        crop_params    = crop_params,
    )


def extract_streams(
    config:   AppConfig,
    source:   Path,
    work_dir: Path,
    *,
    force:       bool             = False,
    cleanup:     CleanupLevel     = CleanupLevel.NONE,
    no_metrics:  bool             = False,
    dry_run:     bool             = False,
    crop_params: CropParams | None = None,
    materialize: bool             = False,
) -> RunResult:
    """Run the pipeline up to and including the extraction phase.

    Drives ``(ExtractionPhase,)``; all upstream phases are executed (not merely
    scanned) as dependencies inside the phases.  No encoding plan is taken or
    built — the extraction closure contains no Probe and must not depend on
    the video configuration being resolvable.  With ``materialize=True`` the
    pass-through video and audio streams are materialized as real files under
    ``extracted/`` (the `extract` command's mode).

    Args:
        config:      Fully assembled application configuration.
        source:      Resolved path to the source video file.
        work_dir:    Working directory (same as used by ``run_pipeline``).
        force: Permission for destructive invalidation effects this
               run when ``True`` (Req 35a: the flag alone wipes nothing;
               each phase's own fatal-band condition consumes it).
        cleanup:     Artifact retention policy for intermediate files.
        no_metrics:  When ``True``, skip writing ``metrics.yaml``.
        dry_run:     Report only — no files written.
        crop_params: Optional manual crop override; ``None`` falls back to
                     cached value in ``probe.yaml``, then auto-detection.

    Returns:
        ``RunResult`` with the run summary.

    Raises:
        FileNotFoundError: If source video does not exist.
    """

    return _drive(
        config,
        None,
        source,
        work_dir,
        (ExtractionPhase,),
        force          = force,
        cleanup        = cleanup,
        no_metrics     = no_metrics,
        dry_run        = dry_run,
        crop_params    = crop_params,
        materialize    = materialize,
    )


def chunk_video(
    config:   AppConfig,
    plan:     EncodingPlan,
    source:   Path,
    work_dir: Path,
    *,
    force:       bool             = False,
    cleanup:     CleanupLevel     = CleanupLevel.NONE,
    no_metrics:  bool             = False,
    dry_run:     bool             = False,
    crop_params: CropParams | None = None,
) -> RunResult:
    """Run the pipeline up to and including the chunking phase.

    Drives ``ChunkingPhase``; all upstream phases are executed (not merely
    scanned) as dependencies inside the phases.

    Args:
        config:      Fully assembled application configuration.
        source:      Resolved path to the source video file.
        work_dir:    Working directory (same as used by ``run_pipeline``).
        force: Permission for destructive invalidation effects this
               run when ``True`` (Req 35a: the flag alone wipes nothing;
               each phase's own fatal-band condition consumes it).
        cleanup:     Artifact retention policy for intermediate files.
        no_metrics:  When ``True``, skip writing ``metrics.yaml``.
        dry_run:     Report only — no files written.
        crop_params: Optional manual crop override; ``None`` falls back to
                     cached value in ``probe.yaml``, then auto-detection.

    Returns:
        ``RunResult`` with the run summary.

    Raises:
        FileNotFoundError: If source video does not exist.
        ValueError:        If scene threshold or min scene length is invalid.
    """

    return _drive(
        config,
        plan,
        source,
        work_dir,
        (ChunkingPhase,),
        force          = force,
        cleanup        = cleanup,
        no_metrics     = no_metrics,
        dry_run        = dry_run,
        crop_params    = crop_params,
    )


def process_audio(
    config:   AppConfig,
    source:   Path,
    work_dir: Path,
    *,
    force:      bool         = False,
    cleanup:    CleanupLevel = CleanupLevel.NONE,
    no_metrics: bool         = False,
    dry_run:    bool         = False,
) -> RunResult:
    """Run the pipeline up to and including the audio processing phase.

    Drives ``AudioPhase`` against the audio closure (Job → Extraction →
    Audio; the walk never reaches ``ProbePhase`` or the video chain, and the
    derived video-need is ``False``). No encoding plan is taken or built —
    the audio pass must not depend on
    the video configuration being resolvable. All upstream phases are
    executed (not merely scanned) as dependencies inside the phases.

    Args:
        config:     Fully assembled application configuration.
        source:     Resolved path to the source video file.
        work_dir:   Working directory (same as used by ``run_pipeline``).
        force: Permission for destructive invalidation effects this
               run when ``True`` (Req 35a: the flag alone wipes nothing;
               each phase's own fatal-band condition consumes it).
        cleanup:    Artifact retention policy for intermediate files.
        no_metrics: When ``True``, skip writing ``metrics.yaml``.
        dry_run:    Report only — no files written.

    Returns:
        ``RunResult`` with the run summary.

    Raises:
        FileNotFoundError: If source video does not exist.
    """

    return _drive(
        config,
        None,
        source,
        work_dir,
        (AudioPhase,),
        force          = force,
        cleanup        = cleanup,
        no_metrics     = no_metrics,
        dry_run        = dry_run,
    )


def encode_chunks(
    config:   AppConfig,
    plan:     EncodingPlan,
    source:   Path,
    work_dir: Path,
    *,
    force:       bool             = False,
    cleanup:     CleanupLevel     = CleanupLevel.NONE,
    no_metrics:  bool             = False,
    dry_run:     bool             = False,
    crop_params: CropParams | None = None,
) -> RunResult:
    """Run the pipeline up to and including the encoding phase.

    Drives ``EncodingPhase``; all upstream phases are executed (not merely
    scanned) as dependencies inside the phases.

    Args:
        config:      Fully assembled application configuration.
        source:      Resolved path to the source video file.
        work_dir:    Working directory (same as used by ``run_pipeline``).
        force: Permission for destructive invalidation effects this
               run when ``True`` (Req 35a: the flag alone wipes nothing;
               each phase's own fatal-band condition consumes it).
        cleanup:     Artifact retention policy for intermediate files.
        no_metrics:  When ``True``, skip writing ``metrics.yaml``.
        dry_run:     Report only — no files written.
        crop_params: Optional manual crop override; ``None`` falls back to
                     cached value in ``probe.yaml``, then auto-detection.

    Returns:
        ``RunResult`` with the run summary.

    Raises:
        FileNotFoundError: If source video does not exist.
        ValueError:        If strategies or quality targets are invalid.
    """

    return _drive(
        config,
        plan,
        source,
        work_dir,
        (EncodingPhase,),
        force          = force,
        cleanup        = cleanup,
        no_metrics     = no_metrics,
        dry_run        = dry_run,
        crop_params    = crop_params,
    )


def merge_final(
    config:   AppConfig,
    plan:     EncodingPlan,
    source:   Path,
    work_dir: Path,
    *,
    force:       bool             = False,
    cleanup:     CleanupLevel     = CleanupLevel.NONE,
    no_metrics:  bool             = False,
    dry_run:     bool             = False,
    crop_params: CropParams | None = None,
) -> RunResult:
    """Run the pipeline up to and including the merge phase.

    Drives ``(MergePhase,)``; all upstream phases are executed (not merely
    scanned) as dependencies inside the phases.  Callers needing the final
    output paths can read them from ``RunResult.output_files``.

    Args:
        config:      Fully assembled application configuration.
        source:      Resolved path to the source video file.
        work_dir:    Working directory (same as used by ``run_pipeline``).
        force: Permission for destructive invalidation effects this
               run when ``True`` (Req 35a: the flag alone wipes nothing;
               each phase's own fatal-band condition consumes it).
        cleanup:     Artifact retention policy for intermediate files.
        no_metrics:  When ``True``, skip writing ``metrics.yaml``.
        dry_run:     Report only — no files written.
        crop_params: Optional manual crop override; ``None`` falls back to
                     cached value in ``probe.yaml``, then auto-detection.

    Returns:
        ``RunResult`` with the run summary (final paths in ``output_files``).

    Raises:
        FileNotFoundError: If source video does not exist.
    """
    return _drive(
        config,
        plan,
        source,
        work_dir,
        (MergePhase,),
        force          = force,
        cleanup        = cleanup,
        no_metrics     = no_metrics,
        dry_run        = dry_run,
        crop_params    = crop_params,
    )


def measure_quality(
    source_video:             Path,
    work_dir:                 Path,
    sampling:                 int,
    concurrency:              int,
    distorted_videos:         list[Path]        | None = None,
    crop_params:              CropParams | None = None,
    screenshot_count:         int | None        = DEFAULT_SCREENSHOT_COUNT,
    screenshot_interval:      str | None        = None,
    scale:                    ScaleSpec | None  = None,
    screenshot_include_edges: bool              = False,
    measure:                  bool              = True,
) -> MeasureResult:
    """Measure quality metrics between a source and one or more encoded videos.

    Computes VMAF, SSIM, and PSNR metrics for each distorted video, writes a
    measurement sidecar YAML per distorted video, generates a quality graph
    per distorted video, and captures screenshots from the source (once,
    shared positions) and each distorted video.

    Screenshots-only mode — no distorted videos, or ``measure=False`` —
    captures every listed video's screenshots and nothing else.

    Screenshot positions are computed from the source video's frame count and
    exact rational FPS using integer frame arithmetic — no float drift.

    All outputs are written under ``work_dir/measure/``.

    Args:
        source_video:             Path to the reference (original) video file.
        work_dir:                 Working directory. Outputs go under ``work_dir/measure/``.
        distorted_videos:         Paths to encoded/distorted videos to measure. Pass an
                                  empty list to run in screenshots-only mode.
        crop_params:              Crop parameters applied to the source during metric
                                  computation. Pass ``None`` to auto-load from
                                  ``job.yaml`` in ``work_dir`` if present; pass an
                                  empty ``CropParams`` to explicitly disable cropping.
        sampling:                 Frame subsampling factor (≥1).
        concurrency:              Maximum videos processed simultaneously (≥1).
        screenshot_count:         Screenshots to capture from each video (≥1, default 20).
                                  In interval mode, acts as a cap on the total count.
        screenshot_interval:      Interval string between screenshots in interval mode
                                  (e.g. ``"30s"``, ``"5m"``). ``None`` = count mode
                                  (evenly spaced across full duration).
        scale:                    The measuring scale request (``--scale`` +
                                  ``--scale-mode``); ``None`` = no scaling.
        screenshot_include_edges: When True, include frame 0 and the last frame in
                                  screenshot positions (count mode only).
        measure:                  Whether the distorted videos are measured.
                                  ``False`` runs in screenshots-only mode.

    Returns:
        ``MeasureResult`` containing source screenshots directory and per-distorted-video
        results (none in screenshots-only mode).

    Raises:
        FileNotFoundError: If ``source_video`` or any path in ``distorted_videos`` does not exist.
        ValueError:        If ``screenshot_count`` < 1.
    """

    if not source_video.exists():
        raise FileNotFoundError(f"Source video not found: {source_video}")

    work_dir = LongPath(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    parsed_interval: float | None = None
    if screenshot_interval is not None:
        parsed_interval = _parse_duration(screenshot_interval)

    return asyncio.run(run_measure(
        source_video             = source_video,
        distorted_videos         = distorted_videos or [],
        work_dir                 = work_dir,
        crop_params              = crop_params,
        sampling                 = sampling,
        concurrency              = concurrency,
        scale                    = scale,
        screenshot_count         = screenshot_count,
        screenshot_interval      = parsed_interval,
        screenshot_include_edges = screenshot_include_edges,
        measure                  = measure,
    ))


__all__ = [
    "chunk_video",
    "encode_chunks",
    "extract_streams",
    "measure_quality",
    "merge_final",
    "process_audio",
    "run_pipeline",
]
