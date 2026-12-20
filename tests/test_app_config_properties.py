"""Property-based tests for AppConfig and _deep_merge.

# Feature: config-refactor
**Validates: Requirements 2.2, 2.5**
"""

import os
from typing import ClassVar

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from pyqenc.app_config import _deep_merge, load_app_config
from pyqenc.audio.filters import PeakNormInstance
from pyqenc.constants import HAMPEL_LOOKBACK
from pyqenc.models import Strategy
from pyqenc.quality_metrics import MetricStatKey

# ---------------------------------------------------------------------------
# Shared strategies
# ---------------------------------------------------------------------------

# Concrete (non-wildcard) profile+preset pairs that resolve to exactly one
# Strategy each — derived from the bundled config so profile renames cannot
# stale this alphabet.
_BUNDLED_CONFIG = load_app_config(default_only=True)
_VALID_STRATEGY_PATTERNS: list[str] = [
    f"{profile}+{_BUNDLED_CONFIG.codecs[profile_cfg.codec].default_preset}"
    for profile, profile_cfg in sorted(_BUNDLED_CONFIG.profiles.items())
]

# Scalars: booleans, integers, floats, strings (but not dicts or lists)
_scalar = st.one_of(
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(),
)

# Simple flat dict: keys are short strings, values are scalars
_flat_dict = st.dictionaries(
    keys=st.text(min_size=1, max_size=20),
    values=_scalar,
    min_size=1,
    max_size=10,
)


# ---------------------------------------------------------------------------
# Property 1: Deep-merge preserves base scalar when override absent
#
# For any valid base config dict and any override dict that does NOT contain
# a given scalar key, the merged result must contain the same value for that
# key as the base.
#
# Bug this catches: if _deep_merge accidentally drops base keys whose
# counterparts do not appear in the override dict, the assertion below fails.
#
# **Validates: Requirements 2.2, 2.5**
# ---------------------------------------------------------------------------

class TestDeepMergePreservesBaseScalarWhenOverrideAbsent:
    """Property 1: base scalar keys absent from override are preserved in result.

    **Validates: Requirements 2.2, 2.5**
    """

    @given(base=_flat_dict, extra=_flat_dict, scalar_value=_scalar)
    @settings(max_examples=500)
    def test_base_scalar_preserved_when_key_absent_from_override(
        self,
        base: dict,
        extra: dict,
        scalar_value: object,
    ) -> None:
        """Merged result retains the base value for any key not present in override.

        # Feature: config-refactor, Property 1
        **Validates: Requirements 2.2, 2.5**
        """
        # Use a sentinel key guaranteed not to collide with any key in `extra`
        SENTINEL_KEY = "__pbt_sentinel_key__"

        base_with_sentinel: dict = {**base, SENTINEL_KEY: scalar_value}

        # Build override that explicitly does NOT contain the sentinel key
        override: dict = {k: v for k, v in extra.items() if k != SENTINEL_KEY}

        result = _deep_merge(base_with_sentinel, override)

        assert SENTINEL_KEY in result, (
            f"_deep_merge dropped base key {SENTINEL_KEY!r} "
            f"that was absent from override.\n"
            f"  base value : {scalar_value!r}\n"
            f"  override   : {override!r}\n"
            f"  result keys: {list(result.keys())}"
        )
        assert result[SENTINEL_KEY] == scalar_value, (
            f"_deep_merge changed the base value for key {SENTINEL_KEY!r} "
            f"even though override did not contain that key.\n"
            f"  expected : {scalar_value!r}\n"
            f"  got      : {result[SENTINEL_KEY]!r}"
        )

    @given(base=_flat_dict)
    @settings(max_examples=300)
    def test_empty_override_leaves_all_base_keys_intact(self, base: dict) -> None:
        """Merging with an empty override dict returns a copy of the entire base.

        Bug: if _deep_merge returns an empty dict (or drops any key) when
        override is {}, every base key would be silently lost.

        # Feature: config-refactor, Property 1
        **Validates: Requirements 2.2, 2.5**
        """
        result = _deep_merge(base, {})

        for key, expected_value in base.items():
            assert key in result, (
                f"_deep_merge(base, {{}}) dropped base key {key!r}.\n"
                f"  base   : {base!r}\n"
                f"  result : {result!r}"
            )
            assert result[key] == expected_value, (
                f"_deep_merge(base, {{}}) changed value for key {key!r}.\n"
                f"  expected : {expected_value!r}\n"
                f"  got      : {result[key]!r}"
            )


# ---------------------------------------------------------------------------
# Property 2: Deep-merge override wins on scalar conflict
#
# For any valid base config dict and override dict that share a scalar key
# with different values, the merged result must use the override's value.
#
# Bug this catches: if _deep_merge accidentally keeps the base value when
# override has a different scalar at the same key, the assertion below fails.
#
# **Validates: Requirements 2.1**
# ---------------------------------------------------------------------------

class TestDeepMergeOverrideWinsOnScalarConflict:
    """Property 2: when base and override share a scalar key, override value wins.

    **Validates: Requirements 2.1**
    """

    @given(
        base=_flat_dict,
        extra=_flat_dict,
        base_value=_scalar,
        override_value=_scalar,
    )
    @settings(max_examples=500)
    def test_override_scalar_wins_over_base_scalar(
        self,
        base: dict,
        extra: dict,
        base_value: object,
        override_value: object,
    ) -> None:
        """Merged result uses the override value when both dicts share a scalar key.

        Bug condition: _deep_merge returns the base value for the conflicting key
        instead of the override value — i.e. override is silently ignored.

        # Feature: config-refactor, Property 2
        **Validates: Requirements 2.1**
        """
        # Ensure the two scalar values are distinct so there is an actual conflict
        # to test. When hypothesis generates equal values the property is vacuously
        # true, so we skip those cases rather than risk a false green.
        from hypothesis import assume
        assume(base_value != override_value)

        SENTINEL_KEY = "__pbt_override_sentinel__"

        base_with_sentinel: dict     = {**base,  SENTINEL_KEY: base_value}
        override_with_sentinel: dict = {**extra, SENTINEL_KEY: override_value}

        result = _deep_merge(base_with_sentinel, override_with_sentinel)

        assert SENTINEL_KEY in result, (
            f"_deep_merge dropped the sentinel key {SENTINEL_KEY!r} entirely.\n"
            f"  base value     : {base_value!r}\n"
            f"  override value : {override_value!r}\n"
            f"  result keys    : {list(result.keys())}"
        )
        assert result[SENTINEL_KEY] == override_value, (
            f"_deep_merge kept the base value for key {SENTINEL_KEY!r} "
            f"instead of using the override value.\n"
            f"  base value     : {base_value!r}\n"
            f"  override value : {override_value!r}\n"
            f"  got            : {result[SENTINEL_KEY]!r}"
        )


# ---------------------------------------------------------------------------
# Property 3: Deep-merge recursively merges nested dicts
#
# For any base config dict and override dict where both contain the same
# dict-valued key, the merged result must contain all keys from both
# sub-dicts, with the override winning on any conflicting scalar leaf.
#
# Bug this catches: if _deep_merge does a shallow merge (override's sub-dict
# completely replaces base's sub-dict instead of recursively merging),
# base-only keys in the nested dict would be silently dropped.
#
# **Validates: Requirements 2.3**
# ---------------------------------------------------------------------------


