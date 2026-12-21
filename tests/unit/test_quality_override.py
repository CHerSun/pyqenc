"""Unit tests for the -q/--quality override, its validation, and derived fixed mode.

Covers the fixed-quality spec's config layer (Req 1–4):

- ``-q`` parsing: single value, pair separators (``:``, ``-``, ``..``),
  unordered input, error forms.
- Override application through ``AppConfig.build_encoding_plan``: per-codec
  direction (CRF and VBR), precedence over profile ranges,
  ``default_quality`` auto-adjust.
- Validation at the shared range-validation site: subset-of-codec and endpoint
  granularity alignment for the CLI override, profile-declared ranges, and
  codec-declared ranges (multi-codec intersection included).
- Derived run mode: ``EncodingPlan.fixed_quality`` derivation and the
  mixed-mode / uniform-label loud exits in ``build_encoding_plan``.
- Searched configs (no override) resolve unchanged.
"""

import argparse
import logging
from copy import replace
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from pyqenc.app_config import (
    AppConfig,
    load_app_config,
)
from pyqenc.cli import _parse_quality_override
from pyqenc.models import CodecConfig, EncodingPlan

_DEFAULT_CONFIG = load_app_config(default_only=True)


def _config_with_strategies(*patterns: str) -> AppConfig:
    """Build a default-config ``AppConfig`` with the given strategy patterns.

    Strategies are injected into the dumped default config and re-validated,
    so the config is constructed through the supported ``model_validate``
    path; resolution itself happens per-call via ``build_encoding_plan``.
    """
    config_dict = _DEFAULT_CONFIG.model_dump()
    config_dict["encoding"]["strategies"] = list(patterns)
    return AppConfig.model_validate(config_dict)


def _resolve_with_override(
    patterns: list[str],
    override: tuple[Decimal, Decimal] | None,
) -> EncodingPlan:
    """Resolve the given patterns under a ``-q`` override; returns the plan."""
    config = _config_with_strategies(*patterns)
    return config.build_encoding_plan(optimize=True, measure=True, quality=override)


# ---------------------------------------------------------------------------
# CLI parsing
# ---------------------------------------------------------------------------

class TestParseQualityOverride:
    """``_parse_quality_override``: all accepted forms and error forms."""

    def test_none_when_flag_absent(self) -> None:
        assert _parse_quality_override(None) is None

    def test_single_value_becomes_fixed_pair(self) -> None:
        assert _parse_quality_override("18") == (Decimal("18"), Decimal("18"))

    def test_single_decimal_value(self) -> None:
        assert _parse_quality_override("18.5") == (Decimal("18.5"), Decimal("18.5"))

    def test_colon_pair(self) -> None:
        assert _parse_quality_override("18:24") == (Decimal("18"), Decimal("24"))

    def test_dash_pair(self) -> None:
        assert _parse_quality_override("18-24") == (Decimal("18"), Decimal("24"))

    def test_dotdot_pair(self) -> None:
        assert _parse_quality_override("18..24") == (Decimal("18"), Decimal("24"))

    def test_pair_returned_in_input_order(self) -> None:
        """The parser does not canonicalize — order normalization is owned
        solely by ``AppConfig.build_encoding_plan`` (pinned there)."""
        assert _parse_quality_override("24:18") == (Decimal("24"), Decimal("18"))

    def test_whitespace_tolerated(self) -> None:
        assert _parse_quality_override(" 18 : 24 ") == (Decimal("18"), Decimal("24"))

    def test_decimal_pair_with_separator(self) -> None:
        assert _parse_quality_override("18.5-22.5") == (Decimal("18.5"), Decimal("22.5"))

    @pytest.mark.parametrize("bad", ["", "   ", "abc", "18:24:30", "18:aa", "a-b", ":"])
    def test_invalid_values_raise(self, bad: str) -> None:
        with pytest.raises(ValueError, match="quality"):
            _parse_quality_override(bad)


# ---------------------------------------------------------------------------
# Override application through build_encoding_plan()
# ---------------------------------------------------------------------------

