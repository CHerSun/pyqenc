"""
Core data models for the quality-based encoding pipeline.

This module defines all data structures used throughout the pipeline,
including configuration, state tracking, and result objects.
All models derive from :class:`~pyqenc.base_model.Model` for validation and
serialisation.
"""
# CHerSun 2026

import hashlib
import logging
from collections.abc import Iterable, Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import Enum, IntEnum
from fractions import Fraction
from pathlib import Path
from typing import Annotated, ClassVar, Final, Self

from pydantic import (
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationInfo,
    field_validator,
    model_validator,
)

from pyqenc.base_model import FingerprintExcluded, Model
from pyqenc.constants import (
    DOWN_ARROW,
    FINGERPRINT_DIGEST_SIZE_BYTES,
    LEFT_ARROW,
    RIGHT_ARROW,
    TIME_SEPARATOR_MS,
    UP_ARROW,
)
from pyqenc.quality_metrics import (
    FIXED_COMPARISON_PAIRS,
    MeasuredMetrics,
    MetricStatKey,
    TargetedMetrics,
)
from pyqenc.utils.naming import sanitize_filesystem_text

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fingerprint — the standard identity-comparison value (spec 2026-10-07, Req 10)
# ---------------------------------------------------------------------------

_NBSP: Final = "\u00a0"
"""Non-breaking space — RENDERS like a plain space but is NOT yaml
whitespace (yaml folds U+0020 only), so storage strings built with it
dump as plain, unquoted scalars."""

_FINGERPRINT_BELT_SEPARATOR: Final = f"{_NBSP}·{_NBSP}"
"""The fingerprint storage-form separator (belt · token)."""

class Fingerprint(Model):
    """An opaque identity token (token-only — no belt).

    THE standard identity-comparison mechanism: one value type for everything
    whose identity is opaque (file content, resolved config objects, id sets).
    ``token`` is authoritative — a hash of the owner-declared canonical form,
    REQUIRED at construction (derivations are total; an unreadable source is
    a fatal at the computing site, never a carried ``None``).
    ``Fingerprint(None, None)`` is unconstructible.

    Plain ``Fingerprint`` carries a token only; a belt magnitude the
    producer structurally guarantees (bytes for files, cardinality for sets)
    belongs to a belt-carrying type declared at the consuming field — never
    an optional member here.  Equality is pydantic's class-sensitive field
    equality and never crosses that line: a guaranteed belt is a semantic
    upgrade, not the same identity.  "Unknown" never occurs INSIDE the type:
    it lives one level up, at the missing-sidecar-field layer (an absent key
    on a sidecar is unknown, never a mismatch).

    Data is separate from means: this type knows nothing about derivations;
    each owning entity declares its own (e.g. ``Strategy.fingerprint``) and
    consumers persist and compare with no knowledge of either. Tokens are
    idempotency markers, never re-validated into the model they summarize
    (a fingerprint may omit required fields by construction) and never
    user-facing data. ``str()`` is the yaml storage form (see the
    ``FingerprintYaml`` aliases below) — belt first, token last.

    Attributes:
        token: The opaque hash token (hex string) — REQUIRED, non-empty.
    """

    model_config = ConfigDict(frozen=True)

    token: str

    @field_validator("token")
    @classmethod
    def _token_present(cls, v: str) -> str:
        """Reject empty tokens — the token is the identity; absent means unset."""
        if not v:
            raise ValueError(
                "Fingerprint token is required — derivations are total; an "
                "unreadable source is a fatal at the computing site."
            )
        return v

    def __str__(self) -> str:
        """The yaml storage form: empty belt part, separator, token.

        The separator (``_FINGERPRINT_BELT_SEPARATOR`` — non-breaking
        spaces around a middle dot, so yaml never quotes the scalar) is
        ALWAYS present; the belt part is empty for a token-only
        :class:`Fingerprint`.  Because the size part (digits or empty) can
        never contain the separator, parsing is a single split on its FIRST
        occurrence — an opaque token can never be mistaken for it.

        Returns:
            The compact storage string ``"<sep><token>"``.
        """
        return f"{_FINGERPRINT_BELT_SEPARATOR}{self.token}"


class SizedFingerprint(Fingerprint):
    """A fingerprint whose belt is guaranteed — the file/set identity.

    The type-level statement of a producer's guarantee: derivations whose
    belt is structural (``BlakeFingerprinter.of_file`` always stats the
    file, ``BlakeFingerprinter.of_ids`` always records cardinality) return
    this, so consumers read ``.size`` as a plain ``int`` with no dead
    None-handling.

    Equality requires token AND size to match — a ``SizedFingerprint`` is
    never equal to a plain :class:`Fingerprint` by design.

    Attributes:
        size: The belt magnitude — bytes for files, cardinality for id sets.
              Always present; required at construction.
    """

    size: int

    def __str__(self) -> str:
        """The yaml storage form: size, separator, token.

        Overrides :class:`Fingerprint`'s ``__str__`` to include the size
        (belt) in the storage string so round-trips reconstruct the correct
        concrete type.

        Returns:
            The compact storage string ``"<size><sep><token>"``.
        """
        return f"{self.size}{_FINGERPRINT_BELT_SEPARATOR}{self.token}"


def _fingerprint_from_str(value: str) -> Fingerprint | SizedFingerprint:
    """Parse the yaml storage string — the ``str()`` inverse.

    The constructed type follows belt presence: a present belt part yields
    :class:`SizedFingerprint`, an empty one a plain :class:`Fingerprint`.

    Args:
        value: ``"<size><sep><token>"`` — the separator is required; an
               empty size part means no belt; ``"0"`` is a real zero belt
               (an empty id set), never conflated with ``None``.

    Returns:
        The fingerprint (sized when the belt part is present).

    Raises:
        ValueError: On a missing separator, a non-digit size part, or an
                    empty token.
    """
    size_part, sep, token = value.partition(_FINGERPRINT_BELT_SEPARATOR)
    if not sep:
        raise ValueError(
            f"Invalid fingerprint string {value!r}: the belt separator "
            "is structural — use the str() storage form"
        )
    if not token:
        raise ValueError(f"Invalid fingerprint string {value!r}: empty token")
    if size_part == "":
        return Fingerprint(token=token)
    if not (size_part.isascii() and size_part.isdigit()):
        raise ValueError(
            f"Invalid fingerprint string {value!r}: bad size part {size_part!r}"
        )
    return SizedFingerprint(token=token, size=int(size_part))


def _fingerprint_from_yaml(value: object) -> object:
    """Accept the storage string wherever a fingerprint loads from yaml.

    ``str(Fingerprint)`` is the declared storage form; a native dict (the
    legacy nested dump) passes through to normal validation unchanged.

    Args:
        value: The raw yaml value — either the compact storage string or a
               legacy nested dict.

    Returns:
        The parsed :class:`Fingerprint` or :class:`SizedFingerprint` when
        *value* is a string; the original *value* otherwise (passed through
        to normal Pydantic validation).
    """
    if isinstance(value, str):
        return _fingerprint_from_str(value)
    return value


FingerprintYaml = Annotated[
    Fingerprint, BeforeValidator(_fingerprint_from_yaml), PlainSerializer(str)
]
"""``Fingerprint`` as it persists: the compact one-line storage string,
parsed back via :func:`_fingerprint_from_str` — the class stays explicitly
typed; only the yaml boundary changes form. For producers whose belt is
structural, use :data:`SizedFingerprintYaml` instead."""

SizedFingerprintYaml = Annotated[
    SizedFingerprint, BeforeValidator(_fingerprint_from_yaml), PlainSerializer(str)
]
"""The sized guarantee at the yaml boundary: persisted fields whose
producer structurally carries the belt (``of_file`` / ``of_ids``). A
belt-less value fails validation here — a corrupted or foreign record,
never a silent accept."""