class TestDeepMergeRecursivelyMergesNestedDicts:
    """Property 3: when both dicts share a dict-valued key, the sub-dicts are
    merged recursively rather than replaced wholesale.

    **Validates: Requirements 2.3**
    """

    @given(
        base_only=_flat_dict,
        override_only=_flat_dict,
        shared_base=_flat_dict,
        shared_override=_flat_dict,
        outer_base=_flat_dict,
        outer_override=_flat_dict,
    )
    @settings(max_examples=500)
    def test_base_only_keys_in_nested_dict_are_preserved(
        self,
        base_only: dict,
        override_only: dict,
        shared_base: dict,
        shared_override: dict,
        outer_base: dict,
        outer_override: dict,
    ) -> None:
        """Keys only in the base sub-dict survive after a deep merge.

        Bug condition: shallow merge — override's sub-dict replaces base's
        sub-dict entirely, silently dropping any key that only existed in the
        base sub-dict.

        # Feature: config-refactor, Property 3
        **Validates: Requirements 2.3**
        """
        NESTED_KEY = "__pbt_nested_key__"

        # Build sub-dicts that share some keys (with different values so there
        # is a real conflict) and each has exclusive keys.
        # Ensure exclusive keys don't collide with shared keys.
        base_sub: dict = {
            **{k: v for k, v in base_only.items() if k not in shared_base},
            **shared_base,
        }
        override_sub: dict = {
            **{k: v for k, v in override_only.items() if k not in shared_base},
            **shared_override,
        }

        base_dict: dict = {
            **{k: v for k, v in outer_base.items() if k != NESTED_KEY},
            NESTED_KEY: base_sub,
        }
        override_dict: dict = {
            **{k: v for k, v in outer_override.items() if k != NESTED_KEY},
            NESTED_KEY: override_sub,
        }

        result = _deep_merge(base_dict, override_dict)

        assert NESTED_KEY in result, (
            f"_deep_merge dropped the nested key {NESTED_KEY!r} entirely.\n"
            f"  result keys: {list(result.keys())}"
        )
        result_sub = result[NESTED_KEY]
        assert isinstance(result_sub, dict), (
            f"_deep_merge replaced the nested dict at {NESTED_KEY!r} with "
            f"a non-dict value: {result_sub!r}"
        )

        # Every key exclusive to the base sub-dict must be present.
        for key, base_value in base_sub.items():
            if key not in override_sub:
                assert key in result_sub, (
                    f"_deep_merge dropped base-only key {key!r} from nested "
                    f"dict at {NESTED_KEY!r}.\n"
                    f"  base sub-dict     : {base_sub!r}\n"
                    f"  override sub-dict : {override_sub!r}\n"
                    f"  result sub-dict   : {result_sub!r}"
                )
                assert result_sub[key] == base_value, (
                    f"_deep_merge changed the value for base-only key "
                    f"{key!r} in nested dict.\n"
                    f"  expected : {base_value!r}\n"
                    f"  got      : {result_sub[key]!r}"
                )

    @given(
        base_only=_flat_dict,
        override_only=_flat_dict,
        outer_base=_flat_dict,
        outer_override=_flat_dict,
    )
    @settings(max_examples=500)
    def test_override_only_keys_in_nested_dict_appear_in_result(
        self,
        base_only: dict,
        override_only: dict,
        outer_base: dict,
        outer_override: dict,
    ) -> None:
        """Keys only in the override sub-dict appear in the result.

        Bug condition: shallow merge that somehow only copies the base sub-dict
        and ignores the override sub-dict's new keys.

        # Feature: config-refactor, Property 3
        **Validates: Requirements 2.3**
        """
        NESTED_KEY = "__pbt_nested_key__"

        # Ensure exclusive key sets don't overlap.
        base_sub: dict = {
            k: v for k, v in base_only.items() if k not in override_only
        }
        override_sub: dict = {
            k: v for k, v in override_only.items() if k not in base_only
        }

        base_dict: dict = {
            **{k: v for k, v in outer_base.items() if k != NESTED_KEY},
            NESTED_KEY: base_sub,
        }
        override_dict: dict = {
            **{k: v for k, v in outer_override.items() if k != NESTED_KEY},
            NESTED_KEY: override_sub,
        }

        result = _deep_merge(base_dict, override_dict)

        result_sub = result.get(NESTED_KEY)
        assert isinstance(result_sub, dict), (
            f"Expected a dict at {NESTED_KEY!r}, got: {result_sub!r}"
        )

        for key, expected_value in override_sub.items():
            assert key in result_sub, (
                f"_deep_merge dropped override-only key {key!r} from nested "
                f"dict at {NESTED_KEY!r}.\n"
                f"  base sub-dict     : {base_sub!r}\n"
                f"  override sub-dict : {override_sub!r}\n"
                f"  result sub-dict   : {result_sub!r}"
            )
            assert result_sub[key] == expected_value, (
                f"_deep_merge changed the value for override-only key "
                f"{key!r} in nested dict.\n"
                f"  expected : {expected_value!r}\n"
                f"  got      : {result_sub[key]!r}"
            )

    @given(
        shared_keys=st.lists(
            st.text(min_size=1, max_size=20),
            min_size=1, max_size=5,
            unique=True,
        ),
        base_values=st.lists(_scalar, min_size=1, max_size=5),
        override_values=st.lists(_scalar, min_size=1, max_size=5),
        outer_base=_flat_dict,
        outer_override=_flat_dict,
    )
    @settings(max_examples=500)
    def test_override_wins_on_conflicting_scalar_leaf_in_nested_dict(
        self,
        shared_keys: list[str],
        base_values: list,
        override_values: list,
        outer_base: dict,
        outer_override: dict,
    ) -> None:
        """For keys present in both sub-dicts, the override value wins.

        Bug condition: deep merge respects recursive key inclusion but keeps
        the base value for conflicting scalar leaves instead of the override
        value.

        # Feature: config-refactor, Property 3
        **Validates: Requirements 2.3**
        """
        from hypothesis import assume

        NESTED_KEY = "__pbt_nested_key__"

        # Pair up shared keys with their base/override values (zip to shortest).
        pairs = list(zip(shared_keys, base_values, override_values))
        # Only test cases where at least one key has differing values.
        differing = [(k, bv, ov) for k, bv, ov in pairs if bv != ov]
        assume(len(differing) > 0)

        base_sub: dict     = {k: bv for k, bv, _ov in pairs}
        override_sub: dict = {k: ov for k, _bv, ov in pairs}

        base_dict: dict = {
            **{k: v for k, v in outer_base.items() if k != NESTED_KEY},
            NESTED_KEY: base_sub,
        }
        override_dict: dict = {
            **{k: v for k, v in outer_override.items() if k != NESTED_KEY},
            NESTED_KEY: override_sub,
        }

        result = _deep_merge(base_dict, override_dict)

        result_sub = result.get(NESTED_KEY)
        assert isinstance(result_sub, dict), (
            f"Expected a dict at {NESTED_KEY!r}, got: {result_sub!r}"
        )

        for key, _base_val, override_val in differing:
            assert result_sub.get(key) == override_val, (
                f"_deep_merge kept the base value for conflicting key "
                f"{key!r} in nested dict instead of using the override "
                f"value.\n"
                f"  base value     : {_base_val!r}\n"
                f"  override value : {override_val!r}\n"
                f"  got            : {result_sub.get(key)!r}"
            )


# ---------------------------------------------------------------------------
# Property 4: Deep-merge fully replaces lists
#
# For any base config dict containing a list-valued key and an override dict
# containing the same key with a different list, the merged result must
# contain exactly the override's list (no elements from the base list).
#
# Additionally, a list-only-in-base survives unchanged when the override
# does not contain that key.
#
# Bug this catches: if _deep_merge merges/appends lists instead of replacing
# them, base elements would leak into the result — e.g. base list [1, 2] and
# override list [3] would produce [1, 2, 3] instead of [3].
#
# **Validates: Requirements 2.4**
# ---------------------------------------------------------------------------

# A list whose elements are drawn from scalars (heterogeneous is fine)
_scalar_list = st.lists(_scalar, min_size=0, max_size=10)


class TestDeepMergeFullyReplacesLists:
    """Property 4: when both dicts share a list-valued key, the override list
    fully replaces the base list (no concatenation / append / partial merge).

    **Validates: Requirements 2.4**
    """

    @given(
        base=_flat_dict,
        extra=_flat_dict,
        base_list=_scalar_list,
        override_list=_scalar_list,
    )
    @settings(max_examples=500)
    def test_override_list_fully_replaces_base_list(
        self,
        base: dict,
        extra: dict,
        base_list: list,
        override_list: list,
    ) -> None:
        """Merged result contains only the override list, not a blend of both.

        Bug condition: _deep_merge concatenates or otherwise mixes the base
        list with the override list, causing base elements to leak into the
        merged result.

        # Feature: config-refactor, Property 4
        **Validates: Requirements 2.4**
        """
        from hypothesis import assume

        # Require the two lists to differ so there is an observable conflict.
        assume(base_list != override_list)

        SENTINEL_KEY = "__pbt_list_sentinel__"

        base_with_sentinel: dict     = {**base,  SENTINEL_KEY: base_list}
        override_with_sentinel: dict = {**extra, SENTINEL_KEY: override_list}

        result = _deep_merge(base_with_sentinel, override_with_sentinel)

        assert SENTINEL_KEY in result, (
            f"_deep_merge dropped the list key {SENTINEL_KEY!r} entirely.\n"
            f"  base list     : {base_list!r}\n"
            f"  override list : {override_list!r}\n"
            f"  result keys   : {list(result.keys())}"
        )
        assert result[SENTINEL_KEY] == override_list, (
            f"_deep_merge did not fully replace the base list with the "
            f"override list.\n"
            f"  base list     : {base_list!r}\n"
            f"  override list : {override_list!r}\n"
            f"  got           : {result[SENTINEL_KEY]!r}"
        )

    @given(
        base=_flat_dict,
        extra=_flat_dict,
        base_list=_scalar_list,
    )
    @settings(max_examples=300)
    def test_base_list_survives_when_override_lacks_key(
        self,
        base: dict,
        extra: dict,
        base_list: list,
    ) -> None:
        """A list key present only in the base dict is preserved in the result.

        Bug condition: _deep_merge drops list-valued keys from the base when
        it only processes the override's keys, losing data the override never
        intended to remove.

        # Feature: config-refactor, Property 4
        **Validates: Requirements 2.4**
        """
        SENTINEL_KEY = "__pbt_list_base_only__"

        base_with_sentinel: dict = {**base, SENTINEL_KEY: base_list}
        # Override must NOT contain the sentinel key.
        override: dict = {k: v for k, v in extra.items() if k != SENTINEL_KEY}

        result = _deep_merge(base_with_sentinel, override)

        assert SENTINEL_KEY in result, (
            f"_deep_merge dropped base list key {SENTINEL_KEY!r} even though "
            f"the override did not contain it.\n"
            f"  base list  : {base_list!r}\n"
            f"  override   : {override!r}\n"
            f"  result keys: {list(result.keys())}"
        )
        assert result[SENTINEL_KEY] == base_list, (
            f"_deep_merge changed the base list for key {SENTINEL_KEY!r} "
            f"even though the override did not contain that key.\n"
            f"  expected : {base_list!r}\n"
            f"  got      : {result[SENTINEL_KEY]!r}"
        )


# ---------------------------------------------------------------------------
# Property 8: Layer priority ordering — three-layer merge
#
# For any three config dicts `base`, `home`, `cwd` that share a scalar key
# with three different values, `_deep_merge(_deep_merge(base, home), cwd)`
# must return the `cwd` value for that key.
#
# Additionally, when `cwd` does not contain the key, `home` must win over
# `base` in the `_deep_merge(base, home)` step.
#
# Bug this catches: wrong merge order causes base to override home/cwd, or
# home to override cwd — i.e. the layered priority is inverted or partially
# wrong.
#
# **Validates: Requirements 1.4**
# ---------------------------------------------------------------------------


