"""Plot text: what a figure shows, its font must be able to draw.

A plot title is often a measured file's stem, and a stem carries the on-disk
time separators (``꞉``, ``․``); media titles add Cyrillic. Matplotlib warns
while saving when the font has no glyph for a character, and draws an empty
box in its place.
"""

import warnings
from decimal import Decimal
from pathlib import Path

import matplotlib
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from matplotlib import font_manager
from matplotlib import pyplot as plt

from pyqenc.quality_metrics import MetricType, StatisticType
from pyqenc.utils.visualization import create_quality_plot, create_unified_plot

_CHUNK_STEM = "00꞉00꞉00꞉000-00꞉00꞉01꞉084․q21.0"
"""A measured file's stem: a chunk id in its on-disk spelling."""

_TITLE_TEXT = f"{_CHUNK_STEM} тест"
"""What a title holds: a chunk-id stem and Cyrillic from a media title."""

_TITLE_ALPHABET = "0123456789-. q꞉․" + "тест" + "іїєґЁёЪъ" + "—…“”×"
"""The characters titles and labels are built from: a chunk id, Cyrillic, common typography."""


def _font_in_use() -> str:
    """The font file the plot style has selected."""
    return font_manager.findfont(font_manager.FontProperties(family=plt.rcParams["font.family"]))


def _bundled_font() -> str:
    """The font file matplotlib itself ships."""
    return font_manager.findfont(font_manager.FontProperties(family="DejaVu Sans"))


def _missing_glyph_warnings(plot) -> list[str]:
    """Save the figure *plot* draws and collect matplotlib's missing-glyph warnings."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        plot()
    return [str(entry.message) for entry in caught if "missing from font" in str(entry.message)]


def _quality_plot(output_path: Path, title: str) -> None:
    create_quality_plot([(0.0, 1.0, Decimal(21))], output_path, "CRF", title=title)


@pytest.fixture(autouse=True)
def _close_figures():
    yield
    plt.close("all")


class TestPlotFont:
    def test_plot_style_selects_the_font_matplotlib_ships(self, tmp_path: Path) -> None:
        """Bug guarded: the plot style left the font to whatever is installed —
        Arial first on Windows — so a saved figure could show empty boxes and
        looked different from machine to machine. The font is the bundled one
        even when the configuration names Arial."""
        with matplotlib.rc_context({"font.family": "Arial"}):
            _quality_plot(tmp_path / "quality.png", f"CRF\n{_TITLE_TEXT}")

            assert _font_in_use() == _bundled_font()

    def test_happy_path_quality_plot_title_needs_no_missing_glyph(self, tmp_path: Path) -> None:
        """A quality plot titled with a file stem and Cyrillic saves with every
        glyph drawn."""
        output = tmp_path / "quality.png"

        found = _missing_glyph_warnings(lambda: _quality_plot(output, f"CRF\n{_TITLE_TEXT}"))

        assert found == []
        assert output.exists()

    def test_happy_path_metrics_plot_title_needs_no_missing_glyph(self, tmp_path: Path) -> None:
        """The metrics plot titled with a file stem and Cyrillic saves with every
        glyph drawn."""
        output = tmp_path / "metrics.png"
        series = {MetricType.VMAF: pd.Series([93.0, 94.0, 95.0], index=[0, 1, 2])}
        stats = {MetricType.VMAF: {stat: 94.0 for stat in StatisticType}}

        found = _missing_glyph_warnings(
            lambda: create_unified_plot(series, stats, 1, output, title=f"Quality metrics\n{_TITLE_TEXT}")
        )

        assert found == []
        assert output.exists()

    @settings(max_examples=5)
    @given(text=st.text(alphabet=_TITLE_ALPHABET, min_size=1, max_size=40))
    def test_properties_any_title_text_needs_no_missing_glyph(self, tmp_path: Path, text: str) -> None:
        """Whatever chunk-id stem, Cyrillic or punctuation a title is built from,
        the saved figure needs no glyph the font lacks."""
        found = _missing_glyph_warnings(lambda: _quality_plot(tmp_path / "quality.png", f"CRF\n{text}"))

        assert found == []
