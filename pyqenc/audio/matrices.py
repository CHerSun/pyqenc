"""Built-in downmix pan matrices and layout channel-count map.

Downmix matrices reduce a source channel layout to a smaller target layout. They
are looked up by the normalized ``(source_layout, target_layout, matrix_name)``
triple (see :data:`DOWNMIX_MATRICES`) and returned as ready-to-use ffmpeg ``pan``
filter fragments.

Design decisions (see ``.kiro/specs/2026-09-11 audio-chains/design.md``):

- **Index-addressed, never channel-name-addressed.** Every matrix uses
  ``pan=<layout>|c0=…|c1=…`` addressing channels by physical position. Named
  addressing (``FL=…``) depends on ffmpeg's interpretation of the input layout,
  which varies across 5.1 encodings (``5.1`` vs ``5.1(side)``, back vs side
  labels) and can silently mis-map. Index addressing takes channels by position
  and is robust.
- **Canonical channel order** is assumed for all matrices::

      5.1: c0=FL c1=FR c2=FC c3=LFE c4=BL c5=BR
      7.1: c0=FL c1=FR c2=FC c3=LFE c4=BL c5=BR c6=SL c7=SR

- **Open registry.** ``DOWNMIX_MATRICES`` is a plain table; adding a named matrix
  is a single new entry and requires no change to the downmix filter or the chain
  executor.

Matrix flavours for the 5.1→2.0 (and derived 7.1→2.0) fold:

- ``std``     — canonical ITU-R BS.775 / ATSC Lo/Ro fold, LFE (c3) dropped.
- ``lfe``     — community "night" fold: the ``std`` fold plus the LFE at −6 dB
                in both channels.
- ``boosted`` — community "nboost" fold: dialog-forward (full FC, reduced
                surrounds, LFE dropped).

``lfe`` and ``boosted`` differ in FC weight, surround weight, and LFE handling —
not merely in an LFE gain — hence two separate entries.

Every fold is written at the ``std`` fold's scale, so the fold a chain names
changes the balance, not the level: the squares of a stereo fold's main-channel
coefficients sum to the ``std`` fold's, so on equal-level channels all three
deliver the same power, and the 7.1→5.1 fold keeps the back pair and folds the
side pair in at −3 dB, as ffmpeg's own remix does in float. The folds can pass
full scale; a normaliser after the fold in the chain sets the level.
"""
# CHerSun 2026

from enum import StrEnum


class Layout(StrEnum):
    """Normalized channel-layout tokens used for matrix lookup and comparison.

    These are the *normalized* forms only (``stereo`` normalizes to ``STEREO``'s
    value ``2.0`` upstream in the :class:`~pyqenc.audio.layout.ChannelLayout`
    parser). Matrix keys and the channel-count map use these values.
    """

    MONO = "1.0"
    STEREO = "2.0"
    SURROUND_51 = "5.1"
    SURROUND_71 = "7.1"


class MatrixName(StrEnum):
    """Built-in downmix matrix names selectable via a ``downmix`` filter's ``matrix:``."""

    STD = "std"
    LFE = "lfe"
    BOOSTED = "boosted"


_LAYOUT_CHANNELS: dict[str, int] = {
    Layout.MONO.value: 1,
    Layout.STEREO.value: 2,
    Layout.SURROUND_51.value: 6,
    Layout.SURROUND_71.value: 8,
}
"""Normalized layout token → channel count. ``stereo`` is normalized to ``2.0``
upstream, so only ``2.0`` appears here."""


def layout_channels(normalized_layout: str) -> int:
    """Return the channel count for a normalized layout token.

    Args:
        normalized_layout: A normalized layout token (e.g. ``2.0``, ``5.1``,
            ``7.1``). ``stereo`` is expected to already be normalized to ``2.0``.

    Returns:
        The number of channels for the layout.

    Raises:
        KeyError: When the layout token is not a known normalized layout.
    """
    return _LAYOUT_CHANNELS[normalized_layout]