class TestDeepMergeLayerPriorityOrdering:
    """Property 8: three-layer merge (base → home → cwd) follows correct priority.

    **Validates: Requirements 1.4**
    """

    @given(
        base=_flat_dict,
        home=_flat_dict,
        cwd=_flat_dict,
        base_value=_scalar,
        home_value=_scalar,
        cwd_value=_scalar,
    )
    @settings(max_examples=500)
    def test_cwd_wins_in_three_layer_merge(
        self,
        base: dict,
        home: dict,
        cwd: dict,
        base_value: object,
        home_value: object,
        cwd_value: object,
    ) -> None:
        """cwd value wins when all three layers share the same scalar key.

        Bug condition: wrong merge order (e.g. merging cwd first, then home
        on top, or merging home+cwd into base) causes cwd's value to be
        silently overridden by home or base.

        # Feature: config-refactor, Property 8
        **Validates: Requirements 1.4**
        """
        from hypothesis import assume

        # All three values must be distinct so there is an unambiguous winner.
        assume(base_value != home_value)
        assume(home_value != cwd_value)
        assume(base_value != cwd_value)

        SENTINEL_KEY = "__pbt_layer_priority_cwd__"

        base_dict: dict = {**{k: v for k, v in base.items() if k != SENTINEL_KEY}, SENTINEL_KEY: base_value}
        home_dict: dict = {**{k: v for k, v in home.items() if k != SENTINEL_KEY}, SENTINEL_KEY: home_value}
        cwd_dict:  dict = {**{k: v for k, v in cwd.items()  if k != SENTINEL_KEY}, SENTINEL_KEY: cwd_value}

        # Correct layered merge: base < home < cwd
        result = _deep_merge(_deep_merge(base_dict, home_dict), cwd_dict)

        assert SENTINEL_KEY in result, (
            f"_deep_merge dropped the sentinel key {SENTINEL_KEY!r} entirely.\n"
            f"  base value : {base_value!r}\n"
            f"  home value : {home_value!r}\n"
            f"  cwd value  : {cwd_value!r}\n"
            f"  result keys: {list(result.keys())}"
        )
        assert result[SENTINEL_KEY] == cwd_value, (
            f"_deep_merge did not give cwd priority in a three-layer merge.\n"
            f"  base value : {base_value!r}\n"
            f"  home value : {home_value!r}\n"
            f"  cwd value  : {cwd_value!r}\n"
            f"  got        : {result[SENTINEL_KEY]!r}"
        )

    @given(
        base=_flat_dict,
        home=_flat_dict,
        cwd=_flat_dict,
        base_value=_scalar,
        home_value=_scalar,
    )
    @settings(max_examples=500)
    def test_home_wins_over_base_when_cwd_absent(
        self,
        base: dict,
        home: dict,
        cwd: dict,
        base_value: object,
        home_value: object,
    ) -> None:
        """home value wins over base when cwd does not contain the key.

        Bug condition: merge order is wrong so base overrides home even when
        cwd is absent — e.g. _deep_merge(home, base) instead of
        _deep_merge(base, home) in the first stage.

        # Feature: config-refactor, Property 8
        **Validates: Requirements 1.4**
        """
        from hypothesis import assume

        assume(base_value != home_value)

        SENTINEL_KEY = "__pbt_layer_priority_home__"

        base_dict: dict = {**{k: v for k, v in base.items() if k != SENTINEL_KEY}, SENTINEL_KEY: base_value}
        home_dict: dict = {**{k: v for k, v in home.items() if k != SENTINEL_KEY}, SENTINEL_KEY: home_value}
        # cwd must NOT contain the sentinel key so home is the last layer that has it.
        cwd_dict:  dict = {k: v for k, v in cwd.items() if k != SENTINEL_KEY}

        result = _deep_merge(_deep_merge(base_dict, home_dict), cwd_dict)

        assert SENTINEL_KEY in result, (
            f"_deep_merge dropped the sentinel key {SENTINEL_KEY!r} entirely.\n"
            f"  base value : {base_value!r}\n"
            f"  home value : {home_value!r}\n"
            f"  result keys: {list(result.keys())}"
        )
        assert result[SENTINEL_KEY] == home_value, (
            f"_deep_merge did not give home priority over base when cwd lacks the key.\n"
            f"  base value : {base_value!r}\n"
            f"  home value : {home_value!r}\n"
            f"  got        : {result[SENTINEL_KEY]!r}"
        )


# ---------------------------------------------------------------------------
# Property 5: AppConfig serialization round-trip
#
# For any valid AppConfig instance, serialising it to a dict via model_dump()
# and feeding that dict back through AppConfig.model_validate() must produce
# an equivalent AppConfig (same field values throughout the model tree), with
# encoding.target_profiles entries and encoding.strategies preserved as their
# raw string forms so that re-validation triggers resolution again correctly.
#
# Bug this catches: if model_dump() serialised anything beyond the raw parse
# form, model_validate() would fail or produce incorrect results. Also
# catches cases where scalar fields lose their values during the round-trip.
#
# **Validates: Requirements 3.1, 11.1, 11.2**
# ---------------------------------------------------------------------------

from pyqenc.app_config import AppConfig, load_app_config

# Load once at module import time — avoids per-example disk I/O when each
# Hypothesis example mutates a copy of this base config.
_BASE_CONFIG: AppConfig = load_app_config(default_only=True)


class TestAppConfigRoundTrip:
    """Property 5: AppConfig model_dump → model_validate round-trip preserves all field values.

    Generates mutated AppConfig instances by starting from load_app_config()
    (which is always valid) and overriding simple scalar fields via Hypothesis.
    This avoids the complexity of generating valid strategy strings from scratch.

    **Validates: Requirements 3.1, 11.1, 11.2**
    """

    @given(
        concurrency=st.integers(min_value=1, max_value=16),
        measurement_sampling=st.integers(min_value=1, max_value=20),
        visual_hash=st.booleans(),
        optimize_tolerance=st.floats(
            min_value=0.0, max_value=50.0, allow_nan=False, allow_infinity=False
        ),
        basis_coverage=st.floats(
            min_value=0.0,
            max_value=100.0,
            exclude_min=True,
            allow_nan=False,
            allow_infinity=False,
        ),
        basis_min_chunks=st.integers(min_value=1, max_value=50),
        basis_skip=st.floats(
            min_value=0.0, max_value=49.0, allow_nan=False, allow_infinity=False
        ),
        extraction_include=st.one_of(st.none(), st.text(min_size=1, max_size=30)),
        extraction_exclude=st.one_of(st.none(), st.text(min_size=1, max_size=30)),
        chunking_min_scene_length=st.integers(min_value=HAMPEL_LOOKBACK + 1, max_value=600),
    )
    @settings(max_examples=50)
    def test_scalar_fields_survive_round_trip(
        self,
        concurrency: int,
        measurement_sampling: int,
        visual_hash: bool,
        optimize_tolerance: float,
        basis_coverage: float,
        basis_min_chunks: int,
        basis_skip: float,
        extraction_include: str | None,
        extraction_exclude: str | None,
        chunking_min_scene_length: int,
    ) -> None:
        """Mutated scalar fields round-trip through model_dump/model_validate unchanged.

        Bug condition: model_dump() or model_validate() silently loses or
        corrupts scalar field values (booleans, ints, floats, optional strings)
        during serialisation → re-validation. Any such loss would mean CLI
        overrides (which are direct attribute assignments) could be silently
        dropped if the config is ever re-validated.

        # Feature: config-refactor, Property 5
        **Validates: Requirements 3.1, 11.1, 11.2**
        """
        # Start from a valid base config to avoid generating invalid strategy strings.
        config = _BASE_CONFIG.model_copy(deep=True)

        # Values above the machine's CPU count clamp at validation — only
        # in-range values can round-trip unchanged.
        cpus = os.cpu_count()
        assume(cpus is None or concurrency <= cpus)

        # Apply Hypothesis-generated mutations to simple scalar fields.
        config.encoding.concurrency       = concurrency
        config.audio.concurrency          = concurrency
        config.measurement.concurrency    = concurrency
        config.measurement.sampling       = measurement_sampling
        config.encoding.visual_hash       = visual_hash
        config.optimization.tolerance     = optimize_tolerance
        config.optimization.basis.coverage        = basis_coverage
        config.optimization.basis.min_chunks      = basis_min_chunks
        config.optimization.basis.skip_start      = basis_skip
        config.optimization.basis.skip_end        = basis_skip
        config.extraction.include         = extraction_include
        config.extraction.exclude         = extraction_exclude
        config.chunking.min_scene_length = chunking_min_scene_length

        # Perform the round-trip.
        dumped        = config.model_dump()
        round_tripped = AppConfig.model_validate(dumped)

        # Verify every mutated scalar field survived the round-trip.
        assert round_tripped.encoding.concurrency == concurrency, (
            f"encoding.concurrency changed during round-trip.\n"
            f"  expected : {concurrency!r}\n"
            f"  got      : {round_tripped.encoding.concurrency!r}"
        )
        assert round_tripped.audio.concurrency == concurrency, (
            f"audio.concurrency changed during round-trip.\n"
            f"  expected : {concurrency!r}\n"
            f"  got      : {round_tripped.audio.concurrency!r}"
        )
        assert round_tripped.measurement.concurrency == concurrency, (
            f"measurement.concurrency changed during round-trip.\n"
            f"  expected : {concurrency!r}\n"
            f"  got      : {round_tripped.measurement.concurrency!r}"
        )
        assert round_tripped.measurement.sampling == measurement_sampling, (
            f"measurement.sampling changed during round-trip.\n"
            f"  expected : {measurement_sampling!r}\n"
            f"  got      : {round_tripped.measurement.sampling!r}"
        )
        assert round_tripped.encoding.visual_hash == visual_hash, (
            f"encoding.visual_hash changed during round-trip.\n"
            f"  expected : {visual_hash!r}\n"
            f"  got      : {round_tripped.encoding.visual_hash!r}"
        )
        assert round_tripped.optimization.tolerance == optimize_tolerance, (
            f"optimization.tolerance changed during round-trip.\n"
            f"  expected : {optimize_tolerance!r}\n"
            f"  got      : {round_tripped.optimization.tolerance!r}"
        )
        assert round_tripped.optimization.basis.coverage == basis_coverage, (
            f"optimization.basis.coverage changed during round-trip.\n"
            f"  expected : {basis_coverage!r}\n"
            f"  got      : {round_tripped.optimization.basis.coverage!r}"
        )
        assert round_tripped.optimization.basis.min_chunks == basis_min_chunks, (
            f"optimization.basis.min_chunks changed during round-trip.\n"
            f"  expected : {basis_min_chunks!r}\n"
            f"  got      : {round_tripped.optimization.basis.min_chunks!r}"
        )
        assert round_tripped.optimization.basis.skip_start == basis_skip, (
            f"optimization.basis.skip_start changed during round-trip.\n"
            f"  expected : {basis_skip!r}\n"
            f"  got      : {round_tripped.optimization.basis.skip_start!r}"
        )
        assert round_tripped.optimization.basis.skip_end == basis_skip, (
            f"optimization.basis.skip_end changed during round-trip.\n"
            f"  expected : {basis_skip!r}\n"
            f"  got      : {round_tripped.optimization.basis.skip_end!r}"
        )
        assert round_tripped.extraction.include == extraction_include, (
            f"extraction.include changed during round-trip.\n"
            f"  expected : {extraction_include!r}\n"
            f"  got      : {round_tripped.extraction.include!r}"
        )
        assert round_tripped.extraction.exclude == extraction_exclude, (
            f"extraction.exclude changed during round-trip.\n"
            f"  expected : {extraction_exclude!r}\n"
            f"  got      : {round_tripped.extraction.exclude!r}"
        )
        assert round_tripped.chunking.min_scene_length == chunking_min_scene_length, (
            f"chunking.min_scene_length changed during round-trip.\n"
            f"  expected : {chunking_min_scene_length!r}\n"
            f"  got      : {round_tripped.chunking.min_scene_length!r}"
        )

    @given(
        quality_targets=st.lists(
            st.sampled_from([
                "vmaf-min:92.0",
                "vmaf-p05:95.0",
                "vif-med:92.0",
                "vif-min:88.0",
                "psnr-med:45.0",
                "psnr-min:42.0",
                "ssim-med:98.0",
                "ssim-min:95.0",
            ]),
            min_size=1,
            max_size=8,
            unique=True,
        ),
        strategies=st.lists(
            st.sampled_from(_VALID_STRATEGY_PATTERNS),
            min_size=1,
            max_size=5,
            unique=True,
        ),
    )
    @settings(max_examples=50)
    def test_quality_targets_and_strategies_survive_as_raw_strings(
        self,
        quality_targets: list[str],
        strategies: list[str],
    ) -> None:
        """quality_targets and strategies are stored and re-serialised as raw strings.

        The config carries only the raw parse form — resolved state lives on
        the ``EncodingPlan`` produced by ``build_encoding_plan``, never on the
        model — so a round-trip must preserve the raw strings and stay
        resolvable.

        # Feature: config-refactor, Property 5
        **Validates: Requirements 3.1, 11.1, 11.2**
        """
        config = _BASE_CONFIG.model_copy(deep=True)
        config.encoding.target_profiles["custom"] = quality_targets
        config.encoding.default_target_profile = "custom"
        config.encoding.strategies = strategies

        dumped        = config.model_dump()
        round_tripped = AppConfig.model_validate(dumped)

        # Profile entries and strategies must survive as their raw string lists.
        assert round_tripped.encoding.target_profiles["custom"] == quality_targets, (
            f"encoding.target_profiles['custom'] did not survive round-trip "
            f"as raw strings.\n"
            f"  expected : {quality_targets!r}\n"
            f"  got      : {round_tripped.encoding.target_profiles['custom']!r}"
        )
        assert round_tripped.encoding.default_target_profile == "custom"
        assert round_tripped.encoding.strategies == strategies, (
            f"encoding.strategies did not survive round-trip as raw strings.\n"
            f"  expected : {strategies!r}\n"
            f"  got      : {round_tripped.encoding.strategies!r}"
        )

        # The round-tripped config must still resolve from its raw strings.
        round_tripped.build_encoding_plan(optimize=True, measure=True)

    def test_default_config_round_trips_without_mutation(self) -> None:
        """load_app_config() round-trips cleanly with all defaults intact.

        Bug condition: the base config from load_app_config() fails to survive
        model_dump/model_validate due to missing required fields, unexpected
        serialisation of private attributes, or other structural issues that
        only manifest at the model boundary.

        # Feature: config-refactor, Property 5
        **Validates: Requirements 3.1, 11.1, 11.2**
        """
        config        = _BASE_CONFIG
        dumped        = config.model_dump()
        round_tripped = AppConfig.model_validate(dumped)

        assert round_tripped.encoding.target_profiles == config.encoding.target_profiles
        assert round_tripped.encoding.default_target_profile == config.encoding.default_target_profile
        assert round_tripped.encoding.strategies        == config.encoding.strategies
        assert round_tripped.encoding.concurrency       == config.encoding.concurrency
        assert round_tripped.measurement.sampling       == config.measurement.sampling
        assert round_tripped.encoding.visual_hash       == config.encoding.visual_hash
        assert round_tripped.optimization.tolerance     == config.optimization.tolerance
        assert round_tripped.optimization.basis         == config.optimization.basis
        assert round_tripped.extraction.include         == config.extraction.include
        assert round_tripped.extraction.exclude         == config.extraction.exclude
        assert round_tripped.chunking.min_scene_length == config.chunking.min_scene_length
        assert set(round_tripped.audio.filters.keys())  == set(config.audio.filters.keys())
        assert [c.name for c in round_tripped.audio.chains] == [c.name for c in config.audio.chains]
        assert round_tripped.audio.select               == config.audio.select
        assert set(round_tripped.codecs.keys())         == set(config.codecs.keys())
        assert set(round_tripped.profiles.keys())       == set(config.profiles.keys())

    def test_default_config_carries_audio_and_measurement_concurrency(self) -> None:
        """The bundled defaults provide the audio and measurement concurrency knobs.

        Bug condition (concurrency spec Req 1): a knob missing from
        default_config.yaml makes every load fail validation (all fields are
        required) or silently falls back to a Python-level default — either
        way the single-source-of-truth rule for defaults is broken.
        """
        config = load_app_config(default_only=True)

        assert isinstance(config.audio.concurrency, int)
        assert isinstance(config.measurement.concurrency, int)
        assert isinstance(config.encoding.concurrency, int)

    def test_default_config_carries_optimization_section(self) -> None:
        """The bundled defaults provide the optimization section (tolerance + basis).

        Bug condition: a field missing from default_config.yaml makes every
        load fail validation (all fields are required) or silently falls
        back to a Python-level default — either way the
        single-source-of-truth rule for defaults is broken.
        """
        config = load_app_config(default_only=True)

        assert isinstance(config.optimization.tolerance, float)
        assert isinstance(config.optimization.basis.coverage, float)
        assert isinstance(config.optimization.basis.min_chunks, int)
        assert isinstance(config.optimization.basis.skip_start, float)
        assert isinstance(config.optimization.basis.skip_end, float)


