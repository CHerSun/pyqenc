"""Unit tests for the ``Fingerprint`` identity mechanism (spec 2026-10-07, Req 10–11).

One value type for every opaque identity comparison in the pipeline: the
required token, the belt size, uniform matching, and the owning entities'
derivations (``Strategy``, id sets, ``File`` sampled content). Each test names
the bug it guards.
"""
# CHerSun 2026

from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from pyqenc.models import (
    CodecConfig,
    Fingerprint,
    SizedFingerprint,
    Strategy,
    _fingerprint_from_str,
    fingerprinter,
)

_SEP = "\u00a0·\u00a0"
"""The storage-form separator as it sits on disk (NBSP — not yaml whitespace)."""


def _codec(**overrides) -> CodecConfig:
    """A minimal valid codec config; ``overrides`` vary identity-bearing args."""
    params: dict = {
        "name": "h265-10bit",
        "default_quality": Decimal(20),
        "default_preset": "slow",
        "quality_range": (Decimal(0), Decimal(51)),
        "quality_granularity": Decimal("0.5"),
        "quality_label": "CRF",
        "presets": ["slow"],
        "encoder_args": ["-c:v", "libx265", "-crf", "{quality}"],
    }
    params.update(overrides)
    return CodecConfig(**params)


def _strategy(**codec_overrides) -> Strategy:
    """A minimal resolved strategy over ``_codec``."""
    return Strategy(
        preset="slow", profile="h265", codec=_codec(**codec_overrides), profile_args=[],
    )


class TestFingerprintType:
    """The value type's construction contract (Req 10)."""

    def test_token_is_required(self) -> None:
        """``Fingerprint(None, None)`` (or a missing/empty token) is unconstructible.

        Bug: an Optional token would let a derivation failure travel as a
        carried None and compare "equal" to another unset fingerprint —
        derivations are total; an unreadable source is a fatal at the
        computing site, never a None inside the type.
        """
        with pytest.raises((ValidationError, TypeError)):
            Fingerprint(None, None)  # ty: ignore[missing-argument, too-many-positional-arguments] — rejection is the test's subject
        with pytest.raises((ValidationError, TypeError)):
            Fingerprint()  # ty: ignore[missing-argument] — rejection is the test's subject
        with pytest.raises(ValidationError):
            Fingerprint(token="")

    def test_token_is_authoritative_size_is_a_belt(self) -> None:
        """Same-type equality: token decides for Fingerprint, token+size for
        SizedFingerprint.  Cross-type comparison always returns False — the
        types are semantically distinct (one guarantees a belt, one does not).

        Bug guarded: cross-type equality returning True would let a
        SizedFingerprint "pass" as a plain Fingerprint identity check,
        defeating the type-level size guarantee.
        """
        base   = SizedFingerprint(token="aa", size=10)
        same   = SizedFingerprint(token="aa", size=10)
        other  = SizedFingerprint(token="bb", size=10)
        belt   = SizedFingerprint(token="aa", size=11)
        bare   = Fingerprint(token="aa")

        assert base == same
        assert base != other
        assert base != belt,  "differing sizes on same type = mismatch"
        assert base != bare,  "cross-type is always unequal by design"
        assert bare != base,  "symmetric: cross-type is always unequal"

    def test_round_trip_through_yaml_dump(self) -> None:
        """The raw model dump stays nested (the class's own shape) — the
        compact one-line storage form belongs to the ``FingerprintYaml``
        boundary aliases, not the value type (see ``TestYamlStorageForm``).
        """
        sized    = SizedFingerprint(token="ab", size=5)
        sizeless = Fingerprint(token="cd")

        assert sized.model_dump(exclude_none=True) == {"token": "ab", "size": 5}
        assert sizeless.model_dump(exclude_none=True) == {"token": "cd"}

        assert SizedFingerprint.model_validate(sized.model_dump()) == sized
        assert Fingerprint.model_validate(sizeless.model_dump()) == sizeless


