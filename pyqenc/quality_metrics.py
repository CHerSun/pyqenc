"""The quality-metrics identity vocabulary — the leaf below the models layer.

Owns the metric vocabulary end to end: the metric and statistic types, the
metric-statistic pair, the measured/targeted set roles, the fixed comparison
pairs, and the per-metric log parsing (each metric's ``MetricInfo`` subclass
parses its own measurement output into plain per-frame floats — pandas and
the shared quantile step stay in the measurer). The module imports nothing
from ``pyqenc.models`` or ``pyqenc.quality`` — the quality target and the
sidecars embed these types, so the dependency direction is one-way
(everything imports this; this imports only the filesystem sanitizer).
"""
# CHerSun 2026

import json
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import (
    Annotated,
    cast,
)

from pydantic import BeforeValidator, PlainSerializer
lazy import pandas as pd

from pyqenc.utils.naming import sanitize_filesystem_text

# ---------------------------------------------------------------------------
# Metric descriptor
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MetricInfo(ABC):
    """Descriptor carrying all metric-specific properties.

    Single source of truth for normalization, display, quality search
    behaviour, and the parsing of the metric's own measurement output.
    Accessed via ``MetricType.PSNR.info`` etc. — one static singleton
    subclass instance per metric, never re-instantiated.

    Attributes:
        name:              Human-readable display name (e.g. ``"PSNR"``).
        higher_is_better:  ``True`` when a higher normalized value is better
                           (VMAF, SSIM, PSNR, VIF after normalization).
        _offset:           Additive offset applied before scaling in the
                           normalization formula: ``normalized = _offset + raw * _scale_factor``.
                           VIF uses ``100.0`` (inverts the scale); all others use ``0.0``.
        _scale_factor:     Multiply the raw value by this after adding ``_offset``.
                           SSIM raw range is 0–1, so ``_scale_factor=100.0``.
                           VIF uses ``-1.0`` to invert. All others use ``1.0``.
        _clip_upper:       After applying the formula, clip values above this threshold.
                           ``None`` means no upper clipping.
                           PSNR: ``100.0`` (caps ∞ dB).
        _clip_lower:       After applying the formula, clip values below this threshold.
                           ``None`` means no lower clipping.
                           VIF: ``0.0`` (prevents negative normalized values).
        lossless_value:    Normalized value that represents lossless quality
                           (``100.0`` for all current metrics after normalization).
        lossless_raw_repr: Human-readable string for the raw lossless value
                           (e.g. ``"∞ dB"`` for PSNR, ``"100.0"`` for SSIM/VMAF/VIF).
        display_unit:      Unit suffix for display (e.g. ``" dB"``, ``"%"``).
        plot_y_min:        Lower bound for the Y-axis in plots (normalized scale).
        plot_y_max:        Upper bound for the Y-axis in plots (normalized scale).
                           Slightly above ``lossless_value`` to leave headroom.
        comparison_range:  Practical value span used *only* as the cross-metric
                           equalizer in ``_score_attempt``'s composite score
                           (deficit / comparison_range, summed over targets)
                           and in the soft-target funding budget, which
                           ``encoding.funding_scale`` multiplies — a hard
                           target's fundable surplus is divided by the smaller
                           of this range and the room between its bar and
                           ``lossless_value``.
                           Only the RATIOS across metrics matter — a uniform
                           rescale of all four divides every score by the same
                           constant and changes no decision. Basis: the
                           p10-p90 span of the metric's per-attempt values
                           over the operating region (max over targeted
                           stats), anchored so ssim = 5.
        acceptance_delta:  Per-metric threshold for early acceptance during the quality search.
                           When all targets pass and the least-proficit target's surplus
                           (smallest surplus across all passing targets) is within this
                           delta, the current quality value is accepted as final without
                           further search — saves an extra encoding pass when the binding
                           constraint is already close enough.  Values are in normalized
                           metric units (post-scale_factor).
        subsample_via_filter: When ``True``, the metric uses a stream-level
                           ``select='not(mod(n,factor))'`` filter on its branch in the
                           combined ffmpeg pass (PSNR, SSIM).  When ``False``,
                           subsampling is handled internally by the filter itself
                           (VMAF via ``n_subsample``) or is not applicable (VIF).
        log_extension:     The metric's measurement-output file extension
                           (``.log`` stats files or the ``.json`` VMAF report).
        std_cutoff_max:    Upper bound on the values entering the std statistic
                           (``None`` = every value); PSNR caps at its clip ceiling.
        skip_first_reading: Exclude the first per-frame value from the
                           statistics step only (the plotted series keeps it).
                           VMAF: the session's first scored frame has no
                           previous frame for the temporal motion feature, so
                           its score is structurally different from every
                           other reading; single-reading series keep it
                           (never an empty series).
    """

    name:                 str
    higher_is_better:     bool
    _offset:              float
    _scale_factor:        float
    _clip_upper:          float | None
    _clip_lower:          float | None
    lossless_value:       float
    lossless_raw_repr:    str
    display_unit:         str
    plot_y_min:           float
    plot_y_max:           float
    comparison_range:     float
    acceptance_delta:     float
    subsample_via_filter: bool
    log_extension:        str
    std_cutoff_max:       float | None
    skip_first_reading:   bool = False

    @abstractmethod
    def parse_log(self, path: Path) -> list[float]:
        """Parse the metric's measurement output into per-frame raw values.

        Args:
            path: The metric's log/report file.

        Returns:
            Per-frame raw values in frame order (plain floats; the
            subsample-factor index mapping and the shared quantile step
            live in the measurer).
        """

    def normalize(self, value: float | pd.Series) -> float | pd.Series:
        """Normalize a raw metric value (or Series) to the display scale.

        Applies ``scale_factor``, then ``clip_lower``, then ``clip_upper``
        in that order.  Handles ``float("inf")`` by treating it as
        ``clip_upper`` (or ``lossless_value`` when no upper clip is set).

        Args:
            value: Raw scalar or ``pd.Series`` from the metric log file.

        Returns:
            Normalized scalar or ``pd.Series`` on the display scale.
        """
        if isinstance(value, pd.Series):
            result = self._offset + value * self._scale_factor
            if self._clip_lower is not None:
                result = result.clip(lower=self._clip_lower)
            if self._clip_upper is not None:
                result = result.clip(upper=self._clip_upper)
            return result
        else:
            # scalar path — handle inf explicitly
            result_f = self._offset + value * self._scale_factor
            if self._clip_lower is not None:
                result_f = max(result_f, self._clip_lower)
            if self._clip_upper is not None:
                result_f = min(result_f, self._clip_upper)
            return result_f

    def passes(self, actual: float, target: float) -> bool:
        """Return ``True`` when *actual* satisfies *target* for this metric.

        For ``higher_is_better`` metrics: ``actual >= target``.
        For inverted metrics (e.g. VIF): ``actual <= target``.

        Args:
            actual: Normalized measured value.
            target: Normalized target threshold.
        """
        return actual >= target if self.higher_is_better else actual <= target

    def deficit(self, actual: float, target: float) -> float:
        """Signed distance from target; negative means the target is not met.

        For ``higher_is_better``: ``actual - target`` (positive = surplus).
        For inverted: ``target - actual`` (positive = surplus, i.e. actual is
        lower than target which is good).

        Args:
            actual: Normalized measured value.
            target: Normalized target threshold.
        """
        return (actual - target) if self.higher_is_better else (target - actual)


