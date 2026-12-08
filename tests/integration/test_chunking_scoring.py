"""Integration test for the chunking phase over a real decode.

The phase's content scoring wraps real external work — a PySceneDetect
decode of the source — so this smoke test runs ``ChunkingPhase.run()`` on a
real, uncut video named by ``PYQENC_REAL_SAMPLE`` and stays skipped
otherwise.  It needs cleanly produced real content: every decoder the
pipeline uses must agree on its frame count.
"""

import subprocess
from fractions import Fraction
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pyqenc.app_config import load_app_config
from pyqenc.app_metrics import NoOpAppMetricsCollector
from pyqenc.constants import TIMESTAMPS_FILENAME
from pyqenc.models import ArtifactState, CleanupLevel, PhaseOutcome, SizedFingerprint
from pyqenc.phase import Artifact, PhaseRegistry
from pyqenc.phases.chunking import ChunkingPhase, ChunkingSidecar
from pyqenc.phases.extraction import ExtractionPhase, ExtractionPhaseResult
from pyqenc.phases.job import JobPhase, JobPhaseResult
from pyqenc.phases.probe import ProbePhase, ProbePhaseResult
from pyqenc.stream_model import (
    CropParams,
    ExtendedVideoStream,
    ProbedFile,
    VideoStream,
    VideoStreamInfo,
)
from pyqenc.utils.timestamps import count_frames, parse_frame_timestamps
from pyqenc.utils.yaml_utils import load_model
from tests.fixtures.extraction_fixtures import run_extraction
from tests.fixtures.video_fixtures import (
    get_real_sample_path,
    get_real_vfr_sample_path,
    real_sample_exists,
    real_vfr_sample_exists,
)

_STUB_FP = SizedFingerprint(token="0" * 32, size=64)
_SKIP = "PYQENC_REAL_SAMPLE does not name an existing video"
_SKIP_VFR = "PYQENC_REAL_VFR_SAMPLE does not name an existing video"
_APP_CONFIG = load_app_config(default_only=True)


def _probe(sample: Path) -> tuple[float, float]:
    """The sample's average video frame rate and container duration (seconds)."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=avg_frame_rate:format=duration",
         "-of", "default=nw=1:nk=1", sample],
        capture_output=True, text=True, check=True,
    )
    rate, duration = (line.strip() for line in result.stdout.splitlines() if line.strip())
    return float(Fraction(rate)), float(duration)


def _extract_pts_index(sample: Path, index_dir: Path) -> Path:
    """The extraction PTS index the way extraction produces it (mkvextract
    timecodes), at the path the phase reads it from."""
    index_dir.mkdir(parents=True, exist_ok=True)
    index = index_dir / TIMESTAMPS_FILENAME
    subprocess.run(
        ["mkvextract", str(sample), "timecodes_v2", f"0:{index}"],
        capture_output=True, check=True,
    )
    return index


def _real_stream(
    sample: Path,
    fps: float,
    duration: float,
    frame_count: int,
) -> ExtendedVideoStream:
    """The sample as the probe's extended stream: the pipeline's frame count,
    the container duration, and the file the decode reads (codec and
    resolution are placeholders — the chunking phase reads neither)."""
    return ExtendedVideoStream(
        stream = VideoStream(
            file = ProbedFile(fingerprint=_STUB_FP, path=sample),
            info = VideoStreamInfo(
                track_id=0, codec_name="h264",
                fps=fps, fps_fraction=Fraction(fps),
                resolution="1920x1080", duration_seconds=duration,
            ),
        ),
        frame_count=frame_count,
        crop        = CropParams(),
    )


def _phase(work_dir: Path, stream: ExtendedVideoStream) -> ChunkingPhase:
    """A ``ChunkingPhase`` whose dependencies are pre-set to completed results:
    the job over ``work_dir`` (holding the extraction PTS index), the probe
    over ``stream``.  Only the content decode is real."""
    config = load_app_config(default_only=True)
    plan = config.build_encoding_plan(optimize=True, measure=True)
    job = MagicMock(spec=JobPhase)
    job.result = JobPhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="job",
        file=Artifact(
            payload=ProbedFile(fingerprint=_STUB_FP, path=stream.stream.file.path),
            state=ArtifactState.COMPLETE,
        ),
        config=config, work_dir=work_dir, force=False,
        cleanup=CleanupLevel.NONE, no_metrics=True,
    )
    extraction = MagicMock(spec=ExtractionPhase)
    extraction.result = ExtractionPhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="extraction", work_dir=work_dir,
        video_stream=Artifact(payload=stream.stream, state=ArtifactState.COMPLETE),
    )
    probe = MagicMock(spec=ProbePhase)
    probe.result = ProbePhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="probe", plan=plan,
        stream=Artifact(payload=stream, state=ArtifactState.COMPLETE),
    )
    registry: PhaseRegistry = {JobPhase: job, ExtractionPhase: extraction, ProbePhase: probe}
    return ChunkingPhase(config, registry, collector=NoOpAppMetricsCollector())


@pytest.mark.skipif(not real_sample_exists(), reason=_SKIP)
@pytest.mark.slow
@pytest.mark.integration
class TestChunkingOnRealSample:
    def test_phase_splits_the_real_sample(self, tmp_path):
        """Given the pipeline's own inputs — the extraction PTS index and the
        probe's stream — one real decode scores every frame and the splitter
        cuts the sample: the phase completes, its chunk windows cover the
        source exactly (Σ frame counts = the index's frame count, no window
        under the minimum), every window opens on its frame's real PTS, and a
        second phase over the work dir reuses the persisted boundaries."""
        sample = get_real_sample_path()
        fps, duration = _probe(sample)
        work_dir = tmp_path / "work"
        index = _extract_pts_index(sample, work_dir / "extracted")
        frame_count = count_frames(index)
        assert frame_count is not None, "mkvextract wrote an index the pipeline cannot read"

        stream = _real_stream(sample, fps, duration, frame_count)
        result = _phase(work_dir, stream).run(dry_run=False)

        assert result.outcome == PhaseOutcome.COMPLETED, result.message
        chunks = [artifact.payload for artifact in result.chunks]
        assert sum(chunk.frame_count for chunk in chunks) == frame_count
        assert all(
            chunk.frame_count >= _APP_CONFIG.chunking.min_scene_length for chunk in chunks
        )
        assert len(chunks) > 1, "the sample carries cuts the splitter must find"
        assert chunks[-1].end_timestamp == duration

        sidecar = load_model(work_dir / "chunking.yaml", ChunkingSidecar)
        assert sidecar is not None, "a completed detection persists its boundaries"
        frames = [record.frame for record in sidecar.scenes]
        assert frames[0] == 0 and frames == sorted(frames)
        assert [chunk.frame_count for chunk in chunks] == [
            later - earlier for earlier, later in zip(frames, frames[1:] + [frame_count])
        ]
        pts_ms = parse_frame_timestamps(index)
        assert [chunk.start_timestamp for chunk in chunks] == [
            pts_ms[frame] / 1000.0 for frame in frames
        ]

        reused = _phase(work_dir, stream).run(dry_run=False)

        assert reused.outcome == PhaseOutcome.REUSED
        assert [artifact.payload for artifact in reused.chunks] == chunks


def _presented_frames(sample: Path) -> int:
    """The video packets a decode presents — those ffprobe does not flag as
    discarded (outside the movie's presentation)."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
         "-show_entries", "packet=flags", "-of", "csv=print_section=0", sample],
        capture_output=True, text=True, check=True,
    )
    return sum("D" not in line for line in result.stdout.splitlines() if line.strip())


