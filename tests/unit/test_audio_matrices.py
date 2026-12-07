"""Unit tests for downmix matrices and the layout channel-count map.

Each test names the concrete bug it guards against, per project standards, and
checks observable behaviour (the returned matrix string / channel count), never
internal representation.
"""

import math
import random
import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pyqenc.audio.matrices import (
    DOWNMIX_MATRICES,
    Layout,
    MatrixName,
    layout_channels,
)


class TestLayoutChannels:
    """`layout_channels()` maps normalized layouts to their channel counts."""

    def test_known_layouts_channel_counts(self) -> None:
        # Bug: a wrong channel count silently mis-scales bitrate and breaks the
        # downmix-only (<=) comparison, causing needless re-encodes or bad folds.
        assert layout_channels(Layout.STEREO.value) == 2
        assert layout_channels(Layout.SURROUND_51.value) == 6
        assert layout_channels(Layout.SURROUND_71.value) == 8

    def test_stereo_token_is_2_0(self) -> None:
        # Bug: `stereo` and `2.0` treated as different layouts would double-count
        # a stereo source as needing a downmix. Normalization collapses them to
        # `2.0`, which is the only 2-channel token this map knows.
        assert Layout.STEREO.value == "2.0"
        assert layout_channels("2.0") == 2

    def test_unknown_layout_raises(self) -> None:
        # Bug: a typo'd or unsupported layout silently returning a default count
        # would corrupt downstream scaling. It must fail loudly instead.
        with pytest.raises(KeyError):
            layout_channels("3.0")


class TestDownmixOnlyComparison:
    """Downmix is reduction-only: a fold applies iff source has MORE channels."""

    def test_downmix_needed_when_source_larger(self) -> None:
        # Bug: failing to downmix a 5.1 source to 2.0 leaves a 6-channel output
        # where stereo was requested.
        assert layout_channels(Layout.SURROUND_51.value) > layout_channels(Layout.STEREO.value)
        assert layout_channels(Layout.SURROUND_71.value) > layout_channels(Layout.SURROUND_51.value)

    def test_no_downmix_when_source_equal_or_smaller(self) -> None:
        # Bug: re-folding an already-stereo (or smaller) source needlessly
        # re-encodes and can alter the signal. Downmix is a no-op when
        # source channels <= target channels.
        assert layout_channels(Layout.STEREO.value) <= layout_channels(Layout.STEREO.value)
        assert layout_channels(Layout.STEREO.value) <= layout_channels(Layout.SURROUND_51.value)


