"""Unit tests for statistical chunking → timestamp-window chunks.

Covers the window model (spec ``2026-09-25 file-stream-model``, Req 4/9.4):
- chunk-id formatting/parsing round-trips (owned by ``VideoStreamChunk``)
- chunk windows from persisted boundaries: each boundary opens a window,
  the frame counts telescope to the source total
- ``ChunkingPhase`` lifecycle: content scoring → split → persist,
  reuse from ``chunking.yaml`` without re-scoring, absent → pending,
  parameter change → re-detect, zero boundaries → whole-video single chunk
- the content trace's frame axis: the pipeline's PTS index decides the
  frame count, never a count derived from the decoder; frames are numbered by
  the decode itself, so uneven frame timing loses no frame

The phase tests go through ``ChunkingPhase.run()``.  Only the decode
boundary is replaced — scenedetect's classes by fakes that return a designed
content-score trace — so the phase's own scoring, split and window
derivation run live in every test.
"""

import logging
import tempfile
from fractions import Fraction
from pathlib import Path

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from pyqenc.app_config import AppConfig, load_app_config
from pyqenc.app_metrics import NoOpAppMetricsCollector
from pyqenc.models import ArtifactState, CleanupLevel, PhaseOutcome, SizedFingerprint
from pyqenc.phase import Artifact, PhaseRegistry
from pyqenc.phases.chunking import (
    ChunkingPhase,
    ChunkingSidecar,
    SceneRecord,
)
from pyqenc.phases.extraction import ExtractionPhase, ExtractionPhaseResult
from pyqenc.phases.job import JobPhase, JobPhaseResult
from pyqenc.phases.probe import ProbePhase, ProbePhaseResult
from pyqenc.stream_model import (
    CropParams,
    ExtendedVideoStream,
    ProbedFile,
    VideoStream,
    VideoStreamChunk,
    VideoStreamInfo,
)
from pyqenc.utils.yaml_utils import load_model, save_model, write_yaml_atomic
from tests.fixtures.scenedetect_fakes import FakeCapture, FakeSceneManager, fake_decode

_STUB_SOURCE_FP = SizedFingerprint(token="0" * 32, size=64)
"""Stub source identity — phases read the job File's fingerprint."""

_APP_CONFIG = load_app_config(default_only=True)

_FRAME_COUNT = 640
_FRAME_PERIOD_MS = 41.708  # 23.976 fps, the ms-quantized grid


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _stream(frame_count: int = _FRAME_COUNT, duration: float = 26.67) -> ExtendedVideoStream:
    """An extended video stream: 24000/1001 fps, 1920x1080, 640 frames."""
    return ExtendedVideoStream(
        stream = VideoStream(
            file = ProbedFile(fingerprint=_STUB_SOURCE_FP, path="D:/media/source.mkv"),
            info = VideoStreamInfo(
                track_id=0, codec_name="hevc",
                fps=23.976, fps_fraction=Fraction(24000, 1001),
                resolution="1920x1080", duration_seconds=duration,
            ),
        ),
        frame_count = frame_count,
        crop        = CropParams(),
    )


def _frame_time(frame: int) -> float:
    """A frame's timestamp the way the extraction PTS index records it:
    the frame period rounded to the millisecond."""
    return round(frame * _FRAME_PERIOD_MS) / 1000


def _persisted_phase(
    work_dir: Path,
    stream: ExtendedVideoStream,
    frames: list[int],
) -> ChunkingPhase:
    """A phase whose ``chunking.yaml`` already holds boundaries at ``frames``
    (the stream start included), current for the registry's source."""
    _write_pts_index(work_dir)
    save_model(work_dir / "chunking.yaml", ChunkingSidecar(
        source           = _STUB_SOURCE_FP,
        min_scene_length = _APP_CONFIG.chunking.min_scene_length,
        scenes = [
            SceneRecord(timestamp_seconds=_frame_time(frame), frame=frame)
            for frame in frames
        ],
    ))
    return _make_phase(work_dir, stream)


def _step_trace() -> list[float]:
    """A trace with one clean cut spike at frame 320 — the splitter's
    must-find boundary (height clears the raw content guard)."""
    trace = [2.0] * 640
    trace[320] = 70.0
    return trace


