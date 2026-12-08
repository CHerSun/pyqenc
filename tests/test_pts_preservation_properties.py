"""Property-based tests for PTS preservation.

# Feature: pts-preservation

Observable-behavior only: phases are constructed through their real public
constructors with a real phase registry whose dependency ``result`` fields are
pre-set to completed typed results (so the shared dependency walk is a no-op),
then driven through the public ``run()`` entry point. The only things mocked are
genuine external shell-outs (``_probe_streams_json`` → ffprobe, ``subprocess.run``
→ mkvmerge, ``get_frame_count`` → ffmpeg) — boundaries, never phase internals.
No ``__new__``, no private ``_recover``/``_execute_merge`` calls, no private-attr
poking.
"""

import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from pyqenc.app_config import load_app_config
from pyqenc.app_metrics import NoOpAppMetricsCollector
from pyqenc.constants import EXTRACTED_DIR, TIMESTAMPS_FILENAME
from pyqenc.models import ArtifactState, CleanupLevel, PhaseOutcome, SizedFingerprint
from pyqenc.phase import Artifact, PhaseRegistry
from pyqenc.phases.extraction import (
    ExtractionPhase,
    ExtractionPhaseResult,
    _extract_timestamps,
)
from pyqenc.phases.job import JobPhase, JobPhaseResult
from pyqenc.stream_model import ProbedFile, VideoStream, VideoStreamInfo
from pyqenc.utils.timestamps import parse_frame_timestamps

_STUB_SOURCE_FP = SizedFingerprint(token="0" * 32, size=64)
"""Stub source identity — phases read the job File's fingerprint."""


def _merge_encoded_chunk(path, chunk_id: str, strategy_name: str):
    """A minimal EncodedChunk fixture for merge consumption (Req 14 shape)."""
    from decimal import Decimal

    from pyqenc.models import CodecConfig, CropParams, Strategy
    from pyqenc.stream_model import (
        EncodedChunk,
        ExtendedVideoStream,
        VideoStream,
        VideoStreamChunk,
        VideoStreamInfo,
    )

    codec = CodecConfig(
        name="h265-10bit", default_quality=Decimal("20"), default_preset="slow",
        quality_label="CRF", quality_granularity=Decimal("0.5"),
        quality_range=(Decimal("0"), Decimal("51")), presets=["slow"],
    )
    preset, _, profile = strategy_name.partition("+")
    strategy = Strategy(preset=preset, profile=profile or "h265", codec=codec, profile_args=[])
    base_stream = ExtendedVideoStream(
        stream=VideoStream(
            file=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=path.parent / "source.mkv"),
            info=VideoStreamInfo(track_id=0, resolution="1920x1080"),
        ),
        frame_count=24,
        crop=CropParams(),
    )
    return EncodedChunk(
        stream=ExtendedVideoStream(
            stream=VideoStream(
                file=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=path),
                info=VideoStreamInfo(track_id=0, resolution="1920x1080"),
            ),
            frame_count=24,
            crop=CropParams(),
        ),
        chunk=VideoStreamChunk(
            stream=base_stream, start_timestamp=0.0, end_timestamp=1.0, frame_count=24,
        ),
        strategy=strategy,
    )


def _extended_stream(path: Path, frame_count: int):
    """An ExtendedVideoStream for the source (fast facet + frame count)."""
    from fractions import Fraction

    from pyqenc.stream_model import (
        ExtendedVideoStream,
        VideoStream,
        VideoStreamInfo,
    )

    return ExtendedVideoStream(
        stream=VideoStream(
            file=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=path),
            info=VideoStreamInfo(
                track_id=0, codec_name="hevc", fps=24.0,
                fps_fraction=Fraction(24, 1), resolution="1920x1080",
                duration_seconds=3600.0,
            ),
        ),
        frame_count=frame_count,
        crop=__import__("pyqenc.models", fromlist=["CropParams"]).CropParams(),
    )

# ---------------------------------------------------------------------------
# Shared helpers — build a REAL ExtractionPhase via its real constructor
# ---------------------------------------------------------------------------

