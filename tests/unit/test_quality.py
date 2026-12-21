"""Unit tests for quality measurement and the quality search."""

import itertools
from collections.abc import Callable
from decimal import Decimal
from typing import ClassVar

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pyqenc.constants import MIN_READINGS_AFTER_SKIP
from pyqenc.models import CodecConfig, FundingPolicy, QualityTarget
from pyqenc.quality import QualitySearch, QualityVerdict, _score_attempt, effective_sampling
from pyqenc.quality_metrics import MetricStatKey, MetricType, TargetedMetrics


def _tm(**pairs: float) -> TargetedMetrics:
    """Build a targeted map from sidecar-form keys (``_tm(vmaf-min=96.0)``)."""
    return TargetedMetrics({MetricStatKey.parse(key): value for key, value in pairs.items()})


_VMAF_MIN = "vmaf-min"
_PSNR_MIN = "psnr-min"
_BETTER   = Decimal("6")     # an x265-like range: the lower quality value is the better one
_WORSE    = Decimal("30")
_GRAN     = Decimal("0.5")
_START    = Decimal("18.0")
_MAX_ATTEMPTS = 60           # above the 49 grid points of the range: a search that never ends fails here

FUNDING = FundingPolicy(scale=1.0, maximum=1.0)
"""The tests' funding policy — identity values.
"""


def _target(key: str, value: float) -> QualityTarget:
    return QualityTarget(identity=MetricStatKey.parse(key), value=value)


def _search(
    *targets:     QualityTarget,
    max_step:     Decimal | None = None,
    better:       Decimal = _BETTER,
    worse:        Decimal = _WORSE,
) -> QualitySearch:
    """A search over the default test range with the given targets."""
    return QualitySearch(
        quality_better   = better,
        quality_worse    = worse,
        quality_targets  = list(targets),
        granularity      = _GRAN,
        funding          = FUNDING,
        quality_max_step = max_step,
    )


def _drive(
    search:    QualitySearch,
    metrics_at: Callable[[Decimal], TargetedMetrics],
    start:     Decimal = _START,
) -> list[Decimal | None]:
    """Record the attempt at *start* and every proposed quality thereafter.

    Returns what each ``record()`` call proposed, in order; the last one is
    ``None``.
    """
    outcomes:  list[Decimal | None] = []
    quality:   Decimal               = start
    for _ in range(_MAX_ATTEMPTS):
        proposed = search.record(quality, metrics_at(quality))
        outcomes.append(proposed)
        if proposed is None:
            return outcomes
        quality = proposed
    pytest.fail(f"the search did not finish within {_MAX_ATTEMPTS} attempts")