class TestMatrixLookup:
    """`DOWNMIX_MATRICES` returns the expected, index-addressed pan spec."""

    def test_51_to_20_std_is_itu_lo_ro_lfe_dropped(self) -> None:
        # Bug: an LFE term sneaking into `std` would deviate from the canonical
        # ITU-R BS.775 / ATSC Lo/Ro fold (LFE must be dropped).
        spec = DOWNMIX_MATRICES[
            (Layout.SURROUND_51.value, Layout.STEREO.value, MatrixName.STD.value)
        ]
        assert spec == "pan=stereo|c0=c0+0.707*c2+0.707*c4|c1=c1+0.707*c2+0.707*c5"
        assert "c3" not in spec  # LFE dropped

    def test_51_to_20_lfe_is_the_std_fold_plus_lfe(self) -> None:
        # Bug: `lfe` was the `std` balance written 9.3 dB lower (scaled so its
        # coefficients add up to 1), so a chain naming it came out that much
        # quieter than the same chain with `std`.
        spec = DOWNMIX_MATRICES[
            (Layout.SURROUND_51.value, Layout.STEREO.value, MatrixName.LFE.value)
        ]
        assert spec == "pan=stereo|c0=c0+0.707*c2+0.707*c4+0.5*c3|c1=c1+0.707*c2+0.707*c5+0.5*c3"

    def test_51_to_20_boosted_is_the_dialog_fold_at_the_std_power(self) -> None:
        # Bug: the dialog fold (full FC, 0.30 surrounds, no LFE) sat about 2.3 dB
        # below `std` on equal-level channels; its gains now carry `std`'s power.
        spec = DOWNMIX_MATRICES[
            (Layout.SURROUND_51.value, Layout.STEREO.value, MatrixName.BOOSTED.value)
        ]
        assert spec == "pan=stereo|c0=1.3018*c2+0.3905*c0+0.3905*c4|c1=1.3018*c2+0.3905*c1+0.3905*c5"
        assert "c3" not in spec  # LFE dropped in boosted

    def test_71_to_51_keeps_the_back_pair_and_folds_the_side_pair_in_at_3db(self) -> None:
        # Bug: the fold averaged each pair (0.5 + 0.5), so the surrounds came out
        # 4.8 dB below ffmpeg's own remix, which keeps the back channel (c4/c5)
        # and folds the side channel (c6/c7) in at -3 dB. The step takes no
        # matrix — its key's matrix-name slot is None — and passes c0..c3 untouched.
        spec = DOWNMIX_MATRICES[
            (Layout.SURROUND_71.value, Layout.SURROUND_51.value, None)
        ]
        assert spec == "pan=5.1|c0=c0|c1=c1|c2=c2|c3=c3|c4=c4+0.707*c6|c5=c5+0.707*c7"

    def test_71_to_20_folds_side_pair_into_back_terms(self) -> None:
        # Bug: dropping the side channels (c6/c7) when going 7.1→2.0 loses the
        # surround content entirely. They must fold into the back terms.
        std = DOWNMIX_MATRICES[
            (Layout.SURROUND_71.value, Layout.STEREO.value, MatrixName.STD.value)
        ]
        assert "c6" in std and "c7" in std
        assert std == (
            "pan=stereo|c0=c0+0.707*c2+0.707*c4+0.707*c6"
            "|c1=c1+0.707*c2+0.707*c5+0.707*c7"
        )

    def test_71_to_20_lfe_and_boosted_strings(self) -> None:
        # Bug: silently changing the 7.1 fold gains changes user-heard output;
        # `lfe` is the std fold plus the LFE, `boosted` the dialog fold at the
        # std fold's power.
        lfe = DOWNMIX_MATRICES[
            (Layout.SURROUND_71.value, Layout.STEREO.value, MatrixName.LFE.value)
        ]
        boosted = DOWNMIX_MATRICES[
            (Layout.SURROUND_71.value, Layout.STEREO.value, MatrixName.BOOSTED.value)
        ]
        assert lfe == (
            "pan=stereo|c0=c0+0.707*c2+0.707*c4+0.707*c6+0.5*c3"
            "|c1=c1+0.707*c2+0.707*c5+0.707*c7+0.5*c3"
        )
        assert boosted == (
            "pan=stereo|c0=1.4029*c2+0.4209*c0+0.4209*c4+0.4209*c6"
            "|c1=1.4029*c2+0.4209*c1+0.4209*c5+0.4209*c7"
        )
        assert "c3" not in boosted  # LFE dropped in boosted

    def test_all_matrices_are_index_addressed(self) -> None:
        # Bug: a channel-name-addressed matrix (FL=/FR=) can mis-map across ffmpeg
        # layout interpretations. Every matrix must address channels by index.
        for spec in DOWNMIX_MATRICES.values():
            assert spec.startswith("pan=")
            assert "FL=" not in spec and "FR=" not in spec

    def test_unknown_matrix_key_raises(self) -> None:
        # Bug: silently returning a default fold for an unregistered
        # (source, target, name) triple would produce wrong audio. Lookup must
        # fail loudly so callers surface a config error.
        with pytest.raises(KeyError):
            DOWNMIX_MATRICES[
                (Layout.SURROUND_51.value, Layout.STEREO.value, "nonexistent")
            ]


_LFE = 3
"""Index of the LFE channel in the canonical channel order (c3)."""