class TestOptimizationBasisValidation:
    """Test-basis knobs: bounds rejection and the head+tail skip sum guard."""

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("coverage", 0.0),
            ("coverage", -1.0),
            ("coverage", 100.5),
            ("min_chunks", 0),
            ("min_chunks", -3),
            ("skip_start", -0.5),
            ("skip_start", 101.0),
            ("skip_end", -0.5),
            ("skip_end", 101.0),
        ],
    )
    def test_out_of_bounds_rejected_on_assignment(self, field: str, value: float) -> None:
        """Out-of-bounds basis values raise ValidationError on assignment.

        Bug condition: an invalid basis reaching the selection code produces
        an empty basis (coverage ≤ 0), a zero-worker pick (min_chunks < 1),
        or an eligibility window sliced outside the chunk list (skips > 100).
        """
        config = _BASE_CONFIG.model_copy(deep=True)

        with pytest.raises(ValidationError):
            setattr(config.optimization.basis, field, value)

    @pytest.mark.parametrize(
        ("skip_start", "skip_end"),
        [(100.0, 0.0), (60.0, 40.0), (49.5, 50.5)],
    )
    def test_skips_summing_to_hundred_rejected(
        self, skip_start: float, skip_end: float
    ) -> None:
        """Head + tail skips summing to 100 or more raise ValidationError.

        Bug condition: skips consuming the whole chunk list silently empty
        the eligibility window, degrading every run to the "use all chunks"
        fallback instead of failing the config at load.
        """
        config = _BASE_CONFIG.model_copy(deep=True)
        config.optimization.basis.skip_end = skip_end  # valid alone…

        with pytest.raises(ValidationError):
            config.optimization.basis.skip_start = skip_start  # …but sums to ≥ 100


class TestChunkingMinSceneLengthBound:
    """The minimum scene length must exceed the splitter's lookback
    (``HAMPEL_LOOKBACK``) — one constant for both, so they cannot drift
    apart. The bound holds on assignment too: the CLI applies its override
    by assigning the field, which would otherwise skip validation.
    """

    def test_happy_path_bundled_default_clears_the_bound(self) -> None:
        """The bundled default sits above the lookback and loads."""
        assert _BASE_CONFIG.chunking.min_scene_length > HAMPEL_LOOKBACK

    @given(length=st.integers(min_value=HAMPEL_LOOKBACK + 1, max_value=600))
    def test_property_length_above_the_lookback_is_accepted(self, length: int) -> None:
        config_dict = _BASE_CONFIG.model_dump()
        config_dict["chunking"]["min_scene_length"] = length
        assert AppConfig.model_validate(config_dict).chunking.min_scene_length == length

    @given(length=st.integers(min_value=1, max_value=HAMPEL_LOOKBACK))
    def test_property_length_at_or_below_the_lookback_is_rejected(self, length: int) -> None:
        """Bug prevented: a minimum at or below the splitter's lookback. The
        splitter scores each frame once for the whole trace — against the
        ``HAMPEL_LOOKBACK`` frames before it and after it — and the chunk
        edges do not shrink those windows; a minimum of the lookback or less
        lets a legal candidate's forward window reach into the next chunk,
        and the whole-trace score would no longer equal the per-chunk one."""
        config_dict = _BASE_CONFIG.model_dump()
        config_dict["chunking"]["min_scene_length"] = length
        with pytest.raises(ValidationError, match="min_scene_length"):
            AppConfig.model_validate(config_dict)

    @given(length=st.integers(min_value=HAMPEL_LOOKBACK + 1, max_value=600))
    def test_property_assignment_above_the_lookback_is_accepted(self, length: int) -> None:
        """The CLI override path: an assignment inside the bound lands."""
        config = _BASE_CONFIG.model_copy(deep=True)
        config.chunking.min_scene_length = length
        assert config.chunking.min_scene_length == length

    @given(length=st.integers(min_value=1, max_value=HAMPEL_LOOKBACK))
    def test_property_assignment_at_or_below_the_lookback_is_rejected(self, length: int) -> None:
        """Bug prevented: ``--min-scene-length`` below the bound accepted
        silently — the override is applied by assigning the field, and a
        model without validated assignment never runs the field constraint;
        a non-positive value then never lets the splitter's right child go."""
        config = _BASE_CONFIG.model_copy(deep=True)
        with pytest.raises(ValidationError, match="min_scene_length"):
            config.chunking.min_scene_length = length
        assert config.chunking.min_scene_length > HAMPEL_LOOKBACK, "a rejected write leaves the value"


class TestConcurrencyValidation:
    """Concurrency knobs: ge=1 rejection, CPU-count clamp, validated assignment.

    **Validates: concurrency spec Req 2–4**
    """

    @pytest.mark.parametrize("domain", ["encoding", "audio", "measurement"])
    def test_below_one_rejected_on_assignment(self, domain: str) -> None:
        """Assigning 0 or a negative value raises ValidationError (Req 2).

        Bug condition: a zero/negative concurrency reaching a phase spawns
        zero workers (silent no-op run) or breaks the bounded runner's
        worker count.
        """
        config = _BASE_CONFIG.model_copy(deep=True)
        subconfig = getattr(config, domain)

        with pytest.raises(ValidationError):
            subconfig.concurrency = 0

    def test_sampling_below_one_rejected_on_assignment(self) -> None:
        """Assigning a non-positive sampling raises ValidationError.

        Bug condition: a zero/negative sampling reaching ffmpeg's select
        expression divides by zero inside the filter, surfacing as a cryptic
        per-video failure instead of a config-time rejection — the config
        layer is the single owner of the bound (run_measure no longer
        re-checks it).
        """
        config = _BASE_CONFIG.model_copy(deep=True)

        with pytest.raises(ValidationError):
            config.measurement.sampling = 0

    @pytest.mark.parametrize("domain", ["encoding", "audio", "measurement"])
    def test_above_cpu_count_clamped_with_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, domain: str,
    ) -> None:
        """Assigning above the CPU count stores the CPU count and warns (Req 3).

        Bug condition: an unclamped value oversubscribes the machine (every
        ffmpeg child already spawns CPU-count threads) and the user is never
        told the effective value differs from what they configured.
        """
        monkeypatch.setattr(os, "cpu_count", lambda: 4)
        config = _BASE_CONFIG.model_copy(deep=True)
        subconfig = getattr(config, domain)

        with caplog.at_level("WARNING"):
            subconfig.concurrency = 9

        assert subconfig.concurrency == 4
        assert "9" in caplog.text and "4" in caplog.text

    @pytest.mark.parametrize("domain", ["encoding", "audio", "measurement"])
    def test_unchanged_when_cpu_count_unknown(
        self, monkeypatch: pytest.MonkeyPatch, domain: str,
    ) -> None:
        """An undeterminable CPU count leaves the value unchanged (Req 3).

        Bug condition: treating an unknown CPU count as 0 or 1 would clamp
        every configured value down to a degenerate bound.
        """
        monkeypatch.setattr(os, "cpu_count", lambda: None)
        config = _BASE_CONFIG.model_copy(deep=True)
        subconfig = getattr(config, domain)

        subconfig.concurrency = 9

        assert subconfig.concurrency == 9

    @given(value=st.integers(min_value=1, max_value=64))
    @settings(max_examples=25)
    def test_stored_value_never_below_one_and_never_above_cpus(self, value: int) -> None:
        """Property: whatever the input, the stored value is in [1, CPU count].

        Bug condition: a clamp or validation path that stores 0, a negative
        number, or an above-CPU value — any of them reaches a phase as a
        ready-to-consume lie.
        """
        cpus = os.cpu_count()

        for domain in ("encoding", "audio", "measurement"):
            config = _BASE_CONFIG.model_copy(deep=True)
            subconfig = getattr(config, domain)
            subconfig.concurrency = value
            stored = subconfig.concurrency

            assert stored >= 1
            if cpus is not None:
                assert stored <= cpus