class TestYamlStorageForm:
    """The one-line storage string every sidecar field persists as."""

    def test_storage_string_and_parse_inverse(self) -> None:
        """``str`` is ``belt<sep>token`` with the separator ALWAYS present
        (empty belt = no belt); ``parse`` is its inverse and the constructed
        class follows belt presence.

        Bug guarded: a bare-token form for belt-less fingerprints would be
        ambiguous exactly when an opaque token contains the separator.
        """
        sized = SizedFingerprint(token="ab", size=5)
        bare  = Fingerprint(token="cd")
        zero_belt = SizedFingerprint(token="ef", size=0)

        assert str(sized) == f"5{_SEP}ab"
        assert str(bare) == f"{_SEP}cd"
        assert str(zero_belt) == f"0{_SEP}ef", "a real zero belt is not None"

        parsed_sized = _fingerprint_from_str(str(sized))
        assert isinstance(parsed_sized, SizedFingerprint) and parsed_sized == sized
        assert _fingerprint_from_str(str(bare)) == bare
        assert _fingerprint_from_str(str(zero_belt)) == zero_belt

    @given(st.text(min_size=1))
    def test_any_token_round_trips(self, token: str) -> None:
        """Opacity property: whatever the token contains — including the
        separator itself — the storage string parses back to it (the
        always-separator design: the size part can never contain the
        separator, so its first occurrence is always the real one).
        """
        assert _fingerprint_from_str(str(Fingerprint(token=token))) == Fingerprint(token=token)
        assert _fingerprint_from_str(str(SizedFingerprint(token=token, size=7))) == (
            SizedFingerprint(token=token, size=7)
        )

    def test_sidecar_fields_persist_as_storage_strings(self) -> None:
        """A real sidecar's fingerprint fields dump as the storage string and
        validate back — the boundary the aliases own.

        Bug guarded: the nested ``{token, size}`` form cost three lines per
        fingerprint on every sidecar.
        """
        from pyqenc.phases.audio import AudioSidecar

        sidecar = AudioSidecar(
            source=SizedFingerprint(token="ab", size=5),
            chains={"normal": Fingerprint(token="cd")},
        )
        dumped = sidecar.model_dump(exclude_none=True)
        assert dumped == {"source": f"5{_SEP}ab", "chains": {"normal": f"{_SEP}cd"}}

        assert AudioSidecar.model_validate(dumped) == sidecar

    def test_legacy_nested_dict_still_validates(self) -> None:
        """Sidecars written before the storage string load unchanged (the
        dict passes through to normal validation)."""
        from pyqenc.phases.audio import AudioSidecar

        legacy = AudioSidecar.model_validate({
            "source": {"token": "ab", "size": 5},
            "chains": {"normal": {"token": "cd"}},
        })
        assert legacy.source == SizedFingerprint(token="ab", size=5)
        assert legacy.chains["normal"] == Fingerprint(token="cd")

    def test_beltless_value_rejected_on_sized_field(self) -> None:
        """A belt-less value where the producer structurally carries the
        belt is a corrupted or foreign record — validation fails loudly
        (the sidecar loads as absent and the phase redoes its work).

        Bug guarded: silently accepting it would lose the sized guarantee
        ``of_file``/``of_ids`` give every written sidecar.
        """
        from pyqenc.phases.audio import AudioSidecar

        with pytest.raises(ValidationError):
            AudioSidecar.model_validate({
                "source": f"{_SEP}ab",  # token-only on a sized field
                "chains": {},
            })

    def test_parse_rejects_malformed_strings(self) -> None:
        """Missing separator (incl. the regular-space lookalike), a bad
        size part, or an empty token all raise — loud, never a guess."""
        for bad in (
            "ab",                        # no separator at all
            " · ab",                     # regular-space lookalike
            f"x{_SEP}ab",                # non-digit size part
            "5",                         # separator lost to editing
            f"5{_SEP}",                  # empty token
        ):
            with pytest.raises(ValueError):
                _fingerprint_from_str(bad)


class TestTokenDerivation:
    """The shared hash primitive and the id-set derivation (Req 10c, 11a)."""

    def test_of_text_deterministic_and_sensitive(self) -> None:
        """Same canonical form → same token; any difference → different token.

        Bug: a non-deterministic or insensitive hash would make every
        fingerprint comparison meaningless.
        """
        assert fingerprinter.of_text("abc") == fingerprinter.of_text("abc")
        assert fingerprinter.of_text("abc") != fingerprinter.of_text("abd")

    def test_of_ids_is_order_insensitive(self) -> None:
        """Set identity does not depend on iteration order.

        Bug: the chunk-set key would spuriously invalidate winners whenever
        the chunking result arrived in a different order.
        """
        assert fingerprinter.of_ids(["b", "a", "c"]) == fingerprinter.of_ids(["c", "a", "b"])

    def test_of_ids_size_is_the_count(self) -> None:
        """``size`` carries the cardinality (Req 11a: count + hash).

        Bug: without the count, two different sets could collide only via
        hash; the belt is the cheap pre-check.
        """
        fp = fingerprinter.of_ids(["a", "b"])
        assert fp.size == 2

    def test_id_set_fingerprint_detects_membership_change(self) -> None:
        """Adding/removing an id changes the fingerprint.

        Bug guarded (Req 19): a re-chunk must wipe winners via this key.
        """
        base = fingerprinter.of_ids(["a", "b"])
        assert base == fingerprinter.of_ids(["a", "b"])
        assert base != fingerprinter.of_ids(["a", "b", "c"])
        assert base != fingerprinter.of_ids(["a"])