# ---------------------------------------------------------------------------
# Per-metric log parsing (each subclass owns its own output format)
# ---------------------------------------------------------------------------

def _parse_psnr_line(line: str) -> float | None:
    """Parse one PSNR log line into its average value, or ``None``."""
    try:
        parts = line.split()
        parsed: dict[str, int | float] = {}
        for part in parts:
            if ":" in part:
                key, value = part.split(":", 1)
                parsed[key] = int(value) if key == "n" else float(value)
        if "n" in parsed and "psnr_avg" in parsed:
            return float(parsed["psnr_avg"])
        return None
    except ValueError, IndexError:
        return None


def _parse_ssim_line(line: str) -> float | None:
    """Parse one SSIM log line into its ``All`` value, or ``None``."""
    try:
        parts = line.split()
        parsed: dict[str, int | float] = {}
        for part in parts:
            if ":" in part:
                key, value = part.split(":", 1)
                parsed[key] = int(value) if key == "n" else float(value)
        if "n" in parsed and "All" in parsed:
            return float(parsed["All"])
        return None
    except ValueError, IndexError:
        return None


def _load_vmaf_frames(path: Path) -> list[dict[str, object]]:
    """Load and validate the ``frames`` array of a VMAF JSON report.

    Raises:
        ValueError: The file is not valid JSON or carries no frames.
        TypeError:  The JSON structure has wrong types.
    """
    try:
        with path.open("r", encoding="utf-8") as fh:
            vmaf_data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in VMAF file {path}: {exc}") from exc

    frames = vmaf_data.get("frames") if isinstance(vmaf_data, dict) else None
    if not isinstance(frames, list):
        raise TypeError(f"VMAF 'frames' is not an array: {path}")
    if not frames:
        raise ValueError(f"VMAF 'frames' array is empty: {path}")
    return cast(list[dict[str, object]], frames)