class BlakeFingerprinter:
    """The single owner of ``Fingerprint`` derivations — the means (Req 10).

    ``Fingerprint`` stays a dumb value record; every token in the system is
    derived HERE: blake2b-128 over each thing's canonical form (Req 10d:
    canonical dumps are never persisted — debug reads the config / source
    of truth, not the sidecar). One method per input kind — no uniform
    ``from_payload``: the file derivation is sampled windows, not a
    canonical-form hash, and pretending otherwise would lie about it.
    """

    @staticmethod
    def _token(canonical: str) -> str:
        """blake2b-128 over the canonical form's UTF-8 bytes."""
        return hashlib.blake2b(
            canonical.encode("utf-8"), digest_size=FINGERPRINT_DIGEST_SIZE_BYTES,
        ).hexdigest()

    @classmethod
    def of_text(cls, canonical: str) -> Fingerprint:
        """A canonical serialization's fingerprint (token only).

        Args:
            canonical: The owner-declared canonical serialization
                       (deterministic for the same value by construction).

        Returns:
            The fingerprint (no belt — text has no meaningful magnitude).
        """
        return Fingerprint(token=cls._token(canonical))

    @classmethod
    def of_ids(cls, ids: Iterable[str]) -> SizedFingerprint:
        """The identity of a set of ids: hash over the sorted ids, ``size`` = count.

        ONE derivation, two vantages (spec 2026-10-07, Req 19/11a): optimization
        persists it as the chunk-set key (mismatch ⇒ wipe winners), and each
        merged output's sidecar carries it as the winner-set fingerprint.
        Order-independent by construction (sorted before hashing).

        Args:
            ids: The member ids in any order (chunk ids / winner ids).

        Returns:
            The set's fingerprint (``size`` = member count — structurally
            guaranteed, hence :class:`SizedFingerprint`).
        """
        ordered = sorted(ids)
        return SizedFingerprint(token=cls._token("\n".join(ordered)), size=len(ordered))

    _FILE_WINDOW_BYTES: ClassVar[int] = 1_048_576
    """Sampled-window size (~1 MiB): head + tail + two interior windows."""

    @classmethod
    def of_file(cls, path: Path) -> SizedFingerprint:
        """The source file's sampled-content fingerprint (spec Req 30).

        Reads head + tail + two interior windows (~1 MiB each, deterministic
        offsets), hashing the concatenation with blake2b-128; ``size`` is the
        file size — structurally guaranteed, hence the
        :class:`SizedFingerprint` return. Threat model — accident only: the
        digest guards against accidental wholesale replacement
        (re-mux/re-download of a same-named file) and in-window corruption;
        it does NOT promise detection of isolated mid-file bit rot
        (coverage is too thin) and NOT adversarial tampering (fixed windows
        are trivially preserved by an attacker).

        Args:
            path: The file to sample.

        Returns:
            The fingerprint (``size`` = file size in bytes).

        Raises:
            OSError: When the file cannot be read — a fatal at the computing
                     site (Job), never a carried ``None``.
        """
        size = path.stat().st_size
        digest = hashlib.blake2b(digest_size=FINGERPRINT_DIGEST_SIZE_BYTES)
        with open(path, "rb") as fh:
            for offset in cls._file_window_offsets(size):
                fh.seek(offset)
                digest.update(fh.read(cls._FILE_WINDOW_BYTES))
        return SizedFingerprint(size=size, token=digest.hexdigest())

    @classmethod
    def _file_window_offsets(cls, size: int) -> list[int]:
        """The four deterministic sample offsets: head, 1/3, 2/3, tail.

        For files smaller than the windows the reads simply overlap or come
        up empty (seeks past EOF read zero bytes) — the derivation stays
        total and deterministic for every size, including zero.
        """
        return sorted({
            0,
            size // 3,
            (size * 2) // 3,
            max(0, size - cls._FILE_WINDOW_BYTES),
        })


fingerprinter = BlakeFingerprinter()
"""The derivation surface callers use — ``fingerprinter.of_text/of_ids/of_file``."""



# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class CleanupLevel(IntEnum):
    """Controls how aggressively intermediate files are removed.

    Attributes:
        NONE:         Keep all intermediate files (default — no ``--cleanup`` flag).
        INTERMEDIATE: Delete workspace files per artifact immediately after it is
                      marked ``COMPLETE`` (``--cleanup`` with no argument).
        ALL:          Superset of ``INTERMEDIATE``; also deletes remaining
                      intermediate directories after full pipeline success
                      (``--cleanup all``).
    """

    NONE         = 0
    INTERMEDIATE = 1
    ALL          = 2


class PhaseOutcome(Enum):
    """Work-state of a pipeline phase — never the run mode.

    This enum describes only *what state the phase's work is in*; it never
    encodes whether the run was a preview (dry-run) or a real execution. Run
    mode is owned by the runner via the ``dry_run`` flag it threads.

    Attributes:
        COMPLETED: Phase did real work and succeeded.
        SUBOPTIMAL: Phase did real work and every deliverable was produced,
                   but at least one item sits below its quality bar (a
                   search-mode winner accepted without meeting the targets).
                   Counts as complete for every consumer.
        REUSED:    All artifacts existed; no work performed (valid in both modes).
        PENDING:   Wanted work remains (one or more artifacts are ``ABSENT`` or
                   ``PARTIAL``), independent of run mode.
        FAILED:    Phase failed (``error`` field populated).
    """

    COMPLETED  = "completed"
    SUBOPTIMAL = "suboptimal"
    REUSED     = "reused"
    PENDING    = "pending"
    FAILED     = "failed"


class ArtifactState(Enum):
    """Completeness (readiness) of a single pipeline artifact.

    Completeness answers one question: are all expected components present, so
    the artifact is ready to be worked on by later stages?  It is orthogonal to
    selection — whether the current run *wants* the artifact — which lives on
    ``Artifact.wanted``, not here.

    Attributes:
        ABSENT:   The artifact's components are not present.  Either nothing has
                  been produced yet, or whatever exists is trivially
                  reproducible with no investment worth protecting.  There is no
                  separate state for cheaply reproducible leftovers — they are
                  simply ABSENT.  ``.tmp`` files are NOT PARTIAL — they are
                  transient crash remnants cleaned up at phase startup before
                  recovery runs, leaving the artifact ABSENT.
        PARTIAL:  A protected investment.  Expensive or valuable work is partly
                  done, but the artifact is NOT yet ready to be worked on by
                  later stages because a required component is missing; it is
                  kept to avoid discarding that investment and to allow
                  resuming.  Examples of this principle: the primary file is
                  present but its sidecar is missing, or quality attempts exist
                  but no winning attempt has been finalised.
        COMPLETE: All of the artifact's expected components are present, so the
                  artifact is fully ready to be worked on by later stages
                  (sidecar present where applicable).
    """

    ABSENT   = "absent"
    PARTIAL  = "partial"    # renamed from ARTIFACT_ONLY
    COMPLETE = "complete"


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------


