"""Unit tests of the log formatting helpers."""

from typing import ClassVar

from hypothesis import given, settings
from hypothesis import strategies as st

from pyqenc.quality_metrics import MetricStatKey, TargetedMetrics
from pyqenc.utils.log_format import fmt_metric_summary, fmt_metric_value

_KEYS = [
    MetricStatKey.parse(f"{metric}-{statistic}")
    for metric in ("vmaf", "ssim", "psnr")
    for statistic in ("min", "median")
]
"""Distinct metric-statistic pairs the property draws its metrics from."""


class TestFmtMetricSummary:
    """The worst target of an attempt line carries the mark its caller gives.

    Bug guarded: the helper decided the mark itself, from the measured value
    against the bar, while the line's status came from the verdict — so a
    soft target funded by the attempt's budget was marked as a miss on a line
    that read "funded" (spec 2026-12-20 budget-shifted-soft-targets).
    """

    METRICS: ClassVar[TargetedMetrics] = TargetedMetrics({
        MetricStatKey.parse("ssim-min"): 97.8,
        MetricStatKey.parse("vmaf-min"): 91.9,
    })
    WORST: ClassVar[MetricStatKey] = MetricStatKey.parse("vmaf-min")

    def test_happy_path_the_worst_target_carries_the_given_mark(self) -> None:
        """The worst-deficit target ends with the caller's mark; every other
        value stays unmarked and the columns keep their width."""
        summary = fmt_metric_summary(self.METRICS, self.WORST, "≈")

        assert summary == "ssim-min=97.8  vmaf-min=91.9≈"

    def test_error_handling_an_unmeasured_worst_target_marks_nothing(self) -> None:
        """Without a worst target, or with one the metrics do not carry, no
        value is marked and nothing is dropped."""
        for worst in (None, MetricStatKey.parse("psnr-min")):
            summary = fmt_metric_summary(self.METRICS, worst, "✘")

            assert summary == "ssim-min=97.8  vmaf-min=91.9"

    @given(
        values=st.lists(st.floats(min_value=0.0, max_value=100.0), min_size=1, max_size=len(_KEYS)),
        worst=st.sampled_from(_KEYS),
        mark=st.sampled_from(["•", "≈", "✘"]),
    )
    @settings(max_examples=100)
    def test_properties_exactly_the_worst_target_is_marked(
        self, values: list[float], worst: MetricStatKey, mark: str,
    ) -> None:
        """For any metrics and any mark, the summary carries every value once
        and the mark ends exactly the entry of the worst target — or of no
        entry when that target was not measured."""
        metrics = TargetedMetrics(dict(zip(_KEYS, values)))
        tokens  = fmt_metric_summary(metrics, worst, mark).split(" ")

        for key, value in metrics.items():
            reading = f"{key.display_name()}={fmt_metric_value(value)}"
            assert reading in tokens or f"{reading}{mark}" in tokens
        expected = (
            [f"{worst.display_name()}={fmt_metric_value(metrics[worst])}{mark}"]
            if worst in metrics else []
        )
        assert [token for token in tokens if token.endswith(mark)] == expected