class TestQualitySearch:
    """The quality search through ``record()`` and its reported state.

    Validates: spec 2026-12-05 quality-search, Requirements 1–11.
    """

    # ------------------------------------------------------------------
    # Happy paths
    # ------------------------------------------------------------------

    def test_happy_path_linear_curve_converges_on_its_boundary(self) -> None:
        """A straight quality curve ends on its exact boundary: the winner is
        the highest passing quality.

        Bug prevented: a winner below the highest passing quality (a larger
        file for no quality), or a search that stops before the passing and
        the failing attempt are adjacent.  ``vmaf = 111.45 - 1.25 * CRF``
        crosses the target 95 between CRF 13.0 and 13.5.
        """
        def metrics(crf: Decimal) -> TargetedMetrics:
            return _tm(vmaf_min=111.45 - 1.25 * float(crf))

        search = _search(_target(_VMAF_MIN, 95.0))

        assert _drive(search, metrics) == [
            Decimal("12.0"), Decimal("13.0"), Decimal("13.5"), None,
        ]
        assert search.best_quality == Decimal("13.0")
        assert search.best_targets_met is True
        assert search.attempts == 4
        assert search.best_metrics is not None
        assert search.best_metrics[_target(_VMAF_MIN, 95.0).identity] == pytest.approx(95.2)

    def test_happy_path_pass_then_miss_follows_the_failing_target(self) -> None:
        """After a pass, the next point follows the earliest crossing of the
        targets that fail at the miss.

        Bug prevented: the jump next to the first miss.  The target with the
        least surplus at the passing point (psnr-min) still passes at the
        miss, so its line points beyond the miss: following it lands one step
        below the miss (CRF 17.5), four steps from the winner.  vmaf-min fails
        at the miss and crosses at CRF 13.04.
        """
        def metrics(crf: Decimal) -> TargetedMetrics:
            return _tm(
                vmaf_min=111.45 - 1.25 * float(crf),
                psnr_min=46.0 - 0.05 * float(crf),
            )

        search = _search(_target(_VMAF_MIN, 95.0), _target(_PSNR_MIN, 45.0))

        assert _drive(search, metrics) == [
            Decimal("12.0"), Decimal("13.0"), Decimal("13.5"), None,
        ]
        assert search.best_quality == Decimal("13.0")
        assert search.best_targets_met is True

    def test_happy_path_passing_curve_walks_to_the_worse_endpoint(self) -> None:
        """While every attempt passes, the search walks to the worse endpoint
        and stops there.

        Bug prevented: a search that keeps stepping inside the range after the
        worse endpoint passed, or one that stops short of it.  ``vmaf =
        100 - 0.1 * CRF`` passes everywhere.
        """
        def metrics(crf: Decimal) -> TargetedMetrics:
            return _tm(vmaf_min=100.0 - 0.1 * float(crf))

        search = _search(_target(_VMAF_MIN, 95.0))

        assert _drive(search, metrics) == [Decimal("24.0"), Decimal("30.0"), None]
        assert search.best_quality == Decimal("30.0")
        assert search.best_targets_met is True

    def test_happy_path_flat_curve_takes_the_endpoint_and_the_smallest_passing_file(self) -> None:
        """Identical metrics at every quality: the endpoint in one step, and
        the endpoint as the winner.

        Bug prevented: a flat curve sent the search halving its way to the
        endpoint (7 attempts instead of 3), and the winner stayed the first
        passing point — a larger file at identical quality.
        """
        search = _search(_target(_VMAF_MIN, 95.0))

        assert _drive(search, lambda crf: _tm(vmaf_min=97.0)) == [
            Decimal("24.0"), Decimal("30.0"), None,
        ]
        assert search.best_quality == Decimal("30.0")
        assert search.best_targets_met is True

    def test_happy_path_failing_curve_takes_the_back_step_then_the_three_point_step(self) -> None:
        """A curve that fails everywhere except in a narrow band next to the
        better endpoint.

        Bug prevented: the band is missed.  The better endpoint itself fails,
        so the search takes its one back-step; that attempt fails too but
        scores above the endpoint, which makes the best attempt interior —
        the next decision is the 3-point step, and its parabola vertex lands
        on the band (vmaf 95.2 at depth 5, CRF 8.5).
        """
        vmaf_by_depth = {0: 94.2, 4: 94.6, 5: 95.2, 6: 94.4, 12: 94.0, 24: 93.0}
        points        = sorted(vmaf_by_depth.items())

        def metrics(crf: Decimal) -> TargetedMetrics:
            depth = float((crf - _BETTER) / _GRAN)
            value = points[-1][1]
            for (d0, v0), (d1, v1) in itertools.pairwise(points):
                if d0 <= depth <= d1:
                    value = v0 + (v1 - v0) * (depth - d0) / (d1 - d0)
                    break
            return _tm(vmaf_min=value)

        search = _search(_target(_VMAF_MIN, 95.0))

        assert _drive(search, metrics) == [
            Decimal("12.0"), Decimal("6.0"), Decimal("9.0"), Decimal("8.5"), None,
        ]
        assert search.best_quality == Decimal("8.5")
        assert search.best_targets_met is True

    def test_happy_path_bitrate_like_range_mirrors_the_crf_range(self) -> None:
        """The same curve gives the same walk in depths when the better
        endpoint is the higher quality value.

        Bug prevented: a step rule written for lower-is-better ranges, walking
        away from the boundary on bitrate-like codecs.  The range 1000..20000
        step 500 mirrors the CRF range 6..30 step 0.5, depth for depth.
        """
        better, worse, gran = Decimal("20000"), Decimal("1000"), Decimal("500")

        def metrics(quality: Decimal) -> TargetedMetrics:
            crf_equivalent = 6.0 + 0.5 * float((better - quality) / gran)
            return _tm(vmaf_min=111.45 - 1.25 * crf_equivalent)

        search = QualitySearch(
            quality_better   = better,
            quality_worse    = worse,
            quality_targets  = [_target(_VMAF_MIN, 95.0)],
            granularity      = gran,
            funding          = FUNDING,
            quality_max_step = None,
        )

        assert _drive(search, metrics, start=Decimal("8000")) == [
            Decimal("14000"), Decimal("13000"), Decimal("12500"), None,
        ]
        assert search.best_quality == Decimal("13000")
        assert search.best_targets_met is True

    def test_happy_path_max_step_caps_every_jump(self) -> None:
        """A configured max step caps every proposal: the walk to the boundary
        proceeds in steps of at most that size.

        Bug prevented: a crossing estimate jumping over the max step.
        """
        def metrics(crf: Decimal) -> TargetedMetrics:
            return _tm(vmaf_min=111.45 - 1.25 * float(crf))

        search = _search(_target(_VMAF_MIN, 95.0), max_step=Decimal("2.0"))

        proposals = _drive(search, metrics)
        assert proposals == [
            Decimal("16.0"), Decimal("14.0"), Decimal("13.0"), Decimal("13.5"), None,
        ]
        walked = [_START, *(q for q in proposals if q is not None)]
        assert all(
            abs(next_q - prev_q) <= Decimal("2.0")
            for prev_q, next_q in itertools.pairwise(walked)
        )
        assert search.best_quality == Decimal("13.0")

    def test_happy_path_early_acceptance_ends_the_search(self) -> None:
        """An attempt whose least surplus is within its acceptance delta is
        the winner at once.

        Bug prevented: the search stepping on after the winner (wasted
        encodes), or recording a further attempt after it is done.
        """
        delta  = MetricType.VMAF.info.acceptance_delta
        search = _search(_target(_VMAF_MIN, 95.0))

        assert search.record(_START, _tm(vmaf_min=95.0 + delta / 2)) is None
        assert search.best_quality == _START
        assert search.best_targets_met is True
        assert search.attempts == 1

        assert search.record(Decimal("24.0"), _tm(vmaf_min=80.0)) is None
        assert search.attempts == 1
        assert search.best_quality == _START

    def test_happy_path_collapsed_range_is_a_single_point_search(self) -> None:
        """With equal endpoints the single quality is recorded once and the
        search is done.

        Bug prevented: a second proposal outside the one-point range — a
        collapsed range must never search.
        """
        search = _search(_target(_VMAF_MIN, 95.0), better=Decimal("18"), worse=Decimal("18"))

        assert search.record(Decimal("18"), _tm(vmaf_min=90.0)) is None
        assert search.best_quality == Decimal("18")
        assert search.best_targets_met is False

    def test_happy_path_nothing_passes_reports_the_better_endpoint(self) -> None:
        """With every attempt failing, the winner is the better endpoint,
        reported as not meeting the targets.

        Bug prevented: ``best_targets_met`` true for an all-failing search, or
        a winner away from the better endpoint.  The walk reaches the endpoint
        in one jump (the crossing lies beyond it); the back-step attempt fails
        lower and nothing else applies.
        """
        def metrics(crf: Decimal) -> TargetedMetrics:
            return _tm(vmaf_min=90.0 - 0.1 * float(crf))

        search = _search(_target(_VMAF_MIN, 95.0))

        assert _drive(search, metrics) == [Decimal("12.0"), Decimal("6.0"), Decimal("9.0"), None]
        assert search.best_quality == Decimal("6.0")
        assert search.best_targets_met is False
        assert search.best_metrics is not None
        assert search.best_metrics[_target(_VMAF_MIN, 95.0).identity] == pytest.approx(89.4)

    # ------------------------------------------------------------------
    # Reported state
    # ------------------------------------------------------------------

    def test_initial_state(self) -> None:
        """Before any record the search reports no attempt and no winner."""
        search = _search(_target(_VMAF_MIN, 95.0))

        assert search.attempts == 0
        assert search.best_quality is None
        assert search.best_metrics is None
        assert search.best_targets_met is False

    def test_done_search_stays_done(self) -> None:
        """After the search is done every record call returns ``None`` and
        changes nothing — even one repeating a recorded quality.

        Bug prevented: a finished search recording further attempts, or
        raising on a repeat.
        """
        search = _search(_target(_VMAF_MIN, 95.0), better=Decimal("18"), worse=Decimal("18.5"))

        assert _drive(search, lambda crf: _tm(vmaf_min=90.0), start=Decimal("18.5")) == [
            Decimal("18.0"), None,
        ]

        assert search.record(Decimal("18.5"), _tm(vmaf_min=90.0)) is None
        assert search.record(Decimal("18.0"), _tm(vmaf_min=90.0)) is None
        assert search.attempts == 2
        assert search.best_quality == Decimal("18.0")

    # ------------------------------------------------------------------
    # Error handling
    # ------------------------------------------------------------------

    def test_error_handling_non_positive_granularity_asserts(self) -> None:
        """A zero or negative granularity breaches the search's contract and
        asserts at construction.

        Bug prevented: an undefined grid passing into the step arithmetic, to
        fail further on as a division error or a mirrored walk (issue #116).
        """
        for granularity in (Decimal("0"), Decimal("-0.5")):
            with pytest.raises(AssertionError, match="granularity must be positive"):
                QualitySearch(
                    quality_better   = _BETTER,
                    quality_worse    = _WORSE,
                    quality_targets  = [_target(_VMAF_MIN, 95.0)],
                    granularity      = granularity,
                    funding          = FUNDING,
                    quality_max_step = None,
                )

    def test_error_handling_misaligned_endpoint_asserts(self) -> None:
        """An endpoint that is not an exact multiple of the granularity breaches
        the search's contract and asserts at construction.

        Bug prevented: the search attempts a range endpoint verbatim, so a
        misaligned endpoint would reach the encoder as a fractional quality —
        the rule the config layer enforces at load, unguarded in the search
        (issue #116).
        """
        for better, worse in ((Decimal("18.3"), _WORSE), (_BETTER, Decimal("30.3"))):
            with pytest.raises(AssertionError, match="exact multiple of the granularity"):
                QualitySearch(
                    quality_better   = better,
                    quality_worse    = worse,
                    quality_targets  = [_target(_VMAF_MIN, 95.0)],
                    granularity      = _GRAN,
                    funding          = FUNDING,
                    quality_max_step = None,
                )

    def test_error_handling_missing_metric_raises_and_records_nothing(self) -> None:
        """An attempt without every targeted metric is rejected before it is
        recorded.

        Bug prevented: a half-recorded attempt poisoning the search (the same
        quality then asserting as a repeat), or a message that does not say
        which quality failed.
        """
        search = _search(_target(_VMAF_MIN, 95.0), _target(_PSNR_MIN, 45.0))

        with pytest.raises(ValueError, match="18.0"):
            search.record(_START, _tm(vmaf_min=96.0))
        assert search.attempts == 0
        assert search.best_quality is None

        assert search.record(_START, _tm(vmaf_min=96.0, psnr_min=46.0)) is not None
        assert search.attempts == 1

    def test_error_handling_repeated_quality_asserts(self) -> None:
        """Recording a quality twice is a programming error: the search never
        proposes a recorded point.

        Bug prevented: a repeated attempt silently overwriting the first
        one's result.
        """
        search = _search(_target(_VMAF_MIN, 95.0))
        search.record(_START, _tm(vmaf_min=80.0))

        with pytest.raises(AssertionError):
            search.record(_START, _tm(vmaf_min=80.0))

    def test_error_handling_off_grid_quality_asserts(self) -> None:
        """A quality between grid points is a programming error: the search
        proposes grid points only, and the first quality — the codec's default
        — is judged here like every later proposal.

        Bug prevented: an off-grid quality entering the records, where the
        step arithmetic rounds it onto a neighbouring grid point (issue #116).
        """
        search = _search(_target(_VMAF_MIN, 95.0))

        with pytest.raises(AssertionError, match="not a grid point"):
            search.record(Decimal("18.3"), _tm(vmaf_min=80.0))
        assert search.attempts == 0

    def test_error_handling_out_of_range_quality_asserts(self) -> None:
        """A quality outside the range is a programming error on both sides and
        whichever endpoint is the better one: a CRF-like range (the lower value
        is better) and a bitrate-like one (the higher value is better).

        Bug prevented: a quality beyond an endpoint entering the records as if
        it were the endpoint itself (issue #116).
        """
        for better, worse, outside in (
            (_BETTER, _WORSE, (Decimal("5.5"), Decimal("30.5"))),
            (Decimal("20000"), Decimal("1000"), (Decimal("500"), Decimal("20500"))),
        ):
            search = _search(_target(_VMAF_MIN, 95.0), better=better, worse=worse)

            for quality in outside:
                with pytest.raises(AssertionError, match="outside the quality range"):
                    search.record(quality, _tm(vmaf_min=96.0))
            assert search.attempts == 0