class Strategy(Model):
    """Resolved encoding strategy — single owner of identity, codec, and ffmpeg args.

    Carries everything needed to identify the strategy — the uniform name pair
    (:meth:`display_name` for logs/sidecars, :meth:`safe_name` for filesystem
    paths: the profile name is validated safe at config load, a preset name
    comes from the encoder and is sanitized on the way to the filesystem) —
    and to encode with it: the codec's two argument stages and
    the ffmpeg arg generation.

    Attributes:
        preset:       FFmpeg preset (e.g. ``'slow'``, ``'veryslow'``).
        profile:      Profile name (e.g. ``'h265-aq'``, ``'h265-crisp'``).
        codec:        Resolved codec configuration.
        profile_args: Resolved profile extra ffmpeg arguments (output stage).
    """

    model_config = ConfigDict(frozen=True)

    preset:       str
    profile:      str
    codec:        CodecConfig
    profile_args: tuple[str, ...]

    @property
    def fingerprint(self) -> Fingerprint:
        """The strategy's resolved-args identity: hash of :meth:`identity_dump_json`.

        The codec's proposal domain and config metadata are left out by their
        marks on ``CodecConfig``; the preset, the profile args and what reaches
        the encoder take part. Opaque — the dump itself is never persisted,
        and the token is never re-validated into a ``Strategy`` (it omits
        fields a ``Strategy`` requires, by construction). Consumers persist it
        and compare with ``==`` — no model-shape knowledge at any comparison
        site. Joining the name family: display/safe/fingerprint.

        Returns:
            The strategy's identity fingerprint (token-only, no belt).
        """
        return fingerprinter.of_text(self.identity_dump_json())

    @field_validator("preset", "profile", mode="before")
    @classmethod
    def _sanitize_dots(cls, v: str) -> str:
        """Replace ASCII dots with ``TIME_SEPARATOR_MS`` so the strategy name is dot-free."""
        return v.replace(".", TIME_SEPARATOR_MS)

    def display_name(self) -> str:
        """Display name — the composed identity, verbatim (``'h265-aq+slow'``).

        The single generator; the safe form is :meth:`safe_name`.
        """
        return f"{self.profile}+{self.preset}"

    def safe_name(self) -> str:
        """Filesystem-safe name: the display name with unsafe characters replaced.

        A profile name is already safe (validated at config load); a preset
        name comes from the encoder and is sanitized here. Uniform pair with
        :meth:`display_name` (methods, like every named element): consumers
        touching the filesystem always take the safe name, no per-type
        thinking.
        """
        return sanitize_filesystem_text(self.display_name())

    def to_output_args(self, quality: Decimal, vf_filter: str | None = None) -> list[str]:
        """Expand the codec's ``encoder_args`` template into the output-stage args.

        Substitution rules applied to every element of ``codec.encoder_args``:

        - ``'{quality}'``     → replaced with ``str(quality)``.  The ``Decimal``
          value is already quantized to the codec's granularity, so ``str()``
          produces the correct representation (e.g. ``'18.5'``, ``'19'``).
          May appear multiple times (e.g. ``-cq:v {quality} -qmin {quality}``).
        - ``'{preset}'``      → replaced with ``self.preset``.
        - ``'{profile_args}'``→ expanded to ``self.profile_args`` in-place.
        - ``'{vf}'``          → replaced with the vf filter chain string
          (e.g. ``'crop=iw-2:ih-44:0:22'``).  When ``{vf}`` is the entire
          element and *vf_filter* is empty/``None``, the element is silently
          dropped.  When ``{vf}`` is embedded inside a larger filter chain
          (any position — ``'{vf},format=p010le,hwupload_cuda'``,
          ``'scale_cuda=format=p010le:{vf}'``), the substituted element is
          re-joined with empty segments dropped, so an absent filter never
          leaves a leading/trailing/doubled comma; a trailing option ``:``
          may remain, which ffmpeg tolerates.

        Args:
            quality:   Quality parameter value as a ``Decimal`` already quantized
                       to the codec's granularity (CRF for x264/x265, CQ for nvenc, …).
            vf_filter: Optional ffmpeg video filter expression (e.g. ``'crop=1920:800:0:140'``).

        Returns:
            The expanded output-stage argument list (the runner owns ``-i``,
            ``-y`` and the ``.tmp`` muxer stage).

        Raises:
            ValueError: If ``codec.encoder_args`` still contains a legacy
                        ``'{input}'`` sentinel.
        """

        def _expand(args: Sequence[str]) -> list[str]:
            quality_str = str(quality)
            result: list[str] = []
            for arg in args:
                if arg == "{profile_args}":
                    result.extend(self.profile_args)
                elif arg == "{vf}":
                    if vf_filter:
                        result.append(vf_filter)
                    else:
                        # Standalone {vf} with no filter — also drop the preceding -vf flag
                        if result and result[-1] == "-vf":
                            result.pop()
                else:
                    expanded = arg.replace("{quality}", quality_str).replace("{preset}", self.preset)
                    # {vf} embedded inside a larger filter chain string — the
                    # substituted chain runs through the join so an absent
                    # filter leaves no empty segment behind (head, middle, or
                    # tail of the template element).
                    if "{vf}" in expanded:
                        expanded = join_filter_chain(
                            expanded.replace("{vf}", vf_filter or "").split(","),
                        )
                    result.append(expanded)
            return result

        result = _expand(self.codec.encoder_args)
        # repeat templating for profile args (they may carry sentinels too)
        result = _expand(result)

        if "{input}" in result:
            raise ValueError(
                f"Codec '{self.codec.name}' encoder_args contains a legacy "
                f"'{{input}}' sentinel — the runner owns '-i <path>'; move any "
                f"pre-input tokens to the codec's pre_input_args."
            )
        return result


# ---------------------------------------------------------------------------
# Scene boundary
# ---------------------------------------------------------------------------

class SceneBoundary(Model):
    """A single scene boundary detected by the scene detector.

    Attributes:
        frame:             Frame number of the boundary.
        timestamp_seconds: Timestamp in seconds of the boundary.
    """

    frame:             int
    timestamp_seconds: float


# ---------------------------------------------------------------------------
# Quality / codec configuration
# ---------------------------------------------------------------------------

class QualityTarget(Model):
    """Quality target specification for encoding.

    The identity is the metric-statistic pair itself — validated against the
    closed sets at construction (a mistyped metric or statistic fails here,
    never at first use). The tolerant string boundary is :meth:`parse`.

    Attributes:
        identity: The targeted metric-statistic pair.
        value:    Target value for the metric.
        soft:     Marks a soft target — its bar may be missed by a fundable
                  amount (spec 2026-12-08 soft-target-funding); hard targets
                  gate unconditionally.
    """

    identity: MetricStatKey
    value:    float
    soft:     bool = False

    @classmethod
    def parse(cls, target_str: str) -> Self:
        """Parse quality target from string format.

        Args:
            target_str: Target string like ``'vmaf-min:95'``, ``'ssim-med:98'``,
                        or ``'vmaf-p25:90'``; a ``~`` prefix on the value
                        (``'vmaf-min:~95'``) marks the target soft.

        Returns:
            QualityTarget instance.

        Raises:
            ValueError: If target string format is invalid.
        """
        try:
            metric_stat, value_str = target_str.split(":")
            identity = MetricStatKey.parse(metric_stat)
            soft   = value_str.startswith("~")
            value  = float(value_str[1:] if soft else value_str)
            return cls(identity=identity, value=value, soft=soft)
        except (ValueError, AttributeError) as e:
            raise ValueError(
                f"Invalid quality target format: '{target_str}'. "
                f"Expected format: 'metric-stat:value' or 'metric-stat:~value' "
                f"(e.g., 'vmaf-min:95')"
            ) from e

    def display_name(self) -> str:
        """Display name — the target as typed (``'vmaf-min:95'``, ``'vmaf-p10:~96.5'``).

        The single spelling of a target: logged verbatim, persisted in
        sidecars, and read back by :meth:`parse`. A soft target carries the
        ``~`` marker on its value.
        """
        return f"{self.identity.display_name()}:{'~' if self.soft else ''}{self.value}"

    @staticmethod
    def in_name_order(targets: Iterable[QualityTarget]) -> list[QualityTarget]:
        """The targets sorted by display name — the order-independent list form.

        Sidecars persist a target set in this order and acceptance compares
        a recorded set against the current one through it, so two runs with
        the same targets in different config order never read as a change.

        Args:
            targets: Quality targets (e.g. from an :class:`EncodingPlan`).

        Returns:
            The targets sorted by :meth:`display_name`.
        """
        return sorted(targets, key=lambda target: target.display_name())