def _write_pts_index(
    work_dir: Path,
    frame_count: int = _FRAME_COUNT,
    first_ms: int = 0,
    times_ms: list[float] | None = None,
) -> None:
    """Write the extraction PTS index (no end marker): a ms-quantized grid
    whose first frame's PTS is ``first_ms`` — a stream need not start at
    zero — or, given ``times_ms``, those per-frame times."""
    index_dir = work_dir / "extracted"
    index_dir.mkdir(parents=True, exist_ok=True)
    lines = (
        [str(round(time)) for time in times_ms]
        if times_ms is not None
        else [f"{first_ms + round(i * _FRAME_PERIOD_MS)}" for i in range(frame_count)]
    )
    (index_dir / "timestamps.txt").write_text(
        "# timestamp format v2\n" + "\n".join(lines) + "\n", encoding="utf-8",
    )


def _make_registry(
    work_dir: Path,
    stream: ExtendedVideoStream | None,
    *,
    config: AppConfig | None = None,
    force:   bool = False,
) -> PhaseRegistry:
    """A real registry with pre-set Job/Extraction/Probe results."""
    collector = NoOpAppMetricsCollector()
    config = config.model_copy(deep=True) if config is not None else _APP_CONFIG.model_copy(deep=True)
    source = work_dir / "source.mkv"

    job_result = JobPhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "job complete",
        file      = Artifact(payload=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=source), state=ArtifactState.COMPLETE),
        config    = config,
        work_dir  = work_dir,
        force     = force,
            cleanup     = CleanupLevel.NONE,
            no_metrics  = True,
    )
    job = JobPhase(config, {}, source=source, work_dir=work_dir, force=False,
                   cleanup=CleanupLevel.NONE, no_metrics=True, collector=collector)
    job.result = job_result

    extraction = ExtractionPhase(config, {}, collector=collector)
    extraction.result = ExtractionPhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="extraction",
        work_dir=work_dir,
        video_stream=(
            Artifact(payload=stream.stream, state=ArtifactState.COMPLETE)
            if stream is not None else None
        ),
    )

    probe = ProbePhase(config, {}, collector=collector, plan=config.build_encoding_plan(optimize=True, measure=True))
    probe.result = ProbePhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="probe",
        plan=config.build_encoding_plan(optimize=True, measure=True),
        stream=(
            Artifact(payload=stream, state=ArtifactState.COMPLETE)
            if stream is not None else None
        ),
    )

    registry: PhaseRegistry = {JobPhase: job, ExtractionPhase: extraction, ProbePhase: probe}
    return registry


def _make_phase(work_dir: Path, stream: ExtendedVideoStream | None) -> ChunkingPhase:
    collector = NoOpAppMetricsCollector()
    config = _APP_CONFIG.model_copy(deep=True)
    registry = _make_registry(work_dir, stream)
    return ChunkingPhase(config, registry, collector=collector)


# ---------------------------------------------------------------------------
# Chunk-id formatting (owned by VideoStreamChunk)
# ---------------------------------------------------------------------------

class TestChunkIdFormatting:
    def test_matches_chunk_name_pattern(self):
        """Output of VideoStreamChunk.format_chunk_id must match CHUNK_NAME_PATTERN."""
        from pyqenc.constants import CHUNK_NAME_PATTERN
        name = VideoStreamChunk.format_chunk_id(0.0, 13.33)
        assert CHUNK_NAME_PATTERN.match(name), f"Pattern mismatch: {name!r}"

    def test_zero_start(self):
        """Zero start timestamp produces correct zero-padded hours/minutes."""
        name = VideoStreamChunk.format_chunk_id(0.0, 13.33)
        assert name.startswith("00꞉00꞉"), f"Unexpected start: {name!r}"

    def test_range_separator_present(self):
        """The range separator '-' separates start and end timestamps."""
        name = VideoStreamChunk.format_chunk_id(0.0, 13.33)
        assert "-" in name, f"Missing range separator in: {name!r}"


# ---------------------------------------------------------------------------
# Chunk windows from persisted boundaries
# ---------------------------------------------------------------------------

def _reused_windows(phase: ChunkingPhase) -> list[VideoStreamChunk]:
    """Run the phase and return its chunk windows — a run over current
    boundaries is a reuse."""
    result = phase.run(dry_run=False)
    assert result.outcome == PhaseOutcome.REUSED
    assert all(a.state == ArtifactState.COMPLETE for a in result.chunks)
    return [artifact.payload for artifact in result.chunks]