@dataclass(frozen=True)
class _PsnrMetricInfo(MetricInfo):
    """PSNR: ffmpeg ``psnr`` stats-file lines (``n:1 psnr_avg:42.0 …``)."""

    def parse_log(self, path: Path) -> list[float]:
        """Parse the PSNR stats file into per-frame average PSNR values.

        Leading non-matching lines end the scan (the file is not a PSNR
        log); trailing junk after the first match is skipped.

        Raises:
            ValueError: No PSNR lines were found.
        """
        values: list[float] = []
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                parsed = _parse_psnr_line(line)
                if parsed is not None:
                    values.append(parsed)
                elif not values:
                    break
        if not values:
            raise ValueError(f"Not a PSNR log file: {path}")
        return values


@dataclass(frozen=True)
class _SsimMetricInfo(MetricInfo):
    """SSIM: ffmpeg ``ssim`` stats-file lines (the ``All`` column)."""

    def parse_log(self, path: Path) -> list[float]:
        """Parse the SSIM stats file into per-frame ``All`` values.

        Leading non-matching lines end the scan (the file is not an SSIM
        log); trailing junk after the first match is skipped.

        Raises:
            ValueError: No SSIM lines were found.
        """
        values: list[float] = []
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                parsed = _parse_ssim_line(line)
                if parsed is not None:
                    values.append(parsed)
                elif not values:
                    break
        if not values:
            raise ValueError(f"Not an SSIM log file: {path}")
        return values


@dataclass(frozen=True)
class _VmafMetricInfo(MetricInfo):
    """VMAF: the libvmaf JSON report's per-frame ``vmaf`` scores."""

    def parse_log(self, path: Path) -> list[float]:
        """Parse the VMAF JSON report into per-frame VMAF scores.

        Raises:
            ValueError: No valid frame entries carry a ``vmaf`` score.
            TypeError:  The JSON structure has wrong types.
        """
        values: list[float] = []
        for frame in _load_vmaf_frames(path):
            if not isinstance(frame, dict):
                raise TypeError(f"VMAF frame is not a dictionary: {path}")
            metrics = frame.get("metrics")
            vmaf    = metrics.get("vmaf") if isinstance(metrics, dict) else None
            if vmaf is None:
                raise ValueError(f"NOT a VMAF file: {path}")
            values.append(float(vmaf))
        return values


_VIF_SCALES: tuple[str, ...] = (
    "integer_vif_scale0",
    "integer_vif_scale1",
    "integer_vif_scale2",
    "integer_vif_scale3",
)