class TestCodecConfigQualityLogPadding:
    """Tests for CodecConfig.quality_log_padding.

    Validates: Requirements 10.7
    """

    def test_crf_range_padding(self):
        """CRF range [0, 51] with granularity 0.5 → padding 4 (len("51.0") == 4)."""
        codec = CodecConfig(
            name="test-quality",
            default_quality=Decimal("18"),
            default_preset="slow",
            quality_label="CRF",
            quality_range=(Decimal("0"), Decimal("51")),
            quality_granularity=Decimal("0.5"),
            encoder_args=["-i", "{input}", "{quality}"],
            presets=["slow"],
        )
        assert codec.quality_log_padding == 4

    def test_vbr_range_padding(self):
        """VBR range [0, 100] with granularity 0.1 → padding 5 (len("100.0") == 5)."""
        codec = CodecConfig(
            name="test-vbr",
            default_quality=Decimal("50"),
            default_preset="slow",
            quality_label="Mbit/s",
            quality_range=(Decimal("0"), Decimal("100")),
            quality_granularity=Decimal("0.1"),
            encoder_args=["-i", "{input}", "{quality}"],
            presets=["slow"],
        )
        assert codec.quality_log_padding == 5

    def test_qp_range_padding(self):
        """QP range [0, 63] with granularity 1 → padding 2 (len("63") == 2)."""
        codec = CodecConfig(
            name="test-qp",
            default_quality=Decimal("32"),
            default_preset="slow",
            quality_label="QP",
            quality_range=(Decimal("0"), Decimal("63")),
            quality_granularity=Decimal("1"),
            encoder_args=["-i", "{input}", "{quality}"],
            presets=["slow"],
        )
        assert codec.quality_log_padding == 2