# ---------------------------------------------------------------------------
# Property 7: Strategy resolution is deterministic
#
# For any AppConfig with a given encoding.strategies list and a given
# codecs/profiles map, build_encoding_plan() is a pure derivation: every call
# returns a plan with the same strategies (same count, same order, same
# content). No resolved state lives on the config between calls.
#
# Bug this catches:
#   - Repeated calls triggering re-expansion of wildcard patterns that
#     produces a different list each time (e.g. dict iteration order is not
#     stable, or expansion has side-effects).
#   - Resolution silently expanding to too many or too few strategies for
#     the given patterns.
#
# **Validates: Requirements 3.3, 3.4, 10.1, 10.2**
# ---------------------------------------------------------------------------

# Hypothesis strategy: pick a non-empty subset of known valid patterns (unique,
# order preserved). Using st.lists with unique=True gives us all orderings.
_strategy_subset = st.lists(
    st.sampled_from(_VALID_STRATEGY_PATTERNS),
    min_size=1,
    max_size=len(_VALID_STRATEGY_PATTERNS),
    unique=True,
)


class TestStrategyResolutionDeterministic:
    """Property 7: build_encoding_plan() is a deterministic pure derivation.

    For any AppConfig with a given encoding.strategies list, every call
    returns a plan carrying the same strategy list.

    **Validates: Requirements 3.3, 3.4, 10.1, 10.2**
    """

    @given(strategy_patterns=_strategy_subset)
    @settings(max_examples=100)
    def test_build_encoding_plan_called_twice_returns_equal_plans(
        self,
        strategy_patterns: list[str],
    ) -> None:
        """Two calls on the same config return equal plans.

        Bug condition: expansion has non-determinism (dict iteration order
        varies between calls, or state mutates during expansion), so
        successive calls return lists with a different order or content.

        # Feature: config-refactor, Property 7
        **Validates: Requirements 3.3, 3.4, 10.1, 10.2**
        """
        config = _BASE_CONFIG.model_copy(deep=True)
        config.encoding.strategies = strategy_patterns

        first  = config.build_encoding_plan(optimize=True, measure=True)
        second = config.build_encoding_plan(optimize=True, measure=True)

        assert first == second, (
            f"build_encoding_plan() returned different plans on two calls.\n"
            f"  first  : {[(s.preset, s.profile) for s in first.strategies]!r}\n"
            f"  second : {[(s.preset, s.profile) for s in second.strategies]!r}\n"
            f"  patterns: {strategy_patterns!r}"
        )

    @given(strategy_patterns=_strategy_subset)
    @settings(max_examples=100)
    def test_resolved_strategies_content_matches_patterns(
        self,
        strategy_patterns: list[str],
    ) -> None:
        """build_encoding_plan() returns exactly the strategies matching the patterns.

        Bug condition: resolution silently expands to too many or too few
        strategies for the given patterns.

        # Feature: config-refactor, Property 7
        **Validates: Requirements 3.3, 3.4, 10.1, 10.2**
        """
        config = _BASE_CONFIG.model_copy(deep=True)
        config.encoding.strategies = strategy_patterns

        resolved: list[Strategy] = config.build_encoding_plan(optimize=True, measure=True).strategies

        # Every resolved strategy must carry one of the (preset, profile) pairs
        # that come from the given patterns.  Since the patterns are all explicit
        # "profile+preset" strings (no wildcards), each must map to exactly one
        # Strategy.  Build the expected (preset, profile) pairs by splitting.
        expected_pairs: list[tuple[str, str]] = [
            (pat.split("+")[1], pat.split("+")[0]) for pat in strategy_patterns
        ]

        actual_pairs: list[tuple[str, str]] = [
            (s.preset, s.profile) for s in resolved
        ]

        assert actual_pairs == expected_pairs, (
            f"resolved strategies (preset, profile) pairs do not match the "
            f"expected pairs derived from the pattern list.\n"
            f"  expected : {expected_pairs!r}\n"
            f"  got      : {actual_pairs!r}\n"
            f"  patterns : {strategy_patterns!r}"
        )

    def test_default_config_resolves_stably(self) -> None:
        """The base loaded config resolves to the same plan on every call.

        Bug condition: load_app_config() returns a config whose resolution
        varies between calls, causing subtle ordering bugs in phases that
        re-derive the plan.

        # Feature: config-refactor, Property 7
        **Validates: Requirements 3.3, 3.4, 10.1, 10.2**
        """
        config = _BASE_CONFIG

        first_read:  list[Strategy] = config.build_encoding_plan(optimize=True, measure=True).strategies
        second_read: list[Strategy] = config.build_encoding_plan(optimize=True, measure=True).strategies

        assert first_read == second_read, (
            "build_encoding_plan() changed between calls on the loaded config.\n"
            f"  first  : {[(s.preset, s.profile) for s in first_read]!r}\n"
            f"  second : {[(s.preset, s.profile) for s in second_read]!r}"
        )


# ---------------------------------------------------------------------------
# Property 9: Strategy deduplication by (preset, profile)
#
# For any encoding.strategies list that contains duplicate (preset, profile)
# combinations — whether from explicit repetition of the same pattern or from
# overlapping wildcard patterns that expand to the same pair — resolved_strategies
# must return a list with no duplicate (preset, profile) pairs, retaining
# only the first occurrence.
#
# Bug this catches:
#   - If deduplication is missing, duplicates appear in resolved_strategies.
#   - If deduplication uses the wrong key (e.g. only preset, only profile,
#     or codec name), combinations that are actually distinct may be wrongly
#     dropped, or true duplicates may survive.
#
# **Validates: Requirements 10.3**
# ---------------------------------------------------------------------------


class TestStrategyDeduplicationByPresetProfile:
    """Property 9: resolved_strategies contains no duplicate (preset, profile) pairs.

    **Validates: Requirements 10.3**
    """

    @given(
        patterns=st.lists(
            st.sampled_from(_VALID_STRATEGY_PATTERNS),
            min_size=2,
            max_size=len(_VALID_STRATEGY_PATTERNS) * 3,
            unique=False,   # allow repeats — that is the whole point of this property
        ),
    )
    @settings(max_examples=300)
    def test_explicit_duplicate_patterns_are_deduplicated(
        self,
        patterns: list[str],
    ) -> None:
        """Repeating the same pattern string multiple times yields no duplicate pairs.

        Bug condition: if resolve() does not deduplicate, every repetition of
        a pattern produces an extra Strategy with the same (preset, profile).
        The resolved list would then contain 2× (or more) the same pair,
        causing encoding phases to process the same strategy redundantly or
        producing incorrect selection logic.

        # Feature: config-refactor, Property 9
        **Validates: Requirements 10.3**
        """
        config = _BASE_CONFIG.model_copy(deep=True)
        config.encoding.strategies = patterns

        # Force fresh resolution with the (possibly duplicate) pattern list.
        resolved: list[Strategy] = config.build_encoding_plan(optimize=True, measure=True).strategies
        actual_pairs: list[tuple[str, str]] = [
            (s.preset, s.profile) for s in resolved
        ]

        # No pair may appear more than once.
        seen: set[tuple[str, str]] = set()
        for pair in actual_pairs:
            assert pair not in seen, (
                f"Duplicate (preset, profile) pair found in resolved_strategies: "
                f"{pair!r}\n"
                f"  strategy patterns : {patterns!r}\n"
                f"  resolved pairs    : {actual_pairs!r}"
            )
            seen.add(pair)

    @given(
        patterns=st.lists(
            st.sampled_from(_VALID_STRATEGY_PATTERNS),
            min_size=2,
            max_size=len(_VALID_STRATEGY_PATTERNS) * 3,
            unique=False,
        ),
    )
    @settings(max_examples=300)
    def test_deduplication_retains_first_occurrence(
        self,
        patterns: list[str],
    ) -> None:
        """When duplicates exist, only the first occurrence of each (preset, profile) is kept.

        Bug condition: deduplication keeps the last occurrence instead of the
        first, or keeps some arbitrary occurrence. The spec requires first-wins
        semantics so that earlier patterns in the list have higher priority —
        a user adding a specific pattern before a wildcard must be able to rely
        on the specific pattern's entry being the one that appears in the
        resolved list (not a later, possibly different, expansion of the same
        pair via a wildcard).

        # Feature: config-refactor, Property 9
        **Validates: Requirements 10.3**
        """
        config = _BASE_CONFIG.model_copy(deep=True)
        config.encoding.strategies = patterns

        # Force fresh resolution.
        resolved: list[Strategy] = config.build_encoding_plan(optimize=True, measure=True).strategies

        # Build the expected first-occurrence order: iterate through the
        # expanded pairs in the same order resolution would produce them
        # (each concrete "profile+preset" pattern expands to exactly one pair),
        # keeping only the first time each pair is seen.
        all_pairs_in_order: list[tuple[str, str]] = []
        for pat in patterns:
            # Each pattern in _VALID_STRATEGY_PATTERNS is "profile+preset" —
            # split and swap to get the (preset, profile) pair stored in Strategy.
            profile_part, preset_part = pat.split("+", 1)
            all_pairs_in_order.append((preset_part, profile_part))

        seen_expected: set[tuple[str, str]] = set()
        expected_pairs: list[tuple[str, str]] = []
        for pair in all_pairs_in_order:
            if pair not in seen_expected:
                seen_expected.add(pair)
                expected_pairs.append(pair)

        actual_pairs: list[tuple[str, str]] = [
            (s.preset, s.profile) for s in resolved
        ]

        assert actual_pairs == expected_pairs, (
            "resolved_strategies did not retain first-occurrence order after "
            "deduplication.\n"
            f"  strategy patterns : {patterns!r}\n"
            f"  expected pairs    : {expected_pairs!r}\n"
            f"  got pairs         : {actual_pairs!r}"
        )

    def test_wildcard_overlap_does_not_produce_duplicates(self) -> None:
        """Overlapping wildcard patterns that expand to the same pair are deduplicated.

        Specifically, "h265*+slow" (wildcard) and "h265+slow" (exact) both
        expand to include the pair ("slow", "h265").  After resolution only
        one entry for ("slow", "h265") must appear, and it must be the one
        from the first pattern ("h265*+slow").

        Bug condition: the deduplication key is wrong (e.g. only the preset,
        or only the profile, or the codec name) — the wildcard expansion and
        the exact pattern produce Strategy objects with the same preset+profile
        but the duplicate check fails to detect the collision.

        # Feature: config-refactor, Property 9
        **Validates: Requirements 10.3**
        """
        config = _BASE_CONFIG.model_copy(deep=True)

        # "h265*+slow" expands to all profiles whose name starts with "h265"
        # (per default_config.yaml); "h265+slow" also expands to exactly
        # ("slow", "h265"). Any profile matching both patterns is a duplicate.
        config.encoding.strategies = ["h265*+slow", "h265+slow", "h265-aq+slow"]

        resolved: list[Strategy] = config.build_encoding_plan(optimize=True, measure=True).strategies
        actual_pairs: list[tuple[str, str]] = [
            (s.preset, s.profile) for s in resolved
        ]

        # No pair may appear more than once.
        seen: set[tuple[str, str]] = set()
        for pair in actual_pairs:
            assert pair not in seen, (
                f"Duplicate (preset, profile) pair {pair!r} produced by "
                f"overlapping wildcard and exact patterns.\n"
                f"  resolved pairs: {actual_pairs!r}"
            )
            seen.add(pair)

        # ("slow", "h265") must appear because "h265*+slow" includes it.
        assert ("slow", "h265") in seen, (
            "Expected ('slow', 'h265') to be in resolved_strategies after "
            "'h265*+slow' pattern, but it was not found.\n"
            f"  resolved pairs: {actual_pairs!r}"
        )


