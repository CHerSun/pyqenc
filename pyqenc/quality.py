"""
Quality measurement and quality adjustment for the encoding pipeline.

This module provides quality measurement against targets and the quality
search for iterative encoding optimization.
"""
# CHerSun 2026

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from enum import Enum
from pathlib import Path
from typing import ClassVar, NamedTuple

from pyqenc.constants import MIN_READINGS_AFTER_SKIP
from pyqenc.models import CropParams, FundingPolicy, QualityTarget, join_filter_chain
from pyqenc.quality_metrics import (
    MeasuredMetrics,
    MetricMap,
    MetricStatKey,
    MetricType,
    TargetedMetrics,
)
from pyqenc.utils.ffmpeg_runner import (
    FFmpegInput,
    FFmpegRequest,
    FFmpegRunResult,
    ProgressCallback,
    run_ffmpeg_async,
)

logger = logging.getLogger(__name__)


def effective_sampling(frames: int, config_sampling: int) -> int:
    """The per-chunk sampling honoring the VMAF reading floor.

    The largest sampling factor not above *config_sampling* that leaves at
    least ``MIN_READINGS_AFTER_SKIP + 1`` scored readings on a chunk of
    *frames* frames — the ``+1`` absorbs the first VMAF reading excluded
    from the statistics (``skip_first_reading``). Chunks too short to reach
    the floor at any sampling measure every frame (``1``) and simply carry
    fewer readings; ``frames <= 0`` (no known count) behaves the same.

    Args:
        frames:          The chunk's frame count.
        config_sampling: The configured sampling factor (``measurement.sampling``).

    Returns:
        The effective sampling factor for the chunk (always >= 1).
    """
    return max(1, min(config_sampling, (frames - 1) // MIN_READINGS_AFTER_SKIP))


async def run_metrics(
    metrics:           Iterable[MetricType],
    distorted:         FFmpegInput,
    reference:         FFmpegInput,
    crop_distorted:    CropParams,
    crop_reference:    CropParams,
    scale_distorted:   tuple[int, int] | None,
    scale_reference:   tuple[int, int] | None,
    use_gpu:           bool,
    sampling:          int,
    output_prefix:     str,
    cwd:               Path | None             = None,
    progress_callback: ProgressCallback | None = None,
    output_extension:  str | None              = None,
    fps:               float | None            = None,
) -> FFmpegRunResult:
    """Build and run a single ffmpeg pass computing all requested metrics simultaneously.

    Uses ``split[]`` to fan decoded frames to multiple metric filters in one process,
    saving the cost of repeated video decoding.  PSNR and SSIM branches apply
    ``select='not(mod(n,sampling))'`` when ``sampling > 1``
    (``MetricInfo.subsample_via_filter == True``).  VMAF uses ``n_subsample``
    internally.  VIF is always embedded in the VMAF pass via ``feature=name=vif``
    and is not a separate branch.

    ffmpeg is run with ``cwd`` set to the distorted file's directory (or an
    explicit override) so that ``output_prefix`` can be a plain UUID-based
    filename with no path separators or special characters.

    Args:
        metrics:           Metrics to compute.  VIF is automatically included when
                           VMAF is present (or when VIF is requested, VMAF is added).
        distorted:         The distorted (encoded) video as a runner input —
                           attempts are read whole.
        reference:         The reference video as a runner input — a chunk
                           window arrives as ``chunk.as_input()`` (per-input
                           ``-ss``/``-t``), so the window is fully bound to the
                           input and the output timeline starts at ~0.
        crop_distorted:    Crop parameters for the distorted input.
        crop_reference:   Crop parameters for the reference input.
        scale_distorted:  Explicit output dimensions to scale the distorted
                           input to (``None`` = no scaling).
        scale_reference:  Explicit output dimensions to scale the reference
                           input to (``None`` = no scaling). Explicit
                           dimensions per side, never width-auto: quantized
                           heights can diverge from an auto height by a pixel
                           and framesync hard-fails on dimension mismatch.
        use_gpu:           Use GPU-accelerated VMAF (``libvmaf_cuda``).
        sampling:          Frame subsampling factor (1 = every frame).
        output_prefix:     Simple filename prefix (no path separators) for metric
                           output files written relative to ``cwd``.
        cwd:               Working directory for the ffmpeg process.  Defaults to
                           the parent directory of ``distorted``.
        progress_callback: Optional ``(frame, out_time_seconds)`` callable
                           invoked once per completed progress block.
        output_extension:  Override the default file extension for metric output
                           files (e.g. ``".tmp"``).
        fps:               The true average frame rate of BOTH inputs, when
                           known. The index-based re-timing substitutes it
                           numerically so both grids are identical regardless
                           of what the containers declare (mkvmerge-written
                           finals have been observed declaring 500/21 for a
                           24000/1001 stream). ``None`` falls back to each
                           input's self-declared ``FRAME_RATE``.  When ``None``, each
                           branch's metric output takes the metric's own
                           ``log_extension``.

    Returns:
        ``FFmpegRunResult`` with returncode, success, stderr_lines, and frame_count.

    Raises:
        ValueError: If ``metrics`` is empty after deduplication.
    """
    if cwd is None:
        cwd = distorted.path.parent

    # Deduplicate and ensure VMAF is present when VIF is requested
    active: set[MetricType] = set(metrics)
    if not active:
        raise ValueError("run_metrics: metrics set is empty")
    if MetricType.VIF in active:
        active.add(MetricType.VMAF)

    # Independent branches: VIF is not a branch (embedded in VMAF)
    branches: list[MetricType] = [m for m in MetricType if m in active and m != MetricType.VIF]
    n_branches = len(branches)

    crop_d     = crop_distorted.to_ffmpeg_filter()   # "" when empty — the filter exists iff it changes pixels
    crop_r     = crop_reference.to_ffmpeg_filter()
    scale_d    = f"scale={scale_distorted[0]}:{scale_distorted[1]}" if scale_distorted else ""
    scale_r    = f"scale={scale_reference[0]}:{scale_reference[1]}" if scale_reference else ""

    # The re-timing rate: the caller-known truth when available (both inputs
    # are the same content), else each input's self-declared rate.
    retime_rate = repr(fps) if fps is not None else "FRAME_RATE"

    # Re-time both inputs to exact index-based CFR before the metric filters.
    # framesync (the dualinput core of psnr/ssim/libvmaf) pairs frames by PTS,
    # and the two inputs' ms-rounded timestamp grids can carry different
    # rounding phases, making framesync duplicate/skip a frame where they
    # diverge.  setpts=N/(FRAME_RATE*TB) rewrites PTS to the frame index on
    # both sides, so pairing is index-perfect.  The rewrite computes in the
    # input's own time base, so one common time base goes first: an attempt is
    # Matroska (1/1000) while a source keeps its container's, and the same
    # frame index would land on different instants on the two sides — each
    # frame then scores against a neighbour's.
    retime = f"settb=AVTB,setpts=N/({retime_rate}*TB)"
    if n_branches == 1:
        # No split needed — single branch uses [main]/[ref] directly
        sel = f"select='not(mod(n,{sampling}))',{retime}" if (
            sampling > 1 and branches[0].info.subsample_via_filter
        ) else retime
        f_dist = f"[0:v]{join_filter_chain([crop_d, scale_d, sel])}[main]"
        f_ref  = f"[1:v]{join_filter_chain([crop_r, scale_r, sel])}[ref]"
        branch_labels_d = ["main"]
        branch_labels_r = ["ref"]
    else:
        # Split into N branches; each branch gets its own label
        split_labels_d = "".join(f"[d{i}]" for i in range(n_branches))
        split_labels_r = "".join(f"[r{i}]" for i in range(n_branches))
        f_dist_base = f"[0:v]{join_filter_chain([crop_d, scale_d, f'split={n_branches}{split_labels_d}'])}"
        f_ref_base  = f"[1:v]{join_filter_chain([crop_r, scale_r, f'split={n_branches}{split_labels_r}'])}"

        # Per-branch select/setpts
        branch_parts_d: list[str] = []
        branch_parts_r: list[str] = []
        branch_labels_d = []
        branch_labels_r = []
        for i, branch in enumerate(branches):
            label_d = f"main{i}"
            label_r = f"ref{i}"
            if sampling > 1 and branch.info.subsample_via_filter:
                sel = f"select='not(mod(n,{sampling}))',{retime}"
                branch_parts_d.append(f"[d{i}]{sel}[{label_d}]")
                branch_parts_r.append(f"[r{i}]{sel}[{label_r}]")
            else:
                branch_parts_d.append(f"[d{i}]{retime}[{label_d}]")
                branch_parts_r.append(f"[r{i}]{retime}[{label_r}]")
            branch_labels_d.append(label_d)
            branch_labels_r.append(label_r)

        f_dist = f_dist_base + ";" + ";".join(branch_parts_d)
        f_ref  = f_ref_base  + ";" + ";".join(branch_parts_r)

    metric_filters: list[str] = []
    for i, branch in enumerate(branches):
        ld = branch_labels_d[i]
        lr = branch_labels_r[i]
        if branch == MetricType.VMAF:
            lib: str     = "libvmaf_cuda" if use_gpu else "libvmaf"
            options: str = "" if use_gpu else "n_threads=4:"
            if sampling > 1:
                options += f"n_subsample={sampling}:"
            ext = output_extension if output_extension is not None else branch.info.log_extension
            metric_filters.append(
                f"[{ld}][{lr}]{lib}={options}"
                f"log_path={output_prefix}{branch.safe_name()}{ext}:log_fmt=json:feature=name=vif"
            )
        elif branch == MetricType.SSIM:
            ext = output_extension if output_extension is not None else branch.info.log_extension
            metric_filters.append(
                f"[{ld}][{lr}]ssim=stats_file={output_prefix}{branch.safe_name()}{ext}"
            )
        elif branch == MetricType.PSNR:
            ext = output_extension if output_extension is not None else branch.info.log_extension
            metric_filters.append(
                f"[{ld}][{lr}]psnr=stats_file={output_prefix}{branch.safe_name()}{ext}"
            )

    filter_complex = f"{f_dist};{f_ref};" + ";".join(metric_filters)

    request = FFmpegRequest(
        inputs         = [distorted, reference],
        output_args    = (),
        filter_complex = filter_complex,
    )
    return await run_ffmpeg_async(request, progress_callback=progress_callback, cwd=cwd)


@dataclass
class QualityLogs:
    """Artifacts generated during quality measurement.

    All log paths point to ``.tmp``-suffixed files during their lifetime —
    they are never renamed to canonical names.  Each file is deleted
    immediately after successful parsing by the quality measurer.

    Attributes:
        psnr_log:  Path to PSNR ``.tmp`` log file, or ``None`` if not generated.
        ssim_log:  Path to SSIM ``.tmp`` log file, or ``None`` if not generated.
        vmaf_json: Path to VMAF ``.tmp`` JSON file, or ``None`` if not generated.
        vif_log:   Path to VIF ``.tmp`` log file, or ``None`` if not generated.
        plot:      Path to unified metrics PNG plot, or ``None`` before plotting.
    """

    psnr_log:  Path | None = None
    ssim_log:  Path | None = None
    vmaf_json: Path | None = None
    vif_log:   Path | None = None
    plot:      Path | None = None


@dataclass
class QualityMeasurement:
    """The measured facts of one quality measurement (no verdict — Req 51-53).

    Verdicts are decisions computed live from ``metrics`` against whatever
    reference the caller holds (e.g. :meth:`QualitySearch.verdict`);
    nothing here compares against foreign state.

    Attributes:
        metrics:     The full measured set — one flat map over the
                     metric-statistic pairs (the measurer's shared quantile
                     step produces it from the per-frame values).
        logs:        The transient metric logs/paths (``QualityLogs``).
        frame_count: Frames of the measured (encoded) file, from the measure
                     run's own progress — the file's count observed by its
                     most recent whole-file decode. The measure run reads the
                     attempt whole and subsampling only reduces scoring, so
                     this is exact; ``0`` = not determined by this run.
    """

    metrics:     MeasuredMetrics
    logs:        QualityLogs
    frame_count: int


# ---------------------------------------------------------------------------
# Scoring helpers
# ---------------------------------------------------------------------------

# Soft-target funding policy (spec 2026-12-08 soft-target-funding; scale and
# maximum moved to config 2026-12-11) — the budget aggregation kind remains a
# developer-adjustable constant; the numeric knobs live in
# ``encoding.funding_scale`` / ``encoding.funding_max`` and arrive here only
# via the plan's :class:`~pyqenc.models.FundingPolicy`. The cost needs no
# aggregation of its own: a soft target judged on its shifted value (spec
# 2026-12-20 budget-shifted-soft-targets) passes exactly when its own miss
# fits the budget, which is the largest miss fitting it.
_FUNDING_BUDGET = "min"    # vouchers -> budget: mean | min | max | metricmax | sum
# Sign carrier for a passing attempt whose surpluses sum to exactly zero.
_MIN_PASS_SCORE = 1e-9


def _surplus_span(target: QualityTarget) -> float:
    """The span a passing target's surplus is measured against for funding.

    ``min(comparison_range, metric max - bar)`` — the leftover range above
    the bar once that is narrower than the comparison range.  ``0.0`` for a
    bar at or above the metric maximum: nothing can sit above it, so
    nothing funds.
    """
    info = target.identity.metric.info
    return max(min(info.comparison_range, info.lossless_value - target.value), 0.0)


def _funding_budget(vouchers: Mapping[MetricStatKey, float], funding: FundingPolicy) -> float:
    """Aggregate per-target vouchers into the funding budget.

    The scale multiplies the aggregation first; the maximum caps the scaled
    value — the cap is the absolute bound on the normalized budget, never a
    value the scale can lift.
    """
    if not vouchers:
        return 0.0
    if _FUNDING_BUDGET == "metricmax":
        best: dict[MetricType, float] = {}
        for identity, contribution in vouchers.items():
            metric = identity.metric
            best[metric] = max(best.get(metric, 0.0), contribution)
        aggregated = sum(best.values())
    else:
        values   = list(vouchers.values())
        if _FUNDING_BUDGET == "mean":
            aggregated = sum(values) / len(values)
        elif _FUNDING_BUDGET == "min":
            aggregated = min(values)
        elif _FUNDING_BUDGET == "max":
            aggregated = max(values)
        elif _FUNDING_BUDGET == "sum":
            aggregated = sum(values)
        else:
            raise ValueError(f"Unknown _FUNDING_BUDGET kind: {_FUNDING_BUDGET}")
    return min(aggregated * funding.scale, funding.maximum)


def _shifted_metrics(
    metrics:         TargetedMetrics,
    quality_targets: list[QualityTarget],
    funding:         FundingPolicy,
) -> tuple[TargetedMetrics, float]:
    """The attempt's metrics with every soft target raised by its budget.

    The budget is read from the measured values — the smallest voucher of the
    passing hard targets over :func:`_surplus_span`, scaled and capped — and
    is expressed in each soft target's own points
    (``budget × comparison_range``). A soft target judged as hard on its
    shifted value passes exactly when its miss fits the budget, so the
    funded verdict, the crossing the search interpolates and early acceptance
    all read one set of values.

    Args:
        metrics:         The targeted metric subset, already normalized.
        quality_targets: Quality targets to evaluate against.
        funding:         The run's funding policy (scale + maximum).

    Returns:
        The shifted metrics and the budget they were raised by; the measured
        metrics themselves and ``0.0`` when no target is soft.
    """
    if not any(target.soft for target in quality_targets):
        return metrics, 0.0

    vouchers: dict[MetricStatKey, float] = {}
    for target in quality_targets:
        if target.soft:
            continue
        info    = target.identity.metric.info
        deficit = info.deficit(metrics[target.identity], target.value)
        if deficit >= 0.0:
            span = _surplus_span(target)
            vouchers[target.identity] = deficit / span if span > 0.0 else 0.0
    budget = _funding_budget(vouchers, funding)

    soft = {target.identity for target in quality_targets if target.soft}
    return TargetedMetrics({
        key: value + budget * key.metric.info.comparison_range if key in soft else value
        for key, value in metrics.items()
    }), budget


class _Judgement(NamedTuple):
    """One attempt's complete judging, computed in a single pass.

    Attributes:
        score:          The signed composite score (see ``_score_attempt``).
        funded_misses:  ``(target, raw shortfall)`` for every soft target that
                        misses on its measured value — the funding candidates
                        the score then admits or rejects by budget.
        shifted:        The metrics every target was judged on as hard: the
                        measured ones with each soft target raised by the
                        attempt's budget (:func:`_shifted_metrics`).
    """

    score:          float
    funded_misses:  list[tuple[QualityTarget, float]]
    shifted:        TargetedMetrics


def _judge_attempt(
    metrics:         TargetedMetrics,
    quality_targets: list[QualityTarget],
    funding:         FundingPolicy,
) -> _Judgement:
    """Judge one attempt in a single pass: the score, the funded misses and
    the shifted values.

    Every target is judged as hard on its shifted value — a hard target on
    its measured value, a soft target on its measured value raised by the
    attempt's budget in the metric's points. The decision core every verdict
    readout derives from: the funded verdict, the crossing the search
    interpolates and early acceptance all live on these values and nowhere
    else. Only passing hard targets feed the budget, each with its surplus
    over :func:`_surplus_span`; a passing soft target never does.

    Args:
        metrics:         The targeted metric subset, already normalized.
        quality_targets: Quality targets to evaluate against.
        funding:         The run's funding policy (scale + maximum).

    Returns:
        The judgement.

    Raises:
        ValueError: If any target identity is absent from *metrics*.
    """
    # Validate all keys are present up front.
    for target in quality_targets:
        if target.identity not in metrics:
            raise ValueError(
                f"Missing metric key '{target.identity.display_name()}' in metrics. "
                f"Available keys: {[key.display_name() for key in metrics]}"
            )
    if not quality_targets:
        return _Judgement(0.0, [], metrics)  # no targets: trivially met (early acceptance)

    shifted, _budget = _shifted_metrics(metrics, quality_targets, funding)

    fail_score   = 0.0
    pass_score   = 0.0
    any_fail     = False
    margins:   list[tuple[float, float]] = []  # (distance to bar, acceptance_delta)
    funded:    list[tuple[QualityTarget, float]] = []  # soft misses

    for target in quality_targets:
        info = target.identity.metric.info

        measured    = info.deficit(metrics[target.identity], target.value)
        deficit     = info.deficit(shifted[target.identity], target.value)
        normalized  = deficit / info.comparison_range

        logger.debug(
            "_judge_attempt: %s actual=%.4f shifted=%.4f target=%.4f deficit=%.4f normalized=%.6f",
            target.identity.display_name(), metrics[target.identity], shifted[target.identity],
            target.value, deficit, normalized,
        )

        if deficit >= 0.0:
            pass_score += normalized
            margins.append((deficit, info.acceptance_delta))
        else:
            fail_score += normalized
            any_fail    = True
        if target.soft and measured < 0.0:
            funded.append((target, -measured))

    if any_fail:
        return _Judgement(fail_score, funded, shifted)

    # Early acceptance: the tightest target is within its acceptance_delta of
    # its bar — no further search can meaningfully improve. For a funded soft
    # target that distance is the leftover budget in its points.
    tightest_margin, tightest_delta = min(margins) if margins else (float("inf"), 0.0)
    if tightest_margin <= tightest_delta:
        return _Judgement(0.0, funded, shifted)

    return _Judgement(pass_score if pass_score > 0.0 else _MIN_PASS_SCORE, funded, shifted)


def _score_attempt(
    metrics:         TargetedMetrics,
    quality_targets: list[QualityTarget],
    funding:         FundingPolicy,
) -> float:
    """Compute a signed composite score for an encoding attempt.

    Metrics must be already normalized (post ``MetricInfo.normalize``), as stored
    in sidecars.  No normalization is performed here.

    Returns a float encoding both pass/fail and distance from the sweet spot.
    Every target is judged as hard on its shifted value — a soft target's
    measured value raised by the attempt's budget in the metric's points
    (spec 2026-12-20 budget-shifted-soft-targets) — so a soft target passes
    exactly when its miss fits the budget (spec 2026-12-08 soft-target-funding):
    - ``0.0``: early acceptance — the attempt passes and the tightest target
      sits within its ``acceptance_delta`` of its bar.  Only the tightest
      constraint is checked — a large surplus on other metrics does not block
      early exit.
    - Positive: the attempt passes — hard targets all met and every soft
      miss funded.  Value is ``sum(shifted surplus / comparison_range)`` over
      the targets.
    - Negative: at least one target fails — a hard miss or a soft miss whose
      cost exceeds the budget.  Value is ``sum(shifted deficit /
      comparison_range)`` over the failing targets.

    ``abs(score)`` measures distance from the sweet spot — closest to zero = best attempt.

    Args:
        metrics:         The targeted metric subset, already normalized.
        quality_targets: Quality targets to evaluate against.
        funding:         The run's funding policy (scale + maximum).

    Returns:
        Signed float score.

    Raises:
        ValueError: If any target identity is absent from *metrics*.
    """
    return _judge_attempt(metrics, quality_targets, funding).score


# ---------------------------------------------------------------------------
# Verdict taxonomy
# ---------------------------------------------------------------------------

class QualityVerdict(Enum):
    """The actionable outcome of judging a measured set against targets.

    The full subset of results a consumer may act on — every pass/fund/miss
    decision anywhere in the pipeline is a :meth:`QualitySearch.verdict`
    readout, never a re-derivation.

    Attributes:
        PASS:   Every target met strictly.
        FUNDED: Hard targets met and every soft miss funded by the passing
                hard targets' surpluses (spec 2026-12-08 soft-target-funding).
        MISS:   A hard miss, a soft miss the budget does not cover, or a
                target missing from the measured set.
    """

    PASS   = "pass"
    FUNDED = "funded"
    MISS   = "miss"


# ---------------------------------------------------------------------------
# Quality search
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Attempt:
    """One recorded attempt of a quality search.

    Attributes:
        metrics: The attempt's targeted metric subset, already normalized.
        shifted: The values every target was judged on as hard — ``metrics``
                 with each soft target raised by the attempt's budget; the
                 values the search interpolates.
        score:   The composite score from ``_score_attempt``: positive when
                 every target passes, negative when one fails.
    """

    metrics: TargetedMetrics
    shifted: TargetedMetrics
    score:   float


class QualitySearch:
    """The per-chunk quality search: walks a codec's quality range attempt by
    attempt toward the winner.

    Attempts live on the granularity grid between the better and the worse
    endpoint and are handled as integer depths from the better endpoint (a
    larger depth is a lower quality).  After every recorded attempt the search
    decides its mode from the records alone and estimates the next point:

    - 2-point mode — a bracket step between a passing and a failing attempt
      (the earliest target crossing), a same-side step (a crossing
      extrapolated beyond the nearest attempt), or the single back-step once
      the better endpoint itself has failed;
    - 3-point mode — every attempt fails and the best attempt is interior:
      the 3-point step from the best attempt and its two neighbours.

    A proposal is always an untried grid point inside the range, never farther
    than one max step from the last attempt.  ``record()`` returns ``None``
    once the search is done and keeps doing so.

    Args:
        quality_better:   Better-quality boundary (codec range start, e.g. CRF 0).
        quality_worse:    Worse-quality boundary (codec range end, e.g. CRF 51).
        quality_targets:  Quality targets to meet.
        granularity:      Minimum step size as a ``Decimal``.  Must be > 0.
        funding:          The run's funding policy (scale + maximum).
        quality_max_step: Optional maximum absolute step size per ``record()`` call.

    Raises:
        ValueError: If ``granularity <= 0``.
    """

    _TOWARD_WORSE:          ClassVar[int]   = 1
    """Depth sign of a step toward the worse endpoint."""
    _TOWARD_BETTER:         ClassVar[int]   = -1
    """Depth sign of a step toward the better endpoint."""
    _BETTER_ENDPOINT_DEPTH: ClassVar[int]   = 0
    """The depth of the better endpoint, the origin the depths are counted from."""
    _ONE_STEP:              ClassVar[int]   = 1
    """One granularity step: two adjacent attempts, a single gap."""
    _THREE_POINT_ATTEMPTS:  ClassVar[int]   = 3
    """Recorded attempts a decision from three points needs at least."""
    _HALF:                  ClassVar[float] = 0.5
    """Half of the leftover (opening step) and of a distance (midpoints)."""
    _VERTEX_TOLERANCE:      ClassVar[float] = 0.5
    """Distance in steps within which a parabola vertex is the best attempt itself."""

    def __init__(
        self,
        quality_better:   Decimal,
        quality_worse:    Decimal,
        quality_targets:  list[QualityTarget],
        granularity:      Decimal,
        funding:          FundingPolicy,
        quality_max_step: Decimal | None = None,
    ) -> None:
        if granularity <= 0:
            raise ValueError(f"granularity must be > 0, got {granularity}")

        self._funding:           FundingPolicy        = funding
        self._targets:           list[QualityTarget] = list(quality_targets)
        self._granularity:       Decimal             = granularity
        self._lower_endpoint:    Decimal             = min(quality_better, quality_worse)
        self._worse_depth:       int                 = self._index_of(max(quality_better, quality_worse))
        self._better_index:      int                 = self._index_of(quality_better)
        self._depth_sign:        int                 = (
            self._TOWARD_WORSE
            if self._index_of(quality_worse) >= self._better_index
            else self._TOWARD_BETTER
        )
        self._max_steps:         int | None          = (
            None if quality_max_step is None
            else max(
                self._ONE_STEP,
                int((quality_max_step / granularity).to_integral_value(rounding=ROUND_FLOOR)),
            )
        )
        self._attempts_by_depth: dict[int, _Attempt] = {}
        self._accepted_depth:    int | None          = None
        self._back_step_taken:   bool                = False
        self._finished:          bool                = False

    # ------------------------------------------------------------------
    # Recording and reported state
    # ------------------------------------------------------------------

    def record(self, quality: Decimal, metrics: TargetedMetrics) -> Decimal | None:
        """Record one attempt and return the next quality to try.

        The attempt is scored against the targets and kept.  ``None`` comes
        back when the attempt is early-accepted (score ``0.0``) or when no
        step applies any more; from then on every call returns ``None`` and
        records nothing.

        Args:
            quality: Quality value used for this attempt: a grid point of
                     the range that was not recorded before.
            metrics: The attempt's targeted metric subset.

        Returns:
            Next quality value (quantized ``Decimal``), or ``None`` when the
            search is done.

        Raises:
            ValueError:      If a target's metric-statistic pair is absent
                             from *metrics*; nothing is recorded then.
            AssertionError:  If *quality* is already recorded, is not a grid
                             point or lies outside the range.
        """
        if self._finished:
            return None

        depth = self._depth_of(quality)
        assert self._BETTER_ENDPOINT_DEPTH <= depth <= self._worse_depth, (
            f"quality {quality} lies outside the quality range"
        )
        assert depth not in self._attempts_by_depth, f"quality {quality} was already recorded"
        try:
            judgement = _judge_attempt(metrics, self._targets, self._funding)
        except ValueError as error:
            raise ValueError(f"QualitySearch: quality {quality}: {error}") from error
        score = judgement.score

        self._attempts_by_depth[depth] = _Attempt(metrics, judgement.shifted, score)
        if score == 0.0:
            self._accepted_depth = depth
            self._finished       = True
            logger.debug("QualitySearch: early acceptance at quality %s", quality)
            return None

        next_quality = self._next_quality()
        if next_quality is None:
            self._finished = True
        return next_quality

    @property
    def attempts(self) -> int:
        """Total number of ``record()`` calls that recorded an attempt."""
        return len(self._attempts_by_depth)

    @property
    def best_quality(self) -> Decimal | None:
        """The winner's quality, or ``None`` before any ``record()`` call.

        The winner is the early-accepted attempt; otherwise the passing
        attempt with the smallest score, among equals the one nearest the
        worse endpoint; otherwise the best failing attempt.
        """
        best_depth = self._best_depth()
        return None if best_depth is None else self._quality_at(best_depth)

    @property
    def best_metrics(self) -> TargetedMetrics | None:
        """Targeted metrics associated with ``best_quality``.

        ``None`` before any ``record()`` call.
        """
        best_depth = self._best_depth()
        return None if best_depth is None else self._attempts_by_depth[best_depth].metrics

    @property
    def best_targets_met(self) -> bool:
        """``True`` when the winner passes every target."""
        best_depth = self._best_depth()
        return best_depth is not None and self._attempts_by_depth[best_depth].score >= 0.0

    @staticmethod
    def find_worst_target(
        metrics:         TargetedMetrics,
        quality_targets: list[QualityTarget],
    ) -> tuple[QualityTarget, float, float] | None:
        """Find the worst-performing target and return it with its deficit and actual value.

        "Worst" means the smallest ``MetricInfo.deficit(actual, target)`` — i.e. the
        target with the least surplus (or largest deficit).

        Args:
            metrics:         The attempt's targeted metric subset.
            quality_targets: The targets the metrics are judged against.

        Returns:
            ``(worst_target, worst_deficit, worst_actual)`` or ``None`` when no
            target has a valid result in *metrics*.
        """
        worst_deficit: float               = float("inf")
        worst_target:  QualityTarget | None = None
        worst_actual:  float               = 0.0

        for target in quality_targets:
            actual = metrics.get(target.identity)
            if actual is None:
                continue
            info    = target.identity.metric.info
            deficit = info.deficit(actual, target.value)
            if deficit < worst_deficit:
                worst_deficit = deficit
                worst_target  = target
                worst_actual  = actual

        if worst_target is None:
            return None
        return worst_target, worst_deficit, worst_actual

    @staticmethod
    def verdict(
        metrics:         MetricMap,
        quality_targets: list[QualityTarget],
        funding:         FundingPolicy,
    ) -> QualityVerdict:
        """The verdict taxonomy's single point of truth.

        Hard targets must pass and the budget must cover every soft miss
        (spec 2026-12-08 soft-target-funding) — the same rule the search
        scorer applies, exposed for every live verdict (encoding attempt
        lines, the winner scan, merge). A target whose identity is missing from
        *metrics* counts as failed.

        Args:
            metrics:         The full measured set.
            quality_targets: The targets to judge against.
            funding:         The run's funding policy (scale + maximum).

        Returns:
            The verdict — ``PASS``, ``FUNDED``, or ``MISS``.
        """
        if any(metrics.get(target.identity) is None for target in quality_targets):
            return QualityVerdict.MISS
        narrowed = metrics.narrowed_to(t.identity for t in quality_targets)
        judgement = _judge_attempt(narrowed, quality_targets, funding)
        if judgement.score < 0.0:
            return QualityVerdict.MISS
        return QualityVerdict.FUNDED if judgement.funded_misses else QualityVerdict.PASS

    # ------------------------------------------------------------------
    # Point selection
    # ------------------------------------------------------------------

    def _next_quality(self) -> Decimal | None:
        """The next quality by decision mode, or ``None`` when the search is done."""
        passing_depths = [
            depth for depth, attempt in self._attempts_by_depth.items() if attempt.score > 0.0
        ]
        if passing_depths:
            return self._step_from_passing(passing_depths)

        # Every attempt fails: walk toward the better endpoint until it is recorded.
        if self._BETTER_ENDPOINT_DEPTH not in self._attempts_by_depth:
            return self._same_side_step(self._TOWARD_BETTER)
        if self._in_three_point_mode():
            return self._three_point_step()
        # 2-point mode with the better endpoint recorded: the one back-step, then done.
        if self._back_step_taken:
            logger.debug("QualitySearch: done — every attempt fails and the back-step was taken")
            return None
        self._back_step_taken = True
        return self._back_step()

    def _step_from_passing(self, passing_depths: list[int]) -> Decimal | None:
        """The next quality while at least one attempt passes.

        A bracket step toward the nearest failing attempt above the best
        passing one, a same-side step toward the worse endpoint while no
        attempt fails above it, or ``None``.

        Args:
            passing_depths: Depths of the recorded passing attempts.
        """
        passing_depth = max(passing_depths)
        failing_above = [
            depth for depth, attempt in self._attempts_by_depth.items()
            if depth > passing_depth and attempt.score < 0.0
        ]
        if failing_above:
            failing_depth = min(failing_above)
            if failing_depth - passing_depth <= self._ONE_STEP:
                logger.debug(
                    "QualitySearch: done — %s passes and %s fails on adjacent grid points",
                    self._quality_at(passing_depth), self._quality_at(failing_depth),
                )
                return None
            return self._bracket_step(passing_depth, failing_depth)

        if self._worse_depth in self._attempts_by_depth:
            logger.debug("QualitySearch: done — the worse endpoint itself passes")
            return None
        return self._same_side_step(self._TOWARD_WORSE)

    def _in_three_point_mode(self) -> bool:
        """Whether at least three attempts are recorded and the best one is not the
        better endpoint — read while every attempt fails and the better endpoint
        is recorded."""
        best_depth = self._best_depth()
        return (
            best_depth is not None
            and best_depth != self._BETTER_ENDPOINT_DEPTH
            and len(self._attempts_by_depth) >= self._THREE_POINT_ATTEMPTS
        )

    def _bracket_step(self, passing_depth: int, failing_depth: int) -> Decimal | None:
        """The bracket step.

        The untried grid point between a passing and a failing attempt nearest
        the earliest crossing: among the targets that fail at the failing
        attempt, the crossing nearest the passing one — on the shifted values
        the attempts were judged on.

        Args:
            passing_depth: Depth of the passing attempt.
            failing_depth: Depth of the failing attempt above it.

        Returns:
            Next quality value, or ``None`` when no grid point is reachable.
        """
        passing_metrics = self._attempts_by_depth[passing_depth].shifted
        failing_metrics  = self._attempts_by_depth[failing_depth].shifted
        crossings: list[tuple[float, QualityTarget]] = []
        for target in self._targets:
            info            = target.identity.metric.info
            surplus_at_pass = info.deficit(passing_metrics[target.identity], target.value)
            deficit_at_fail = info.deficit(failing_metrics[target.identity], target.value)
            if deficit_at_fail >= 0.0:
                continue    # this target passes at the failing attempt too
            crossings.append((
                passing_depth
                + (surplus_at_pass / (surplus_at_pass - deficit_at_fail))
                * (failing_depth - passing_depth),
                target,
            ))
        assert crossings, "a failing attempt has at least one target below its value"

        crossing, crossing_target = min(
            crossings, key=lambda item: abs(item[0] - passing_depth)
        )
        next_quality = self._propose(crossing, passing_depth, failing_depth)
        logger.debug(
            "QualitySearch: bracket step between %s (pass) and %s (miss): "
            "earliest crossing %.2f (%s) -> %s",
            self._quality_at(passing_depth), self._quality_at(failing_depth),
            self._estimated_quality(crossing), crossing_target.identity.display_name(), next_quality,
        )
        return next_quality

    def _same_side_step(self, direction: int) -> Decimal | None:
        """The same-side step toward the endpoint in *direction*.

        Called while that endpoint is not recorded and no attempt of the
        other side lies beyond the attempts of this side.  With a single
        attempt (the opening step) the estimate is half of the leftover, at
        least one step.  With two or more it is the crossing extrapolated
        beyond the nearest attempt — the nearest crossing toward the worse
        endpoint, where the first failing target ends the walk; the farthest
        toward the better endpoint, where every target must pass.  A flat or
        reversed curve gives no crossing: the endpoint itself is the estimate.

        Args:
            direction: ``_TOWARD_WORSE`` or ``_TOWARD_BETTER``.

        Returns:
            Next quality value, or ``None`` when no grid point is reachable.
        """
        toward_worse  = direction == self._TOWARD_WORSE
        edge_depth    = self._worse_depth if toward_worse else self._BETTER_ENDPOINT_DEPTH
        side_depths   = sorted(
            (depth for depth, attempt in self._attempts_by_depth.items()
             if (attempt.score > 0.0) == toward_worse),
            key = lambda depth: -direction * depth,    # nearest the endpoint first
        )
        nearest_depth = side_depths[0]
        leftover      = (edge_depth - nearest_depth) * direction
        opening       = len(side_depths) == 1
        crossing      = (
            None if opening
            else self._crossing_beyond(
                side_depths[1], nearest_depth, farthest=not toward_worse,
            )
        )
        if crossing is not None:
            estimate = crossing
            reason   = f"crossing {self._estimated_quality(crossing):.2f}"
        elif opening:
            estimate = nearest_depth + direction * max(
                self._ONE_STEP, min(leftover, leftover * self._HALF),
            )
            reason   = "half of the leftover"
        else:
            estimate = nearest_depth + direction * leftover
            reason   = "no usable crossing, the endpoint itself"

        next_quality = self._propose(
            estimate, min(nearest_depth, edge_depth), max(nearest_depth, edge_depth),
        )
        logger.debug(
            "QualitySearch: %s step toward the %s endpoint from %s: %s -> %s",
            "opening" if opening else "same-side",
            "worse" if toward_worse else "better",
            self._quality_at(nearest_depth), reason, next_quality,
        )
        return next_quality

    def _crossing_beyond(
        self,
        previous_depth: int,
        nearest_depth:  int,
        *,
        farthest:       bool,
    ) -> float | None:
        """The crossing of a straight line through two same-side attempts, extended
        beyond the nearest one.

        Every target whose signed distance to its value has the same sign at
        both attempts and lies nearer to zero at the nearest one votes.

        Args:
            previous_depth: The farther attempt from the endpoint walked to.
            nearest_depth:  The nearer one; the crossing lies beyond it.
            farthest:       Whether to return the crossing farthest from the
                            nearest attempt (toward the better endpoint) rather
                            than the nearest one.

        Returns:
            The crossing's depth, or ``None`` when no target gives one.
        """
        previous_metrics = self._attempts_by_depth[previous_depth].shifted
        nearest_metrics  = self._attempts_by_depth[nearest_depth].shifted
        crossing_depths: list[float] = []
        for target in self._targets:
            info             = target.identity.metric.info
            previous_deficit = info.deficit(previous_metrics[target.identity], target.value)
            nearest_deficit  = info.deficit(nearest_metrics[target.identity], target.value)
            span             = previous_deficit - nearest_deficit
            if span == 0.0:
                continue
            crossing_fraction = previous_deficit / span
            if crossing_fraction <= 1.0:
                continue    # the crossing does not lie beyond the nearest attempt
            crossing_depths.append(
                previous_depth + crossing_fraction * (nearest_depth - previous_depth)
            )
        if not crossing_depths:
            return None
        if farthest:
            return max(crossing_depths, key=lambda crossing: abs(crossing - nearest_depth))
        return min(crossing_depths, key=lambda crossing: abs(crossing - nearest_depth))

    def _back_step(self) -> Decimal | None:
        """The back-step: the untried grid point nearest the midpoint between the
        better endpoint and its nearest recorded attempt.

        Returns:
            Next quality value, or ``None`` when the better endpoint is the
            only recorded attempt or no grid point is reachable.
        """
        inner_depths = [
            depth for depth in self._attempts_by_depth if depth > self._BETTER_ENDPOINT_DEPTH
        ]
        if not inner_depths:
            logger.debug(
                "QualitySearch: done — the better endpoint is the only attempt and it fails",
            )
            return None

        nearest_depth = min(inner_depths)
        next_quality  = self._propose(
            nearest_depth * self._HALF, self._BETTER_ENDPOINT_DEPTH, nearest_depth,
        )
        logger.debug(
            "QualitySearch: back-step: midpoint between %s and %s -> %s",
            self._quality_at(self._BETTER_ENDPOINT_DEPTH),
            self._quality_at(nearest_depth), next_quality,
        )
        return next_quality

    def _three_point_step(self) -> Decimal | None:
        """The 3-point step: from the best failing attempt and its two neighbours.

        The parabola vertex while the parabola through the three scores is
        concave; otherwise the midpoint of the larger gap beside the best
        attempt, the gap toward the better endpoint when the gaps are equal.

        Returns:
            Next quality value, or ``None`` when the search is done: no
            recorded attempt on one side of the best, both gaps single steps,
            the vertex at the best attempt, or no grid point reachable.
        """
        best_depth   = self._best_depth()
        assert best_depth is not None, "3-point mode holds three recorded attempts"
        lower_depths = [depth for depth in self._attempts_by_depth if depth < best_depth]
        upper_depths = [depth for depth in self._attempts_by_depth if depth > best_depth]
        if not lower_depths or not upper_depths:
            logger.debug(
                "QualitySearch: done — the best failing attempt has no recorded neighbour on one side",
            )
            return None
        lower_depth, upper_depth = max(lower_depths), min(upper_depths)
        if upper_depth - lower_depth <= 2 * self._ONE_STEP:
            logger.debug("QualitySearch: done — both gaps beside the best attempt are single steps")
            return None

        attempts     = self._attempts_by_depth
        lower_score  = attempts[lower_depth].score
        best_score   = attempts[best_depth].score
        upper_score  = attempts[upper_depth].score
        left_gap, right_gap = best_depth - lower_depth, upper_depth - best_depth
        left_slope          = (best_score - lower_score) / left_gap
        curvature           = (
            (upper_score - best_score) / right_gap - left_slope
        ) / (upper_depth - lower_depth)
        if curvature < 0.0:    # concave: the parabola has a maximum
            vertex = (lower_depth + best_depth) * self._HALF - left_slope / (2 * curvature)
            if abs(vertex - best_depth) < self._VERTEX_TOLERANCE:
                logger.debug("QualitySearch: done — the parabola vertex is at the best attempt")
                return None
            if lower_depth < vertex < upper_depth:
                next_quality = self._propose(vertex, lower_depth, upper_depth)
                logger.debug(
                    "QualitySearch: 3-point step on %s, %s, %s: parabola vertex %.2f -> %s",
                    self._quality_at(lower_depth), self._quality_at(best_depth),
                    self._quality_at(upper_depth),
                    self._estimated_quality(vertex), next_quality,
                )
                return next_quality

        if left_gap >= right_gap:
            gap_from, gap_to = lower_depth, best_depth
        else:
            gap_from, gap_to = best_depth, upper_depth
        next_quality = self._propose((gap_from + gap_to) * self._HALF, gap_from, gap_to)
        logger.debug(
            "QualitySearch: 3-point step on %s, %s, %s: the larger gap %s..%s -> %s",
            self._quality_at(lower_depth), self._quality_at(best_depth),
            self._quality_at(upper_depth),
            self._quality_at(gap_from), self._quality_at(gap_to), next_quality,
        )
        return next_quality

    def _propose(self, estimate: float, depth_from: int, depth_to: int) -> Decimal | None:
        """The untried grid point of ``[depth_from, depth_to]`` nearest *estimate*,
        among equals the one nearer the worse endpoint, within one max step of
        the last recorded attempt.

        When the interval holds no such point, the nearest untried point of
        the max-step window is taken instead.

        Args:
            estimate:    The estimated depth.
            depth_from:  Lower bound of the interval.
            depth_to:    Upper bound of the interval.

        Returns:
            Next quality value, or ``None`` when no grid point is reachable.
        """
        candidates = [
            depth for depth in range(depth_from, depth_to + 1)
            if depth not in self._attempts_by_depth and self._within_max_step(depth)
        ]
        if not candidates:
            candidates = [
                depth for depth in self._max_step_window()
                if depth not in self._attempts_by_depth
            ]
        if not candidates:
            logger.debug("QualitySearch: done — no untried grid point is reachable")
            return None
        return self._quality_at(
            min(candidates, key=lambda depth: (abs(depth - estimate), -depth))
        )

    # ------------------------------------------------------------------
    # The grid
    # ------------------------------------------------------------------

    def _index_of(self, quality: Decimal) -> int:
        """The grid index of *quality* counted from the lower endpoint (the nearest step)."""
        return int(
            ((quality - self._lower_endpoint) / self._granularity).to_integral_value()
        )

    def _depth_of(self, quality: Decimal) -> int:
        """The depth of a recorded *quality*: its grid index counted from the better
        endpoint, signed toward the worse one.

        Asserts that *quality* is a grid point: the encoding loop records only
        what the search proposed.
        """
        steps = (quality - self._lower_endpoint) / self._granularity
        assert steps == steps.to_integral_value(), (
            f"quality {quality} is not a grid point of granularity {self._granularity}"
        )
        return (int(steps) - self._better_index) * self._depth_sign

    def _quality_at(self, depth: int) -> Decimal:
        """The quality value of a grid *depth*."""
        index = self._better_index + depth * self._depth_sign
        return (self._lower_endpoint + index * self._granularity).quantize(self._granularity)

    def _estimated_quality(self, estimate: float) -> float:
        """An estimated depth as a quality value, for the log lines."""
        return float(self._lower_endpoint) + (
            self._better_index + estimate * self._depth_sign
        ) * float(self._granularity)

    def _best_depth(self) -> int | None:
        """The winner's depth, or ``None`` before any ``record()`` call.

        The early-accepted attempt; otherwise the passing attempt with the
        smallest score, among equals the one nearest the worse endpoint;
        otherwise the failing attempt with the highest score, among equals
        the one nearest the better endpoint.
        """
        if self._accepted_depth is not None:
            return self._accepted_depth
        passing_depths = [
            depth for depth, attempt in self._attempts_by_depth.items() if attempt.score > 0.0
        ]
        if passing_depths:
            return min(
                passing_depths,
                key=lambda depth: (self._attempts_by_depth[depth].score, -depth),
            )
        if not self._attempts_by_depth:
            return None
        return max(
            self._attempts_by_depth,
            key=lambda depth: (self._attempts_by_depth[depth].score, -depth),
        )

    def _last_depth(self) -> int:
        """The depth of the most recently recorded attempt."""
        return next(reversed(self._attempts_by_depth))

    def _within_max_step(self, depth: int) -> bool:
        """Whether *depth* lies at most one max step from the last recorded attempt."""
        return (
            self._max_steps is None
            or abs(depth - self._last_depth()) <= self._max_steps
        )

    def _max_step_window(self) -> range:
        """The grid points within one max step of the last recorded attempt.

        The whole grid when no max step is configured.
        """
        if self._max_steps is None:
            return range(self._BETTER_ENDPOINT_DEPTH, self._worse_depth + self._ONE_STEP)
        last_depth = self._last_depth()
        return range(
            max(self._BETTER_ENDPOINT_DEPTH, last_depth - self._max_steps),
            min(self._worse_depth, last_depth + self._max_steps) + self._ONE_STEP,
        )