class TestScoreAttempt:
    """Unit tests for _score_attempt(, FUNDING).

    Validates: Requirements 1.3
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _vmaf_target(value: float = 95.0) -> QualityTarget:
        return QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=value)

    @staticmethod
    def _psnr_target(value: float = 45.0) -> QualityTarget:
        return QualityTarget(identity=MetricStatKey.parse("psnr-median"), value=value)

    # ------------------------------------------------------------------
    # Early acceptance (returns 0.0)
    # ------------------------------------------------------------------

    def test_early_acceptance_single_target_at_delta(self):
        """All targets pass and surplus well within acceptance_delta → 0.0."""
        target = self._vmaf_target(95.0)
        delta  = MetricType.VMAF.info.acceptance_delta
        # surplus = delta * 0.5 — clearly within, avoids float boundary issues
        metrics = _tm(vmaf_min=95.0 + delta * 0.5)
        assert _score_attempt(metrics, [target], FUNDING) == 0.0

    def test_early_acceptance_surplus_below_delta(self):
        """Surplus well below acceptance_delta → 0.0."""
        target = self._vmaf_target(95.0)
        delta  = MetricType.VMAF.info.acceptance_delta
        metrics = _tm(vmaf_min=95.0 + delta * 0.1)
        assert _score_attempt(metrics, [target], FUNDING) == 0.0

    def test_early_acceptance_multiple_targets_all_within_delta(self):
        """Multiple targets all within acceptance_delta → 0.0."""
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0),
            QualityTarget(identity=MetricStatKey.parse("psnr-median"), value=45.0),
        ]
        vmaf_delta = MetricType.VMAF.info.acceptance_delta
        psnr_delta = MetricType.PSNR.info.acceptance_delta
        metrics = _tm(
            vmaf_min    = 95.0 + vmaf_delta * 0.5,
            psnr_median = 45.0 + psnr_delta * 0.5,
        )
        assert _score_attempt(metrics, targets, FUNDING) == 0.0

    # ------------------------------------------------------------------
    # Pass (returns positive)
    # ------------------------------------------------------------------

    def test_pass_large_surplus_returns_positive(self):
        """All targets pass with surplus > acceptance_delta → positive score."""
        target  = self._vmaf_target(80.0)
        metrics = _tm(vmaf_min=95.0)   # surplus = 15, well above delta
        score   = _score_attempt(metrics, [target], FUNDING)
        assert score > 0.0

    def test_pass_score_sums_all_targets(self):
        """Pass score sums surplus/comparison_range for ALL targets."""
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=80.0),
            QualityTarget(identity=MetricStatKey.parse("psnr-median"), value=40.0),
        ]
        metrics = _tm(
            vmaf_min    = 95.0,   # surplus = 15
            psnr_median = 50.0,   # surplus = 10
        )
        score = _score_attempt(metrics, targets, FUNDING)
        vmaf_info = MetricType.VMAF.info
        psnr_info = MetricType.PSNR.info
        expected  = (15.0 / vmaf_info.comparison_range) + (10.0 / psnr_info.comparison_range)
        assert abs(score - expected) < 1e-9
        assert score > 0.0

    def test_pass_one_target_above_delta_one_below(self):
        """Least-proficit surplus ≤ delta → early acceptance even if another target has large surplus.

        The binding constraint (PSNR, smallest surplus) is within its delta, so
        further search cannot meaningfully improve the tightest metric.  The large
        VMAF surplus is irrelevant to the early-exit decision.
        """
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=80.0),
            QualityTarget(identity=MetricStatKey.parse("psnr-median"), value=44.9),
        ]
        psnr_delta = MetricType.PSNR.info.acceptance_delta
        metrics = _tm(
            vmaf_min    = 95.0,                     # large surplus > delta — not the binding constraint
            psnr_median = 44.9 + psnr_delta * 0.5,  # tiny surplus ≤ delta — least proficit
        )
        score = _score_attempt(metrics, targets, FUNDING)
        assert score == 0.0  # early acceptance: least-proficit metric is within its delta

    # ------------------------------------------------------------------
    # Fail (returns negative)
    # ------------------------------------------------------------------

    def test_fail_single_target_returns_negative(self):
        """Any target not met → negative score."""
        target  = self._vmaf_target(95.0)
        metrics = _tm(vmaf_min=90.0)   # deficit = -5
        score   = _score_attempt(metrics, [target], FUNDING)
        assert score < 0.0

    def test_fail_score_sums_only_failing_targets(self):
        """Fail score sums deficit/comparison_range for FAILING targets only."""
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0),
            QualityTarget(identity=MetricStatKey.parse("psnr-median"), value=45.0),
        ]
        metrics = _tm(
            vmaf_min    = 90.0,   # fails: deficit = -5
            psnr_median = 50.0,   # passes: surplus = 5 (should NOT contribute)
        )
        score     = _score_attempt(metrics, targets, FUNDING)
        vmaf_info = MetricType.VMAF.info
        expected  = -5.0 / vmaf_info.comparison_range   # only vmaf contributes
        assert abs(score - expected) < 1e-9
        assert score < 0.0

    def test_fail_multiple_failing_targets(self):
        """Multiple failing targets all contribute to the negative score."""
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0),
            QualityTarget(identity=MetricStatKey.parse("psnr-median"), value=45.0),
        ]
        metrics = _tm(
            vmaf_min    = 90.0,   # deficit = -5
            psnr_median = 40.0,   # deficit = -5
        )
        score     = _score_attempt(metrics, targets, FUNDING)
        vmaf_info = MetricType.VMAF.info
        psnr_info = MetricType.PSNR.info
        expected  = (-5.0 / vmaf_info.comparison_range) + (-5.0 / psnr_info.comparison_range)
        assert abs(score - expected) < 1e-9
        assert score < 0.0

    # ------------------------------------------------------------------
    # Missing key raises ValueError
    # ------------------------------------------------------------------

    def test_missing_key_raises_value_error(self):
        """Missing metric key in metrics dict raises ValueError."""
        target  = self._vmaf_target(95.0)
        metrics = _tm(psnr_min=50.0)   # wrong key
        with pytest.raises(ValueError, match="vmaf-min"):
            _score_attempt(metrics, [target], FUNDING)

    def test_missing_one_of_multiple_keys_raises(self):
        """Missing any one key among multiple targets raises ValueError."""
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0),
            QualityTarget(identity=MetricStatKey.parse("psnr-median"), value=45.0),
        ]
        metrics = _tm(vmaf_min=96.0)   # psnr-median missing
        with pytest.raises(ValueError, match="psnr-median"):
            _score_attempt(metrics, targets, FUNDING)

    def test_empty_targets_returns_zero(self):
        """No targets → all pass trivially → early acceptance → 0.0."""
        assert _score_attempt(_tm(), [], FUNDING) == 0.0

    # ------------------------------------------------------------------
    # Inf handling
    # ------------------------------------------------------------------

    def test_inf_actual_not_expected_but_handled_gracefully(self):
        """inf actual value is not expected (metrics are pre-normalized) but doesn't crash."""
        target  = QualityTarget(identity=MetricStatKey.parse("psnr-min"), value=45.0)
        # inf would be a bug upstream, but _score_attempt should not crash —
        # it just computes deficit(inf, 45.0) = inf - 45.0 = inf → positive score
        metrics = _tm(psnr_min=float("inf"))
        score   = _score_attempt(metrics, [target], FUNDING)
        # inf - 45.0 = inf → surplus is inf → positive score
        assert score > 0.0