# ---------------------------------------------------------------------------
# Property 10: Invalid AppConfig raises ValidationError
#
# For any merged config dict that violates a field constraint — including an
# unknown strategy profile or preset name, or an unrecognised quality target
# metric or statistic — calling AppConfig.model_validate() must raise a
# ValidationError that identifies the offending field or value.
#
# Bug this catches:
#   - If AppConfig silently ignores invalid quality target strings (e.g. no
#     validation in QualityTarget.parse), encoding phases would later fail
#     with cryptic errors instead of clear load-time failures.
#   - If AppConfig silently ignores unknown strategy profile/preset names,
#     phases might receive empty strategy lists or silently skip the bad entry.
#
# **Validates: Requirements 3.2, 3.5, 3.6**
# ---------------------------------------------------------------------------



class TestValidationErrorOnInvalidStrings:
    """Property 10: AppConfig.model_validate() raises ValidationError on invalid strategy/target strings.

    **Validates: Requirements 3.2, 3.5, 3.6**
    """

    def _base_dict(self) -> dict:
        """Return a model_dump() of the valid base config as a plain dict for mutation."""
        return _BASE_CONFIG.model_dump()

    def test_invalid_quality_target_metric_raises_validation_error(self) -> None:
        """Resolution rejects a targets entry with an unknown metric name.

        Bug condition: if QualityTarget.parse() does not validate the metric name,
        an invalid string like "badmetric-min:95" would be stored silently and
        encoding phases would later fail when trying to look up the metric — or
        worse, silently produce incorrect results.

        **Validates: Requirements 3.2, 3.5**
        """
        data = self._base_dict()
        # "badmetric" is not a valid MetricType value (valid: vmaf, ssim, psnr, vif)
        data["encoding"]["target_profiles"]["high"] = ["badmetric-min:95"]
        config = AppConfig.model_validate(data)

        import pytest
        with pytest.raises(ValueError) as exc_info:
            config.build_encoding_plan(optimize=True, measure=True)

        # The error must mention the offending field or value
        error_str = str(exc_info.value)
        assert "badmetric" in error_str.lower() or "targets" in error_str.lower() or "encoding" in error_str.lower(), (
            "ValueError was raised but does not identify the offending "
            f"'badmetric' metric or the targets field.\n"
            f"  error: {error_str}"
        )

    def test_invalid_quality_target_statistic_raises_validation_error(self) -> None:
        """Resolution rejects a targets entry with an unknown statistic name.

        Bug condition: if QualityTarget.parse() does not validate the statistic,
        a target like "vmaf-badstat:95" would be accepted silently even though
        no phase knows how to compute "badstat" — leading to KeyError or
        AttributeError deep in the pipeline instead of a clear startup failure.

        **Validates: Requirements 3.2, 3.5**
        """
        data = self._base_dict()
        # "badstat" is not among the valid stats (min, med, median, max, p05, p10, p25, p75, p90, p95)
        data["encoding"]["target_profiles"]["high"] = ["vmaf-badstat:95"]
        config = AppConfig.model_validate(data)

        import pytest
        with pytest.raises(ValueError) as exc_info:
            config.build_encoding_plan(optimize=True, measure=True)

        error_str = str(exc_info.value)
        assert "badstat" in error_str.lower() or "targets" in error_str.lower() or "encoding" in error_str.lower(), (
            "ValueError was raised but does not identify the offending "
            f"'badstat' statistic or the targets field.\n"
            f"  error: {error_str}"
        )

    def test_unknown_strategy_profile_raises_validation_error(self) -> None:
        """Resolution rejects a strategies entry referencing an unknown profile name.

        Bug condition: if strategy resolution does not check profile names,
        "nonexistent-profile+slow" would expand to an empty list (or raise an
        unrelated AttributeError) instead of clearly identifying the missing
        profile at the run boundary. Encoding phases would then silently have
        fewer strategies than intended.

        **Validates: Requirements 3.2, 3.6**
        """
        data = self._base_dict()
        # "nonexistent-profile" does not exist in the bundled profiles dict
        data["encoding"]["strategies"] = ["nonexistent-profile+slow"]
        config = AppConfig.model_validate(data)

        import pytest
        with pytest.raises(ValueError) as exc_info:
            config.build_encoding_plan(optimize=True, measure=True)

        error_str = str(exc_info.value)
        assert (
            "nonexistent-profile" in error_str.lower()
            or "strategies" in error_str.lower()
            or "encoding" in error_str.lower()
            or "unknown profile" in error_str.lower()
        ), (
            "ValueError was raised but does not identify the offending "
            f"'nonexistent-profile' name or the strategies field.\n"
            f"  error: {error_str}"
        )

    def test_unknown_strategy_preset_for_valid_profile_raises_validation_error(self) -> None:
        """Resolution rejects a strategies entry whose preset is not supported by the profile's codec.

        Bug condition: if pattern expansion does not check preset membership
        against the codec's preset list, "h265+badpreset" would silently produce
        a Strategy with an unsupported preset, causing ffmpeg to fail at encode time
        with a confusing message rather than a clear startup error.

        **Validates: Requirements 3.2, 3.6**
        """
        data = self._base_dict()
        # "badpreset" is not in h265-10bit codec's presets list
        # "h265" is a known profile that uses the h265-10bit codec
        data["encoding"]["strategies"] = ["h265+badpreset"]
        config = AppConfig.model_validate(data)

        import pytest
        with pytest.raises(ValueError) as exc_info:
            config.build_encoding_plan(optimize=True, measure=True)

        error_str = str(exc_info.value)
        assert (
            "badpreset" in error_str.lower()
            or "strategies" in error_str.lower()
            or "encoding" in error_str.lower()
            or "preset" in error_str.lower()
        ), (
            "ValueError was raised but does not identify the offending "
            f"'badpreset' preset or the strategies field.\n"
            f"  error: {error_str}"
        )


_PAIRS: list[str] = [
    f"{metric}-{statistic}"
    for metric in ("vmaf", "ssim", "psnr", "vif")
    for statistic in ("min", "p10", "median")
]
"""Metric-statistic pairs the one-target-per-pair property draws its sets from."""


class TestOneTargetPerPair:
    """One target per metric-statistic pair, checked where the plan is built.

    Bug guarded: a target set could name one pair twice — from ``--targets``
    or from a target profile — and the second bar shadowed the first: the
    shifted value is stored per pair, so a hard target sharing its pair with
    a soft one was judged on the shifted value and passed below its bar.

    Validates: the plan-building contract of ``AppConfig.build_encoding_plan``.
    """

    STRATEGY: ClassVar[list[str]] = ["h265-aq+slow"]

    def _plan(self, entries: list[str]):
        return _BASE_CONFIG.build_encoding_plan(
            optimize=True, measure=True, strategies=self.STRATEGY, targets=entries,
        )

    def test_happy_path_one_metric_under_several_statistics(self) -> None:
        """A metric may be targeted under several statistics — only the pair
        has to be unique, and the plan keeps the targets in their given order."""
        plan = self._plan(["vmaf-min:95", "vmaf-p10:96.5", "ssim-med:98.5"])
        assert [target.identity.display_name() for target in plan.targets] == [
            "vmaf-min", "vmaf-p10", "ssim-median",
        ]

    def test_error_handling_raw_targets_naming_a_pair_twice(self) -> None:
        """``--targets`` with two bars on one pair is rejected, naming the
        pair and every target of the set."""
        with pytest.raises(ValueError) as exc_info:
            self._plan(["ssim-med:98.5", "vmaf-min:95", "vmaf-min:~92.7"])
        message = str(exc_info.value)
        assert "'vmaf-min' twice" in message
        assert "vmaf-min:95.0" in message and "vmaf-min:~92.7" in message

    def test_error_handling_the_same_entry_twice(self) -> None:
        """Repeating one entry is a duplicated pair like any other."""
        with pytest.raises(ValueError, match="'vmaf-min' twice"):
            self._plan(["vmaf-min:~92.7", "vmaf-min:~92.7"])

    def test_error_handling_a_target_profile_naming_a_pair_twice(self) -> None:
        """A target profile is held to the same rule, whichever way it is
        selected."""
        data = _BASE_CONFIG.model_dump()
        data["encoding"]["target_profiles"]["high"] = ["vmaf-min:95", "vmaf-min:~92.7"]
        config = AppConfig.model_validate(data)

        with pytest.raises(ValueError, match="'vmaf-min' twice"):
            config.build_encoding_plan(optimize=True, measure=True)

    @given(st.lists(
        st.tuples(
            st.sampled_from(_PAIRS),
            st.floats(min_value=50.0, max_value=99.0),
            st.booleans(),
        ),
        min_size=1, max_size=6,
    ))
    def test_properties_rejected_exactly_when_a_pair_repeats(self, drawn) -> None:
        """A generated set builds exactly when no pair repeats — the plan
        carries its targets in order — and is rejected naming the first pair
        that repeats otherwise."""
        entries = [
            f"{pair}:{'~' if is_soft else ''}{bar:.1f}" for pair, bar, is_soft in drawn
        ]
        identities = [MetricStatKey.parse(pair) for pair, _bar, _soft in drawn]
        repeated = next(
            (key for i, key in enumerate(identities) if key in identities[:i]), None,
        )
        if repeated is None:
            assert [target.identity for target in self._plan(entries).targets] == identities
            return

        with pytest.raises(ValueError) as exc_info:
            self._plan(entries)
        assert f"{repeated.display_name()!r} twice" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Task 3.10: load_app_config() with only bundled default produces valid AppConfig