class TestChunkWindows:
    def test_each_boundary_opens_a_window(self, tmp_path):
        """Each persisted boundary opens a [start, end) window; the last
        closes against the stream duration."""
        chunks = _reused_windows(_persisted_phase(tmp_path, _stream(), [0, 320]))
        assert len(chunks) == 2
        assert chunks[0].start_timestamp == 0.0
        assert chunks[0].end_timestamp == _frame_time(320)
        assert chunks[1].start_timestamp == _frame_time(320)
        assert chunks[1].end_timestamp == 26.67

    def test_frame_counts_telescope_to_source_total(self, tmp_path):
        """Req 9.4: chunk counts are boundary frame differences, the last
        closing against the source total — Σ chunks == source by construction."""
        stream = _stream(frame_count=640)
        chunks = _reused_windows(_persisted_phase(tmp_path, stream, [0, 320]))
        assert [c.frame_count for c in chunks] == [320, 320]
        assert sum(c.frame_count for c in chunks) == stream.frame_count

    def test_unknown_source_total_gives_unknown_last_count(self, tmp_path):
        """frame_count=0 (unknown sentinel) on the stream → the last chunk's
        count is also unknown, never a fabricated number."""
        chunks = _reused_windows(_persisted_phase(tmp_path, _stream(frame_count=0), [0, 320]))
        assert [c.frame_count for c in chunks] == [320, 0]

    def test_unknown_duration_fails_the_phase(self, tmp_path):
        """Bug prevented: a window that silently closes at a guessed end —
        without a stream duration the last window cannot be closed; the phase
        fails and names the cause instead of emitting a wrong window."""
        stream = _stream()
        stream = stream.model_copy(update={
            "stream": stream.stream.model_copy(update={
                "info": stream.stream.info.model_copy(update={"duration_seconds": None}),
            }),
        })
        phase = _persisted_phase(tmp_path, stream, [0, 320])
        result = phase.run(dry_run=False)
        assert result.outcome == PhaseOutcome.FAILED
        assert "duration" in result.message.lower()
        assert result.chunks == []

    def test_chunk_ids_derive_from_windows(self, tmp_path):
        """The chunk id is a pure function of the window — never stored."""
        chunks = _reused_windows(_persisted_phase(tmp_path, _stream(), [0, 320]))
        expected_end = _frame_time(320)
        assert chunks[0].safe_name() == VideoStreamChunk.format_chunk_id(0.0, expected_end)

    def test_as_input_carries_the_window(self, tmp_path):
        """The chunk input is the source + selector + input-side window."""
        chunks = _reused_windows(_persisted_phase(tmp_path, _stream(), [0, 320]))
        inp = chunks[0].as_input()
        assert str(inp.path).endswith("source.mkv")
        assert inp.selector == "0:0"
        assert inp.start_seconds == 0.0
        assert inp.duration_seconds == pytest.approx(_frame_time(320))


# ---------------------------------------------------------------------------
# Content scoring — the pipeline's frame axis
# ---------------------------------------------------------------------------