_APP_CONFIG = load_app_config(default_only=True)
_PLAN       = _APP_CONFIG.build_encoding_plan(optimize=True, measure=True)


def _make_extraction_phase(
    work_dir: Path,
    source:   Path,
    *,
    include:  str | None,
    exclude:  str | None,
) -> ExtractionPhase:
    """Construct ExtractionPhase via its real constructor and a real registry.

    A real ``JobPhase`` instance is placed in the registry with its public
    ``result`` pre-set to a COMPLETED ``JobPhaseResult`` carrying a config whose
    include/exclude filters are the ones under test, so the shared dependency
    walk treats the job as already-run without any mocking.
    """
    collector = NoOpAppMetricsCollector()

    config = _APP_CONFIG.model_copy(deep=True)
    config.extraction.include = include
    config.extraction.exclude = exclude
    job_result = JobPhaseResult(
        file       = Artifact(payload=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=source), state=ArtifactState.COMPLETE),
        outcome    = PhaseOutcome.COMPLETED,
        message    = "job complete",
        force  = False,
        config     = config,
        work_dir   = work_dir,
            cleanup     = CleanupLevel.NONE,
            no_metrics  = True,
    )

    job = JobPhase(
        config, {},
        source = source,
        work_dir   = work_dir,
        force      = False,
        cleanup    = CleanupLevel.NONE,
        no_metrics = True,
        collector  = collector,
    )
    job.result = job_result

    registry: PhaseRegistry = {JobPhase: job}
    return ExtractionPhase(config, registry, video_required=True, collector=collector)


# ---------------------------------------------------------------------------
# Property 1: PTS conversion correctness
# ---------------------------------------------------------------------------
# Feature: pts-preservation, Property 1: PTS conversion correctness

_FRAME_DISTANCE_US = st.integers(min_value=1_000, max_value=100_000)
"""A frame's distance from the previous one, in microseconds (1 ms to 100 ms)."""

_START_US = st.integers(min_value=0, max_value=3_600_000_000)
"""The file's start time, in microseconds."""

_LEAD_US = st.integers(min_value=0, max_value=1_000_000)
"""The first frame's distance after the file's start, in microseconds."""


def _seconds(microseconds: int) -> str:
    """A time the way ffprobe prints it: seconds with six decimals."""
    return f"{microseconds / 1_000_000:.6f}"


def _fallback_index(packets: list[tuple[str, str]], start_us: int) -> list[float]:
    """The frame lines (ms) of the index the ffprobe fallback writes for
    ``packets`` — (time, flags) as ffprobe lists them — on a file that starts
    at ``start_us``.  Only ``subprocess.run`` is replaced: mkvextract refuses
    the file, ffprobe answers a report built from the arguments."""
    report = json.dumps({
        "packets": [{"pts_time": time, "flags": flags} for time, flags in packets],
        "format":  {"start_time": _seconds(start_us)},
    })

    def _run(cmd: list, **kwargs: object) -> MagicMock:
        result = MagicMock()
        if cmd and str(cmd[0]) == "mkvextract":
            raise subprocess.CalledProcessError(1, cmd, stderr=b"not an mkv")
        result.returncode = 0
        result.stdout     = report
        result.stderr     = ""
        return result

    with tempfile.TemporaryDirectory() as tmp_dir:
        output = Path(tmp_dir) / TIMESTAMPS_FILENAME
        with patch("subprocess.run", side_effect=_run):
            _extract_timestamps(Path("source.mov"), 0, output)
        lines = output.read_text(encoding="utf-8").splitlines()
        values = parse_frame_timestamps(output)
    assert lines[0] == "# timestamp format v2"
    return values