class TestOverrideApplication:
    """The override threads into strategy resolution as the effective range."""

    def test_crf_direction_better_lower(self) -> None:
        plan = _resolve_with_override(["h265-aq"], (Decimal("18"), Decimal("24")))
        (strategy,) = plan.strategies
        assert strategy.codec.quality_better == Decimal("18")
        assert strategy.codec.quality_worse == Decimal("24")

    def test_crf_unordered_input_normalized(self) -> None:
        plan = _resolve_with_override(["h265-aq"], (Decimal("24"), Decimal("18")))
        (strategy,) = plan.strategies
        assert strategy.codec.quality_better == Decimal("18")
        assert strategy.codec.quality_worse == Decimal("24")

    def test_vbr_direction_better_higher(self) -> None:
        # VBR codec range is [99.5, 0.5] (higher = better): the canonical
        # (lower, upper) override must be re-ordered into that convention.
        plan = _resolve_with_override(
            ["nvenc-h265-10bit-vbr"], (Decimal("10"), Decimal("40")),
        )
        (strategy,) = plan.strategies
        assert strategy.codec.quality_better == Decimal("40")
        assert strategy.codec.quality_worse == Decimal("10")

    def test_override_replaces_profile_range(self) -> None:
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["profiles"]["h265-aq"]["quality_range"] = [12.0, 20.0]
        config = AppConfig.model_validate(config_dict)
        plan = config.build_encoding_plan(optimize=True, measure=True,
            strategies = ["h265-aq"],
            quality    = (Decimal("22"), Decimal("26")),
        )
        (strategy,) = plan.strategies
        # CLI wins over the profile band entirely.
        assert (strategy.codec.quality_better, strategy.codec.quality_worse) == (
            Decimal("22"), Decimal("26"),
        )

    def test_fixed_quality_derivation_single_point(self) -> None:
        plan = _resolve_with_override(["h265-aq", "h264"], (Decimal("18"), Decimal("18")))
        assert plan.fixed_quality is True
        assert all(
            s.codec.quality_better == s.codec.quality_worse == Decimal("18")
            for s in plan.strategies
        )

    def test_fixed_quality_false_for_ranged_override(self) -> None:
        plan = _resolve_with_override(["h265-aq"], (Decimal("18"), Decimal("24")))
        assert plan.fixed_quality is False

    def test_default_quality_auto_adjusted_to_override(self, caplog: pytest.LogCaptureFixture) -> None:
        # h265 default_quality is 18.0; pinning to 20 excludes it → nearest
        # bound (20) with a recorded adjustment.
        with caplog.at_level(logging.DEBUG, logger="pyqenc.app_config"):
            plan = _resolve_with_override(["h265-aq"], (Decimal("20"), Decimal("20")))
        (strategy,) = plan.strategies
        assert strategy.codec.default_quality == Decimal("20")
        assert "default_quality" in caplog.text and "adjusted" in caplog.text

    def test_default_quality_untouched_when_inside_override(self) -> None:
        plan = _resolve_with_override(["h265-aq"], (Decimal("16"), Decimal("22")))
        (strategy,) = plan.strategies
        assert strategy.codec.default_quality == Decimal("18.0")

    def test_default_quality_auto_adjusted_for_profile_narrowing(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The same auto-adjust applies retroactively to profile-declared
        # narrowing (pre-existing gap closed by the spec).
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["profiles"]["h265-aq"]["quality_range"] = [20.0, 24.0]
        config = AppConfig.model_validate(config_dict)
        with caplog.at_level(logging.DEBUG, logger="pyqenc.app_config"):
            plan = config.build_encoding_plan(optimize=True, measure=True, strategies=["h265-aq"])
        (strategy,) = plan.strategies
        assert strategy.codec.default_quality == Decimal("20.0")
        assert "default_quality" in caplog.text

    def test_vbr_default_quality_adjusted_to_lower_bound(self) -> None:
        # VBR default 20.0; override [30, 60] excludes it → nearest bound is 30.
        plan = _resolve_with_override(
            ["nvenc-h265-10bit-vbr"], (Decimal("30"), Decimal("60")),
        )
        (strategy,) = plan.strategies
        assert strategy.codec.default_quality == Decimal("30")


class TestSearchedRunsUnchanged:
    """Without the override, resolution is identical to today's behavior."""

    def test_no_override_resolves_default_ranges(self) -> None:
        plan = _resolve_with_override(["h265-aq", "h264"], None)
        default_plan = _config_with_strategies("h265-aq", "h264").build_encoding_plan(optimize=True, measure=True)
        assert [
            (s.codec.quality_better, s.codec.quality_worse) for s in plan.strategies
        ] == [
            (s.codec.quality_better, s.codec.quality_worse)
            for s in default_plan.strategies
        ]
        assert plan.fixed_quality is False

    def test_override_clearing_restores_original_ranges(self) -> None:
        config = _config_with_strategies("h265-aq")
        original = [
            (s.codec.quality_better, s.codec.quality_worse)
            for s in config.build_encoding_plan(optimize=True, measure=True).strategies
        ]
        plan = config.build_encoding_plan(optimize=True, measure=True, quality=(Decimal("18"), Decimal("18")))
        assert plan.fixed_quality is True
        restored = config.build_encoding_plan(optimize=True, measure=True)
        assert [
            (s.codec.quality_better, s.codec.quality_worse)
            for s in restored.strategies
        ] == original


class TestMeasuresAttempts:
    """The plan's attempt-measurement derivation (``--no-measure`` wiring)."""

    def test_searched_always_measures(self) -> None:
        """The search steers by measurements — the flag never disables them."""
        plan = _config_with_strategies("h265-aq").build_encoding_plan(
            optimize=True, measure=False,
        )
        assert plan.fixed_quality is False
        assert plan.measures_attempts is True

    def test_fixed_default_measures(self) -> None:
        plan = _resolve_with_override(["h265-aq"], (Decimal("18"), Decimal("18")))
        assert plan.measures_attempts is True

    def test_fixed_no_measure_skips_attempts_even_with_elimination(self) -> None:
        """The elimination feeds on the optimization phase's own measured
        test population, never on full-video attempts — opted-out reporting
        (no judged tables, no merged measurement) leaves them unconsumed."""
        plan = _config_with_strategies("h265-aq", "h264").build_encoding_plan(
            optimize=True, measure=False, quality=(Decimal("18"), Decimal("18")),
        )
        assert plan.fixed_quality is True
        assert len(plan.strategies) == 2
        assert plan.measures_attempts is False

    def test_fixed_no_optimize_skips_attempt_measurement(self) -> None:
        """No elimination runs, so no anchor exists to judge attempts — they
        encode unmeasured even with measurements on (the merged-output
        measurement remains)."""
        plan = _config_with_strategies("h265-aq", "h264").build_encoding_plan(
            optimize=False, measure=True, quality=(Decimal("18"), Decimal("18")),
        )
        assert plan.fixed_quality is True
        assert plan.measures_attempts is False

    def test_fixed_no_measure_no_elimination_skips_attempts(self) -> None:
        """No elimination applies (--no-optimize or a single strategy): the
        optimization phase is skipped, no anchor judges the attempts — they
        are not measured (approved-plan table row)."""
        single = _config_with_strategies("h265-aq").build_encoding_plan(
            optimize=True, measure=False, quality=(Decimal("18"), Decimal("18")),
        )
        assert single.fixed_quality is True
        assert single.measures_attempts is False

        no_optimize = _config_with_strategies("h265-aq", "h264").build_encoding_plan(
            optimize=False, measure=False, quality=(Decimal("18"), Decimal("18")),
        )
        assert no_optimize.fixed_quality is True
        assert no_optimize.measures_attempts is False


# ---------------------------------------------------------------------------
# Validation: subset + endpoint granularity alignment
# ---------------------------------------------------------------------------

class TestOverrideValidation:
    """The override lives at the shared range-validation site (Req 2)."""

    def test_subset_below_rejected(self) -> None:
        with pytest.raises(ValueError, match="subset"):
            _resolve_with_override(["h265-aq"], (Decimal("1"), Decimal("24")))

    def test_subset_above_rejected(self) -> None:
        with pytest.raises(ValueError, match="subset"):
            _resolve_with_override(["h265-aq"], (Decimal("18"), Decimal("31")))

    def test_vbr_subset_rejected(self) -> None:
        with pytest.raises(ValueError, match="subset"):
            _resolve_with_override(
                ["nvenc-h265-10bit-vbr"], (Decimal("0.2"), Decimal("24")),
            )

    def test_single_point_granularity_rejected(self) -> None:
        # av1 granularity is 1 (integer steps): -q 18.5 must exit loudly
        # naming the codec and the nearest aligned values.
        with pytest.raises(ValueError, match=r"av1.*aligned values are 18\.0 and 19\.0"):
            _resolve_with_override(["av1"], (Decimal("18.5"), Decimal("18.5")))

    def test_pair_granularity_rejected(self) -> None:
        # h265 granularity 0.5: fractional quarters are off the grid.
        with pytest.raises(ValueError, match="granularity 0.5"):
            _resolve_with_override(["h265-aq"], (Decimal("22.3"), Decimal("28.7")))

    def test_multi_codec_intersection(self) -> None:
        # h265 (0.5) + AV1 (1.0) matched by one override: the coarsest step
        # wins — 18.5 is legal for h265 but must fail naming the AV1 side.
        with pytest.raises(ValueError, match=r"av1.*aligned values are 18\.0 and 19\.0"):
            _resolve_with_override(["h265-aq", "av1"], (Decimal("18.5"), Decimal("18.5")))

    def test_aligned_pair_accepted_across_codecs(self) -> None:
        plan = _resolve_with_override(["h265-aq", "av1"], (Decimal("18"), Decimal("24")))
        assert len(plan.strategies) == 2


class TestProfileAndCodecAlignment:
    """Endpoint alignment applies retroactively to profile- and codec-declared ranges."""

    def test_profile_range_misaligned_rejected_at_load(self) -> None:
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["profiles"]["h265-aq"]["quality_range"] = [18.5, 24.0]
        # av1 codec granularity is 1 — an av1 profile with a fractional bound
        # must fail validation at config load.
        config_dict["profiles"]["av1"]["quality_range"] = [18.5, 24.0]
        with pytest.raises(ValidationError, match="granularity 1"):
            AppConfig.model_validate(config_dict)

    def test_profile_range_aligned_accepted(self) -> None:
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["profiles"]["av1"]["quality_range"] = [18.0, 24.0]
        config = AppConfig.model_validate(config_dict)
        plan = config.build_encoding_plan(optimize=True, measure=True, strategies=["av1"])
        (strategy,) = plan.strategies
        assert strategy.codec.quality_better == Decimal("18.0")

    def test_codec_range_misaligned_rejected(self) -> None:
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["codecs"]["av1-10bit"]["quality_range"] = [4.5, 30]
        with pytest.raises(ValidationError, match="not an exact multiple"):
            AppConfig.model_validate(config_dict)


class TestCodecDefaultQuality:
    """A codec's own ``default_quality`` and ``quality_granularity`` are validated
    with its range at load, and again on every replacement — the path the
    encoding plan takes for a narrowed codec.  The narrowing itself is
    ``TestOverrideApplication``: the default moves to the nearest bound, and the
    moved value is what these rules then check.
    """

    def test_off_grid_default_quality_rejected_at_load(self) -> None:
        """A codec ``default_quality`` off the granularity grid is rejected at
        load, naming the codec and the nearest aligned values.

        Bug prevented: the off-grid start passed config loading and reached the
        encoding phase, where the search asserted only once the first attempt
        had been encoded (issue #116).
        """
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["codecs"]["h265-10bit"]["default_quality"] = 18.3
        with pytest.raises(
            ValidationError,
            match=r"h265-10bit.*default_quality.*18\.3.*aligned values are 18\.0 and 18\.5",
        ):
            AppConfig.model_validate(config_dict)

    def test_out_of_range_default_quality_rejected_at_load(self) -> None:
        """A codec ``default_quality`` outside its own range is rejected at load,
        naming the range.

        Bug prevented: only a range narrowed by ``-q`` or a profile moved the
        default; a default outside the codec's own range was accepted and the
        search asserted on it (issue #116).
        """
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["codecs"]["h265-10bit"]["default_quality"] = 32
        with pytest.raises(
            ValidationError,
            match=r"default_quality 32 lies outside the quality range \[2\.0, 30\.0\]",
        ):
            AppConfig.model_validate(config_dict)

    @pytest.mark.parametrize("granularity", ["0", "-0.5"])
    def test_non_positive_granularity_rejected_as_a_validation_error(self, granularity: str) -> None:
        """A zero or negative ``quality_granularity`` is a validation error
        naming the codec.

        Bug prevented: zero escaped config loading as a raw
        ``decimal.InvalidOperation`` out of the endpoint rule's modulo, and a
        negative value was accepted (issue #116).
        """
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["codecs"]["h265-10bit"]["quality_granularity"] = granularity
        with pytest.raises(
            ValidationError,
            match=rf"h265-10bit.*quality_granularity must be positive, got {granularity}",
        ):
            AppConfig.model_validate(config_dict)

    def test_replaced_codec_is_revalidated(self) -> None:
        """The encoding plan narrows a codec through ``copy.replace``, and the
        replacement is validated like a construction: a default quality moved
        off the grid is refused on that path too.

        Bug prevented: an effective codec escaping the rule the loaded config
        passed (issue #116).
        """
        codec = _DEFAULT_CONFIG.codecs["h265-10bit"]
        with pytest.raises(ValidationError, match="not an exact multiple"):
            replace(codec, default_quality=Decimal("18.3"))


class TestCodecDefaultQualityProperties:
    """The rule over generated grids."""

    @given(
        granularity=st.decimals(
            min_value=Decimal("0.05"), max_value=Decimal("5"), places=2,
            allow_nan=False, allow_infinity=False,
        ),
        start=st.integers(min_value=-50, max_value=50),
        width=st.integers(min_value=1, max_value=40),
        offset=st.integers(min_value=0, max_value=40),
    )
    def test_properties_default_on_the_grid_inside_the_range_constructs(
        self, granularity: Decimal, start: int, width: int, offset: int,
    ) -> None:
        """A range of whole steps admits exactly the defaults that are whole
        steps inside it.

        Bug prevented: a default on the grid and inside the range rejected, or
        one off the grid or beyond an endpoint accepted (issue #116).
        """

        def codec(default: Decimal) -> CodecConfig:
            return CodecConfig(
                name               = "generated",
                quality_label      = "Q",
                quality_granularity = granularity,
                quality_range      = (
                    Decimal(start) * granularity, Decimal(start + width) * granularity,
                ),
                default_quality    = default,
                default_preset     = "p",
                presets            = ("p",),
            )

        default = Decimal(start + offset) * granularity
        if offset <= width:
            assert codec(default).default_quality == default
        else:
            with pytest.raises(ValidationError, match="lies outside the quality range"):
                codec(default)
        with pytest.raises(ValidationError, match="not an exact multiple"):
            codec(default + granularity / 10)


# ---------------------------------------------------------------------------
# build_encoding_plan mode checks (exercised through _build_config)
# ---------------------------------------------------------------------------

def _build_args(**overrides: object) -> argparse.Namespace:
    """A minimal namespace carrying only the probed override attributes."""
    defaults: dict[str, object] = {
        "include": None, "exclude": None,
        "min_scene_length": None,
        "targets": None, "strategies": None, "quality": None,
        "optimize": True, "measure": True, "concurrency": None,
        "sampling": None, "no_visual_hash": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _build_config_isolated(
    monkeypatch: pytest.MonkeyPatch,
    args: argparse.Namespace,
    *,
    base_config: AppConfig | None = None,
) -> EncodingPlan:
    """``_build_config`` + ``_build_plan`` pinned to the bundled default.

    Returns the resolved ``EncodingPlan`` (the mode-check surface); the
    module-level default is deep-copied so it stays pristine for other tests.
    """
    config = (base_config if base_config is not None else _DEFAULT_CONFIG).model_copy(deep=True)
    monkeypatch.setattr("pyqenc.cli.load_app_config", lambda: config)
    from pyqenc.cli import _build_config as build_config
    from pyqenc.cli import _build_plan as resolve_plan
    return resolve_plan(args, build_config(args))


def _build_config_only(
    monkeypatch: pytest.MonkeyPatch,
    args: argparse.Namespace,
) -> AppConfig:
    """``_build_config`` alone (the audio-subcommand surface — no plan)."""
    config = _DEFAULT_CONFIG.model_copy(deep=True)
    monkeypatch.setattr("pyqenc.cli.load_app_config", lambda: config)
    from pyqenc.cli import _build_config as build_config
    return build_config(args)


class TestBuildConfigModeChecks:
    """Post-resolve loud exits in ``build_encoding_plan`` via ``_build_config`` (Req 3.2, Req 4)."""

    def test_uniform_label_required_under_q(self, monkeypatch: pytest.MonkeyPatch) -> None:
        args = _build_args(strategies="h265-aq,vulkan-h265-10bit-qp", quality="18")
        with pytest.raises(ValueError, match="different quality labels.*CRF.*QP"):
            _build_config_isolated(monkeypatch, args)

    def test_same_label_families_accepted_under_q(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # h265-aq and av1 both carry the default "CRF" label — string equality
        # passes; knob-scale incomparability is the banner's message, not a stop.
        args = _build_args(strategies="h265-aq,av1", quality="18")
        plan = _build_config_isolated(monkeypatch, args)
        assert plan.fixed_quality is True

    def test_mixed_fixed_and_searched_stops(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["profiles"]["h265-aq"]["quality_range"] = [18.0, 18.0]
        base = AppConfig.model_validate(config_dict)
        args = _build_args(strategies="h265-aq,h264")
        with pytest.raises(ValueError, match="Mixed fixed and searched"):
            _build_config_isolated(monkeypatch, args, base_config=base)

    def test_q_pinning_all_strategies_avoids_mixed_stop(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        args = _build_args(strategies="h265-aq,h264", quality="20")
        plan = _build_config_isolated(monkeypatch, args)
        assert plan.fixed_quality is True

    def test_default_config_builds_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The default searched configuration must build identically (no -q).
        plan = _build_config_isolated(monkeypatch, _build_args())
        assert plan.fixed_quality is False

    def test_no_optimize_flag_lands_on_the_plan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The mode switch is volatile run intent: argparse default True,
        # --no-optimize carries False into EncodingPlan.optimize — the
        # config never sees it.
        plan_on = _build_config_isolated(monkeypatch, _build_args())
        plan_off = _build_config_isolated(monkeypatch, _build_args(optimize=False))
        assert plan_on.optimize is True
        assert plan_off.optimize is False

    def test_no_measure_flag_lands_on_the_plan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Same shape as --no-optimize: argparse default True, --no-measure
        # carries False into EncodingPlan.measure — the config never sees it.
        plan_on = _build_config_isolated(monkeypatch, _build_args())
        plan_off = _build_config_isolated(monkeypatch, _build_args(measure=False))
        assert plan_on.measure is True
        assert plan_off.measure is False

    def test_invalid_q_exits_with_value_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        args = _build_args(strategies="h265-aq,av1", quality="18.5")
        with pytest.raises(ValueError, match="granularity 1"):
            _build_config_isolated(monkeypatch, args)


class TestPlanConstructionInvariants:
    """The plan's own construction-time invariants (typed after-validators)."""

    def test_no_strategies_is_loud(self) -> None:
        """An empty strategy set is a configuration error at the run boundary,
        not a phase failure minutes into the pipeline."""
        config = _config_with_strategies()
        config.encoding.strategies = []
        with pytest.raises(ValueError, match="no strategies.*nothing to encode"):
            config.build_encoding_plan(optimize=True, measure=True)

    def test_searched_run_without_targets_is_loud(self) -> None:
        """Without targets a searched run degenerates into a single
        default-quality encode — no bar means no search."""
        config = _config_with_strategies("h265-aq", "h264")
        with pytest.raises(ValueError, match="Searched run has no quality targets"):
            config.build_encoding_plan(optimize=True, measure=True, targets=[])

    def test_fixed_run_without_targets_allowed(self) -> None:
        """Fixed runs legitimately omit targets (the API-legal empty list):
        the fixed knob is the reference and config targets drive nothing
        there — a script-driven fixed run invents no targets."""
        config = _config_with_strategies("h265-aq")
        plan = config.build_encoding_plan(optimize=True, measure=True,
            strategies=["h265-aq"], targets=[], quality=(Decimal("18"), Decimal("18")),
        )
        assert plan.fixed_quality is True
        assert plan.targets == []


class TestAudioPassNeverResolves:
    """The audio subcommand must not depend on the video config resolving."""

    def test_no_quality_args_no_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A namespace without quality arguments (the audio parser's shape)
        builds a config without ever touching plan resolution — so a
        video-degenerate config (e.g. targets stripped by a fixed-only or
        audio-only user) cannot fail the audio pass."""
        def _boom(self: AppConfig, **_kwargs: object) -> EncodingPlan:
            raise AssertionError("the audio pass must not resolve the plan")

        monkeypatch.setattr(AppConfig, "build_encoding_plan", _boom)
        # An audio-shaped namespace: no strategies/targets/quality attrs at all.
        audio_args = argparse.Namespace(include=None, exclude=None)
        config = _build_config_only(monkeypatch, audio_args)
        assert isinstance(config, AppConfig)

# ---------------------------------------------------------------------------
# Funding knobs (encoding.funding_scale / encoding.funding_max)
# ---------------------------------------------------------------------------

class TestFundingConfig:
    """The funding knobs: config-required, bounded, and the plan's only source."""

    def test_keys_are_required(self) -> None:
        """No code default exists — a config without the keys fails to load."""
        for key in ("funding_scale", "funding_max"):
            config_dict = _DEFAULT_CONFIG.model_dump()
            del config_dict["encoding"][key]
            with pytest.raises(ValidationError):
                AppConfig.model_validate(config_dict)

    def test_scale_must_be_positive(self) -> None:
        """A zero or negative multiplier is a broken policy, rejected at load."""
        for bad in (0.0, -0.5):
            config_dict = _DEFAULT_CONFIG.model_dump()
            config_dict["encoding"]["funding_scale"] = bad
            with pytest.raises(ValidationError):
                AppConfig.model_validate(config_dict)

    def test_max_is_a_normalized_cap(self) -> None:
        """funding_max lives on the normalized scale: within (0, 1.0]."""
        for bad in (0.0, 1.5):
            config_dict = _DEFAULT_CONFIG.model_dump()
            config_dict["encoding"]["funding_max"] = bad
            with pytest.raises(ValidationError):
                AppConfig.model_validate(config_dict)

    def test_plan_carries_the_config_values(self) -> None:
        """The plan's funding is the config's, verbatim — no other source."""
        from pyqenc.models import FundingPolicy

        config_dict = _DEFAULT_CONFIG.model_dump()
        config_dict["encoding"]["funding_scale"] = 0.5
        config_dict["encoding"]["funding_max"] = 0.8
        plan = AppConfig.model_validate(config_dict).build_encoding_plan(
            optimize=True, measure=True,
        )
        assert plan.funding == FundingPolicy(scale=0.5, maximum=0.8)