#
# Calling load_app_config() without any home/cwd config files present must
# return a fully valid AppConfig whose default encoding resolves to
# non-empty strategies and targets, non-empty codecs and profiles dicts, and a
# non-empty audio.convert_pattern string.
#
# Bug this catches:
#   - If load_app_config() fails when optional config files are absent,
#     first-run users without ~/.config/pyqenc/config.yaml would get an
#     immediate crash instead of a working default configuration.
#   - If the bundled default_config.yaml is structurally invalid or missing
#     required keys, model_validate() would raise a ValidationError and the
#     app would be unusable out of the box.
#   - If the bundled default fails to resolve (bad pattern, bad target),
#     every run would crash at the CLI boundary.
#
# **Validates: Requirements 1.1, 1.2, 1.3, 11.1**
# ---------------------------------------------------------------------------


class TestLoadAppConfigWithBundledDefault:
    """Task 3.10: load_app_config() with only bundled default produces valid AppConfig.

    **Validates: Requirements 1.1, 1.2, 1.3, 11.1**
    """

    def test_returns_valid_app_config_instance(self) -> None:
        """load_app_config() returns an AppConfig without raising any exception.

        Bug condition: if load_app_config() raises FileNotFoundError (missing
        bundled default), ValidationError (invalid default_config.yaml), or
        any other exception, the application is entirely broken for new users.

        **Validates: Requirements 1.1, 1.2**
        """
        config = load_app_config(default_only=True)
        assert isinstance(config, AppConfig), (
            f"load_app_config() did not return an AppConfig instance; "
            f"got: {type(config)!r}"
        )

    def test_resolved_targets_is_non_empty(self) -> None:
        """The bundled default resolves to at least one quality target.

        Bug condition: if the bundled default_config.yaml resolves to no
        quality targets (an empty default target profile), encoding phases
        would silently accept
        any quality and produce maximally compressed (low quality) output
        rather than reporting the missing target configuration.

        **Validates: Requirements 1.2, 1.3**
        """
        config = load_app_config(default_only=True)
        targets = config.build_encoding_plan(optimize=True, measure=True).targets
        assert len(targets) > 0, (
            "load_app_config() returned a config resolving to no quality targets. "
            "plan.targets is empty — the bundled default must define "
            "at least one quality target."
        )

    def test_resolved_strategies_is_non_empty(self) -> None:
        """The bundled default resolves to at least one strategy.

        Bug condition: if the bundled default_config.yaml has an empty
        encoding.strategies list (or all patterns expand to nothing), encoding
        phases would have no strategies to evaluate and would produce no output
        with a confusing "no strategies" error instead of a clear configuration
        failure.

        **Validates: Requirements 1.2, 1.3**
        """
        config = load_app_config(default_only=True)
        strategies = config.build_encoding_plan(optimize=True, measure=True).strategies
        assert len(strategies) > 0, (
            "load_app_config() returned a config resolving to no strategies. "
            "plan.strategies is empty — the bundled default must "
            "define at least one strategy pattern that expands to valid strategies."
        )

    def test_codecs_is_non_empty(self) -> None:
        """load_app_config() returns a config with at least one codec definition.

        Bug condition: if AppConfig.codecs is empty, strategy resolution would
        always fail (no codecs to look up profiles against), but encoding phases
        might not discover this until deep into the pipeline.

        **Validates: Requirements 1.2**
        """
        config = load_app_config(default_only=True)
        assert len(config.codecs) > 0, (
            "load_app_config() returned a config with no codec definitions. "
            "AppConfig.codecs must not be empty — the bundled default must "
            "define at least one codec."
        )

    def test_profiles_is_non_empty(self) -> None:
        """load_app_config() returns a config with at least one profile definition.

        Bug condition: if AppConfig.profiles is empty, all strategy patterns would
        expand to empty lists (no profiles to match against), resulting in
        resolved_strategies being empty and the encoding phase silently doing nothing.

        **Validates: Requirements 1.2**
        """
        config = load_app_config(default_only=True)
        assert len(config.profiles) > 0, (
            "load_app_config() returned a config with no profile definitions. "
            "AppConfig.profiles must not be empty — the bundled default must "
            "define at least one profile."
        )

    def test_audio_palette_and_chains_are_non_empty(self) -> None:
        """load_app_config() returns a config with a working filter palette and chains.

        Bug condition: if audio.filters or audio.chains is empty, the audio
        phase would have nothing to reference or produce — users would get
        video-only output with no indication audio processing was skipped.
        Also verifies every chain references only defined filters (the
        cross-field validator actually ran on the bundled default).

        **Validates: Requirements 1.1, 4.1, 12.2**
        """
        config = load_app_config(default_only=True)
        assert len(config.audio.filters) > 0, (
            "load_app_config() returned a config with an empty audio.filters palette."
        )
        assert len(config.audio.chains) > 0, (
            "load_app_config() returned a config with no audio.chains."
        )
        for chain in config.audio.chains:
            for filter_name in chain.filters:
                assert filter_name in config.audio.filters, (
                    f"Chain {chain.name!r} references undefined filter {filter_name!r}."
                )


# ---------------------------------------------------------------------------
# Task 9.3: AppConfig.model_validate({}) raises ValidationError
#
# Passing an empty dict to model_validate() must raise a ValidationError
# because all AppConfig fields are required — no Python-level defaults exist.
#
# Bug this catches: Python defaults silently masking missing YAML keys —
# if any required field has a Python default fallback, model_validate({})
# would succeed and an invalid config could be constructed silently.
#
# **Validates: Requirements 2.6, 2.7**
# ---------------------------------------------------------------------------


class TestAppConfigRequiresAllFields:
    """Task 9.3: AppConfig.model_validate({}) raises ValidationError.

    **Validates: Requirements 2.6, 2.7**
    """

    def test_empty_dict_raises_validation_error(self) -> None:
        """AppConfig.model_validate({}) must raise ValidationError.

        Bug condition: Python defaults silently masking missing YAML keys.
        If any required top-level field (encoding, chunking, audio, measurement,
        etc.) has a Python-level default, model_validate({}) would succeed and
        produce a partially-initialised config that could cause confusing errors
        deep in the pipeline instead of a clear startup failure.

        **Validates: Requirements 2.6, 2.7**
        """
        import pytest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            AppConfig.model_validate({})


# ---------------------------------------------------------------------------
# Task 3: AudioConfig — layered-merge semantics and load-time validation
#
# The new audio config surface is a filter palette (dict-merge across layers),
# chains (list-replace), and select (list-replace). Every invalid audio config
# must fail at load with a ValidationError, before any phase runs (Req 12.1).
#
# **Validates: Requirements 1.1, 1.3, 1.4, 1.5, 4.1, 4.2, 4.3, 4.4, 4.9, 5.2,
#              8.4, 12.1**
# ---------------------------------------------------------------------------

import pytest

from pyqenc.app_config import AudioConfig


def _valid_audio_dict() -> dict:
    """Return a minimal valid ``audio`` config dict for mutation in tests."""
    return {
        "filters": {
            "peaknorm":  {"type": "peaknorm", "target_dbfs": -1.0},
            "to_stereo_lfe":  {"type": "downmix", "to": "2.0", "matrix": "lfe"},
            "aac":       {"type": "encode", "codec": "aac",
                          "bitrate_per_channel": "96k", "extension": "m4a"},
            "passthrough": {"type": "passthrough"},
        },
        "chains": [
            {"name": "normal", "filters": ["peaknorm"]},
            {"name": "night",  "filters": ["to_stereo_lfe", "aac"]},
        ],
        "select": [],
        "concurrency": 1,
    }


class TestAudioConfigLayeredMerge:
    """Task 3: filters dict-merge; chains/select list-replace across layers.

    **Validates: Requirements 1.3, 4.2, 5.2**
    """

    def test_filters_dict_merge_adds_and_overrides_without_redefining_palette(self) -> None:
        """A later layer adds one filter and tunes another; the rest survive.

        Bug condition: if ``filters`` used list-replace (or the loader dropped
        base keys), a user overriding one filter's param would wipe the entire
        bundled palette — exactly the repetition Req 1.3 forbids.

        **Validates: Requirements 1.3**
        """
        base = {"audio": _valid_audio_dict()}
        override = {"audio": {"filters": {
            # tune an existing filter's param
            "peaknorm": {"type": "peaknorm", "target_dbfs": -2.0},
            # add a brand-new named filter
            "loudnorm": {"type": "loudnorm", "i": -16.0, "tp": -1.5, "lra": 11.0},
        }}}

        merged = _deep_merge(base, override)
        audio = AudioConfig.model_validate(merged["audio"])

        # Untouched base filters survive (dict-merge, not replace).
        assert {"peaknorm", "to_stereo_lfe", "aac", "passthrough", "loudnorm"} <= set(audio.filters)
        # Overridden param won.
        peak = audio.filters["peaknorm"]
        assert isinstance(peak, PeakNormInstance)
        assert peak.target_dbfs == -2.0
        # Added filter present.
        assert audio.filters["loudnorm"].type == "loudnorm"

    def test_chains_and_select_list_replace_wholesale(self) -> None:
        """A later layer's chains/select lists replace the base lists entirely.

        Bug condition: if ``chains``/``select`` were element-merged or appended,
        a user redefining chains would inherit stale base chains they meant to
        drop (Req 4.2 / 5.2 require wholesale replacement).

        **Validates: Requirements 4.2, 5.2**
        """
        base = {"audio": _valid_audio_dict()}
        override = {"audio": {
            "chains": [{"name": "only", "filters": ["peaknorm"]}],
            "select": [{"for": "lang=eng"}],
        }}

        merged = _deep_merge(base, override)
        audio = AudioConfig.model_validate(merged["audio"])

        assert [c.name for c in audio.chains] == ["only"]
        assert len(audio.select) == 1
        assert audio.select[0].for_ == "lang=eng"