@dataclass(frozen=True)
class _VifMetricInfo(MetricInfo):
    """VIF: the four per-scale scores embedded in the VMAF JSON, averaged."""

    def parse_log(self, path: Path) -> list[float]:
        """Parse VIF per-frame scores from the VMAF JSON report.

        libvmaf embeds VIF when run with ``feature=name=vif``: each frame
        carries ``integer_vif_scale0`` … ``integer_vif_scale3`` (range 0–1,
        1.0 = lossless); the combined score is the average of the four.

        Raises:
            ValueError: A frame lacks the VIF scale data.
            TypeError:  The JSON structure has wrong types.
        """
        values: list[float] = []
        for frame in _load_vmaf_frames(path):
            if not isinstance(frame, dict):
                raise TypeError(f"VMAF frame is not a dictionary: {path}")
            metrics = frame.get("metrics", {})
            scales  = [metrics.get(s) for s in _VIF_SCALES] if isinstance(metrics, dict) else [None] * 4
            if any(scale is None for scale in scales):
                raise ValueError(
                    f"VIF scale data missing from frame {frame.get('frameNum')} in {path}. "
                    f"Ensure libvmaf was run with feature=name=vif."
                )
            values.append(sum(cast(list[float], scales)) / len(_VIF_SCALES))
        return values


# ---------------------------------------------------------------------------
# Metric types
# ---------------------------------------------------------------------------

class MetricType(Enum):
    """Supported video quality metrics.

    Each member's ``.value`` is the lowercase token behind every name
    composed from a metric — the display name, the filesystem-safe log file
    names, ffmpeg filter names, and metric-statistic names.  Use ``.info`` to
    access the full ``MetricInfo`` descriptor for normalization, display,
    and quality search.
    """

    VMAF = "vmaf"
    SSIM = "ssim"
    PSNR = "psnr"
    VIF  = "vif"

    @property
    def info(self) -> MetricInfo:
        """Return the ``MetricInfo`` descriptor for this metric type."""
        return _METRIC_INFO[self]

    def display_name(self) -> str:
        """Display name — the metric's token (``'vmaf'``).

        The single generator; the safe form is :meth:`safe_name`.
        """
        return self.value

    def safe_name(self) -> str:
        """Filesystem-safe name — passthrough sanitize (the token is literal).

        Uniform pair with :meth:`display_name` (methods, like every named
        element): consumers touching the filesystem always take the safe
        name, no per-type thinking.
        """
        return sanitize_filesystem_text(self.display_name())