@pytest.mark.skipif(not real_vfr_sample_exists(), reason=_SKIP_VFR)
@pytest.mark.slow
@pytest.mark.integration
class TestChunkingOnUnevenlyTimedSample:
    def test_phase_scores_every_frame_of_an_unevenly_timed_sample(self, tmp_path):
        """Bug prevented (TODO §174): scores keyed by the decoder's own frame
        numbers, which it derives from timestamps — on a source whose frames
        are not evenly timed those numbers drift from the decode, and the
        phase failed on the first one the decoder skipped.

        Given the pipeline's own inputs over a real unevenly timed source
        outside Matroska — the per-frame index from the real extraction (the
        ffprobe fallback: one line per frame a decode presents) — one real
        decode scores every frame: the phase completes, its chunk windows
        cover the index exactly, and every window opens on its frame's
        indexed PTS."""
        sample = get_real_vfr_sample_path()
        fps, duration = _probe(sample)
        work_dir = tmp_path / "work"

        extracted = run_extraction(sample, work_dir)
        index = extracted.timestamps_path
        assert index is not None, f"extraction produced no per-frame index: {extracted.message}"
        frame_count = count_frames(index)
        assert frame_count is not None, "extraction wrote an index the pipeline cannot read"
        assert frame_count == _presented_frames(sample), "the index lists exactly the decoded frames"

        stream = _real_stream(sample, fps, duration, frame_count)
        result = _phase(work_dir, stream).run(dry_run=False)

        assert result.outcome == PhaseOutcome.COMPLETED, result.message
        chunks = [artifact.payload for artifact in result.chunks]
        assert sum(chunk.frame_count for chunk in chunks) == frame_count
        assert chunks[-1].end_timestamp == duration

        sidecar = load_model(work_dir / "chunking.yaml", ChunkingSidecar)
        assert sidecar is not None, "a completed detection persists its boundaries"
        frames = [record.frame for record in sidecar.scenes]
        assert frames[0] == 0 and frames == sorted(frames)
        assert [chunk.frame_count for chunk in chunks] == [
            later - earlier for earlier, later in zip(frames, frames[1:] + [frame_count])
        ]
        pts_ms = parse_frame_timestamps(index)
        assert [chunk.start_timestamp for chunk in chunks] == [
            pts_ms[frame] / 1000.0 for frame in frames
        ]