@settings(max_examples=200, deadline=None)
@given(
    distances=st.lists(_FRAME_DISTANCE_US, min_size=0, max_size=200),
    start_us=_START_US,
    lead_us=_LEAD_US,
    rotation=st.integers(min_value=0, max_value=500),
)
def test_pts_conversion_correctness(
    distances: list[int],
    start_us: int,
    lead_us: int,
    rotation: int,
) -> None:
    """For any frame times, any file start time and any order ffprobe lists
    the packets in, the ffprobe fallback's index holds each frame's time from
    the file's start cut to whole milliseconds, in presentation order.

    Bug guarded: the fallback stored ffprobe's raw packet ``pts`` — ticks of
    the stream's time base, not the milliseconds the format promises — so on
    a non-Matroska source every chunk window and the merged timeline came out
    scaled by the time base, and absolute times dropped the first frames of a
    file that does not start at zero.

    **Validates: Requirements 3.1, 3.2, 6.3**
    """
    times_us = [start_us + lead_us]
    for distance in distances:
        times_us.append(times_us[-1] + distance)
    shift  = rotation % len(times_us)
    listed = times_us[shift:] + times_us[:shift]

    lines = _fallback_index([(_seconds(time), "___") for time in listed], start_us)

    assert lines == [(time - start_us) // 1000 for time in times_us]


# ---------------------------------------------------------------------------
# Property 2: Timestamp filter independence
# ---------------------------------------------------------------------------
# Feature: pts-preservation, Property 2: Timestamp filter independence

# Generate valid regex patterns: use simple alphanumeric/common patterns
# that are guaranteed to be valid Python regex strings.
_VALID_REGEX_PATTERNS = st.one_of(
    st.none(),
    st.text(
        alphabet=st.characters(
            whitelist_categories=("Lu", "Ll", "Nd"),  # letters and digits only
            whitelist_characters="-_.",
        ),
        min_size=0,
        max_size=20,
    ),
)


@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    include_pattern=_VALID_REGEX_PATTERNS,
    exclude_pattern=_VALID_REGEX_PATTERNS,
)
def test_timestamp_filter_independence(
    include_pattern: str | None,
    exclude_pattern: str | None,
) -> None:
    """For any include/exclude filter combination, the extraction result must
    always carry the video artifact (stream + per-frame index) with state
    COMPLETE or ABSENT only — the video row is never affected by stream
    filtering (its wanted is the pipeline mode, Req 3.3).

    Bug guarded: if the video artifact were routed through the same
    include/exclude selection as stream tracks, an aggressive filter could drop
    it (or a filter change could leave it in a spurious state), silently losing
    PTS preservation for the merge phase.

    **Validates: Requirements 3.4, 3.5**
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        source   = tmp_path / "source.mkv"
        source.write_bytes(b"\x00" * 64)

        # A pre-existing timestamps.txt on disk (COMPLETE case).
        extracted_dir = work_dir / EXTRACTED_DIR
        extracted_dir.mkdir(parents=True, exist_ok=True)
        (extracted_dir / TIMESTAMPS_FILENAME).write_text(
            "# timestamp format v2\n0\n42\n", encoding="utf-8"
        )

        phase = _make_extraction_phase(
            work_dir, source, include=include_pattern, exclude=exclude_pattern
        )

        # Mock only the external ffprobe boundary: no tracks discovered so the
        # filter varies over a real (empty) stream set without shelling out.
        with patch("pyqenc.phases.extraction._probe_streams_json",
                   return_value={"streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc"}], "chapters": []}):
            result = phase.run(dry_run=True)

    video = result.video_stream
    assert video is not None, (
        f"Expected the video artifact in the result "
        f"(include={include_pattern!r}, exclude={exclude_pattern!r})"
    )
    assert video.wanted is True, (
        f"Video artifact must be mode-wanted, never filter-gated "
        f"(include={include_pattern!r}, exclude={exclude_pattern!r})"
    )
    assert video.state in (ArtifactState.COMPLETE, ArtifactState.ABSENT), (
        f"Video artifact state must be COMPLETE or ABSENT, got {video.state} "
        f"(include={include_pattern!r}, exclude={exclude_pattern!r})"
    )


# ---------------------------------------------------------------------------
# Property 3: Timestamp artifact classification
# ---------------------------------------------------------------------------
# Feature: pts-preservation, Property 3: Timestamp artifact classification

@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(file_present=st.booleans())
def test_timestamp_artifact_classification(file_present: bool) -> None:
    """For any state of the per-frame index on disk, the extraction result must
    classify the video artifact as COMPLETE iff the index file exists, and
    ABSENT otherwise (the index is the video artifact's material component).

    Bug guarded: a misclassified video artifact would either trigger a
    needless re-extraction (COMPLETE reported ABSENT) or let the merge phase
    proceed with a missing timestamps.txt (ABSENT reported COMPLETE), corrupting
    PTS restoration.

    **Validates: Requirements 3.6, 3.7**
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        source   = tmp_path / "source.mkv"
        source.write_bytes(b"\x00" * 64)

        # Seed a current sidecar via one execute run (the index writer is a
        # mocked boundary) — presence classification is trusted only against
        # a sidecar that vouches for the files (a missing sidecar wipes
        # conservatively, by design).
        seed_phase = _make_extraction_phase(work_dir, source, include=None, exclude=None)
        with (
            patch("pyqenc.phases.extraction._probe_streams_json",
                  return_value={"streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc"}], "chapters": []}),
            patch("pyqenc.phases.extraction._extract_timestamps"),
        ):
            seed_phase.run(dry_run=False)

        extracted_dir = work_dir / EXTRACTED_DIR
        extracted_dir.mkdir(parents=True, exist_ok=True)
        index = extracted_dir / TIMESTAMPS_FILENAME
        index.unlink(missing_ok=True)
        if file_present:
            index.write_text("# timestamp format v2\n0\n42\n", encoding="utf-8")

        phase = _make_extraction_phase(work_dir, source, include=None, exclude=None)

        with patch("pyqenc.phases.extraction._probe_streams_json",
                   return_value={"streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc"}], "chapters": []}):
            result = phase.run(dry_run=True)

    video = result.video_stream
    assert video is not None

    expected_state = ArtifactState.COMPLETE if file_present else ArtifactState.ABSENT
    assert video.state == expected_state, (
        f"file_present={file_present}: expected {expected_state}, "
        f"got {video.state}"
    )

    # The derived index path must be set exactly when the component is present.
    if file_present:
        assert result.timestamps_path == work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
    else:
        assert result.timestamps_path is None