_METRIC_INFO: dict[MetricType, MetricInfo] = {
    MetricType.VMAF: _VmafMetricInfo(
        name              = "VMAF",
        higher_is_better  = True,
        _offset           = 0.0,
        _scale_factor     = 1.0,
        _clip_upper       = None,
        _clip_lower       = None,
        lossless_value    = 100.0,
        lossless_raw_repr = "100.0",
        display_unit      = "",
        plot_y_min        = 0.0,
        plot_y_max        = 103.0,
        comparison_range  = 16.0,  # measured p10-p90 span ratio (5.4 vs ssim 1.7), anchored ssim=5
        acceptance_delta  = 0.15,  # ≈ p50 of the per-0.5-step change (0.147-0.171); ≤ 2×p25 keeps the worst-case accept inside two steps
        subsample_via_filter = False,  # VMAF uses n_subsample internally
        log_extension     = ".json",
        std_cutoff_max    = None,
        skip_first_reading = True,  # the session's first frame has no motion predecessor
    ),
    MetricType.SSIM: _SsimMetricInfo(
        name              = "SSIM",
        higher_is_better  = True,
        _offset           = 0.0,
        _scale_factor     = 100.0,
        _clip_upper       = None,
        _clip_lower       = None,
        lossless_value    = 100.0,
        lossless_raw_repr = "100.0",
        display_unit      = "",
        plot_y_min        = 0.0,
        plot_y_max        = 103.0,
        comparison_range  = 5.0,   # measured p10-p90 span (1.7) — the scale anchor
        acceptance_delta  = 0.07,  # ≈ p50 of the per-0.5-step change (pooled 0.074; ssim's narrow scale rounds to 0.01)
        subsample_via_filter = True,   # uses select='not(mod(n,factor))' on its branch
        log_extension     = ".log",
        std_cutoff_max    = None,
    ),
    MetricType.PSNR: _PsnrMetricInfo(
        name              = "PSNR",
        higher_is_better  = True,
        _offset           = 0.0,
        _scale_factor     = 1.0,
        _clip_upper       = 100.0,
        _clip_lower       = None,
        lossless_value    = 100.0,
        lossless_raw_repr = "inf dB",
        display_unit      = " dB",
        plot_y_min        = 0.0,
        plot_y_max        = 103.0,
        comparison_range  = 20.0,  # measured p10-p90 span ratio (6.9 vs ssim 1.7), anchored ssim=5
        acceptance_delta  = 0.24,  # ≈ p50 of the per-0.5-step change (distribution is tight: p25-p90 = 0.21-0.30)
        subsample_via_filter = True,   # uses select='not(mod(n,factor))' on its branch
        log_extension     = ".log",
        std_cutoff_max    = 100.0,
    ),
    MetricType.VIF: _VifMetricInfo(
        name              = "VIF",
        higher_is_better  = True,
        _offset           = 0.0,
        _scale_factor     = 100.0,
        _clip_upper       = 100.0,
        _clip_lower       = 0.0,
        lossless_value    = 100.0,
        lossless_raw_repr = "100.0",
        display_unit      = "",
        plot_y_min        = 0.0,
        plot_y_max        = 103.0,
        comparison_range  = 21.0,  # measured p10-p90 span ratio (7.0 vs ssim 1.7), anchored ssim=5
        acceptance_delta  = 0.25,  # ≈ p25-p50 of the per-0.5-step change (p50 0.27-0.31) — conservative: fires just under a typical step
        subsample_via_filter = False,  # VIF has no independent branch; embedded in VMAF
        log_extension     = ".json",
        std_cutoff_max    = None,
    ),
}


# ---------------------------------------------------------------------------
# Metric-statistic identity
# ---------------------------------------------------------------------------

class StatisticType(Enum):
    """The closed set of measured statistics.

    Member values are the statistic tokens — the single spelling inside
    metric-statistic names (``vmaf-min``). The chart vocabulary (the plot
    and table labels: ``Min, 5%, 10%, …, 95%, Max, Std``) lives on
    :attr:`display`. Declaration order is the closed set's order (headers
    list a metric's compared statistics in it).
    """

    MIN    = "min"
    P05    = "p05"
    P10    = "p10"
    P25    = "p25"
    MEDIAN = "median"
    P75    = "p75"
    P90    = "p90"
    P95    = "p95"
    MAX    = "max"
    STD    = "std"

    @property
    def display(self) -> str:
        """The chart label: percentiles as percents, min/max/std as words."""
        return _STATISTIC_DISPLAY[self]

    def display_name(self) -> str:
        """Display name — the statistic's token (``'median'``)."""
        return self.value


_STATISTIC_DISPLAY: dict[StatisticType, str] = {
    StatisticType.MIN:    "Min",
    StatisticType.P05:    "5%",
    StatisticType.P10:    "10%",
    StatisticType.P25:    "25%",
    StatisticType.MEDIAN: "50%",
    StatisticType.P75:    "75%",
    StatisticType.P90:    "90%",
    StatisticType.P95:    "95%",
    StatisticType.MAX:    "Max",
    StatisticType.STD:    "Std",
}

_STATISTIC_ALIASES: dict[str, str] = {
    "med": "median",
}