# ---------------------------------------------------------------------------
# run_metrics composed command (golden)
# ---------------------------------------------------------------------------

class TestRunMetricsCommandGolden:
    def test_golden_argv(self, tmp_path) -> None:
        """Bug prevented: the quality call-site conversion drifting from the
        original hand-built command — per-input ``-t`` windows before each
        ``-i``, the metric filter graph, null output."""
        import asyncio
        from unittest.mock import patch

        from pyqenc.models import CropParams
        from pyqenc.quality import run_metrics
        from pyqenc.utils.ffmpeg_runner import (
            _PROGRESS_FLAGS,
            FFmpegInput,
            FFmpegRunResult,
            compose_command,
        )

        distorted = tmp_path / "enc" / "dist.mkv"
        reference = tmp_path / "chunks" / "ref.mkv"

        captured: list = []

        async def fake_async(request, **_kwargs):
            captured.append(request)
            return FFmpegRunResult(returncode=0, success=True)

        with patch("pyqenc.quality.run_ffmpeg_async", side_effect=fake_async):
            asyncio.run(
                run_metrics(
                    metrics         = {MetricType.PSNR},
                    distorted       = FFmpegInput(path=distorted),
                    reference       = FFmpegInput(path=reference, start_seconds=584.917, duration_seconds=116.5),
                    crop_distorted  = CropParams(),
                    crop_reference  = CropParams(),
                    scale_distorted = None,
                    scale_reference = None,
                    use_gpu         = False,
                    sampling        = 1,
                    output_prefix   = "uuid",
                )
            )

        assert len(captured) == 1
        graph = (
            "[0:v]settb=AVTB,setpts=N/(FRAME_RATE*TB)[main];"
            "[1:v]settb=AVTB,setpts=N/(FRAME_RATE*TB)[ref];"
            "[main][ref]psnr=stats_file=uuidpsnr.log"
        )
        argv = [str(a) for a in compose_command(captured[0])[0]]
        assert argv == [
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-i", str(distorted),
            "-ss", "584.917", "-t", "116.5", "-i", str(reference),
            "-filter_complex", graph,
            "-map_chapters", "-1",
            "-f", "null", "-",
        ]

    def test_golden_argv_with_fps(self, tmp_path) -> None:
        """Bug guarded: the re-timing must substitute the caller-known fps
        numerically — per-input FRAME_RATE trusts container declarations, and
        mkvmerge-written finals declare guessed rates (500/21 for 24000/1001),
        mispairing frames at file scale."""
        import asyncio
        from unittest.mock import patch

        from pyqenc.models import CropParams
        from pyqenc.quality import run_metrics
        from pyqenc.utils.ffmpeg_runner import (
            _PROGRESS_FLAGS,
            FFmpegInput,
            FFmpegRunResult,
            compose_command,
        )

        distorted = tmp_path / "enc" / "dist.mkv"
        reference = tmp_path / "chunks" / "ref.mkv"

        captured: list = []

        async def fake_async(request, **_kwargs):
            captured.append(request)
            return FFmpegRunResult(returncode=0, success=True)

        with patch("pyqenc.quality.run_ffmpeg_async", side_effect=fake_async):
            asyncio.run(
                run_metrics(
                    metrics         = {MetricType.PSNR},
                    distorted       = FFmpegInput(path=distorted),
                    reference       = FFmpegInput(path=reference),
                    crop_distorted  = CropParams(),
                    crop_reference  = CropParams(),
                    scale_distorted = None,
                    scale_reference = None,
                    use_gpu         = False,
                    sampling        = 1,
                    output_prefix   = "uuid",
                    fps             = 24000 / 1001,
                )
            )

        graph = ("[0:v]settb=AVTB,setpts=N/(23.976023976023978*TB)[main];"
                 "[1:v]settb=AVTB,setpts=N/(23.976023976023978*TB)[ref];[main][ref]psnr=stats_file=uuidpsnr.log")
        argv = [str(a) for a in compose_command(captured[0])[0]]
        assert argv == [
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-i", str(distorted),
            "-i", str(reference),
            "-filter_complex", graph,
            "-map_chapters", "-1",
            "-f", "null", "-",
        ]

    def test_golden_argv_with_reference_crop(self, tmp_path) -> None:
        """A set crop appears as a segment on its own side only — the
        distorted side stays filter-free (its crop is empty by construction)."""
        import asyncio
        from unittest.mock import patch

        from pyqenc.models import CropParams
        from pyqenc.quality import run_metrics
        from pyqenc.utils.ffmpeg_runner import (
            _PROGRESS_FLAGS,
            FFmpegInput,
            FFmpegRunResult,
            compose_command,
        )

        captured: list = []

        async def fake_async(request, **_kwargs):
            captured.append(request)
            return FFmpegRunResult(returncode=0, success=True)

        with patch("pyqenc.quality.run_ffmpeg_async", side_effect=fake_async):
            asyncio.run(
                run_metrics(
                    metrics         = {MetricType.PSNR},
                    distorted       = FFmpegInput(path=tmp_path / "enc" / "dist.mkv"),
                    reference       = FFmpegInput(path=tmp_path / "chunks" / "ref.mkv"),
                    crop_distorted  = CropParams(),
                    crop_reference  = CropParams(top=22, bottom=22),
                    scale_distorted = None,
                    scale_reference = None,
                    use_gpu         = False,
                    sampling        = 1,
                    output_prefix   = "uuid",
                )
            )

        graph = (
            "[0:v]settb=AVTB,setpts=N/(FRAME_RATE*TB)[main];"
            "[1:v]crop=iw-0:ih-44:0:22,settb=AVTB,setpts=N/(FRAME_RATE*TB)[ref];"
            "[main][ref]psnr=stats_file=uuidpsnr.log"
        )
        argv = [str(a) for a in compose_command(captured[0])[0]]
        assert argv == [
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-i", str(tmp_path / "enc" / "dist.mkv"),
            "-i", str(tmp_path / "chunks" / "ref.mkv"),
            "-filter_complex", graph,
            "-map_chapters", "-1",
            "-f", "null", "-",
        ]