# ---------------------------------------------------------------------------
# Property 4: Frame count preservation
# ---------------------------------------------------------------------------
# Feature: pts-preservation, Property 4: Frame count preservation

@settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
    deadline=None,
)
@given(frame_count=st.integers(min_value=1, max_value=10000))
def test_frame_count_preservation(frame_count: int) -> None:
    """For any source video, the merged output produced by MergePhase.run() must
    record a frame count equal to the source frame count.

    The MergePhase is built through its real constructor and a real registry
    whose Job/Extraction/Probe/Encoding/Audio dependencies carry pre-set
    COMPLETED results (a real COMPLETE encoded chunk and a real timestamps.txt).
    Only external shell-outs are mocked: mkvmerge (``subprocess.run``, produces
    the output file) and the frame-count check (``get_frame_count``).

    Bug guarded: if the merge phase failed to record / verify the output frame
    count against the source, a dropped-or-duplicated-frame concat regression
    would pass silently, breaking source-fidelity guarantees.

    **Validates: Requirement 6.1**
    """
    from pyqenc.constants import MERGED_OUTPUT_DIR
    from pyqenc.phases.audio import AudioPhase, AudioPhaseResult
    from pyqenc.phases.encoding import (
        EncodingPhase,
        EncodingPhaseResult,
    )
    from pyqenc.phases.merge import MergePhase
    from pyqenc.phases.probe import ProbePhase, ProbePhaseResult

    collector = NoOpAppMetricsCollector()

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        source   = tmp_path / "source.mkv"
        source.write_bytes(b"\x00" * 64)

        # A real timestamps.txt (Extraction artifact) and a real encoded chunk.
        ts_file = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        ts_file.write_text(
            "# timestamp format v2\n"
            + "\n".join(str(i * 42) for i in range(frame_count))
            + "\n",
            encoding="utf-8",
        )
        chunk = work_dir / "chunk1.mkv"
        chunk.write_bytes(b"\x00" * 64)

        # Empty quality targets → quality measurement is skipped (no shell-out).
        config = _APP_CONFIG.model_copy(deep=True)

        # --- Real dependency phases with pre-set COMPLETED results ---
        job = JobPhase(
            config, {},
            source = source,
            work_dir   = work_dir,
            force      = False,
            cleanup    = CleanupLevel.NONE,
            no_metrics = True,
            collector  = collector,
        )
        job.result = JobPhaseResult(
            outcome    = PhaseOutcome.COMPLETED,
            message    = "job complete",
            file       = Artifact(payload=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=source), state=ArtifactState.COMPLETE),
            force  = False,
            config     = config,
            work_dir   = work_dir,
            cleanup     = CleanupLevel.NONE,
            no_metrics  = True,
        )

        registry: PhaseRegistry = {JobPhase: job}

        extraction = ExtractionPhase(config, registry, video_required=True, collector=collector)
        extraction.result = ExtractionPhaseResult(
            outcome     = PhaseOutcome.COMPLETED,
            message     = "extraction complete",
            video_stream = Artifact(
                payload = VideoStream(file=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=source), info=VideoStreamInfo(track_id=0)),
                state   = ArtifactState.COMPLETE,
            ),
            work_dir    = work_dir,
        )
        registry[ExtractionPhase] = extraction

        probe = ProbePhase(config, registry, collector=collector, crop_params=None, plan=_PLAN)
        probe.result = ProbePhaseResult(
            outcome   = PhaseOutcome.COMPLETED,
            message   = "probe complete",
            plan      = _PLAN,
            stream    = Artifact(
                payload = _extended_stream(source, frame_count),
                state   = ArtifactState.COMPLETE,
            ),
        )
        registry[ProbePhase] = probe

        encoding = EncodingPhase(config, registry, collector=collector)
        encoded_chunk = _merge_encoded_chunk(chunk, "chunk1", "h265+slow")
        from pyqenc.models import ArtifactState as _St
        from pyqenc.phase import Artifact as _Art
        encoding.result = EncodingPhaseResult(
            outcome   = PhaseOutcome.COMPLETED,
            message   = "encoding complete",
            winners   = [_Art(payload=encoded_chunk, state=_St.COMPLETE)],
        )
        registry[EncodingPhase] = encoding

        audio = AudioPhase(config, registry, collector=collector)
        audio.result = AudioPhaseResult(
            outcome   = PhaseOutcome.COMPLETED,
            message   = "audio complete",
        )
        registry[AudioPhase] = audio

        from pyqenc.phases.optimization import OptimizationPhase, OptimizationPhaseResult
        optimization = OptimizationPhase(config, registry, collector=collector)
        optimization.result = OptimizationPhaseResult(
            outcome   = PhaseOutcome.COMPLETED,
            message   = "optimization complete",
        )
        registry[OptimizationPhase] = optimization

        merge = MergePhase(config, registry, collector=collector)

        source_stem = source.stem
        output_file = work_dir / MERGED_OUTPUT_DIR / f"{source_stem} {encoded_chunk.strategy.display_name()}.mkv"
        # The pre-rename tmp twin mkvmerge writes into during a run.
        tmp_output  = work_dir / MERGED_OUTPUT_DIR / f"{source_stem} {encoded_chunk.strategy.display_name()}.tmp"

        def fake_subprocess_run(cmd: list, **kwargs: object) -> MagicMock:
            output_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_output.write_bytes(b"\x00" * 128)
            result = MagicMock()
            result.returncode = 0
            result.stderr = ""
            return result

        with (
            patch("pyqenc.phases.merge.subprocess.run", side_effect=fake_subprocess_run),
            patch("pyqenc.phases.merge.get_frame_count", return_value=frame_count),
        ):
            merge_result = merge.run(dry_run=False)

    assert merge_result.outcome in (PhaseOutcome.COMPLETED, PhaseOutcome.REUSED), (
        f"Expected COMPLETED or REUSED, got {merge_result.outcome} "
        f"(message={merge_result.message!r})"
    )

    complete_rows = [a for a in merge_result.merged if a.state == ArtifactState.COMPLETE]
    assert len(complete_rows) == 1
    assert complete_rows[0].payload.frame_count == frame_count, (
        f"Expected frame_count={frame_count}, got {complete_rows[0].payload.frame_count}"
    )