class TestContentScoringFrameAxis:
    """The content trace is indexed by the pipeline's frames — the frame
    lines of the extraction PTS index — never by a count taken from the
    decoder. The happy path is the lifecycle's fresh run: a cut spike the
    decoder reports for frame 320 splits the 640-frame index at 320."""

    def test_decoder_short_of_the_pipeline_frames_fails(self, tmp_path):
        """Bug prevented: boundaries anchored to the wrong frames — when the
        decoder scores fewer frames than the pipeline's index holds, the
        frames cannot be matched up. The phase must fail, naming the first
        frame the decoder has no score for, rather than pad the trace."""
        _write_pts_index(tmp_path, frame_count=6)
        phase = _make_phase(tmp_path, _stream())
        with fake_decode([0.0, 1.0, 2.0, 3.0, 4.0]):     # frames 1..4 only
            result = phase.run(dry_run=False)
        assert FakeSceneManager.decodes == 1
        assert FakeCapture.releases == 1, "a failed scoring still hands the decoder's handle back"
        assert result.outcome == PhaseOutcome.FAILED
        assert "no frame 5 of the 6 frames" in result.message
        assert not (tmp_path / "chunking.yaml").exists()

    def test_decoder_scoring_past_the_pipeline_frames_fails(self, tmp_path):
        """Bug prevented: a duration-derived frame count taken as the number
        of frames — a decoder that reports more frames than the pipeline's
        index holds must be refused: its extra frames are not the
        pipeline's."""
        _write_pts_index(tmp_path, frame_count=6)
        phase = _make_phase(tmp_path, _stream())
        with fake_decode([float(frame) for frame in range(8)]):   # frames up to 7
            result = phase.run(dry_run=False)
        assert result.outcome == PhaseOutcome.FAILED
        assert "frame 6 and beyond" in result.message
        assert not (tmp_path / "chunking.yaml").exists()

    def test_uneven_frame_timing_scores_every_frame(self, tmp_path):
        """Bug prevented (TODO §174): scores taken under the decoder's own
        frame numbers, which it derives from timestamps — on a source whose
        frames are not evenly timed those numbers drift from the decode (here
        frames 12 and 13 share number 12 and number 20 is never used), so the
        phase refused a source it could have scored. Every decoded frame must
        carry a score whatever the timing: the phase completes and its
        windows cover the index exactly."""
        frame_count = 24
        # 24 frames on a 41.708 ms grid with the 21st a frame longer; the
        # decoder reports the average rate, 23.017 fps against the nominal.
        times_ms = [
            frame * _FRAME_PERIOD_MS + (_FRAME_PERIOD_MS if frame > 20 else 0.0)
            for frame in range(frame_count)
        ]
        average_rate = frame_count / ((times_ms[-1] - times_ms[0] + _FRAME_PERIOD_MS) / 1000)
        _write_pts_index(tmp_path, times_ms=times_ms)
        phase = _make_phase(
            tmp_path, _stream(frame_count=frame_count, duration=(times_ms[-1] + _FRAME_PERIOD_MS) / 1000),
        )

        with fake_decode([2.0] * frame_count, times_ms, frame_rate=average_rate):
            result = phase.run(dry_run=False)

        assert result.outcome == PhaseOutcome.COMPLETED, result.message
        assert FakeCapture.releases == 1
        assert sum(artifact.payload.frame_count for artifact in result.chunks) == frame_count


_FRAME_LENGTHS = st.lists(st.integers(min_value=1, max_value=4), min_size=2, max_size=40)
"""Each frame's length in frame periods — 1 is an evenly timed frame."""

_REPORTED_RATES = st.floats(min_value=1.0, max_value=120.0, allow_nan=False, allow_infinity=False)
"""The frame rate the decoder's stream reports."""


@settings(max_examples=100, deadline=None)
@given(lengths=_FRAME_LENGTHS, reported_rate=_REPORTED_RATES)
def test_uneven_timing_always_scores_every_frame(lengths: list[int], reported_rate: float):
    """Property: for any frame timing and any frame rate the decoder reports,
    the phase scores every frame of the PTS index — it completes and its
    windows cover the source exactly.

    Bug guarded (TODO §174): frame numbers taken from the decoder, which
    derives them from timestamps, left numbers unused on an unevenly timed
    source and the phase failed on the first of them.

    **Validates: file-stream-model Req 4/9.4 — the trace is indexed by the
    pipeline's frames, whatever the decoder's numbering**
    """
    times_ms = [sum(lengths[: frame + 1]) * _FRAME_PERIOD_MS for frame in range(len(lengths))]
    with tempfile.TemporaryDirectory() as tmp_dir:
        work_dir = Path(tmp_dir)
        _write_pts_index(work_dir, times_ms=times_ms)
        stream = _stream(frame_count=len(lengths), duration=(times_ms[-1] + _FRAME_PERIOD_MS) / 1000)
        with fake_decode([2.0] * len(lengths), times_ms, frame_rate=reported_rate):
            result = _make_phase(work_dir, stream).run(dry_run=False)

    assert result.outcome == PhaseOutcome.COMPLETED, result.message
    assert sum(artifact.payload.frame_count for artifact in result.chunks) == len(lengths)


# ---------------------------------------------------------------------------
# ChunkingPhase — sidecar lifecycle
# ---------------------------------------------------------------------------