def _parse_quality_target(raw: object) -> object:
    """BeforeValidator for :data:`QualityTargetYaml`."""
    return QualityTarget.parse(raw) if isinstance(raw, str) else raw


def _dump_quality_target(target: QualityTarget) -> str:
    """PlainSerializer for :data:`QualityTargetYaml`."""
    return target.display_name()


QualityTargetYaml = Annotated[
    QualityTarget,
    BeforeValidator(_parse_quality_target),
    PlainSerializer(_dump_quality_target),
]
"""A quality target as a pydantic field: the typed target in memory, its
display name on disk."""


FundingScale = Annotated[float, Field(gt=0.0)]
"""A soft-target budget multiplier — positive, unbounded above."""

FundingMaximum = Annotated[float, Field(gt=0.0, le=1.0)]
"""The absolute cap on the normalized funding budget — a normalized value."""


class FundingPolicy(Model):
    """The soft-target funding knobs, config-sourced end to end.

    The only home of the scale and the maximum: the scorer takes them from
    here, never from code constants, and the config carries no defaults
    beyond its YAML file.

    Attributes:
        scale:   Budget multiplier applied to the averaged passing surpluses.
        maximum: Absolute cap on the scaled budget, applied AFTER the scale.
    """

    model_config = ConfigDict(frozen=True)

    scale:   FundingScale
    maximum: FundingMaximum


class EncodingPlan(Model):
    """The run's resolved encoding inputs — derived once, consumed everywhere.

    Produced by :meth:`pyqenc.app_config.AppConfig.build_encoding_plan` at the
    run boundary (the CLI) from the raw config plus any CLI overrides, then
    threaded through ``JobPhaseResult`` like every other volatile per-run
    parameter. Phases consume this object; nobody re-resolves
    ``encoding.strategies`` downstream, and the config is never written
    after load.

    Attributes:
        strategies: Resolved strategies (identity + effective codec each).
        targets:    Resolved quality targets.
        optimize:   Whether the run size-selects strategies via the
                    optimization phase (``--no-optimize`` encodes every
                    strategy full-length instead).
        measure:    Whether reporting measurements are kept (``--no-measure``
                    opts out: merged-output measurement always; attempt
                    measurement when the fixed run also opted out of
                    optimization).
        funding:    The soft-target funding policy (scale + maximum),
                    resolved from ``encoding.funding_scale`` /
                    ``encoding.funding_max``.
        scale:      The requested output scale (``--scale`` +
                    ``--scale-mode``); ``None`` = no scaling. The pre-probe
                    form — the probe resolves it against the source
                    dimensions and crop into a ``ResolvedScale``.
    """

    model_config = ConfigDict(frozen=True)

    strategies: list[Strategy]
    targets:    list[QualityTarget]
    optimize:   bool
    measure:    bool
    funding:    FundingPolicy
    scale:      ScaleSpec | None = None

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        """Construction-time plan invariants (typed — no dict plumbing).

        - No strategies, no plan: the plan IS the video encoding work; an
          empty strategy set is a configuration error, failed loudly at
          run boundary instead of minutes into the pipeline.
        - A searched (ranged) run must carry quality targets — without a
          judging reference the search degenerates into a single
          default-quality encode. Fixed runs legitimately omit targets: the
          fixed knob is the reference and config targets drive nothing
          there.
        """
        if not self.strategies:
            raise ValueError(
                "Encoding plan has no strategies — there is nothing to encode. "
                "Check encoding.strategies / --strategies."
            )
        if not self.fixed_quality and not self.targets:
            raise ValueError(
                "Searched run has no quality targets — the search has no bar "
                "to meet. Provide targets via --targets (a target profile "
                "name or raw metric-stat:value pairs; defined profiles live "
                "in config encoding.target_profiles) "
                "(fixed runs via -q / collapsed profiles may omit targets)."
            )
        return self

    @property
    def fixed_quality(self) -> bool:
        """Whether the run pins the quality knob: every strategy's effective
        range is a single point (``quality_better == quality_worse``).

        Derived from ``strategies``, never an input — a collapsed config
        profile and the ``-q`` override produce the same value here.
        """
        return bool(self.strategies) and all(
            s.codec.quality_better == s.codec.quality_worse
            for s in self.strategies
        )

    @property
    def measures_attempts(self) -> bool:
        """Whether encoding attempts get quality measurements.

        The search always steers by measurements; a fixed run measures its
        attempts only for the judged reporting an anchor makes meaningful
        (optimize and measurement both on). The elimination itself never
        consumes them — it feeds on the optimization phase's own measured
        test population — so ``--no-optimize`` (no anchor) and the
        measurement opt-out (no reporting) each skips them alone.
        """
        return (
            (not self.fixed_quality)
            or (self.optimize and self.measure)
        )

    def targeted(self, metrics: MeasuredMetrics) -> TargetedMetrics:
        """The mode-aware full→targeted narrowing front.

        A searched plan narrows to the configured targets' identities
        (guaranteed present by the construction invariants); a fixed plan
        narrows to the fixed comparison pairs. Delegates to
        ``metrics.narrowed_to`` — the mode picks the pair set, the primitive
        filters.

        Args:
            metrics: The full measured set of one measurement.

        Returns:
            The targeted subset for this plan's mode.
        """
        if self.fixed_quality:
            return metrics.narrowed_to(FIXED_COMPARISON_PAIRS)
        return metrics.narrowed_to(t.identity for t in self.targets)


def _coerce_decimal_pair(v: tuple | list) -> tuple[Decimal, Decimal]:
    """Coerce a two-element quality range to ``(Decimal, Decimal)``.

    The shared ``quality_range`` before-validator body: each element passes
    through ``str`` first so floats and YAML strings both land on the exact
    same ``Decimal`` value.  Config order is preserved — the caller's
    convention (first = better end) decides meaning, not the helper.

    Args:
        v: The two-element range (ints, floats, or strings).

    Returns:
        The pair as ``Decimal`` values.
    """
    return Decimal(str(v[0])), Decimal(str(v[1]))


def quality_alignment_error(
    value:      Decimal,
    granularity: Decimal,
    owner:      str,
    rule:       str = (
        "Range endpoints are attempted verbatim by the quality search, so they "
        "must sit on the granularity grid."
    ),
) -> str | None:
    """Return the misalignment error line for *value*, or ``None`` when aligned.

    A quality the search takes as it is given — an effective-range endpoint at
    every layer that supplied it (codec, profile, CLI override), or the default
    quality it starts from — must be an exact multiple of the codec's quality
    granularity: a misaligned value would reach ``to_output_args``, whose
    contract requires already-quantized values, and feed fractional values to
    integer-step encoders.

    Args:
        value:       The quality value to check.
        granularity: The codec's quality granularity (the required step).
        owner:       Error-message prefix naming the violating layer
                     (e.g. ``"Codec 'av1'"``).
        rule:        The closing sentence saying why *value* must sit on the
                     grid.

    Returns:
        The full error line, or ``None`` when *value* sits on the grid.
    """
    if value % granularity == 0:
        return None
    below = (value / granularity).to_integral_value(ROUND_FLOOR) * granularity
    above = (value / granularity).to_integral_value(ROUND_CEILING) * granularity
    return (
        f"{owner}: quality value {value} is not an exact multiple of the "
        f"granularity {granularity}; nearest aligned values are {below} and {above}. "
        f"{rule}"
    )