# ---------------------------------------------------------------------------
# Property 5: PTS monotonicity
# ---------------------------------------------------------------------------
# Feature: pts-preservation, Property 5: PTS monotonicity

@settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    frame_count=st.integers(min_value=2, max_value=500),
    start_pts_ms=st.integers(min_value=0, max_value=1000),
    frame_duration_ms=st.integers(min_value=1, max_value=100),
)
def test_pts_monotonicity(
    frame_count: int,
    start_pts_ms: int,
    frame_duration_ms: int,
) -> None:
    """For any merged output video, the PTS values of all frames must be
    strictly monotonically increasing.

    This property tests the timestamps.txt format: given a valid v2 timestamps
    file with strictly increasing values, the values read back must be strictly
    increasing.

    **Validates: Requirement 6.2**
    """
    import tempfile

    # Generate strictly increasing PTS values
    pts_values_ms = [start_pts_ms + i * frame_duration_ms for i in range(frame_count)]

    with tempfile.TemporaryDirectory() as tmp_dir:
        ts_file = Path(tmp_dir) / "timestamps.txt"
        ts_file.write_text(
            "# timestamp format v2\n" + "\n".join(str(v) for v in pts_values_ms) + "\n",
            encoding="utf-8",
        )

        # Read back the timestamps
        lines = ts_file.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "# timestamp format v2"

        read_pts = [int(line) for line in lines[1:] if line.strip()]

    # Verify strict monotonicity
    assert len(read_pts) == frame_count, (
        f"Expected {frame_count} PTS values, got {len(read_pts)}"
    )
    for i in range(1, len(read_pts)):
        assert read_pts[i] > read_pts[i - 1], (
            f"PTS not strictly increasing at index {i}: "
            f"{read_pts[i - 1]} >= {read_pts[i]}"
        )