class TestStrategyFingerprint:
    """The strategy's resolved-args identity (Req 10a)."""

    def test_same_strategy_same_token(self) -> None:
        """Identical resolved strategies produce identical tokens.

        Bug: drift would spuriously invalidate attempts on every run.
        """
        assert _strategy().fingerprint == _strategy().fingerprint

    def test_default_quality_is_excluded(self) -> None:
        """``codec.default_quality`` does not change the fingerprint — it is
        the search's starting point, not product identity (Req 10a).

        Bug guarded: tuning the starting quality would demand wiping attempts
        that are still perfectly valid products of the same strategy.
        """
        base = _strategy(default_quality=Decimal(20))
        tuned = _strategy(default_quality=Decimal(28))
        assert base.fingerprint == tuned.fingerprint

    def test_quality_proposal_domain_is_excluded(self) -> None:
        """The whole quality-PROPOSAL domain is excluded (Req 10a, amended
        2026-10-09): range, granularity, and max step steer which quality
        values get proposed — an attempt at a given quality is the same
        product whatever proposals produced it.

        Bug guarded (found live on a real ``search → -q 18`` toggle): the
        ``-q`` override rewrites the effective range; with the range in the
        fingerprint, every strategy flipped into the per-strategy
        catastrophic fatal — demanding ``--force`` to wipe attempts that
        were valid products. Quality-change invalidation is owned by the
        mode tag and the fixed-quality map, never the fingerprint.
        """
        base = _strategy()
        steered = _strategy(
            quality_range=(Decimal("18"), Decimal("18")),
            quality_granularity=Decimal("1"),
            quality_max_step=Decimal("4"),
            default_quality=Decimal(18),
        )
        assert base.fingerprint == steered.fingerprint

    def test_q_toggle_keeps_fingerprint_via_build_encoding_plan(self) -> None:
        """End-to-end over the real resolution path: resolving the same
        strategy with vs without the ``-q`` override yields the SAME
        fingerprint (the live e2e scenario, pinned at the source of the
        2026-10-09 fatal)."""
        from pyqenc.app_config import load_app_config

        cfg = load_app_config(default_only=True)
        search = cfg.build_encoding_plan(optimize=True, measure=True, strategies=["h265+slow"], targets=["vmaf-min:93.0"])
        fixed = cfg.build_encoding_plan(optimize=True, measure=True,
            strategies=["h265+slow"], quality=(Decimal("18"), Decimal("18")),
        )
        assert search.strategies[0].fingerprint == fixed.strategies[0].fingerprint

    def test_encoder_args_change_is_detected(self) -> None:
        """A deep codec-args edit changes the token (Req 39: catastrophic
        per-strategy invalidation keys off this).

        Bug guarded (TODO §68/O-5): codec config edits were invisible —
        attempts of the old args would be silently reused.
        """
        base = _strategy()
        edited = _strategy(encoder_args=["-c:v", "libx265", "-crf", "{quality}", "-tune", "grain"])
        assert base.fingerprint != edited.fingerprint

    def test_preset_change_is_detected(self) -> None:
        """The strategy's own preset participates in its identity."""
        base = _strategy()
        other = Strategy(
            preset="fast", profile="h265", codec=_codec(), profile_args=[],
        )
        assert base.fingerprint != other.fingerprint


class TestSourceFingerprint:
    """``File.sampled_fingerprint`` — the source identity derivation (Req 30)."""

    def test_same_content_same_token_regardless_of_path(self) -> None:
        """Identity is content, not location (Req 34's locator split).

        Bug: hashing the path would fatal on a moved source instead of the
        sanctioned locator rewrite.
        """
        data = b"x" * (3 * 1024 * 1024)  # 3 MiB: all four windows land in content
        a = Path("D:/_encoding/tmp/fp_a.mkv")
        b = Path("D:/_encoding/tmp/fp_b.bin")
        for p in (a, b):
            p.write_bytes(data)
        try:
            fp_a = fingerprinter.of_file(a)
            fp_b = fingerprinter.of_file(b)
            assert fp_a == fp_b
            assert fp_a.size == fp_b.size == len(data)
        finally:
            a.unlink(missing_ok=True)
            b.unlink(missing_ok=True)

    def test_changed_content_changes_token(self) -> None:
        """A wholesale replacement of equal size is detected (the threat
        model's headline case: re-mux/re-download).

        Bug: keying on size only (today's job identity) accepts a replaced
        source of the same length.
        """
        size = 3 * 1024 * 1024
        p = Path("D:/_encoding/tmp/fp_c.mkv")
        try:
            p.write_bytes(b"a" * size)
            original = fingerprinter.of_file(p)
            p.write_bytes(b"b" * size)
            replaced = fingerprinter.of_file(p)
            assert original != replaced
        finally:
            p.unlink(missing_ok=True)

    def test_tiny_file_derivation_is_total(self) -> None:
        """Zero- and few-byte files hash deterministically (windows overlap
        or read empty) — the derivation never fails or carries None.

        Bug: an edge-case crash or a None token on small sources would break
        the "derivations are total" contract.
        """
        p = Path("D:/_encoding/tmp/fp_d.bin")
        try:
            p.write_bytes(b"")
            empty = fingerprinter.of_file(p)
            assert empty.size == 0
            assert empty.token

            p.write_bytes(b"abc")
            tiny = fingerprinter.of_file(p)
            assert tiny.size == 3
            assert tiny.token
            assert tiny != empty
        finally:
            p.unlink(missing_ok=True)