@dataclass(frozen=True)
class MetricStatKey:
    """The identity of one measured value: a metric paired with a statistic.

    The single naming authority for metric-statistic names: ``display_name``
    is THE name (``vmaf-min``) — logged, persisted, and used as a dict key
    in one strict spelling, composed from the two levels' display names.
    ``parse`` is its tolerant inverse for external input (dash or underscore
    separators, the ``med`` alias, case-insensitive). Frozen and hashable —
    usable directly as the key of measured-metrics maps.

    Attributes:
        metric:    The measured metric.
        statistic: The measured statistic.
    """

    metric:    MetricType
    statistic: StatisticType

    def display_name(self) -> str:
        """Return the display name, e.g. ``vmaf-min``."""
        return f"{self.metric.display_name()}-{self.statistic.display_name()}"

    @classmethod
    def parse(cls, text: str) -> MetricStatKey:
        """Parse a metric-statistic key from tolerant input.

        Args:
            text: Key text with a dash or underscore separator and optional
                case variation, e.g. ``vmaf-median`` or ``VMAF_MEDIAN``.

        Returns:
            The typed key.

        Raises:
            ValueError: No separator, unknown metric, or unknown statistic —
                loud, never a silent round-trip.
        """
        normalized = text.strip().lower().replace("-", "_")
        metric_token, sep, statistic_token = normalized.partition("_")
        if not sep or not statistic_token:
            raise ValueError(
                f"Invalid metric-statistic key '{text}': "
                f"expected 'metric-statistic' (e.g. 'vmaf-median')"
            )
        try:
            metric = MetricType(metric_token)
        except ValueError:
            valid = sorted(m.value for m in MetricType)
            raise ValueError(
                f"Invalid metric '{metric_token}' in '{text}'. Must be one of: {valid}"
            ) from None
        try:
            statistic = StatisticType(_STATISTIC_ALIASES.get(statistic_token, statistic_token))
        except ValueError:
            valid = sorted(s.value for s in StatisticType)
            raise ValueError(
                f"Invalid statistic '{statistic_token}' in '{text}'. Must be one of: {valid}"
            ) from None
        return cls(metric=metric, statistic=statistic)


# ---------------------------------------------------------------------------
# The measured/targeted set roles
# ---------------------------------------------------------------------------

_EMPTY: Mapping[MetricStatKey, float] = MappingProxyType({})
"""Immutable shared empty — safe as a constructor default (copied on build)."""


class MetricMap(Mapping[MetricStatKey, float]):
    """A frozen map from metric-statistic pairs to measured values.

    The shared implementation of the two set roles (:class:`MeasuredMetrics`,
    :class:`TargetedMetrics`). The ``Mapping`` mixin derives the read surface
    (``get``/``items``/``keys``/``values``/``__contains__``/``__iter__``/
    ``__len__``) from the three primitives below; there is no mutation
    surface — immutability is structural, not by convention. Equality is
    same-role only: a full set is never equal to a targeted subset even
    content-wise, and a map never equals a plain dict.

    Owned operations (each has live consumers; no operator overloads — set
    algebra stays on the pair sets as plain ``frozenset`` arithmetic):

    - :meth:`narrowed_to` — the single full→targeted narrowing primitive.
    - :meth:`covers` — the presence check (a pick-up's subset test).
    - :meth:`worst_of` — the per-key min aggregation across maps.
    """

    def __init__(self, data: Mapping[MetricStatKey, float] = _EMPTY) -> None:
        self._data: dict[MetricStatKey, float] = dict(data)

    def __getitem__(self, key: MetricStatKey) -> float:
        return self._data[key]

    def __iter__(self) -> Iterator[MetricStatKey]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        return self._data == other._data

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._data!r})"

    def narrowed_to(self, pairs: Iterable[MetricStatKey]) -> TargetedMetrics:
        """The subset restricted to *pairs* — the narrowing primitive.

        Args:
            pairs: The wanted pair set (a pair absent from this map is
                simply omitted from the result).

        Returns:
            The narrowed map as the targeted role.
        """
        wanted = frozenset(pairs)
        return TargetedMetrics({k: v for k, v in self._data.items() if k in wanted})

    def covers(self, pairs: Iterable[MetricStatKey]) -> bool:
        """Whether every pair in *pairs* is present in this map.

        Args:
            pairs: The required pair set (empty vacuously covered).
        """
        return all(pair in self._data for pair in pairs)

    @staticmethod
    def worst_of(maps: Iterable[TargetedMetrics]) -> TargetedMetrics:
        """The per-key minimum across *maps* (the worst-chunk aggregation).

        A pair present on some maps still aggregates over those maps; a pair
        present on none is absent from the result.

        Args:
            maps: The per-chunk targeted maps.

        Returns:
            The per-key minima as the targeted role.
        """
        mins: dict[MetricStatKey, float] = {}
        for metrics in maps:
            for key, value in metrics.items():
                mins[key] = min(mins[key], value) if key in mins else value
        return TargetedMetrics(mins)