class CodecConfig(Model):
    """Configuration for a video codec — a frozen value.

    Frozen, and its three argument lists are tuples, so that a
    :class:`Strategy` holding it is hashable and can key a table.

    Two groups of fields are marked :class:`~pyqenc.base_model.FingerprintExcluded`:
    a strategy's fingerprint (``Strategy.fingerprint``) ignores them.
    ``default_quality``, ``quality_range``, ``quality_granularity`` and
    ``quality_max_step`` only steer which quality values the search proposes —
    an attempt at a given quality is the same product whichever proposals led
    to it, so a narrowed range (a profile's, or the ``-q`` override) must not
    invalidate attempts. A changed quality is caught where it matters: a
    fixed run records the quality it used, and the mode tag tells a fixed run
    from a searched one. ``name``, ``default_preset``, ``presets`` and
    ``quality_label`` never reach the encoder command. Everything else —
    ``resolution_granularity``, ``pre_input_args``, ``encoder_args`` — is the
    product.

    Attributes:
        name:            Codec identifier (e.g., ``'h264-8bit'``, ``'h265-10bit'``).
        default_quality: The quality the search starts from: an exact multiple of
                         ``quality_granularity`` inside ``quality_range``.
        default_preset:  Default preset used when a strategy pattern omits the preset part
                         (e.g. ``'h265*'`` expands using each codec's ``default_preset``).
                         Must be one of the values in ``presets``.
        quality_range:   Valid quality range as ``(first, last)`` tuple stored in config order.
                         ``quality_range[0]`` is always the *better* end (lower CRF = better quality,
                         higher bitrate = better quality).  For CRF/CQ/QP codecs use ``[0, 51]``
                         (0 = lossless, 51 = worst).  For VBR bitrate codecs use ``[99, 0]``
                         (99 Mbit/s = best, 0 = worst).  Order is preserved as-is from config.
        quality_label:       Human-readable label for the quality parameter used in logs
                             and plots (e.g. ``'CRF'``, ``'CQ'``).
        quality_granularity: Step size for the quality search algorithm, positive.  CRF/CQ codecs
                             typically use ``0.5``; QP-based codecs prefer ``1.0`` (integer
                             steps).  The search result is rounded to the nearest multiple
                             of this value.
        resolution_granularity: The pixel granularity the codec requires of output
                             dimensions (4:2:0 formats need even — ``2``; older
                             codecs may need 4 or more). Scaled output dimensions
                             quantize onto this grid; a run with mixed codecs uses
                             the minimum across its strategies.
        pre_input_args:      Input-stage tokens emitted before the input's
                             window flags and ``-i`` (e.g. ``-hwaccel`` /
                             ``-init_hw_device`` vulkan setup). The single
                             source of truth for the default is here in the
                             bundled config.
        encoder_args:        The output-stage ffmpeg argument template (the
                         ``"-i", "{input}"`` pair is gone — the runner owns
                         ``-i <path>``).  Sentinels:

                         - ``'{quality}'`` — replaced with the quality value; may appear
                           multiple times (e.g. ``-cq:v {quality} -qmin {quality}``).
                         - ``'{preset}'`` — replaced with the strategy preset name.
                         - ``'{profile_args}'`` — expanded to the profile's extra args.
                         - ``'{vf}'`` — replaced with the vf filter chain when
                           active (e.g. crop, scale), or silently dropped when
                           standalone and no filter is set.  Can be embedded
                           inside a larger filter chain in any position:
                           ``'{vf},format=p010le,hwupload_cuda'`` or
                           ``'scale_cuda=format=p010le:{vf}'`` — an absent
                           filter leaves no empty chain segment behind (a
                           trailing option ``:`` may remain; ffmpeg tolerates
                           it).
        presets:         Names of the presets supported by this encoder.
    """

    model_config = ConfigDict(frozen=True)

    name:                   Annotated[str, FingerprintExcluded]
    quality_label:          Annotated[str, FingerprintExcluded]
    quality_granularity:    Annotated[Decimal, FingerprintExcluded]
    quality_range:          Annotated[tuple[Decimal, Decimal], FingerprintExcluded]
    default_quality:        Annotated[Decimal, FingerprintExcluded]
    default_preset:         Annotated[str, FingerprintExcluded]
    resolution_granularity: int                                   = 2
    quality_max_step:       Annotated[Decimal | None, FingerprintExcluded] = None
    presets:                Annotated[tuple[str, ...], FingerprintExcluded] = ()
    pre_input_args:         tuple[str, ...]                         = ()
    encoder_args:           tuple[str, ...]                         = ()

    @classmethod
    def from_config(cls, key: str, entry: dict) -> Self:
        """Build a codec from its entry under ``codecs``.

        The config stores codecs as ``{key: {fields}}``. The key is what a
        profile's ``codec`` refers to; it is also the codec's name, unless the
        entry carries a ``name`` of its own, which then wins.

        Args:
            key:   The entry's key under ``codecs``.
            entry: The entry's fields.

        Returns:
            The codec.
        """
        fields = {**entry, "name": entry.get("name", key)}
        return cls(**fields)

    @model_validator(mode="after")
    def _validate_default_preset(self) -> Self:
        """Ensure ``default_preset`` is one of ``presets``.

        Raises:
            ValueError: If ``default_preset`` is not one of ``presets``.
        """
        if self.default_preset not in self.presets:
            raise ValueError(
                f"Codec '{self.name}': default_preset '{self.default_preset}' "
                f"is not in the presets list {', '.join(self.presets)}."
            )
        return self

    @model_validator(mode="after")
    def _validate_range_endpoint_alignment(self) -> Self:
        """Require both ``quality_range`` endpoints on the granularity grid.

        Raises:
            ValueError: If either endpoint is not an exact multiple of
                ``quality_granularity``.
        """
        for endpoint in self.quality_range:
            error = quality_alignment_error(
                endpoint, self.quality_granularity, f"Codec '{self.name}' quality_range",
            )
            if error is not None:
                raise ValueError(error)
        return self

    @field_validator("quality_granularity")
    @classmethod
    def _validate_quality_granularity(cls, value: Decimal, info: ValidationInfo) -> Decimal:
        """Require a positive ``quality_granularity`` — the grid is undefined otherwise.

        A field validator, so it runs before every model validator that
        divides by the granularity.

        Raises:
            ValueError: If ``quality_granularity`` is zero or negative.
        """
        if value <= 0:
            codec = info.data.get("name")
            owner = f"Codec '{codec}': " if codec else ""
            raise ValueError(f"{owner}quality_granularity must be positive, got {value}")
        return value

    @model_validator(mode="after")
    def _validate_default_quality(self) -> Self:
        """Require ``default_quality`` on the granularity grid and inside ``quality_range``.

        The quality search starts from ``default_quality`` and records it like
        every proposal it makes, so a start off the grid or outside the range
        cannot be searched; it is rejected here, where the field can be named.

        Raises:
            ValueError: If ``default_quality`` is not an exact multiple of
                ``quality_granularity``, or lies outside ``quality_range``.
        """
        owner = f"Codec '{self.name}' default_quality"
        error = quality_alignment_error(
            self.default_quality,
            self.quality_granularity,
            owner,
            rule=(
                "The quality search starts from the default quality and records it "
                "like every proposal, so it must sit on the granularity grid."
            ),
        )
        if error is not None:
            raise ValueError(error)
        if not min(self.quality_range) <= self.default_quality <= max(self.quality_range):
            raise ValueError(
                f"{owner} {self.default_quality} lies outside the quality range "
                f"[{self.quality_range[0]}, {self.quality_range[1]}]."
            )
        return self

    @property
    def quality_better(self) -> Decimal:
        """The quality value representing the *better* end of the range (``quality_range[0]``)."""
        return self.quality_range[0]

    @property
    def quality_worse(self) -> Decimal:
        """The quality value representing the *worse* end of the range (``quality_range[1]``)."""
        return self.quality_range[1]

    @field_validator("quality_range", mode="before")
    @classmethod
    def _normalise_quality_range(
        cls, v: tuple[Decimal | float | str, Decimal | float | str] | list,
    ) -> tuple[Decimal, Decimal]:
        """Convert ``quality_range`` elements to ``Decimal``, preserving config order.

        ``quality_range[0]`` is always the *better* end as specified in config.
        """
        return _coerce_decimal_pair(v)

    @property
    def quality_log_padding(self) -> int:
        """Computed column width for quality parameter log formatting.

        Derives the correct padding width from the codec's own range and granularity
        so log columns align correctly for any codec (e.g. CRF 0–51 with gran 0.5 → 4 chars;
        VBR 0–100 with gran 0.1 → 5 chars; QP 0–63 with gran 1 → 2 chars).
        """
        max_val = max(abs(self.quality_better), abs(self.quality_worse))
        return len(str(Decimal(str(max_val)).quantize(self.quality_granularity)))

    @field_validator("default_quality", "quality_granularity", "quality_max_step", mode="before")
    @classmethod
    def _to_decimal(cls, v: Decimal | float | str | None) -> Decimal | None:
        """Coerce numeric config values to ``Decimal`` for exact arithmetic."""
        if v is None:
            return None
        return Decimal(str(v))