_TERM = re.compile(r"(?:(\d+(?:\.\d+)?)\*)?c(\d)")


def _stereo_spec(source: str, name: MatrixName) -> str:
    return DOWNMIX_MATRICES[(source, Layout.STEREO.value, name.value)]


def _coefficients(spec: str) -> dict[tuple[int, int], float]:
    """``{(output index, input index): gain}`` of a ``pan`` spec."""
    gains: dict[tuple[int, int], float] = {}
    for output_terms in spec.split("|")[1:]:
        output, expression = output_terms.split("=")
        for term in expression.split("+"):
            match = _TERM.fullmatch(term)
            assert match is not None, term
            factor = float(match.group(1)) if match.group(1) else 1.0
            key = (int(output[1:]), int(match.group(2)))
            gains[key] = gains.get(key, 0.0) + factor
    return gains


def _power(gains: dict[tuple[int, int], float]) -> float:
    """The gain a fold gives the power of equal-level, independent main channels."""
    return sum(gain * gain for (_, source), gain in gains.items() if source != _LFE)


def _mean_power(gains: dict[tuple[int, int], float], frames: list[list[float]]) -> float:
    """Mean output power per output channel of a fold applied to ``frames``."""
    outputs = sorted({output for output, _ in gains})
    total = 0.0
    for frame in frames:
        for output in outputs:
            value = sum(gain * frame[source] for (out, source), gain in gains.items() if out == output)
            total += value * value
    return total / (len(frames) * len(outputs))


class TestStereoFoldsCarryTheStdPower:
    """Every stereo fold delivers the std fold's power: the fold a chain names changes the balance, not the level."""

    @pytest.mark.parametrize("source", [Layout.SURROUND_51.value, Layout.SURROUND_71.value])
    def test_every_fold_sums_to_the_std_fold(self, source: str) -> None:
        # Bug: the folds sat at other scales — `lfe` 9.3 dB below `std`, `boosted`
        # about 2.3 dB below it on equal-level channels.
        target = _power(_coefficients(_stereo_spec(source, MatrixName.STD)))
        for name in MatrixName:
            assert _power(_coefficients(_stereo_spec(source, name))) == pytest.approx(target, rel=1e-4)

    @pytest.mark.parametrize("source", [Layout.SURROUND_51.value, Layout.SURROUND_71.value])
    def test_equal_level_channels_come_out_at_the_std_power(self, source: str) -> None:
        # Bug: the same independent, equal-level channels folded to another level
        # through `lfe` or `boosted` than through `std`.
        rng = random.Random(0)
        frames = [[rng.gauss(0.0, 1.0) for _ in range(layout_channels(source))] for _ in range(20_000)]
        for frame in frames:
            frame[_LFE] = 0.0                            # the LFE is lfe's own addition, not part of the comparison
        std = _mean_power(_coefficients(_stereo_spec(source, MatrixName.STD)), frames)
        for name in MatrixName:
            got = _mean_power(_coefficients(_stereo_spec(source, name)), frames)
            assert 10 * math.log10(got / std) == pytest.approx(0.0, abs=0.1)

    @pytest.mark.parametrize("source", [Layout.SURROUND_51.value, Layout.SURROUND_71.value])
    @given(frame=st.lists(st.floats(min_value=-1.0, max_value=1.0, width=16), min_size=8, max_size=8))
    def test_properties_lfe_is_the_std_fold_plus_half_the_lfe(self, source: str, frame: list[float]) -> None:
        """Property: on any input, `lfe` outputs what `std` outputs plus half the LFE channel."""
        std, lfe = (_coefficients(_stereo_spec(source, name)) for name in (MatrixName.STD, MatrixName.LFE))
        for output in (0, 1):
            expected = sum(gain * frame[inp] for (out, inp), gain in std.items() if out == output) + 0.5 * frame[_LFE]
            got = sum(gain * frame[inp] for (out, inp), gain in lfe.items() if out == output)
            assert got == pytest.approx(expected, rel=1e-12, abs=1e-12)