class MeasuredMetrics(MetricMap):
    """The full measured set — one measurement's every metric and statistic.

    The re-judging substrate: attempt, standalone-measure, and merged-output
    sidecars hold this role (a work directory re-judges attempts under new
    targets without re-measuring).
    """


class TargetedMetrics(MetricMap):
    """A subset narrowed to a pair set — the judging/presentation basis.

    Search runs narrow to the configured targets' identities; fixed runs
    narrow to :data:`FIXED_COMPARISON_PAIRS`. The winner sidecar and the
    comparison rows hold this role.
    """


# ---------------------------------------------------------------------------
# Pydantic boundary aliases (typed in memory, display names on disk)
# ---------------------------------------------------------------------------

def _wrap_role(raw: object, role: type[MetricMap]) -> object:
    """The shared BeforeValidator body: string keys parse, mappings wrap."""
    if isinstance(raw, role):
        return raw
    if isinstance(raw, Mapping):
        return role({
            MetricStatKey.parse(key) if isinstance(key, str) else key: float(value)
            for key, value in raw.items()
        })
    return raw


def _parse_measured_metrics(raw: object) -> object:
    """BeforeValidator for :data:`MeasuredMetricsYaml`."""
    return _wrap_role(raw, MeasuredMetrics)


def _parse_targeted_metrics(raw: object) -> object:
    """BeforeValidator for :data:`TargetedMetricsYaml`."""
    return _wrap_role(raw, TargetedMetrics)


def _dump_metric_map(mapping: Mapping[MetricStatKey, float]) -> dict[str, float]:
    """PlainSerializer shared by both roles: typed keys become their display names."""
    return {key.display_name(): value for key, value in mapping.items()}


MeasuredMetricsYaml = Annotated[
    MeasuredMetrics,
    BeforeValidator(_parse_measured_metrics),
    PlainSerializer(_dump_metric_map),
]
"""The full measured set as a pydantic field: the role instance in memory,
``vmaf-median`` display-name keys on disk."""

TargetedMetricsYaml = Annotated[
    TargetedMetrics,
    BeforeValidator(_parse_targeted_metrics),
    PlainSerializer(_dump_metric_map),
]
"""The targeted subset as a pydantic field: the role instance in memory,
``vmaf-median`` display-name keys on disk (both roles dump identically)."""


def _parse_metric_stat_key(raw: object) -> object:
    """BeforeValidator for :data:`MetricStatKeyYaml`."""
    return MetricStatKey.parse(raw) if isinstance(raw, str) else raw


def _dump_metric_stat_key(key: MetricStatKey) -> str:
    """PlainSerializer for :data:`MetricStatKeyYaml`."""
    return key.display_name()


MetricStatKeyYaml = Annotated[
    MetricStatKey,
    BeforeValidator(_parse_metric_stat_key),
    PlainSerializer(_dump_metric_stat_key),
]
"""A metric-statistic pair as a pydantic field: the typed key in memory, its
display name on disk."""


# ---------------------------------------------------------------------------
# The fixed comparison narrower
# ---------------------------------------------------------------------------

FIXED_COMPARISON_PAIRS: tuple[MetricStatKey, ...] = tuple(
    MetricStatKey(metric=metric, statistic=statistic)
    for metric in MetricType
    for statistic in (StatisticType.P10, StatisticType.MEDIAN)
)
"""The fixed-mode compared pairs — every metric × {P10, MEDIAN}, canonical
metric-major order (stable table columns; the stat rank follows the closed
set's declaration order). The sole narrower authority for fixed runs:
shrinking the compared metric dimension is an edit to this constant alone
(which metrics get measured remains ``measurement.metrics``' job)."""