class AttemptMetadata(Model):
    """Metadata about a completed encoded chunk attempt artifact on disk.

    Facts of the attempt as known at its exact cache address: the path is
    the statically composed attempt name (``<chunk>.q<q>.mkv`` — Req 9; no
    resolution component ever — Req 9b).

    Attributes:
        path:            Path to the encoded attempt file.
        chunk_id:        Chunk identifier (the composed name's identity part).
        strategy:        Encoding strategy display name.
        quality:         Quality value used for this attempt.
        file_size_bytes: File size in bytes.
    """

    path:            Path
    chunk_id:        str
    strategy:        str
    quality:         Decimal
    file_size_bytes: int


# ---------------------------------------------------------------------------
# Resolution — the derivable dimension value
# ---------------------------------------------------------------------------

class Resolution(Model):
    """Pixel dimensions as a mathematical value: ``width x height``.

    The output resolution of any encoded product is fully DERIVABLE — the
    encode's only dimension-changing filter is the crop
    (``crop=iw-{l+r}:ih-{t+b}``), so ``output = source - crop`` BY
    CONSTRUCTION (found live 2026-10-09: 1920x1080 − ↑22↓22 = 1920x1036,
    exactly what the legacy post-encode ffprobe returned). Nothing probes
    or persists per-attempt resolutions anymore; the source fact lives in
    Extraction's ``VideoStreamInfo.resolution``, the crop in Probe's facet,
    and this operator is the single derivation.

    Human-facing only: derived for display (probe info line,
    ``probe.yaml``) — never an invalidation key, never a completeness
    input.

    Attributes:
        width:  Pixel width.
        height: Pixel height.
    """

    model_config = ConfigDict(frozen=True)

    width:  int
    height: int

    @classmethod
    def parse(cls, value: str) -> Self:
        """Parse a ``'WxH'`` string (the stream-info convention).

        Args:
            value: The resolution string (e.g. ``'1920x1080'``).

        Returns:
            The parsed dimensions.

        Raises:
            ValueError: If the string is not ``WxH`` with positive ints.
        """
        width_s, _, height_s = value.partition("x")
        try:
            width, height = int(width_s), int(height_s)
        except ValueError as exc:
            raise ValueError(f"Not a resolution string: {value!r}") from exc
        if width <= 0 or height <= 0:
            raise ValueError(f"Not a resolution string: {value!r}")
        return cls(width=width, height=height)

    def __sub__(self, crop: CropParams) -> Resolution:
        """Apply crop margins: ``source - crop = output dimensions``.

        The mathematical form of the crop filter's dimension arithmetic —
        margins subtract from the corresponding axis.

        Args:
            crop: The crop margins to subtract.

        Returns:
            The cropped dimensions.
        """
        return Resolution(
            width  = self.width - crop.left - crop.right,
            height = self.height - crop.top - crop.bottom,
        )

    def __str__(self) -> str:
        return f"{self.width}x{self.height}"


# ---------------------------------------------------------------------------
# Crop parameters
# ---------------------------------------------------------------------------

class CropParams(Model):
    """Black border crop parameters — a frozen value.

    Frozen because a chunk's identity includes its crop: a chunk and an
    attempt are hashable only if every model they hold is.

    Attributes:
        top:    Pixels to crop from top.
        bottom: Pixels to crop from bottom.
        left:   Pixels to crop from left.
        right:  Pixels to crop from right.
    """

    model_config = ConfigDict(frozen=True)

    top:    int = 0
    bottom: int = 0
    left:   int = 0
    right:  int = 0

    def is_empty(self) -> bool:
        """Return ``True`` if no cropping is needed."""
        return not (self.top or self.bottom or self.left or self.right)

    def to_ffmpeg_filter(self) -> str:
        """Convert to an ffmpeg crop filter segment.

        Returns:
            The crop filter like ``'crop=iw-2:ih-44:0:22'``, or an empty
            string when the crop is empty — a filter segment exists in a
            chain iff it changes pixels.
        """
        if self.is_empty():
            return ""
        return (
            f"crop=iw-{self.left + self.right}:ih-{self.top + self.bottom}"
            f":{self.left}:{self.top}"
        )

    def __str__(self) -> str:
        """String representation for storage and display."""
        return f"{self.top},{self.bottom},{self.left},{self.right}"

    def display(self) -> str:
        """String representation for display."""
        return f"{UP_ARROW}{self.top} {DOWN_ARROW}{self.bottom} {LEFT_ARROW}{self.left} {RIGHT_ARROW}{self.right}"

    @classmethod
    def parse(cls, crop_str: str) -> Self:
        """Parse from comma-separated string format.

        Accepts 2 or 4 comma-separated values:

        - 2 values: ``top,bottom`` (left and right default to 0)
        - 4 values: ``top,bottom,left,right``

        Args:
            crop_str: Crop string like ``"140,140"`` or ``"140,140,0,0"``.

        Returns:
            CropParams instance.

        Raises:
            ValueError: If format is invalid.

        Examples:
            >>> CropParams.parse("140,140")
            CropParams(top=140, bottom=140, left=0, right=0)
            >>> CropParams.parse("140,140,0,0")
            CropParams(top=140, bottom=140, left=0, right=0)
        """
        parts = crop_str.split(",")
        if len(parts) == 2:
            return cls(top=int(parts[0]), bottom=int(parts[1]), left=0, right=0)
        elif len(parts) == 4:
            return cls(
                top=int(parts[0]),
                bottom=int(parts[1]),
                left=int(parts[2]),
                right=int(parts[3]),
            )
        else:
            raise ValueError(
                f"Invalid crop format: '{crop_str}'. Expected 2 or 4 comma-separated values "
                f"(e.g., '140,140' or '140,140,0,0')"
            )


def _crop_from_yaml(value: object) -> object:
    """Accept the model's storage string wherever a CropParams loads from yaml.

    ``str(CropParams)`` is the declared storage form ("top,bottom,left,right"
    — always canonical four values); a native dict (the model's own default
    dump) passes through to normal validation unchanged.
    """
    if isinstance(value, str):
        return CropParams.parse(value)
    return value


CropYaml = Annotated[CropParams, BeforeValidator(_crop_from_yaml), PlainSerializer(str)]
"""``CropParams`` as it persists: the compact one-line storage string
(``crop: 22,22,0,0``), parsed back via ``CropParams.parse`` — the class
stays explicitly typed; only the yaml boundary changes form."""


# ---------------------------------------------------------------------------
# Output scale
# ---------------------------------------------------------------------------