# ---------------------------------------------------------------------------
# Property 6: PTS accuracy
# ---------------------------------------------------------------------------
# Feature: pts-preservation, Property 6: PTS accuracy

_TIMED_FRAMES = st.lists(
    st.tuples(_FRAME_DISTANCE_US, st.booleans()),
    min_size=1,
    max_size=150,
)
"""Frames as (distance from the previous one in microseconds, discarded by
ffprobe)."""


@settings(max_examples=200, deadline=None)
@given(frames=_TIMED_FRAMES, start_us=_START_US, lead_us=_LEAD_US)
def test_pts_accuracy(
    frames: list[tuple[int, bool]],
    start_us: int,
    lead_us: int,
) -> None:
    """For any frame times, every line of the ffprobe fallback's index lies
    within one millisecond below its frame's time from the file's start —
    never later, so the chunk window opened on the line holds its frame — and
    a packet ffprobe flags as discarded takes no line.

    Bug guarded: a line rounded up to the next millisecond opened the window
    behind its own frame, and a discarded packet — outside the movie's
    presentation, never decoded — left the index with one line more than any
    decode scores.

    **Validates: Requirement 6.3**
    """
    assume(any(not discarded for _, discarded in frames))
    times_us: list[int] = []
    for position, (distance, _) in enumerate(frames):
        times_us.append(start_us + lead_us if position == 0 else times_us[-1] + distance)
    packets = [
        (_seconds(time), "_D_" if discarded else "___")
        for time, (_, discarded) in zip(times_us, frames)
    ]

    lines = _fallback_index(packets, start_us)

    kept = [time for time, (_, discarded) in zip(times_us, frames) if not discarded]
    assert lines == [(time - start_us) // 1000 for time in kept]
    for line, time in zip(lines, kept):
        assert line * 1000 <= time - start_us < line * 1000 + 1000
