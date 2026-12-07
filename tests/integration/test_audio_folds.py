"""Real-ffmpeg tests for the downmix folds.

The registry's pan specs run through real ffmpeg on generated surround tracks
whose channels carry independent, equal-level noise. Every stereo fold must
deliver the ``std`` fold's power: the fold a chain names changes the balance, not
the level. The 7.1→5.1 fold must give what ffmpeg's own remix gives in float.
"""

import math
import random
import shutil
import subprocess
import wave
from array import array
from pathlib import Path

import pytest

from pyqenc.audio.matrices import (
    DOWNMIX_FORMAT,
    DOWNMIX_MATRICES,
    Layout,
    MatrixName,
    layout_channels,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not on PATH"),
]

_RATE = 24_000
_DURATION_S = 3
_LFE = 3
"""Index of the LFE channel in the canonical channel order (c3)."""


def _source(path: Path, channels: int) -> None:
    """A surround track of independent, equal-level noise; the LFE channel is silent."""
    rng = random.Random(0)
    frames = bytearray()
    for _ in range(_RATE * _DURATION_S):
        for index in range(channels):
            sample = 0.0 if index == _LFE else rng.gauss(0.0, 0.2)
            frames += int(sample * 32767).to_bytes(2, "little", signed=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(_RATE)
        wav.writeframes(bytes(frames))


def _decode(path: Path, *audio_args: str) -> array[float]:
    """The track's samples, decoded by real ffmpeg through ``audio_args``."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0",
         *audio_args, "-f", "f32le", "-"],
        capture_output=True, check=True,
    )
    samples = array("f")
    samples.frombytes(p.stdout)
    return samples


def _fold_power(path: Path, spec: str) -> float:
    """Mean power per output sample of the track folded through ``spec`` by real ffmpeg."""
    samples = _decode(path, "-af", f"{DOWNMIX_FORMAT},{spec}")
    # a stereo fold keeps every source frame: 2 outputs x the source's frame count
    assert len(samples) == 2 * _RATE * _DURATION_S
    return sum(value * value for value in samples) / len(samples)


def _channel_powers(path: Path, *audio_args: str, channels: int) -> list[float]:
    """Mean power of each output channel of the track decoded through ``audio_args``."""
    samples = _decode(path, *audio_args)
    assert len(samples) == channels * _RATE * _DURATION_S
    return [
        sum(value * value for value in samples[index::channels]) / (_RATE * _DURATION_S)
        for index in range(channels)
    ]


class TestStereoFoldPower:
    @pytest.mark.parametrize("source", [Layout.SURROUND_51.value, Layout.SURROUND_71.value])
    def test_every_fold_delivers_the_std_power(self, source: str, tmp_path: Path) -> None:
        # Bug: the folds sat at other scales — `lfe` 9.3 dB below `std`, `boosted`
        # about 2.3 dB below it — so the fold a chain named decided the level.
        track = tmp_path / "source.wav"
        _source(track, layout_channels(source))

        power = {
            name: _fold_power(track, DOWNMIX_MATRICES[(source, Layout.STEREO.value, name.value)])
            for name in MatrixName
        }

        for name in MatrixName:
            offset = 10 * math.log10(power[name] / power[MatrixName.STD])
            assert offset == pytest.approx(0.0, abs=0.1)


class TestSurroundPairFold:
    def test_71_to_51_is_ffmpegs_own_remix(self, tmp_path: Path) -> None:
        # Bug: the fold averaged the side pair and the back pair (0.5 + 0.5)
        # where ffmpeg's own remix keeps the back channel and folds the side
        # channel in at -3 dB, so the surrounds came out 4.8 dB quieter. The
        # reference is ffmpeg's float path, the one this fold runs on; writing an
        # integer format straight, ffmpeg scales the whole mix down instead.
        track = tmp_path / "source71.wav"
        _source(track, layout_channels(Layout.SURROUND_71.value))
        spec = DOWNMIX_MATRICES[(Layout.SURROUND_71.value, Layout.SURROUND_51.value, None)]

        ours = _channel_powers(track, "-af", f"{DOWNMIX_FORMAT},{spec}", channels=6)
        reference = _channel_powers(track, "-ac", "6", channels=6)

        for mine, theirs in zip(ours, reference, strict=True):
            if theirs == 0.0:  # the LFE is silent in the source
                assert mine == 0.0
            else:
                assert 10 * math.log10(mine / theirs) == pytest.approx(0.0, abs=0.1)