class ScaleAlgorithm(str, Enum):
    """The swscale scaler applied by the scale filter (``flags=`` option).

    The closed set of ffmpeg's swscale algorithms — config values outside it
    fail validation at load with the valid names listed (ffmpeg itself would
    otherwise reject them late, at the first encode).

    Attributes:
        FAST_BILINEAR: Fast bilinear (lowest quality, fastest).
        BILINEAR:      Bilinear.
        BICUBIC:       Bicubic — ffmpeg's own default.
        EXPERIMENTAL:  Experimental.
        NEIGHBOR:      Nearest neighbor.
        AREA:          Averaging area.
        BICUBLIN:      Luma bicubic, chroma bilinear.
        GAUSS:         Gaussian approximation.
        SINC:          Sinc.
        LANCZOS:       Lanczos (sinc/sinc) — the archival default.
        SPLINE:        Natural bicubic spline.
    """

    FAST_BILINEAR = "fast_bilinear"
    BILINEAR      = "bilinear"
    BICUBIC       = "bicubic"
    EXPERIMENTAL  = "experimental"
    NEIGHBOR      = "neighbor"
    AREA          = "area"
    BICUBLIN      = "bicublin"
    GAUSS         = "gauss"
    SINC          = "sinc"
    LANCZOS       = "lanczos"
    SPLINE        = "spline"


class ScaleMode(str, Enum):
    """How a scale target maps onto the cropped source dimensions.

    Attributes:
        OFF:     No scaling — the resolved state of both "no target given"
                 and any target that resolves to a no-op (pixel-identical
                 products key identically).
        CONTAIN: Fit inside the box (display-aspect-aware), aspect
                 preserved, never upscales.
        COVER:   Reach the box on both axes (one equal), aspect preserved,
                 never upscales.
        EXACT:   The target dimensions verbatim — aspect may change by
                 design (the fix-distorted-aspect tool); the one mode where
                 upscaling is permitted (user-owned override).
    """

    OFF     = "off"
    CONTAIN = "contain"
    COVER   = "cover"
    EXACT   = "exact"


class ScaleSpec(Model):
    """The run's requested output scale — the plan-level, pre-probe form.

    Built exactly once at the run boundary (the CLI target plus the config's
    algorithm) and threaded on :attr:`EncodingPlan.scale`; ``None`` there is
    the absent request. The concrete pixel-shaping value exists only after
    the crop and source dimensions are known — the probe resolves this spec
    into a :class:`ResolvedScale`.

    Attributes:
        mode:      The mapping mode; never ``OFF`` — absence of a request is
                   ``plan.scale is None``, not a spec value.
        width:     Target width in pixels (the box width, or the exact
                   output width under ``exact``).
        height:    Target height in pixels; ``None`` means unbounded (the
                   ``W``-only box form). Required by ``cover`` and ``exact``.
        algorithm: The swscale scaler, sourced from config at the plan
                   boundary.
    """

    model_config = ConfigDict(frozen=True)

    mode:      ScaleMode
    width:     int
    height:    int | None = None
    algorithm: ScaleAlgorithm

    @model_validator(mode="after")
    def _validate_spec(self) -> Self:
        """Construction-time invariants of a scale request.

        Raises:
            ValueError: On a non-positive dimension, a mode that needs the
                height, or ``OFF`` as a spec mode.
        """
        if self.mode == ScaleMode.OFF:
            raise ValueError("ScaleSpec never encodes absence — use plan.scale = None")
        if self.width <= 0 or (self.height is not None and self.height <= 0):
            raise ValueError(f"Scale dimensions must be positive (got {self.width}x{self.height})")
        if self.height is None and self.mode in (ScaleMode.COVER, ScaleMode.EXACT):
            raise ValueError(f"Scale mode {self.mode.value!r} requires an explicit height")
        return self

    @classmethod
    def parse(cls, target: str, *, mode: ScaleMode, algorithm: ScaleAlgorithm) -> Self:
        """Parse a CLI ``--scale`` value (``"W"`` or ``"WxH"``) into a spec.

        Args:
            target:    The raw target string.
            mode:      The mapping mode from ``--scale-mode``.
            algorithm: The configured scaler.

        Returns:
            The :class:`ScaleSpec`.

        Raises:
            ValueError: If the target is not ``W`` or ``WxH`` with positive
                integers.
        """
        width_s, sep, height_s = target.partition("x")
        if not width_s.isdigit() or (sep and not height_s.isdigit()):
            raise ValueError(
                f"Invalid --scale target {target!r}: expected W or WxH with "
                f"positive integers (e.g. 1920 or 1920x1080)"
            )
        width = int(width_s)
        height = int(height_s) if sep else None
        if width <= 0 or (height is not None and height <= 0):
            raise ValueError(
                f"Invalid --scale target {target!r}: dimensions must be positive"
            )
        return cls(mode=mode, width=width, height=height, algorithm=algorithm)


class ResolvedScale(Model):
    """The probe-resolved output scale — the concrete pixel-shaping value.

    ``OFF`` is the resolved state of both "no request" and any request that
    resolves to a no-op (the source already fits / equals the target) —
    pixel-identical products key identically, so no-op targets never
    invalidate. Applied modes carry the codec-granularity-quantized output
    dimensions and the algorithm; ``exact`` additionally snaps the sample
    aspect ratio to 1:1 (the deliberate geometry redefinition — every other
    mode preserves DAR exactly by letting ffmpeg recompute SAR).

    Attributes:
        mode:      The applied mode; ``OFF`` when nothing is applied.
        width:     Resolved output width (``0`` iff ``OFF``).
        height:    Resolved output height (``0`` iff ``OFF``).
        algorithm: The applied scaler (``None`` iff ``OFF`` — nothing is
                   applied).
    """

    model_config = ConfigDict(frozen=True)

    mode:      ScaleMode            = ScaleMode.OFF
    width:     int                  = 0
    height:    int                  = 0
    algorithm: ScaleAlgorithm | None = None

    @model_validator(mode="after")
    def _validate_resolved(self) -> Self:
        """``OFF`` and applied states are internally consistent.

        Raises:
            ValueError: On a mixed state (off with dimensions, or applied
                with non-positive ones / a missing algorithm).
        """
        off = self.mode == ScaleMode.OFF
        if off and (self.width or self.height or self.algorithm is not None):
            raise ValueError("ResolvedScale OFF carries no dimensions or algorithm")
        if not off and (self.width <= 0 or self.height <= 0 or self.algorithm is None):
            raise ValueError(
                f"ResolvedScale {self.mode.value!r} requires positive dimensions "
                f"and an algorithm"
            )
        return self

    def __str__(self) -> str:
        """The storage/display form: ``"off"`` or ``"<mode> <W>x<H> <algorithm>"``."""
        if self.mode == ScaleMode.OFF:
            return ScaleMode.OFF.value
        assert self.algorithm is not None  # the invariant validator guarantees it
        return f"{self.mode.value} {self.width}x{self.height} {self.algorithm.value}"

    @classmethod
    def parse(cls, value: str) -> Self:
        """Parse the storage string back (the inverse of ``str``).

        Args:
            value: ``"off"`` or ``"<mode> <W>x<H> <algorithm>"``.

        Returns:
            The :class:`ResolvedScale`.

        Raises:
            ValueError: If the string is not the storage form.
        """
        if value.strip() == ScaleMode.OFF.value:
            return cls()
        parts = value.split()
        if len(parts) != 3:
            raise ValueError(f"Invalid resolved scale {value!r}: expected 'off' or '<mode> <W>x<H> <algorithm>'")
        try:
            mode = ScaleMode(parts[0])
        except ValueError:
            raise ValueError(f"Invalid resolved scale {value!r}: unknown mode {parts[0]!r}") from None
        dims = parts[1].split("x")
        if len(dims) != 2:
            raise ValueError(f"Invalid resolved scale {value!r}: bad dimensions {parts[1]!r}")
        try:
            algorithm = ScaleAlgorithm(parts[2])
        except ValueError:
            raise ValueError(f"Invalid resolved scale {value!r}: unknown algorithm {parts[2]!r}") from None
        return cls(mode=mode, width=int(dims[0]), height=int(dims[1]), algorithm=algorithm)

    def to_ffmpeg_filter(self) -> str:
        """Convert to the ffmpeg scale filter segments.

        Returns:
            ``""`` when off; else ``scale=W:H:flags=<algorithm>`` with a
            trailing ``setsar=1`` segment under ``exact`` — a segment exists
            in a chain iff it changes pixels.
        """
        if self.mode == ScaleMode.OFF:
            return ""
        assert self.algorithm is not None  # the invariant validator guarantees it
        return join_filter_chain([
            f"scale={self.width}:{self.height}:flags={self.algorithm.value}",
            "setsar=1" if self.mode == ScaleMode.EXACT else "",
        ])