class TestEffectiveSampling:
    """The per-chunk sampling override keeping the VMAF reading floor."""

    def test_short_chunk_reduces_sampling_to_one(self) -> None:
        """A 24-frame chunk cannot keep sampling 5 (5 readings, 4 after the
        skip) — every frame is measured instead."""
        assert effective_sampling(24, 5) == 1

    def test_boundary_chunks_step_down_one_factor_at_a_time(self) -> None:
        """The override is the largest factor that still leaves 21 scored
        readings: 100 frames keep 4 (sampling 5 would leave 20 after the
        skip), 105 keep 5 exactly (21 readings)."""
        assert effective_sampling(100, 5) == 4
        assert effective_sampling(105, 5) == 5

    def test_long_chunk_keeps_the_configured_factor(self) -> None:
        """A chunk with frames to spare is never reduced."""
        assert effective_sampling(2400, 3) == 3

    def test_unknown_or_tiny_frame_counts_measure_every_frame(self) -> None:
        """No known count (0) or a sub-floor chunk clamps to 1 rather than
        to 0 — sampling is a positive factor."""
        assert effective_sampling(0, 5) == 1
        assert effective_sampling(1, 5) == 1
        assert effective_sampling(1, 1) == 1

    @given(
        frames = st.integers(min_value=0, max_value=5000),
        config = st.integers(min_value=1, max_value=50),
    )
    def test_effective_never_exceeds_config_nor_reaches_zero(self, frames: int, config: int) -> None:
        """The effective factor is a valid sampling: at least 1, never above
        the configured factor."""
        eff = effective_sampling(frames, config)
        assert 1 <= eff <= config

    @given(
        frames = st.integers(min_value=0, max_value=5000),
        config = st.integers(min_value=1, max_value=50),
    )
    def test_effective_factor_honors_the_reading_floor_or_saturates(
        self, frames: int, config: int,
    ) -> None:
        """Whenever the factor exceeds 1, the chunk still yields at least
        MIN_READINGS_AFTER_SKIP + 1 scored readings (the +1 absorbs the
        skipped first VMAF reading); a saturated 1 means the chunk is shorter
        than the floor allows."""
        eff = effective_sampling(frames, config)
        if eff > 1:
            assert -(-frames // eff) >= MIN_READINGS_AFTER_SKIP + 1

    @given(
        frames = st.integers(min_value=0, max_value=5000),
        config = st.integers(min_value=1, max_value=50),
    )
    def test_effective_factor_is_the_largest_floor_honoring_one(
        self, frames: int, config: int,
    ) -> None:
        """No larger factor honors the floor: stepping the effective factor up
        one more (when still under the config) breaks the reading guarantee —
        the override is maximal, not merely sufficient."""
        eff = effective_sampling(frames, config)
        if eff < config:
            assert -(-frames // (eff + 1)) <= MIN_READINGS_AFTER_SKIP


class TestScoreAttemptFunding:
    """Funded soft-miss scoring (spec 2026-12-08 soft-target-funding).

    Bug guarded: a chunk whose single metric cannot reach its bar dragged
    the walk to the quality floor with no pass anywhere. Funding lets a
    soft miss pass on the strength of the passing targets' surpluses — while
    never funding a hard miss or a miss the budget cannot cover.

    Validates: spec 2026-12-08 soft-target-funding, Req 5-6; Req 3-4 as
    superseded by spec 2026-12-20 budget-shifted-soft-targets.
    """

    TARGETS: ClassVar[list[QualityTarget]] = [
        QualityTarget.parse("ssim-med:98.5"),
        QualityTarget.parse("vmaf-min:~92.7"),
    ]

    def test_funded_soft_miss_returns_positive(self):
        """ssim surplus 1.0 over a bar with 1.5 points of room (0.667),
        averaged over the two targets: a budget of 0.333 (5.3 VMAF points)
        funds a 1.4-point vmaf-min miss (cost 0.0875)."""
        score = _score_attempt(_tm(vmaf_min=91.3, ssim_median=99.5), self.TARGETS, FUNDING)
        assert score > 0.0

    def test_funded_miss_near_its_bar_is_not_early_accepted(self):
        """A 0.1-point funded vmaf-min miss (within the 0.15 delta of its bar)
        is not at the edge of the funded region: the budget of 0.333 leaves
        5.2 VMAF points, so the search goes on (spec 2026-12-20
        budget-shifted-soft-targets, Req 4)."""
        score = _score_attempt(_tm(vmaf_min=92.6, ssim_median=99.5), self.TARGETS, FUNDING)
        assert score > 0.0

    def test_soft_miss_deeper_than_the_budget_returns_negative(self):
        """A 12.7-point vmaf-min miss (cost 0.79) is past the 0.333 budget."""
        assert _score_attempt(_tm(vmaf_min=80.0, ssim_median=99.5), self.TARGETS, FUNDING) < 0.0

    def test_hard_miss_returns_negative_despite_a_rich_surplus(self):
        """No budget applies while any hard target misses (Req 5)."""
        assert _score_attempt(_tm(vmaf_min=91.3, ssim_median=98.0), self.TARGETS, FUNDING) < 0.0

    def test_unfunded_soft_miss_returns_negative(self):
        """A thin surplus (ssim 98.6 -> 0.067, 0.033 after the average over
        the two targets) cannot cover the 0.0875 cost."""
        assert _score_attempt(_tm(vmaf_min=91.3, ssim_median=98.6), self.TARGETS, FUNDING) < 0.0

    def test_search_elects_funded_attempt_as_met(self):
        """A funded attempt elects a winner reporting targets met (public walk)."""
        search = QualitySearch(
            quality_better=Decimal("6.0"),
            quality_worse=Decimal("30.0"),
            quality_targets=self.TARGETS,
            granularity=Decimal("0.5"),
            funding=FUNDING,
        )
        search.record(Decimal("18.0"), _tm(vmaf_min=91.3, ssim_median=99.5))
        assert search.best_targets_met is True

    def test_missing_key_raises(self):
        """Funding does not relax the full-key contract."""
        with pytest.raises(ValueError, match="vmaf-min"):
            _score_attempt(_tm(ssim_median=99.5), self.TARGETS, FUNDING)


class TestShiftedSoftTargets:
    """Soft targets judged as hard on budget-shifted values (spec 2026-12-20
    budget-shifted-soft-targets).

    Bug guarded: under soft targets the walk stopped 1 to 12 granularity
    steps short of the cheapest passing quality. Early acceptance counted a
    soft miss by its distance to the bar instead of to the funding edge, and
    a soft target already missing at the passing attempt gave the bracket no
    crossing to interpolate.

    Validates: spec 2026-12-20 budget-shifted-soft-targets, Req 1-5.
    """

    # ssim-med: delta 0.07 over a 5-point range, 1.5 points of room above the
    # bar. vmaf-min: delta 0.15 over a 16-point range.
    TARGETS: ClassVar[list[QualityTarget]] = [
        QualityTarget.parse("ssim-med:98.5"),
        QualityTarget.parse("vmaf-min:~92.7"),
    ]
    POLICY: ClassVar[FundingPolicy] = FundingPolicy(scale=0.7, maximum=0.25)
    VMAF_MIN = MetricStatKey.parse("vmaf-min")

    def _search(self) -> QualitySearch:
        return QualitySearch(
            quality_better=Decimal("2.0"),
            quality_worse=Decimal("30.0"),
            quality_targets=self.TARGETS,
            granularity=Decimal("0.5"),
            funding=self.POLICY,
        )

    def test_bracket_steps_to_the_shifted_crossing_of_a_funded_target(self):
        """The passing attempt is funded and the failing one fails a hard
        target: the next point is the crossing of the soft target's SHIFTED
        value. At CRF 10 the ssim surplus of 1.0 over the 1.5 points of room
        gives a budget of 0.233 (3.73 VMAF points); vmaf-min 90.97 misses by
        1.73, so 2.0 points of shifted surplus remain against 7.7 missing at
        CRF 18 — a crossing at 11.65, the grid point 11.5 (Req 3.2)."""
        search = self._search()
        search.record(Decimal("18.0"), _tm(vmaf_min=85.0, ssim_median=97.0))
        nxt = search.record(Decimal("10.0"), _tm(vmaf_min=90.97, ssim_median=99.5))
        assert nxt == Decimal("11.5")

    def test_attempt_at_the_funding_edge_is_early_accepted(self):
        """An ssim surplus of 1.0 (0.667), averaged over the two targets and
        scaled by 0.7, gives a budget of 0.233 (3.73 VMAF points); a 3.6-point
        vmaf-min miss leaves 0.13 of shifted surplus, inside the delta: the
        attempt is accepted and the search ends. The miss is far from its
        bar — only the distance to the funding edge counts (Req 4.1)."""
        metrics = _tm(vmaf_min=89.1, ssim_median=99.5)
        search = self._search()
        assert search.record(Decimal("18.0"), metrics) is None
        assert search.best_targets_met is True
        assert QualitySearch.verdict(metrics, self.TARGETS, self.POLICY) is QualityVerdict.FUNDED

    def test_funded_miss_near_its_bar_does_not_end_the_search(self):
        """A 0.1-point funded miss sits at the expensive end of the funded
        region, 3.6 shifted points from its edge: no early acceptance
        (Req 4.1)."""
        search = self._search()
        nxt = search.record(Decimal("18.0"), _tm(vmaf_min=92.6, ssim_median=99.5))
        assert nxt is not None
        assert search.best_targets_met is True

    def test_strictly_passing_soft_target_does_not_end_the_search(self):
        """A soft target 0.1 above its bar (inside its delta) has the whole
        budget added to its surplus and no hard target is within its delta:
        the search goes on — its first misses are still funded, so no edge is
        near (Req 4.2)."""
        search = self._search()
        assert search.record(Decimal("18.0"), _tm(vmaf_min=92.8, ssim_median=99.5)) is not None

    def test_hard_target_within_its_delta_still_accepts_early(self):
        """Hard targets keep the pure delta: a passing hard target 0.05 above
        its bar (delta 0.07) ends the search although the soft target passes
        with room to spare (Req 4.1)."""
        search = self._search()
        assert search.record(Decimal("18.0"), _tm(vmaf_min=95.0, ssim_median=98.55)) is None

    def test_winner_reports_measured_metrics(self):
        """The winner's metrics are the measured ones, not the shifted values
        the search judged on (Req 3.3)."""
        search = self._search()
        search.record(Decimal("18.0"), _tm(vmaf_min=89.1, ssim_median=99.5))
        assert search.best_targets_met is True
        assert search.best_metrics is not None
        assert search.best_metrics[self.VMAF_MIN] == 89.1


class TestVerdictTaxonomy:
    """The public verdict enum: the single source of the pass/fund/miss call.

    Every consumer (attempt lines, the winner scan, merge) switches on this
    taxonomy; nothing re-derives it from deficits or target flags.

    Validates: spec 2026-12-08 soft-target-funding, Req 3-6.
    """

    TARGETS: ClassVar[list[QualityTarget]] = [
        QualityTarget.parse("ssim-med:98.5"),
        QualityTarget.parse("vmaf-min:~92.7"),
    ]

    def test_strict_pass_is_pass(self):
        """Every target met strictly reports PASS — no funded misses."""
        assert (
            QualitySearch.verdict(_tm(vmaf_min=95.0, ssim_median=99.5), self.TARGETS, FUNDING)
            is QualityVerdict.PASS
        )

    def test_funded_soft_miss_is_funded(self):
        """A soft miss covered by the budget reports FUNDED."""
        assert (
            QualitySearch.verdict(_tm(vmaf_min=91.3, ssim_median=99.5), self.TARGETS, FUNDING)
            is QualityVerdict.FUNDED
        )

    def test_unfunded_soft_miss_is_miss(self):
        """A miss the budget cannot cover reports MISS."""
        assert (
            QualitySearch.verdict(_tm(vmaf_min=91.3, ssim_median=98.6), self.TARGETS, FUNDING)
            is QualityVerdict.MISS
        )

    def test_missing_metric_key_is_miss(self):
        """The public verdict never raises on absent keys — it fails."""
        assert (
            QualitySearch.verdict(_tm(ssim_median=99.5), self.TARGETS, FUNDING)
            is QualityVerdict.MISS
        )

    def test_no_targets_vacuously_pass(self):
        """The unmeasured/no-bar domain carries the vacuous PASS."""
        assert QualitySearch.verdict(_tm(), [], FUNDING) is QualityVerdict.PASS

class TestFundingSurplusSpan:
    """What a passing target's surplus is measured against.

    Bug guarded: the surplus was divided by the whole comparison range, so a
    bar near the metric maximum — where every point of surplus is expensive —
    produced a near-zero budget share and soft misses on high profiles were
    almost never funded.

    Validates: spec 2026-12-08 soft-target-funding, Req 3-4 as superseded by
    spec 2026-12-20 budget-shifted-soft-targets (surplus over the room above
    the bar, averaged over every target).
    """

    @staticmethod
    def _targets(ssim_bar: str) -> list[QualityTarget]:
        return [QualityTarget.parse(f"ssim-med:{ssim_bar}"), QualityTarget.parse("vmaf-min:~92.7")]

    def test_the_same_surplus_funds_more_above_a_high_bar(self):
        """ssim +1.0 with 1.5 points of room (0.667; 0.333 averaged over the
        two targets = 5.3 VMAF points) funds a 4-point vmaf-min miss; the same
        +1.0 over a bar with the whole 5-point range left (0.2; 0.1 = 1.6
        points) does not."""
        high_bar = _tm(ssim_median=99.5, vmaf_min=88.7)     # 98.5 + 1.0
        low_bar  = _tm(ssim_median=91.0, vmaf_min=88.7)     # 90.0 + 1.0
        assert QualitySearch.verdict(high_bar, self._targets("98.5"), FUNDING) is QualityVerdict.FUNDED
        assert QualitySearch.verdict(low_bar, self._targets("90.0"), FUNDING) is QualityVerdict.MISS

    def test_a_surplus_is_not_capped_at_one_range(self):
        """psnr-min +30 dB = 1.5 ranges: averaged over the two targets at
        scale 1.0 the budget is 0.75, not 0.5, and covers a 9.6-point vmaf-min
        miss (cost 0.6)."""
        targets = [
            QualityTarget(identity=MetricStatKey.parse("psnr-min"), value=40.0),
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=92.7, soft=True),
        ]
        measured = _tm(psnr_min=70.0, vmaf_min=83.1)
        policy   = FundingPolicy(scale=1.0, maximum=1.0)
        assert QualitySearch.verdict(measured, targets, policy) is QualityVerdict.FUNDED

    def test_a_bar_at_the_metric_maximum_funds_nothing(self):
        """Nothing can sit above a bar at the metric maximum: the span is zero,
        the surplus share is zero, and any soft miss stays a miss (no
        division)."""
        targets  = [QualityTarget.parse("ssim-med:100.0"), QualityTarget.parse("vmaf-min:~92.7")]
        measured = _tm(ssim_median=100.0, vmaf_min=91.3)
        assert QualitySearch.verdict(measured, targets, FUNDING) is QualityVerdict.MISS


class TestFundingPolicyOrder:
    """The policy's arithmetic: scale first, maximum after (the absolute cap)."""

    TARGETS: ClassVar[list[QualityTarget]] = [
        QualityTarget(identity=MetricStatKey.parse("psnr-min"), value=40.0),
        QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0, soft=True),
    ]
    METRICS: ClassVar[TargetedMetrics] = _tm(psnr_min=54.0, vmaf_min=91.8)
    # Budget base: psnr-min +14/20 = 0.700, averaged over the two targets =
    # 0.350 (the soft target misses and yields nothing).
    # Cost:         vmaf-min -3.2/16 = 0.200.

    def _score(self, scale: float, maximum: float) -> float:
        return _score_attempt(
            self.METRICS, self.TARGETS, FundingPolicy(scale=scale, maximum=maximum)
        )

    def test_identity_policy_funds_the_miss(self) -> None:
        """Scale 1.0, max 1.0: budget 0.350 >= cost 0.200 -> positive."""
        assert self._score(1.0, 1.0) > 0.0

    def test_scale_shrinks_the_budget(self) -> None:
        """Scale 0.5 halves the budget base: budget 0.175 < cost -> negative."""
        assert self._score(0.5, 1.0) < 0.0

    def test_maximum_caps_regardless_of_scale(self) -> None:
        """A rich scaled budget still cannot exceed the absolute cap: 0.35 * 2
        = 0.7 clamps to 0.05 < cost -> negative."""
        assert self._score(2.0, 0.05) < 0.0

    def test_maximum_applies_after_scale(self) -> None:
        """Cap 0.25 over a scaled 0.7 keeps 0.25 >= cost -> positive."""
        assert self._score(2.0, 0.25) > 0.0