class TestSelectEntryAlias:
    """Task 3: SelectEntry accepts the YAML ``for:`` key via alias.

    **Validates: Requirements 5.1**
    """

    def test_for_key_populates_for_field(self) -> None:
        """YAML ``for``/``exclude``/``prefer`` populate the model fields.

        Bug condition: without ``populate_by_name`` + alias, the reserved
        keyword ``for`` in YAML could not map to the field and select config
        would fail to load.

        **Validates: Requirements 5.1**
        """
        audio_dict = _valid_audio_dict()
        audio_dict["select"] = [
            {"for": "lang=rus", "exclude": "comment", "prefer": ["ch=7.1", "ch=5.1"]},
        ]
        audio = AudioConfig.model_validate(audio_dict)
        entry = audio.select[0]
        assert entry.for_ == "lang=rus"
        assert entry.exclude == "comment"
        assert entry.prefer == ["ch=7.1", "ch=5.1"]


class TestAudioConfigInvalidRaisesValidationError:
    """Task 3: every invalid audio config raises ValidationError at load.

    Each case is a distinct bug that must be caught at config load (Req 12.1)
    rather than surfacing deep in the audio phase.

    **Validates: Requirements 1.4, 1.5, 4.3, 4.4, 4.9, 8.4, 12.1**
    """

    def test_unknown_filter_type_raises(self) -> None:
        """A filter def with a type not in the registry is rejected (Req 1.4)."""
        audio_dict = _valid_audio_dict()
        audio_dict["filters"]["bogus"] = {"type": "does-not-exist"}
        with pytest.raises(ValidationError):
            AudioConfig.model_validate(audio_dict)

    def test_invalid_filter_param_raises(self) -> None:
        """A parameter not valid for the filter's type is rejected (Req 1.5)."""
        audio_dict = _valid_audio_dict()
        # peaknorm's param model forbids extras.
        audio_dict["filters"]["peaknorm"] = {"type": "peaknorm", "target_dbfs": -1.0, "bogus": 1}
        with pytest.raises(ValidationError):
            AudioConfig.model_validate(audio_dict)

    def test_unknown_chain_filter_reference_raises(self) -> None:
        """A chain referencing an undefined filter name is rejected (Req 4.4)."""
        audio_dict = _valid_audio_dict()
        audio_dict["chains"].append({"name": "bad", "filters": ["nope"]})
        with pytest.raises(ValidationError):
            AudioConfig.model_validate(audio_dict)

    def test_duplicate_chain_name_raises(self) -> None:
        """Two chains with the same name are rejected (Req 4.3)."""
        audio_dict = _valid_audio_dict()
        audio_dict["chains"].append({"name": "normal", "filters": ["peaknorm"]})
        with pytest.raises(ValidationError):
            AudioConfig.model_validate(audio_dict)

    def test_passthrough_not_alone_raises(self) -> None:
        """A passthrough filter combined with others in a chain is rejected (Req 4.9)."""
        audio_dict = _valid_audio_dict()
        audio_dict["chains"].append(
            {"name": "mixed", "filters": ["passthrough", "peaknorm"]}
        )
        with pytest.raises(ValidationError):
            AudioConfig.model_validate(audio_dict)

    def test_passthrough_alone_is_valid(self) -> None:
        """A chain consisting solely of passthrough loads fine (Req 4.9 / 11.1)."""
        audio_dict = _valid_audio_dict()
        audio_dict["chains"].append({"name": "copy", "filters": ["passthrough"]})
        audio = AudioConfig.model_validate(audio_dict)
        assert any(c.name == "copy" for c in audio.chains)

    @pytest.mark.parametrize("bad_name", ["night/day", "a:b", "q?", 'a"b', "x|y", "<z>", "*", "  "])
    def test_filesystem_unsafe_chain_name_raises(self, bad_name: str) -> None:
        """A chain name with filesystem-unsafe characters is rejected (Req 8.4)."""
        audio_dict = _valid_audio_dict()
        audio_dict["chains"].append({"name": bad_name, "filters": ["peaknorm"]})
        with pytest.raises(ValidationError):
            AudioConfig.model_validate(audio_dict)


# ---------------------------------------------------------------------------
# Strategy names: the profile name is checked, the preset name is sanitized
# (Req 15.6, file-stream-model spec; its preset half superseded 2026-12-14)
# ---------------------------------------------------------------------------

class TestStrategyNames:
    def test_bundled_profile_and_preset_names_are_safe(self) -> None:
        """Every bundled default_config.yaml profile and preset name is
        filesystem-safe as written — a bundled strategy's display name and
        safe name are the same text."""
        from pyqenc.app_config import load_app_config
        from pyqenc.utils.naming import is_filesystem_safe_name

        cfg = load_app_config(default_only=True)
        for profile_name in cfg.profiles:
            assert is_filesystem_safe_name(profile_name), profile_name
        for codec in cfg.codecs.values():
            for preset in codec.presets:
                assert is_filesystem_safe_name(preset), preset

    def _bundled_config_dict(self) -> dict:
        from pyqenc.app_config import load_app_config
        return load_app_config(default_only=True).model_dump(mode="json")

    def _strategy_for(self, preset: str) -> Strategy:
        first_codec = next(iter(_BUNDLED_CONFIG.codecs))
        return Strategy(
            preset=preset,
            profile="h265",
            codec=_BUNDLED_CONFIG.codecs[first_codec],
            profile_args=[],
        )

    def test_unsafe_profile_name_rejected_naming_offender(self) -> None:
        """Bug prevented: an unsafe profile name reaching the filesystem as a
        strategy directory name (the error must name the offender)."""
        from pyqenc.app_config import AppConfig

        data = self._bundled_config_dict()
        first = next(iter(data["profiles"]))
        data["profiles"] = {"bad/name": data["profiles"][first]}
        with pytest.raises(ValidationError, match="bad/name"):
            AppConfig.model_validate(data)

    def test_profile_name_with_strategy_separator_rejected_naming_offender(self) -> None:
        """Bug guarded: a profile name is the ``profile`` part of the parsed
        ``profile+preset`` strategy pattern, so a ``+`` inside it would split
        the pattern in the wrong place (the error must name the offender)."""
        from pyqenc.app_config import AppConfig

        data = self._bundled_config_dict()
        first = next(iter(data["profiles"]))
        data["profiles"] = {"h265+x": data["profiles"][first]}
        with pytest.raises(ValidationError, match=r"h265\+x"):
            AppConfig.model_validate(data)

    def test_unsafe_preset_name_loads_and_is_sanitized_in_the_safe_name(self) -> None:
        """A preset name comes from the encoder and is not ours to reject: a
        preset with a filesystem-unsafe character loads, the display name keeps
        it verbatim, and the safe name that names folders and files is
        sanitized."""
        from pyqenc.app_config import AppConfig
        from pyqenc.utils.naming import is_filesystem_safe_name

        data = self._bundled_config_dict()
        first_codec = next(iter(data["codecs"]))
        data["codecs"][first_codec]["presets"].append("slow:ok?")
        config = AppConfig.model_validate(data)

        strategy = Strategy(preset="slow:ok?", profile="h265", codec=config.codecs[first_codec], profile_args=[])

        assert strategy.display_name() == "h265+slow:ok?"
        assert is_filesystem_safe_name(strategy.safe_name())

    @given(preset=st.text(alphabet=st.characters(blacklist_characters=".", blacklist_categories=("Cs",)), min_size=1))
    def test_strategy_safe_name_is_filesystem_safe_for_any_preset(self, preset: str) -> None:
        """For any preset text the strategy's safe name is filesystem-safe, and
        its display name carries the preset verbatim: what is shown is the
        encoder's own name, what lands on disk is always usable."""
        from pyqenc.utils.naming import is_filesystem_safe_name

        strategy = self._strategy_for(preset)

        assert strategy.display_name() == f"h265+{preset}"
        assert is_filesystem_safe_name(strategy.safe_name())


# ---------------------------------------------------------------------------
# Codec entries: the config stores codecs as {key: {fields}}
# ---------------------------------------------------------------------------

class TestCodecEntries:
    def _bundled_config_dict(self) -> dict:
        from pyqenc.app_config import load_app_config
        return load_app_config(default_only=True).model_dump(mode="json")

    def test_entry_key_is_the_codec_name(self) -> None:
        """A codec entry's key under ``codecs`` is the codec's name."""
        for key, codec in _BUNDLED_CONFIG.codecs.items():
            assert codec.name == key

    def test_entry_may_carry_its_own_name(self) -> None:
        """A user may name a codec differently from the key the profiles refer
        to: an entry's own ``name`` wins over its key."""
        from pyqenc.app_config import AppConfig

        data = self._bundled_config_dict()
        first_codec = next(iter(data["codecs"]))
        data["codecs"][first_codec]["name"] = "hevc-main"

        config = AppConfig.model_validate(data)

        assert config.codecs[first_codec].name == "hevc-main"

    def test_codec_key_may_carry_the_strategy_separator(self) -> None:
        """Only a profile name is parsed as ``profile+preset``; a codec key is
        a lookup key, so a ``+`` in it is not an error."""
        from pyqenc.app_config import AppConfig

        data = self._bundled_config_dict()
        first_codec = next(iter(data["codecs"]))
        data["codecs"]["extra+one"] = dict(data["codecs"][first_codec])

        config = AppConfig.model_validate(data)

        assert "extra+one" in config.codecs

    def test_profile_must_name_a_defined_codec(self) -> None:
        """Bug guarded: a profile's codec was checked only when the profile
        carried a quality range. A profile without one could name a codec that
        does not exist, and the config loaded; it failed only when a strategy
        used it (the error must name the offender)."""
        from pyqenc.app_config import AppConfig

        data = self._bundled_config_dict()
        data["profiles"]["orphan"] = {"codec": "no-such-codec"}
        with pytest.raises(ValidationError, match="no-such-codec"):
            AppConfig.model_validate(data)

    def test_entry_that_is_not_a_mapping_rejected(self) -> None:
        """A codec entry that is not a mapping is a configuration error."""
        from pyqenc.app_config import AppConfig

        data = self._bundled_config_dict()
        data["codecs"]["broken"] = 5
        with pytest.raises(ValidationError):
            AppConfig.model_validate(data)