def _scale_from_yaml(value: object) -> object:
    """Accept the model's storage string wherever a ResolvedScale loads from yaml."""
    if isinstance(value, str):
        return ResolvedScale.parse(value)
    return value


ScaleYaml = Annotated[ResolvedScale, BeforeValidator(_scale_from_yaml), PlainSerializer(str)]
"""``ResolvedScale`` as it persists: the compact one-line storage string
(``scale: contain 1920x800 lanczos``), parsed back via
``ResolvedScale.parse`` — the class stays explicitly typed; only the yaml
boundary changes form."""


def _floor_to_granularity(value: int, granularity: int) -> int:
    """Round down to a granularity multiple, never below one multiple."""
    return max((value // granularity) * granularity, granularity)


def _ceil_to_granularity(value: int, granularity: int) -> int:
    """Round up to a granularity multiple, never below one multiple."""
    return max(-(-value // granularity) * granularity, granularity)


def _round_to_granularity(value: int, granularity: int) -> int:
    """Round to the nearest granularity multiple, ties up, never below one."""
    return max((value + granularity // 2) // granularity * granularity, granularity)


def resolve_scale(
    source:       Resolution,
    sar:          Fraction | None,
    crop:         CropParams,
    spec:         ScaleSpec | None,
    granularity:  int,
) -> ResolvedScale:
    """Resolve a scale request against the cropped source dimensions.

    The display aspect ratio drives the fit: the output's displayed rect
    keeps DAR exactly whatever the quantized storage dimensions (ffmpeg's
    scale filter recomputes SAR), so contain/cover fit the *displayed*
    picture, not the storage frame ratio (ffmpeg's
    ``force_original_aspect_ratio`` fits storage — verified 2026-11-02 — and
    is not usable here). Never-upscale: contain/cover targets the source
    already satisfies resolve to ``OFF``.

    Args:
        source:      The source storage dimensions.
        sar:         The source sample aspect ratio; ``None`` treats the
                     source as square-pixel.
        crop:        The committed crop (applied before the scale).
        spec:        The plan's scale request; ``None`` resolves to ``OFF``.
        granularity: The codec resolution granularity (the run's strategies'
                     minimum); dimensions quantize onto its grid.

    Returns:
        The :class:`ResolvedScale` (``OFF`` for no-op requests).

    Raises:
        ValueError: If the request admits no on-grid result — a target
            dimension below the granularity, a contain box whose derived
            height falls below it, or a cover target the source cannot
            reach without upscaling (quantization included).
    """
    cropped = source - crop
    if spec is None:
        return ResolvedScale()
    if spec.width < granularity or (spec.height is not None and spec.height < granularity):
        raise ValueError(
            f"Scale target {spec.width}x{spec.height or '?'} is below the codec "
            f"resolution granularity {granularity} — dimensions must admit at "
            f"least one granularity unit"
        )

    aspect = Fraction(cropped.width) * (sar if sar is not None else Fraction(1)) / cropped.height

    if spec.mode == ScaleMode.CONTAIN:
        # Displayed rect of storage height h is (aspect*h, h) — fit it in the box.
        height_cap = spec.width // aspect                 # floor: tallest displayed height under the width cap
        target_h = min(spec.height, height_cap) if spec.height is not None else height_cap
        if aspect * cropped.height <= spec.width and (
            spec.height is None or cropped.height <= spec.height
        ):
            return ResolvedScale()
        if target_h < granularity:
            raise ValueError(
                f"Scale box {spec.width}x{spec.height or '?'} admits no "
                f"{granularity}-granular height for a {cropped.width}x{cropped.height} "
                f"source — the aspect/target combination is too extreme"
            )
    elif spec.mode == ScaleMode.COVER:
        assert spec.height is not None  # ScaleSpec requires it under cover
        # The minimum displayed height that covers the box; cover scales
        # DOWN to it — a source already at or below it cannot cover without
        # upscaling, which never happens here.
        target_h = max(spec.height, -(-spec.width // aspect))
        if cropped.height <= target_h:
            return ResolvedScale()
    else:
        assert spec.height is not None  # ScaleSpec requires it under exact
        if (
            (spec.width, spec.height) == (cropped.width, cropped.height)
            and (sar is None or sar == 1)
        ):
            return ResolvedScale()
        return ResolvedScale(
            mode      = ScaleMode.EXACT,
            width     = _round_to_granularity(spec.width, granularity),
            height    = _round_to_granularity(spec.height, granularity),
            algorithm = spec.algorithm,
        )

    # Contain floors onto the grid (stays inside the box); cover ceils
    # (keeps reaching beyond it); a mode-quantized dimension never leaves its
    # side of the box by construction.
    if spec.mode == ScaleMode.CONTAIN:
        quantized_h = _floor_to_granularity(target_h, granularity)
        quantized_w = _floor_to_granularity(round(aspect * quantized_h), granularity)
    else:
        quantized_h = _ceil_to_granularity(target_h, granularity)
        quantized_w = _ceil_to_granularity(round(aspect * quantized_h), granularity)
    # Never-upscale is a displayed-rect invariant: the displayed height is
    # the storage height (SAR absorbs width rounding), so the height alone
    # decides — a granularity jump past the source height is an upscale.
    if quantized_h > cropped.height:
        raise ValueError(
            f"Scale target {spec.width}x{spec.height or '?'} cannot be reached "
            f"from a {cropped.width}x{cropped.height} source at granularity "
            f"{granularity} without upscaling the picture — cover never "
            f"upscales; use exact for a deliberate upscale"
        )
    return ResolvedScale(
        mode      = spec.mode,
        width     = quantized_w,
        height    = quantized_h,
        algorithm = spec.algorithm,
    )


def comparison_scale(
    resolved: ResolvedScale,
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """The measurement alignment policy — per-side explicit scale dims.

    The reference is scaled down to the output dimensions; the distorted
    side is untouched (attempts are produced at the output dimensions by
    construction — the probe key guarantees it). Explicit dimensions, never
    ``scale=W:-1``: granularity-quantized heights can diverge from the
    auto-height by a pixel and framesync hard-fails on dimension mismatch.
    The single home of the policy — the flip to
    upscale-distorted-to-source rewrites only this function (and must then
    invalidate measurements: numbers are not comparable across scales).

    Args:
        resolved: The probe-resolved scale.

    Returns:
        ``(reference_dims, distorted_dims)`` — each ``None`` when that side
        needs no scaling.
    """
    if resolved.mode == ScaleMode.OFF:
        return None, None
    return (resolved.width, resolved.height), None


# ---------------------------------------------------------------------------
# Filter-chain composition
# ---------------------------------------------------------------------------

def join_filter_chain(parts: Iterable[str]) -> str:
    """Join filter segments into one ffmpeg chain, dropping absent segments.

    A filter segment exists in a chain iff it changes pixels — empty
    segments (``""``, from unset crop/scale) are omitted. ffmpeg's graph
    parser hard-rejects empty segments in any position (``No such filter:
    ''`` — leading, trailing, and doubled middle commas alike), so the join
    is the single composition rule for every ``-vf``/``filter_complex``
    chain the pipeline builds.

    Args:
        parts: Filter segments in application order; empty segments are
            skipped.

    Returns:
        The comma-joined chain; empty when no segment is present.
    """
    return ",".join(part for part in parts if part)