DOWNMIX_FORMAT: str ="aformat=sample_fmts=flt"
"""ffmpeg filter fragment converting the input to float samples before downmixing:
the built-in matrices can produce positive gain, which integer sample formats
(16/32-bit) cannot represent — ``flt`` avoids clipping."""

DOWNMIX_MATRICES: dict[tuple[str, str, str | None], str] = {
    # 7.1 → 5.1
    # No matrix: the back pair is kept and the side pair folded in at −3 dB — the
    # std convention, and what ffmpeg's own remix does in float.
    (Layout.SURROUND_71.value, Layout.SURROUND_51.value, None):
        "pan=5.1|c0=c0|c1=c1|c2=c2|c3=c3|c4=c4+0.707*c6|c5=c5+0.707*c7",
    # 5.1 → 2.0
    (Layout.SURROUND_51.value, Layout.STEREO.value, MatrixName.STD.value):
        "pan=stereo|c0=c0+0.707*c2+0.707*c4|c1=c1+0.707*c2+0.707*c5",                                         # std: ITU-R BS.775 / ATSC Lo/Ro fold, LFE (c3) dropped.
    # lfe: the std fold plus the LFE at -6 dB.
    (Layout.SURROUND_51.value, Layout.STEREO.value, MatrixName.LFE.value):
        "pan=stereo|c0=c0+0.707*c2+0.707*c4+0.5*c3|c1=c1+0.707*c2+0.707*c5+0.5*c3",
        #"pan=stereo|c0=0.5*c2+0.707*c0+0.707*c4+0.5*c3|c1=0.5*c2+0.707*c1+0.707*c5+0.5*c3",                  # David's LFE downmix from doom9 forum
    # boosted: FC full, surrounds 0.30, LFE dropped — scaled to the std fold's power.
    (Layout.SURROUND_51.value, Layout.STEREO.value, MatrixName.BOOSTED.value):
        "pan=stereo|c0=1.3018*c2+0.3905*c0+0.3905*c4|c1=1.3018*c2+0.3905*c1+0.3905*c5",
    # 7.1 → 2.0
    (Layout.SURROUND_71.value, Layout.STEREO.value, MatrixName.STD.value):
        "pan=stereo|c0=c0+0.707*c2+0.707*c4+0.707*c6|c1=c1+0.707*c2+0.707*c5+0.707*c7",        # std: ITU-R BS.775 / ATSC Lo/Ro fold, LFE (c3) dropped.
    # lfe: the std fold plus the LFE at -6 dB.
    (Layout.SURROUND_71.value, Layout.STEREO.value, MatrixName.LFE.value):
        "pan=stereo|c0=c0+0.707*c2+0.707*c4+0.707*c6+0.5*c3"
                  "|c1=c1+0.707*c2+0.707*c5+0.707*c7+0.5*c3",
        #"pan=stereo|c0=0.5*c2+0.707*c0+0.707*c4+0.707*c6+0.5*c3"
        #"|c1=0.5*c2+0.707*c1+0.707*c5+0.707*c7+0.5*c3",                                       # David's LFE downmix
    # boosted: FC full, surrounds (back+side) 0.30, LFE dropped — scaled to the std fold's power.
    (Layout.SURROUND_71.value, Layout.STEREO.value, MatrixName.BOOSTED.value):
        "pan=stereo|c0=1.4029*c2+0.4209*c0+0.4209*c4+0.4209*c6|c1=1.4029*c2+0.4209*c1+0.4209*c5+0.4209*c7",
}
"""Registry of built-in downmix matrices, index-addressed.

Keyed by ``(normalized source layout, normalized target layout, matrix name)``.
The 7.1→5.1 fold takes no matrix, so its key's matrix-name slot is ``None``. The
set is open — add a named matrix by adding an entry; no filter/executor change is
needed."""