class TestAllSoftTargetSet:
    """A target set made of soft targets alone funds (spec 2026-12-20
    budget-shifted-soft-targets, Req 1.2).

    Bug guarded: only hard targets fed the budget, so a set without a hard
    target never funded and a single soft miss dragged the walk to the
    quality floor.

    Validates: spec 2026-12-20 budget-shifted-soft-targets, Req 1.2.
    """

    # Every surplus is averaged over the two targets.
    TARGETS: ClassVar[list[QualityTarget]] = [
        QualityTarget.parse("ssim-med:~98.5"),
        QualityTarget.parse("vmaf-min:~92.7"),
    ]

    def test_a_passing_soft_target_funds_a_missing_one(self):
        """ssim-med 99.5 passes with a surplus of 1.0 over 1.5 points of room
        (0.667): the budget is 0.333 (5.3 VMAF points) and funds a 1.4-point
        vmaf-min miss."""
        assert (
            QualitySearch.verdict(_tm(ssim_median=99.5, vmaf_min=91.3), self.TARGETS, FUNDING)
            is QualityVerdict.FUNDED
        )

    def test_every_target_passing_strictly_is_a_pass(self):
        """With both soft targets above their bars the verdict is the strict pass."""
        assert (
            QualitySearch.verdict(_tm(ssim_median=99.5, vmaf_min=95.0), self.TARGETS, FUNDING)
            is QualityVerdict.PASS
        )

    def test_no_target_passing_leaves_nothing_to_fund(self):
        """Every target missing means no surplus at all: the budget is zero
        and both misses stay misses."""
        assert (
            QualitySearch.verdict(_tm(ssim_median=98.0, vmaf_min=91.3), self.TARGETS, FUNDING)
            is QualityVerdict.MISS
        )

    def test_a_missing_target_keeps_its_share_of_the_average(self):
        """The average runs over every target, passing or not: the ssim
        surplus of 1.0 (0.667) funds a 4-point vmaf-min miss in a two-target
        set (budget 0.333 = 5.3 points), but not once a third target misses
        (budget 0.222 = 3.6 points)."""
        two   = _tm(ssim_median=99.5, vmaf_min=88.7, psnr_min=30.0)
        three = [*self.TARGETS, QualityTarget.parse("psnr-min:~40.0")]
        assert (
            QualitySearch.verdict(two, self.TARGETS, FUNDING) is QualityVerdict.FUNDED
        )
        assert QualitySearch.verdict(two, three, FUNDING) is QualityVerdict.MISS

    def test_search_elects_the_funded_attempt_as_met(self):
        """The walk judges the funded attempt as met: it elects a winner
        reporting targets met (public walk)."""
        search = QualitySearch(
            quality_better=Decimal("6.0"),
            quality_worse=Decimal("30.0"),
            quality_targets=self.TARGETS,
            granularity=Decimal("0.5"),
            funding=FUNDING,
        )
        search.record(Decimal("18.0"), _tm(ssim_median=99.5, vmaf_min=91.3))
        assert search.best_targets_met is True
