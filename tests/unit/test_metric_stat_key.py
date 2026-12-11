"""Unit tests for the metric-statistic identity type (unified-quality-summaries
Req 7 base; metric-stat-identity spec).

``MetricStatKey`` is the single naming authority for metric-statistic names:
``display_name`` is the one strict spelling (logged, persisted, and used as a
dict key), ``parse`` is its tolerant inverse for external input, and the
pydantic aliases keep the typed key in memory with display names on disk.
Each test names the contract it guards.
"""
# CHerSun 2026

from dataclasses import FrozenInstanceError

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

from pyqenc.models import QualityTarget
from pyqenc.quality_metrics import (
    MeasuredMetrics,
    MeasuredMetricsYaml,
    MetricStatKey,
    MetricStatKeyYaml,
    MetricType,
    StatisticType,
    TargetedMetrics,
    TargetedMetricsYaml,
)


class _AttemptProbe(BaseModel):
    """Minimal model exercising the measured-role alias on a pydantic field."""

    model_config = {"arbitrary_types_allowed": True}

    metrics: MeasuredMetricsYaml = MeasuredMetrics()


class _WinnerProbe(BaseModel):
    """Minimal model exercising the targeted-role alias on a pydantic field."""

    model_config = {"arbitrary_types_allowed": True}

    metrics: TargetedMetricsYaml = TargetedMetrics()


class _LimiterProbe(BaseModel):
    """Minimal model exercising the pair alias on a pydantic field."""

    limiter: MetricStatKeyYaml


ALL_KEYS: list[MetricStatKey] = [
    MetricStatKey(metric=metric, statistic=statistic)
    for metric in MetricType
    for statistic in StatisticType
]


class TestIdentity:
    """The identity's name and frozenness (Req 7.1–7.2)."""

    def test_happy_path_display_names(self) -> None:
        """The canonical spelling is the token at every level: ``vmaf``,
        ``median``, and the dash-joined ``vmaf-median``."""
        assert MetricType.VMAF.display_name() == "vmaf"
        assert StatisticType.MEDIAN.display_name() == "median"
        key = MetricStatKey(metric=MetricType.VMAF, statistic=StatisticType.MEDIAN)
        assert key.display_name() == "vmaf-median"

    @given(
        metric=st.sampled_from(MetricType),
        statistic=st.sampled_from(StatisticType),
    )
    def test_display_name_round_trips_through_parse(self, metric: MetricType, statistic: StatisticType) -> None:
        """``parse(display_name())`` returns the identity it was derived from."""
        key = MetricStatKey(metric=metric, statistic=statistic)
        assert MetricStatKey.parse(key.display_name()) == key

    @given(
        metric=st.sampled_from(MetricType),
        statistic=st.sampled_from(StatisticType),
    )
    def test_display_name_is_the_strict_dash_spelling(self, metric: MetricType, statistic: StatisticType) -> None:
        """Output is strict: the name is lowercase and dash-separated, never
        the underscore spelling (the earlier sidecar-key form)."""
        name = MetricStatKey(metric=metric, statistic=statistic).display_name()
        assert "_" not in name
        assert name == name.lower()

    @given(metric=st.sampled_from(MetricType))
    def test_metric_safe_name_is_the_token(self, metric: MetricType) -> None:
        """The metric's filesystem-safe name is its token unchanged — the
        measurement log files are named with it."""
        assert metric.safe_name() == metric.display_name()

    def test_display_names_never_collide(self) -> None:
        """Distinct pairs have distinct display names across the closed set."""
        names = [key.display_name() for key in ALL_KEYS]
        assert len(set(names)) == len(ALL_KEYS)

    def test_keys_are_hashable_and_frozen(self) -> None:
        """The type works directly as a dict key and rejects mutation."""
        key = MetricStatKey(metric=MetricType.VMAF, statistic=StatisticType.MEDIAN)
        lookup = {key: 96.0}
        assert lookup[MetricStatKey(metric=MetricType.VMAF, statistic=StatisticType.MEDIAN)] == 96.0
        assert hash(key) == hash(MetricStatKey(metric=MetricType.VMAF, statistic=StatisticType.MEDIAN))
        with pytest.raises(FrozenInstanceError):
            key.statistic = StatisticType.P10  # ty: ignore[invalid-assignment] — rejection is the test's subject


class TestParse:
    """Tolerant input parsing (Req 7.1, Req 7.2)."""

    @pytest.mark.parametrize("key", ALL_KEYS, ids=lambda k: k.display_name())
    def test_parse_round_trips_the_display_name(self, key: MetricStatKey) -> None:
        """``parse(display_name(k)) == k`` for the whole closed cross-product."""
        assert MetricStatKey.parse(key.display_name()) == key

    @given(
        metric=st.sampled_from(MetricType),
        statistic=st.sampled_from(StatisticType),
        separator=st.sampled_from(["-", "_"]),
        upper=st.booleans(),
    )
    def test_parse_ignores_separator_and_case(self, metric: MetricType, statistic: StatisticType, separator: str, upper: bool) -> None:
        """Loose input: dash or underscore and any case parse to the same
        identity (user freedom; older sidecars carry the underscore form)."""
        token = f"{metric.value}{separator}{statistic.value}"
        if upper:
            token = token.upper()
        assert MetricStatKey.parse(token) == MetricStatKey(metric=metric, statistic=statistic)

    def test_parse_accepts_the_med_alias(self) -> None:
        """``med`` is the CLI alias for ``median``."""
        assert MetricStatKey.parse("vmaf-med") == MetricStatKey(
            metric=MetricType.VMAF, statistic=StatisticType.MEDIAN,
        )

    @pytest.mark.parametrize(
        "bad",
        ["vmaf", "", "  ", "vmaf-", "-median", "foo-median", "vmaf-p99", "vmaf-median-extra"],
    )
    def test_parse_fails_loudly(self, bad: str) -> None:
        """No separator, unknown metric, or unknown statistic raise — never a
        silent round-trip of a mistyped key."""
        with pytest.raises(ValueError, match="Invalid (metric-statistic key|metric|statistic)"):
            MetricStatKey.parse(bad)