class TestChunkingPhaseLifecycle:
    def test_execute_scores_splits_and_persists_scenes(self, tmp_path):
        """A fresh run scores the content trace, splits at its cut spike,
        writes chunking.yaml (PTS-anchored boundaries with frames), and
        emits the derived windows."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        _write_pts_index(work_dir)
        phase = _make_phase(work_dir, _stream())

        with fake_decode(_step_trace()):
            result = phase.run(dry_run=False)

        assert FakeSceneManager.decodes == 1
        assert FakeCapture.releases == 1, "the decoder's file handle is handed back after the decode"
        assert result.outcome == PhaseOutcome.COMPLETED
        assert len(result.chunks) == 2
        assert all(a.state == ArtifactState.COMPLETE for a in result.chunks)
        assert sum(a.payload.frame_count for a in result.chunks) == 640

        sidecar = load_model(work_dir / "chunking.yaml", ChunkingSidecar)
        assert sidecar is not None
        assert sidecar.min_scene_length == _APP_CONFIG.chunking.min_scene_length
        assert [record.frame for record in sidecar.scenes] == [0, 320]
        # PTS-anchored: the boundary timestamp is the frame's index PTS, exactly.
        assert sidecar.scenes[1].timestamp_seconds == _frame_time(320)

    def test_first_window_opens_on_the_first_frames_pts(self, tmp_path):
        """Bug prevented: the first window hard-anchored at 0.0 — a stream
        need not start at time zero, and the stream-start boundary is frame
        0 like any other: its timestamp is that frame's entry in the PTS
        index, exactly."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        first_ms = 21
        _write_pts_index(work_dir, first_ms=first_ms)
        phase = _make_phase(work_dir, _stream())

        with fake_decode(_step_trace()):
            result = phase.run(dry_run=False)

        assert result.outcome == PhaseOutcome.COMPLETED
        assert result.chunks[0].payload.start_timestamp == first_ms / 1000.0
        sidecar = load_model(work_dir / "chunking.yaml", ChunkingSidecar)
        assert sidecar is not None
        assert sidecar.scenes[0] == SceneRecord(frame=0, timestamp_seconds=first_ms / 1000.0)
        assert sidecar.scenes[1].timestamp_seconds == (first_ms + round(320 * _FRAME_PERIOD_MS)) / 1000.0

    def test_reuse_loads_scenes_without_rescoring(self, tmp_path):
        """Bug prevented: re-running scoring on every run — cached boundaries
        must be loaded and the phase return REUSED."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        _write_pts_index(work_dir)
        phase = _make_phase(work_dir, _stream())

        with fake_decode(_step_trace()):
            phase.run(dry_run=False)

        phase2 = _make_phase(work_dir, _stream())
        with fake_decode(_step_trace()):
            result = phase2.run(dry_run=False)

        assert FakeSceneManager.decodes == 0
        assert result.outcome == PhaseOutcome.REUSED
        assert len(result.chunks) == 2

    def test_no_sidecar_is_pending(self, tmp_path):
        """No chunking.yaml → a dry run reports the phase as pending and
        decodes nothing."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        _write_pts_index(work_dir)
        phase = _make_phase(work_dir, _stream())
        with fake_decode(_step_trace()):
            result = phase.run(dry_run=True)
        assert FakeSceneManager.decodes == 0
        assert result.outcome == PhaseOutcome.PENDING
        assert not (work_dir / "chunking.yaml").exists()

    def test_zero_boundaries_treat_video_as_one_chunk(self, tmp_path):
        """When the splitter yields no interior boundaries (a uniform trace),
        the entire video is one chunk — a single boundary at frame 0."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        _write_pts_index(work_dir)
        phase = _make_phase(work_dir, _stream())

        with fake_decode([5.0] * 640):
            result = phase.run(dry_run=False)

        assert result.outcome == PhaseOutcome.COMPLETED
        assert len(result.chunks) == 1
        assert result.chunks[0].payload.frame_count == 640

    def test_missing_pts_index_fails_loudly(self, tmp_path, caplog):
        """Without the extraction PTS index boundaries cannot be anchored —
        a typed FAILED result, never grid-time guessing; nothing is decoded.

        Bug prevented: a stack trace for an expected failure — the missing
        index is a run-state fact the user acts on, reported by the phase's
        closing status line; the log carries no exception record."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        phase = _make_phase(work_dir, _stream())  # no timestamps.txt written

        with fake_decode(_step_trace()), caplog.at_level(logging.DEBUG, logger="pyqenc.phases.chunking"):
            result = phase.run(dry_run=False)

        assert FakeSceneManager.decodes == 0
        assert result.outcome == PhaseOutcome.FAILED
        assert "PTS index" in result.message
        assert not [record for record in caplog.records if record.exc_info], caplog.text

    def test_identity_mismatch_without_permission_fatals(self, tmp_path):
        """C-2: boundaries of the OLD source's timeline are never current —
        an identity mismatch is catastrophic: fatal without --force; with
        the permission the sidecar is discarded and detection re-runs.
        Legacy pre-spec ``chunks/`` leftovers are nobody's concern
        (no-migration policy) and are left in place."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        _write_pts_index(work_dir)
        legacy = work_dir / "chunks"
        legacy.mkdir()
        (legacy / "old.mkv").write_bytes(b"x")

        phase = _make_phase(work_dir, _stream())
        with fake_decode(_step_trace()):
            phase.run(dry_run=False)
        assert (work_dir / "chunking.yaml").exists()

        # Corrupt the recorded identity key (a different source).
        sidecar_path = work_dir / "chunking.yaml"
        data = yaml.safe_load(sidecar_path.read_text(encoding="utf-8"))
        data["source"] = str(SizedFingerprint(token="f" * 32, size=_STUB_SOURCE_FP.size))
        write_yaml_atomic(sidecar_path, data)

        # Without permission: fatal.
        denied = _make_phase(work_dir, _stream())
        result = denied.run(dry_run=False)
        assert result.outcome == PhaseOutcome.FAILED
        assert "identity mismatch" in result.message.lower()
        assert "--force" in result.message

        # With permission: discard + re-detect.
        registry = _make_registry(work_dir, _stream(), force=True)
        collector = NoOpAppMetricsCollector()
        config = _APP_CONFIG.model_copy(deep=True)
        phase2 = ChunkingPhase(config, registry, collector=collector)
        with fake_decode(_step_trace()):
            phase2.run(dry_run=False)

        assert FakeSceneManager.decodes == 1, "the identity wipe must invalidate the cached scenes"
        assert legacy.exists(), "legacy leftovers are deliberately untouched"
        assert (work_dir / "chunking.yaml").exists()
        restored = load_model(work_dir / "chunking.yaml", ChunkingSidecar)
        assert restored is not None and restored.source == _STUB_SOURCE_FP

    def test_detection_params_change_redetects_automatically(self, tmp_path):
        """C-1: a min-scene-length change discards the persisted boundaries
        — automatic re-detect (user-initiated config edit, nothing deleted)."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        _write_pts_index(work_dir)
        phase = _make_phase(work_dir, _stream())
        with fake_decode(_step_trace()):
            phase.run(dry_run=False)
        assert (work_dir / "chunking.yaml").exists()

        config = _APP_CONFIG.model_copy(deep=True)
        config.chunking.min_scene_length = 30
        registry = _make_registry(work_dir, _stream(), config=config)
        phase2 = ChunkingPhase(config, registry, collector=NoOpAppMetricsCollector())
        with fake_decode(_step_trace()):
            phase2.run(dry_run=False)

        assert FakeSceneManager.decodes == 1, "a detection-parameter change must re-detect"

        sidecar = load_model(work_dir / "chunking.yaml", ChunkingSidecar)
        assert sidecar is not None
        assert sidecar.min_scene_length == 30

    def test_sidecar_with_the_retired_mode_key_is_reused(self, tmp_path):
        """Bug prevented: every run started before chunking's ``mode`` key
        was retired re-detecting — a decode of the whole source for a
        boundary set that is still current — because the persisted key
        failed validation. A ``mode`` on disk is ignored: the boundaries
        load and the phase returns REUSED."""
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True)
        _write_pts_index(work_dir)
        phase = _make_phase(work_dir, _stream())
        with fake_decode(_step_trace()):
            phase.run(dry_run=False)

        # The key every sidecar written before the retirement carries.
        sidecar_path = work_dir / "chunking.yaml"
        data = yaml.safe_load(sidecar_path.read_text(encoding="utf-8"))
        data["mode"] = "fast"
        write_yaml_atomic(sidecar_path, data)

        phase2 = _make_phase(work_dir, _stream())
        with fake_decode(_step_trace()):
            result = phase2.run(dry_run=False)

        assert FakeSceneManager.decodes == 0
        assert result.outcome == PhaseOutcome.REUSED
        assert [a.payload.frame_count for a in result.chunks] == [320, 320]
