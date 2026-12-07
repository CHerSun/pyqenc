"""Real-ffmpeg tests for the stereo downmix folds.

The registry's pan specs run through real ffmpeg on generated surround tracks
whose channels carry independent, equal-level noise. Every fold must deliver the
``std`` fold's power: the fold a chain names changes the balance, not the level.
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


def _fold_power(path: Path, spec: str) -> float:
    """Mean power per output sample of the track folded through ``spec`` by real ffmpeg."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0",
         "-af", f"{DOWNMIX_FORMAT},{spec}", "-f", "f32le", "-"],
        capture_output=True, check=True,
    )
    samples = array("f")
    samples.frombytes(p.stdout)
    # a stereo fold keeps every source frame: 2 outputs x the source's frame count
    assert len(samples) == 2 * _RATE * _DURATION_S
    return sum(value * value for value in samples) / len(samples)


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