class TestRoleAliases:
    """The pydantic role-alias boundary: typed maps in memory, display-name
    keys on disk (Req 2.3)."""

    def test_validation_yields_the_role_instances(self) -> None:
        """String-keyed payloads validate into the field's role instance —
        the full-set role for measured fields, the narrowed role for
        targeted ones."""
        attempt = _AttemptProbe.model_validate(
            {"metrics": {"vmaf-median": 96.0, "psnr-p10": 43}}
        )
        assert isinstance(attempt.metrics, MeasuredMetrics)
        assert attempt.metrics[MetricStatKey.parse("vmaf-median")] == 96.0
        assert attempt.metrics[MetricStatKey.parse("psnr-p10")] == 43.0

        winner = _WinnerProbe.model_validate({"metrics": {"vmaf-median": 96.0}})
        assert isinstance(winner.metrics, TargetedMetrics)
        assert winner.metrics[MetricStatKey.parse("vmaf-median")] == 96.0

    def test_save_load_round_trip_preserves_values_and_identities(self) -> None:
        """A save→load cycle preserves the measured values and pair
        identities (Req 6.3) — both roles serialize identically."""
        probe = _AttemptProbe.model_validate(
            {"metrics": {"vmaf-median": 96.0, "ssim-p10": 96.5}}
        )
        reloaded = _AttemptProbe.model_validate(
            yaml.safe_load(yaml.safe_dump(probe.model_dump()))
        )
        assert reloaded == probe
        assert reloaded.metrics == probe.metrics

    def test_legacy_underscore_keys_load_and_re_emit_display_names(self) -> None:
        """A sidecar written with underscore keys loads as the same measurement
        as its display-name spelling, and what is written back is the strict
        display-name form."""
        legacy = _AttemptProbe.model_validate({"metrics": {"vmaf_median": 96.0}})
        assert legacy.metrics == MeasuredMetrics({MetricStatKey.parse("vmaf-median"): 96.0})
        assert legacy.model_dump()["metrics"] == {"vmaf-median": 96.0}

    def test_non_mapping_rejected(self) -> None:
        """A non-mapping payload fails pydantic validation, not silently."""
        with pytest.raises(ValidationError):
            _AttemptProbe.model_validate({"metrics": 5})


class TestKeyAlias:
    """The pydantic pair alias: the typed key in memory, its display name on disk."""

    def test_happy_path_string_becomes_the_key(self) -> None:
        """A persisted pair validates into the typed key and dumps back as its
        display name."""
        probe = _LimiterProbe.model_validate({"limiter": "vmaf-p10"})
        assert probe.limiter == MetricStatKey(metric=MetricType.VMAF, statistic=StatisticType.P10)
        assert probe.model_dump() == {"limiter": "vmaf-p10"}

    def test_legacy_underscore_string_loads_as_the_key(self) -> None:
        """An older underscore spelling loads as the same key and is re-emitted
        in the strict form."""
        probe = _LimiterProbe.model_validate({"limiter": "vmaf_p10"})
        assert probe.limiter == MetricStatKey(metric=MetricType.VMAF, statistic=StatisticType.P10)
        assert probe.model_dump() == {"limiter": "vmaf-p10"}

    @pytest.mark.parametrize("bad", ["vmaf", "vmaf-p99", "foo-p10"])
    def test_invalid_pair_fails_validation(self, bad: str) -> None:
        """An unknown metric or statistic fails pydantic validation — never a
        silent round-trip."""
        with pytest.raises(ValidationError):
            _LimiterProbe.model_validate({"limiter": bad})


class TestQualityTargetIdentity:
    """The target fold: the identity is the pair, validated at construction
    (Req 5.1–5.2, Req 12.2)."""

    def test_parse_yields_the_typed_identity(self) -> None:
        target = QualityTarget.parse("vmaf-med:96.0")
        assert target.identity == MetricStatKey(
            metric=MetricType.VMAF, statistic=StatisticType.MEDIAN,
        )
        assert target.value == 96.0

    def test_construction_rejects_unknown_statistic(self) -> None:
        """A statistic outside the closed set fails at construction — never
        at first use."""
        with pytest.raises(ValidationError):
            QualityTarget(
                identity={"metric": "vmaf", "statistic": "p99"},  # type: ignore[arg-type]
                value=90.0,
            )

    def test_construction_rejects_unknown_metric(self) -> None:
        """A metric outside the closed set fails at construction."""
        with pytest.raises(ValidationError):
            QualityTarget(
                identity={"metric": "vmaf2", "statistic": "min"},  # type: ignore[arg-type]
                value=90.0,
            )
