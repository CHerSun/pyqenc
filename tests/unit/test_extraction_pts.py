"""Unit tests for stream enumeration and container-artifact extraction.

Observable-behavior only. Every ExtractionPhase test constructs a REAL phase
through its public constructor and a real phase registry whose ``JobPhase``
dependency carries a pre-set COMPLETED ``JobPhaseResult`` (including the
job's ``File``), then drives the public ``run()`` entry point and asserts on
the public ``ExtractionPhaseResult``, on-disk ``extracted/`` and
``extraction.yaml``. The only things mocked are genuine external shell-outs:
``_probe_streams_json`` (ffprobe enumeration — fed canned ffprobe JSON),
``run_ffmpeg`` and ``subprocess.run`` / ``_extract_timestamps`` — boundaries,
never phase internals.

Covers:
- Enumeration: typed streams from ffprobe JSON (fps fraction, layout, forced,
  attachment detection, multi-video warning)
- Video/audio tracks are NEVER extracted (direct-from-source model)
- Subtitle / attachment / chapters extraction commands and file-trust wrapping
- ``extraction.yaml``: persisted on execute, loaded on reuse (no re-probe),
  Identity-key mismatch: fatal without --force, wipe + re-derive with it (X-2)
- Result payload: stream objects plus the interim legacy views
- ``_extract_timestamps``: the ffprobe fallback's index — whole milliseconds
  from the file's start, one line per decoded frame
"""

import json
import os
import subprocess as _subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
import yaml

from pyqenc.app_config import load_app_config
from pyqenc.app_metrics import NoOpAppMetricsCollector
from pyqenc.constants import EXTRACTED_DIR, TIMESTAMPS_FILENAME
from pyqenc.models import ArtifactState, CleanupLevel, PhaseOutcome, SizedFingerprint
from pyqenc.phase import Artifact, PhaseRegistry
from pyqenc.phases.extraction import (
    ExtractionPhase,
    _enumerate_streams,
    _extract_timestamps,
)
from pyqenc.phases.job import JobPhase, JobPhaseResult
from pyqenc.stream_model import File, ProbedFile
from pyqenc.utils.ffmpeg_runner import (
    _PROGRESS_FLAGS,
    FFmpegRequest,
    FFmpegRunResult,
    compose_command,
)
from pyqenc.utils.long_path import LongPath
from pyqenc.utils.timestamps import parse_frame_timestamps
from pyqenc.utils.yaml_utils import write_yaml_atomic

_APP_CONFIG = load_app_config(default_only=True)

_STUB_FINGERPRINT = SizedFingerprint(token="0" * 32, size=64)
"""The live source identity stub files carry (constant across a test unless
an identity-mismatch case deliberately varies it)."""


# ---------------------------------------------------------------------------
# Shared real-construction helpers
# ---------------------------------------------------------------------------




def _make_extraction_phase(
    work_dir: Path,
    source:   Path,
    *,
    include:        str | None = None,
    exclude:        str | None = None,
    video_required: bool       = True,
    materialize:    bool       = False,
    force:          bool       = False,
    source_fingerprint: SizedFingerprint | None = None,
) -> ExtractionPhase:
    """Construct a REAL ExtractionPhase via its constructor and a real registry.

    A real ``JobPhase`` is placed in the registry with its public ``result``
    pre-set to a COMPLETED ``JobPhaseResult`` carrying the config (include/
    exclude filters), the job's ``File`` (with its identity fingerprint) and
    the ``--force`` permission flag under test, so the shared dependency walk
    treats the job as already-run without any mocking of phase internals.
    """
    collector = NoOpAppMetricsCollector()

    config = _APP_CONFIG.model_copy(deep=True)
    config.extraction.include = include
    config.extraction.exclude = exclude

    fingerprint = source_fingerprint if source_fingerprint is not None else _STUB_FINGERPRINT
    job_result = JobPhaseResult(
        outcome    = PhaseOutcome.COMPLETED,
        message    = "job complete",
        file       = Artifact(payload=ProbedFile(
            path            = source,
            fingerprint     = fingerprint,
        ), state=ArtifactState.COMPLETE),
        force      = force,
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
    return ExtractionPhase(
        config, registry,
        video_required = video_required,
        materialize    = materialize,
        collector      = collector,
    )


def _make_work_and_source(tmp_path: Path) -> tuple[Path, Path]:
    """Create a work dir and a fake source video; return (work_dir, source)."""
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "source.mkv"
    source.write_bytes(b"\x00" * 64)
    return work_dir, source


# ---------------------------------------------------------------------------
# Canned ffprobe JSON (the enumeration boundary)
# ---------------------------------------------------------------------------

def _video_json(track_id: int = 0, codec: str = "hevc") -> dict:
    return {
        "index": track_id, "codec_type": "video", "codec_name": codec,
        "r_frame_rate": "24000/1001", "width": 1920, "height": 1080,
        "pix_fmt": "yuv420p10le", "duration": "5964.48", "start_time": "0.000000",
        "tags": {"language": "eng"},
    }


def _audio_json(track_id: int = 1, codec: str = "flac") -> dict:
    return {
        "index": track_id, "codec_type": "audio", "codec_name": codec,
        "channel_layout": "5.1(side)", "duration": "5964.50",
        "tags": {"language": "eng", "title": "Surround 5.1"},
    }


def _subtitle_json(track_id: int = 3, codec: str = "subrip", forced: int = 0) -> dict:
    return {
        "index": track_id, "codec_type": "subtitle", "codec_name": codec,
        "duration": "5964.48",
        "disposition": {"forced": forced},
        "tags": {"language": "eng", "title": "Full"},
    }


def _attachment_json(track_id: int = 4, filename: str = "cover.jpg") -> dict:
    """An attached-picture attachment — a video-codec stream (ffprobe keeps
    attached pics on video streams; the disposition flag is the marker)."""
    return {
        "index": track_id, "codec_type": "video", "codec_name": "mjpeg",
        "disposition": {"attached_pic": 1},
        "tags": {"filename": filename, "mimetype": "image/jpeg"},
    }


def _font_attachment_json(track_id: int = 5, filename: str = "font.ttf") -> dict:
    """A true attachment (a font): its own codec_type, no codec name, no
    attached_pic disposition — only the dedicated type reveals it."""
    return {
        "index": track_id, "codec_type": "attachment", "codec_name": None,
        "disposition": {"attached_pic": 0},
        "tags": {"filename": filename, "mimetype": "font/ttf"},
    }


def _ffprobe_json(*streams: dict, chapters: list | None = None) -> dict:
    data: dict = {"streams": list(streams)}
    if chapters is not None:
        data["chapters"] = chapters
    return data


# ---------------------------------------------------------------------------
# Enumeration (pure function on parsed ffprobe JSON)
# ---------------------------------------------------------------------------

class TestEnumerateStreams:
    def test_typed_streams_built_from_ffprobe_json(self) -> None:
        """Bug prevented: enumeration losing type-specific fast-facet fields —
        fps fraction, channel layout, forced flag, attachment filename."""
        file = File(path=LongPath("D:/media/source.mkv"))
        video, audio, subs, attachments, has_chapters = _enumerate_streams(
            _ffprobe_json(
                _video_json(), _audio_json(), _subtitle_json(), _attachment_json(),
                chapters=[{"id": 0}],
            ),
            file,
        )

        assert len(video) == 1 and video[0].info.fps_fraction == __import__("fractions").Fraction(24000, 1001)
        assert video[0].info.resolution == "1920x1080"
        assert len(audio) == 1 and audio[0].info.layout is not None
        assert audio[0].info.layout.normalized == "5.1"
        assert len(subs) == 1 and subs[0].info.is_forced is False
        assert len(attachments) == 1 and attachments[0].info.filename == "cover.jpg"
        assert has_chapters is True
        # Every stream composes the single job File.
        assert all(s.file is file for s in [*video, *audio, *subs, *attachments])

    def test_true_attachments_are_enumerated_with_mkv_ids(self) -> None:
        """Bug prevented: fonts (codec_type "attachment", no attached_pic
        disposition, non-image mimetype) silently dropped from the inventory.
        Mixed-kind attachments carry 1-based positional mkv IDs alongside
        their ffprobe track ids, and preserve mimetype/codec_type."""
        file = File(path=LongPath("src.mkv"))
        _, _, _, attachments, _ = _enumerate_streams(
            _ffprobe_json(
                _video_json(),
                _attachment_json(track_id=6, filename="cover.jpg"),
                _font_attachment_json(track_id=7, filename="font.ttf"),
            ),
            file,
        )
        assert [(a.info.track_id, a.info.attachment_id) for a in attachments] == [(6, 1), (7, 2)]
        pic, font = attachments
        assert pic.info.codec_type == "video" and pic.info.codec_name == "mjpeg"
        assert pic.info.mimetype == "image/jpeg"
        assert font.info.codec_type == "attachment" and font.info.codec_name is None
        assert font.info.mimetype == "font/ttf"

    def test_data_streams_are_skipped(self) -> None:
        file = File(path=LongPath("src.mkv"))
        video, audio, subs, attachments, has_chapters = _enumerate_streams(
            _ffprobe_json(_video_json(), {"index": 9, "codec_type": "data", "codec_name": "bin_data"}),
            file,
        )
        assert len(video) == 1 and not audio and not subs and not attachments
        assert has_chapters is False

    def test_multi_video_streams_warn(self) -> None:
        """Req 13: more than one video stream triggers a prominent warning —
        scene detection and default-selector consumers use the first."""
        import pyqenc.phases.extraction as ex_mod

        file = File(path=LongPath("src.mkv"))
        with patch.object(ex_mod.logger, "warning") as warn_mock:
            _enumerate_streams(_ffprobe_json(_video_json(0), _video_json(2)), file)

        assert any("video stream" in str(call) for call in warn_mock.call_args_list)


# ---------------------------------------------------------------------------
# 2.1  _extract_timestamps — the ffprobe fallback (the helper at its subprocess boundary)
# ---------------------------------------------------------------------------

def _ffprobe_report(packets: list[tuple[str, str]], start_time: str = "0.000000") -> str:
    """A fake ffprobe JSON report: each video packet as ffprobe lists it —
    ``pts_time`` in seconds and its flags — plus the file's start time."""
    return json.dumps({
        "packets": [{"pts_time": time, "flags": flags} for time, flags in packets],
        "format":  {"start_time": start_time},
    })


def _fallback_run(report: str) -> Callable[..., MagicMock]:
    """A ``subprocess.run`` stand-in for the index writer's shells-out:
    mkvextract refuses the file, ffprobe answers ``report``."""
    def _run(cmd: list, **kwargs: object) -> MagicMock:
        result = MagicMock()
        if cmd and str(cmd[0]) == "mkvextract":
            raise _subprocess.CalledProcessError(1, cmd, stderr=b"not an mkv")
        result.returncode = 0
        result.stdout     = report
        result.stderr     = ""
        return result

    return _run


def _fallback_index(packets: list[tuple[str, str]], start_time: str = "0.000000") -> list[float]:
    """Run the index writer on ``packets`` — (time, flags) as ffprobe lists
    them, for a file starting at ``start_time`` — and return its frame lines
    (ms) through the public parser; the header line is checked on the way."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        output = Path(tmp_dir) / TIMESTAMPS_FILENAME
        with patch("subprocess.run", side_effect=_fallback_run(_ffprobe_report(packets, start_time))):
            _extract_timestamps(Path("source.mov"), 0, output)
        assert output.read_text(encoding="utf-8").splitlines()[0] == "# timestamp format v2"
        return parse_frame_timestamps(output)


class TestExtractTimestampsFormat:
    """The ffprobe fallback of the per-frame PTS index: whole milliseconds
    counted from the file's start, one line per decoded frame, in presentation
    order.

    The implementation tries mkvextract first; these tests make it refuse the
    file, so the fallback runs on the report ffprobe gives for a non-Matroska
    container — packet times in seconds. (Its raw ``pts`` would be ticks of
    the stream's time base, which are milliseconds only on Matroska.)
    """

    _FRAMES: ClassVar[list[tuple[str, str]]] = [
        ("0.000000", "K__"),
        ("0.016667", "___"),
        ("0.033333", "___"),
        ("0.050000", "___"),
        ("0.066667", "___"),
    ]

    def test_times_are_written_as_whole_milliseconds(self) -> None:
        """Bug prevented (TODO §192): the fallback stored ffprobe's raw
        ``pts`` under a header that promises milliseconds, so every reader
        scaled a non-Matroska source's timeline by its time base — the merged
        output came out 15 times too long on a 1/15360 s file. Packet times
        read as seconds must come out as whole milliseconds."""
        assert _fallback_index(self._FRAMES) == [0.0, 16.0, 33.0, 50.0, 66.0]

    def test_fractional_milliseconds_are_cut_not_rounded(self) -> None:
        """A line must never be later than its frame: the chunk window that
        opens on the line would start after the frame and skip it — at 60 fps
        a rounded-up 17 does that to the frame at 16.667 ms."""
        assert _fallback_index([("0.016667", "___"), ("0.029000", "___")]) == [16.0, 29.0]

    def test_times_count_from_the_files_start(self) -> None:
        """Bug prevented (TODO §192): absolute container times on a file that
        does not start at zero — ffmpeg's input-side ``-ss`` counts from the
        file's start time, so the first chunk window opened behind the file's
        first frame and dropped it."""
        packets = [("0.016016", "K__"), ("0.032682", "___"), ("0.049349", "___")]
        assert _fallback_index(packets, start_time="0.016016") == [0.0, 16.0, 33.0]

    def test_a_discarded_packet_takes_no_line(self) -> None:
        """Bug prevented (TODO §192): a sample outside the movie's edit list —
        ffprobe flags it discarded and no decoder presents it — was listed as
        a frame, so the index held one line more than any decode scores and
        the content scoring refused the source."""
        packets = [("0.000000", "K__"), ("0.016667", "___"), ("0.033333", "_D_")]
        assert _fallback_index(packets) == [0.0, 16.0]

    def test_lines_follow_the_presentation_order(self) -> None:
        """ffprobe lists packets as they sit in the file — decode order for
        B-frame content; the index is in presentation order, ascending."""
        packets = [("0.033333", "___"), ("0.000000", "K__"), ("0.016667", "___")]
        assert _fallback_index(packets) == [0.0, 16.0, 33.0]

    def test_output_file_created(self, tmp_path: Path) -> None:
        output = tmp_path / TIMESTAMPS_FILENAME
        with patch("subprocess.run", side_effect=_fallback_run(_ffprobe_report(self._FRAMES))):
            _extract_timestamps(Path("source.mov"), 0, output)
        assert output.exists()

    def test_tmp_file_not_left_behind(self, tmp_path: Path) -> None:
        output = tmp_path / TIMESTAMPS_FILENAME
        with patch("subprocess.run", side_effect=_fallback_run(_ffprobe_report(self._FRAMES))):
            _extract_timestamps(Path("source.mov"), 0, output)
        assert not (tmp_path / "timestamps.tmp").exists()

    def test_ffprobe_failure_propagates_and_leaves_no_index(self, tmp_path: Path) -> None:
        """ffprobe failing is fatal for the index: the process error is
        re-raised and no file is written — the video row reports the failure
        instead of a reader finding a missing or half-written index."""
        output = tmp_path / TIMESTAMPS_FILENAME

        def _failing_run(cmd: list, **kwargs: object) -> MagicMock:
            if cmd and str(cmd[0]) == "mkvextract":
                raise _subprocess.CalledProcessError(1, cmd, stderr=b"not an mkv")
            raise _subprocess.CalledProcessError(2, cmd, stderr="ffprobe broke")

        with (
            patch("subprocess.run", side_effect=_failing_run),
            pytest.raises(_subprocess.CalledProcessError),
        ):
            _extract_timestamps(Path("source.mov"), 0, output)
        assert not output.exists()

    def test_a_packet_without_a_time_fails_and_leaves_no_index(self, tmp_path: Path) -> None:
        """A report with no readable frame time must not become an index: a
        file with invented times is worse than none. The failure is the
        phase's typed row error (``ValueError``), naming the source."""
        output = tmp_path / TIMESTAMPS_FILENAME
        report = json.dumps({"packets": [{"flags": "K__"}], "format": {"start_time": "0.000000"}})
        with (
            patch("subprocess.run", side_effect=_fallback_run(report)),
            pytest.raises(ValueError, match="frame times"),
        ):
            _extract_timestamps(Path("source.mov"), 0, output)
        assert not output.exists()


# ---------------------------------------------------------------------------
# Command-capture harness — drive a REAL phase through run(dry_run=False)
# ---------------------------------------------------------------------------

def _run_and_capture(
    tmp_path:  Path,
    ffprobe_data: dict,
    *,
    subprocess_side_effect: Callable[..., object] | None = None,
    make_outputs: bool = True,
):
    """Drive a REAL ExtractionPhase.run(dry_run=False) with canned ffprobe JSON.

    Returns ``(ffmpeg_cmds, subprocess_cmds, work_dir, source)`` where
    ``ffmpeg_cmds`` holds composed launch argvs in call order.

    External boundaries patched: ``_probe_streams_json`` (canned JSON),
    ``run_ffmpeg`` (composed-argv sink), ``_extract_timestamps`` (own boundary),
    and — when a side effect is given — ``subprocess.run`` (chapters path).
    """
    work_dir, source = _make_work_and_source(tmp_path)
    phase = _make_extraction_phase(work_dir, source)

    ffmpeg_cmds:     list[list[str]] = []
    subprocess_cmds: list[list] = []

    def fake_run_ffmpeg(request: FFmpegRequest, **kwargs: object) -> FFmpegRunResult:
        ffmpeg_cmds.append([str(a) for a in compose_command(request)[0]])
        result = MagicMock()
        result.success = True
        result.returncode = 0
        result.stderr_lines = []
        result.frame_count = None
        if make_outputs and request.output is not None:
            request.output.parent.mkdir(parents=True, exist_ok=True)
            request.output.write_bytes(b"x" * 16)
        if make_outputs:
            # -dump_attachment targets write directly (not muxer outputs).
            for inp in request.inputs:
                for j, arg in enumerate(inp.pre_input_args):
                    if str(arg).startswith("-dump_attachment"):
                        target = Path(os.fspath(inp.pre_input_args[j + 1]))
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(b"x" * 16)
        return result

    def default_subprocess(cmd: list, **kwargs: object) -> MagicMock:
        subprocess_cmds.append(list(cmd))
        if str(cmd[0]) == "mkvextract" and "attachments" in cmd:
            # Success including outputs: materialize each "N:<target>" pair.
            for token in cmd[cmd.index("attachments") + 1:]:
                Path(str(token).split(":", 1)[1]).write_bytes(b"x" * 16)
        result = MagicMock()
        result.returncode = 0
        result.stdout     = ""
        result.stderr     = ""
        return result

    def recording_subprocess(cmd: list, **kwargs: object) -> object:
        effect = subprocess_side_effect
        assert effect is not None  # sp_effect chose the recording wrapper only when set
        subprocess_cmds.append(list(cmd))
        return effect(cmd, **kwargs)

    sp_effect = recording_subprocess if subprocess_side_effect is not None else default_subprocess

    with (
        patch("pyqenc.phases.extraction._probe_streams_json", return_value=ffprobe_data),
        patch("pyqenc.phases.extraction.run_ffmpeg", side_effect=fake_run_ffmpeg),
        patch("pyqenc.phases.extraction._extract_timestamps"),
        patch("subprocess.run", side_effect=sp_effect),
    ):
        phase.run(dry_run=False)

    return ffmpeg_cmds, subprocess_cmds, work_dir, source


# ---------------------------------------------------------------------------
# Direct-from-source: video/audio are never extracted
# ---------------------------------------------------------------------------

class TestNoVideoAudioExtraction:
    def test_video_and_audio_produce_no_ffmpeg_commands(self, tmp_path: Path) -> None:
        """Req 7.4: video and audio tracks are never copied to extracted/ —
        the phase extracts only container artifacts."""
        ffmpeg_cmds, _, work_dir, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _audio_json()),
        )
        assert ffmpeg_cmds == [], f"Unexpected extraction commands: {ffmpeg_cmds}"
        extracted = list((work_dir / EXTRACTED_DIR).glob("*")) if (work_dir / EXTRACTED_DIR).exists() else []
        assert extracted == [], f"Unexpected extracted files: {extracted}"

    def test_result_carries_streams_and_legacy_views(self, tmp_path: Path) -> None:
        """ExtractionPhaseResult exposes the stream objects; the interim
        legacy views derive from them and point at the SOURCE."""
        work_dir, source = _make_work_and_source(tmp_path)
        phase = _make_extraction_phase(work_dir, source)
        with (
            patch("pyqenc.phases.extraction._probe_streams_json",
                  return_value=_ffprobe_json(_video_json(), _audio_json())),
        ):
            result = phase.run(dry_run=True)

        assert result.video_stream is not None
        assert result.video_stream.payload.info.fps_fraction is not None
        assert len(result.audio_streams) == 1
        assert result.audio_streams[0].payload.info.layout is not None
        # Stream objects compose the job File — path is the source.
        assert result.video_stream.payload.file.path == File(path=source).path


# ---------------------------------------------------------------------------
# Golden composed argv — subtitle and attachment call sites
# ---------------------------------------------------------------------------

class TestExtractionCommandGolden:
    """Pin the full composed argv for the remaining extraction call sites."""

    def test_text_subtitle_copy_golden(self, tmp_path: Path) -> None:
        """Text subtitles: selector from as_input, single srt muxer for the
        .tmp output, file name owned by the stream class."""
        ffmpeg_cmds, _, work_dir, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _subtitle_json(track_id=3)),
        )
        sub_cmds = [c for c in ffmpeg_cmds if "-map" in c and c[c.index("-map") + 1] == "0:3"]
        assert sub_cmds, f"Expected a subtitle extraction command: {ffmpeg_cmds}"
        out_tmp = work_dir / EXTRACTED_DIR / "#3 (subtitle-subrip) lang=eng title=Full.tmp"
        assert sub_cmds[0] == [
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-i", str(work_dir.parent / "source.mkv"),
            "-map", "0:3",
            "-c", "copy",
            "-map_chapters", "-1",
            "-f", "srt", str(out_tmp),
        ]

    def test_attachment_mkvextract_batch_golden(self, tmp_path: Path) -> None:
        """Attachments extract as ONE mkvextract call — the mkv numbering
        space (1-based positional, not the ffprobe index), every absent
        attachment as an ``N:<tmp>`` pair in that single call."""
        ffmpeg_cmds, subprocess_cmds, work_dir, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _attachment_json(track_id=6)),
        )
        tmp_target = work_dir / EXTRACTED_DIR / "#6 (attachment-mjpeg) filename=cover.tmp"
        recorded = [[str(a) for a in cmd] for cmd in subprocess_cmds]
        assert recorded == [[
            "mkvextract", str(work_dir.parent / "source.mkv"),
            "attachments", f"1:{tmp_target}",
        ]], f"Unexpected mkvextract calls: {subprocess_cmds}"
        assert ffmpeg_cmds == [], "primary success must not reach the ffmpeg fallback"
        final = work_dir / EXTRACTED_DIR / "#6 (attachment-mjpeg) filename=cover.jpg"
        assert final.exists() and final.stat().st_size > 0

    def test_attachment_mkvextract_batches_all_attachments(self, tmp_path: Path) -> None:
        """Multiple attachments (mixed kinds) land in one call as successive
        ID:target pairs — IDs are 1-based positions, not track ids."""
        _, subprocess_cmds, work_dir, _ = _run_and_capture(
            tmp_path, _ffprobe_json(
                _video_json(),
                _attachment_json(track_id=6, filename="cover.jpg"),
                _font_attachment_json(track_id=7, filename="font.ttf"),
            ),
        )
        extracted = work_dir / EXTRACTED_DIR
        recorded = [[str(a) for a in cmd] for cmd in subprocess_cmds]
        assert recorded == [[
            "mkvextract", str(work_dir.parent / "source.mkv"),
            "attachments",
            f"1:{extracted / '#6 (attachment-mjpeg) filename=cover.tmp'}",
            f"2:{extracted / '#7 (attachment-font) filename=font.tmp'}",
        ]]

    def test_attachment_fallback_stream_copy_golden(self, tmp_path: Path) -> None:
        """Attached pictures fall back to a byte-faithful ``-c copy -f data``
        stream copy when mkvextract fails (non-MKV source) — the runner's
        .tmp-then-rename protocol carries the file-trust rule."""
        def _mkvextract_fails(cmd: list, **kwargs: object) -> MagicMock:
            raise _subprocess.CalledProcessError(2, cmd, stderr=b"not a Matroska file")

        ffmpeg_cmds, _, work_dir, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _attachment_json(track_id=4)),
            subprocess_side_effect=_mkvextract_fails,
        )
        out_tmp = work_dir / EXTRACTED_DIR / "#4 (attachment-mjpeg) filename=cover.tmp"
        assert ffmpeg_cmds == [[
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-i", str(work_dir.parent / "source.mkv"),
            "-map", "0:4",
            "-c", "copy",
            "-map_chapters", "-1",
            "-f", "data", str(out_tmp),
        ]], f"Unexpected fallback commands: {ffmpeg_cmds}"

    def test_attachment_fallback_dump_golden(self, tmp_path: Path) -> None:
        """True attachments (fonts) fall back to the input-side
        ``-dump_attachment`` option — stream copy yields an empty file for
        them; the dump writes directly, so the .tmp sibling is the target."""
        def _mkvextract_fails(cmd: list, **kwargs: object) -> MagicMock:
            raise _subprocess.CalledProcessError(2, cmd, stderr=b"not a Matroska file")

        ffmpeg_cmds, _, work_dir, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _font_attachment_json(track_id=5)),
            subprocess_side_effect=_mkvextract_fails,
        )
        tmp_target = work_dir / EXTRACTED_DIR / "#5 (attachment-font) filename=font.tmp"
        assert ffmpeg_cmds == [[
            "ffmpeg", *_PROGRESS_FLAGS, "-y",
            "-dump_attachment:5", str(tmp_target),
            "-i", str(work_dir.parent / "source.mkv"),
            "-map_chapters", "-1",
            "-f", "null", "-",
        ]], f"Unexpected fallback commands: {ffmpeg_cmds}"
        final = work_dir / EXTRACTED_DIR / "#5 (attachment-font) filename=font.ttf"
        assert final.exists() and final.stat().st_size > 0

    def test_bitmap_subtitle_stays_on_matroska_muxer(self, tmp_path: Path) -> None:
        ffmpeg_cmds, _, _, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _subtitle_json(track_id=5, codec="hdmv_pgs_subtitle")),
        )
        sub_cmds = [c for c in ffmpeg_cmds if "-map" in c and c[c.index("-map") + 1] == "0:5"]
        assert sub_cmds
        muxers = [sub_cmds[0][i + 1] for i, a in enumerate(sub_cmds[0]) if a == "-f"]
        assert muxers == ["matroska"]


# ---------------------------------------------------------------------------
# Subtitle / chapters dispatch
# ---------------------------------------------------------------------------

class TestSubtitleChaptersDispatch:
    def test_chapters_fall_back_to_ffprobe_xml(self, tmp_path: Path) -> None:
        """Chapter extraction falls back to ffprobe -show_chapters xml when
        mkvextract is unavailable (subprocess boundary)."""

        def _sp(cmd: list, **kwargs: object) -> MagicMock:
            result = MagicMock()
            if cmd and str(cmd[0]) == "mkvextract":
                raise _subprocess.CalledProcessError(1, cmd, stderr=b"not an mkv")
            result.returncode = 0
            result.stdout     = "<chapters/>"
            result.stderr     = ""
            return result

        _, subprocess_cmds, _, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), chapters=[{"id": 0}]),
            subprocess_side_effect=_sp,
        )
        ffprobe_calls = [c for c in subprocess_cmds if c and str(c[0]) == "ffprobe" and "-show_chapters" in c]
        assert ffprobe_calls, f"Expected ffprobe chapters fallback: {subprocess_cmds}"
        flat = [str(a) for a in ffprobe_calls[0]]
        assert "-print_format" in flat and flat[flat.index("-print_format") + 1] == "xml"

    def test_subtitles_use_run_ffmpeg_never_mkvextract(self, tmp_path: Path) -> None:
        """Subtitle tracks extract through the unified runner, never mkvextract."""
        ffmpeg_cmds, subprocess_cmds, _, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _subtitle_json(track_id=2)),
        )
        assert any("-map" in c for c in ffmpeg_cmds)
        assert not [c for c in subprocess_cmds if c and str(c[0]) == "mkvextract"]


# ---------------------------------------------------------------------------
# extraction.yaml — persistence, reuse without re-probe, identity mismatch
# ---------------------------------------------------------------------------

class TestExtractionSidecarLifecycle:
    def test_sidecar_persisted_on_execute(self, tmp_path: Path) -> None:
        """A fresh run writes extraction.yaml with the stream inventory
        (info slices + the source identity key)."""
        _, _, work_dir, _ = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _audio_json(), _subtitle_json()),
        )
        data = yaml.safe_load((work_dir / "extraction.yaml").read_text(encoding="utf-8"))
        assert set(data) == {"source", "streams", "chapters"}
        assert data["source"] == str(_STUB_FINGERPRINT)
        assert data["chapters"] is False
        assert data["streams"]["video"]["fps_fraction"] == [24000, 1001]
        assert len(data["streams"]["audio"]) == 1
        assert data["streams"]["subtitles"][0]["track_id"] == 3

    def test_reuse_run_loads_sidecar_without_ffprobe(self, tmp_path: Path) -> None:
        """Bug prevented: the every-run ffprobe re-probe — a matching sidecar
        must be loaded instead."""
        _, _, work_dir, source = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json(), _audio_json()),
        )
        assert (work_dir / "extraction.yaml").exists()

        phase = _make_extraction_phase(work_dir, source)
        with (
            patch("pyqenc.phases.extraction._probe_streams_json") as probe_mock,
        ):
            result = phase.run(dry_run=True)

        probe_mock.assert_not_called()
        assert result.video_stream is not None
        assert result.video_stream.payload.info.codec_name == "hevc"
        assert len(result.audio_streams) == 1

    def test_identity_mismatch_fatals_without_permission(self, tmp_path: Path) -> None:
        """A sidecar recorded for a different source identity is catastrophic:
        without --force the phase fails loudly (X-2 — never an optimistic
        re-enumerate-and-trust); with the permission it wipes extracted/ and
        re-enumerates."""
        _, _, work_dir, source = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json()),
        )
        # Corrupt the recorded identity key (a different source's token).
        sidecar_path = work_dir / "extraction.yaml"
        data = yaml.safe_load(sidecar_path.read_text(encoding="utf-8"))
        data["source"] = str(SizedFingerprint(token="f" * 32, size=_STUB_FINGERPRINT.size))
        write_yaml_atomic(sidecar_path, data)

        # Without permission: fatal.
        phase = _make_extraction_phase(work_dir, source)
        result = phase.run(dry_run=True)
        assert result.outcome is PhaseOutcome.FAILED
        assert "identity mismatch" in result.message.lower()
        assert "--force" in result.message

        # With permission: wipe + re-enumerate (the live identity still
        # contradicts the corrupted key).
        phase2 = _make_extraction_phase(work_dir, source, force=True)
        with (
            patch("pyqenc.phases.extraction._probe_streams_json",
                  return_value=_ffprobe_json(_video_json())) as probe_mock,
        ):
            phase2.run(dry_run=True)

        assert probe_mock.called

    def test_missing_sidecar_wipes_extracted_conservatively(self, tmp_path: Path) -> None:
        """X-1: a missing extraction.yaml while extracted/ holds files is the
        unknown-currency condition — the files are wiped (nothing proves what
        produced them) and re-extracted, never trusted by name."""
        _, _, work_dir, source = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json()),
        )
        stale = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("# timestamp format v2\n0\n", encoding="utf-8")
        (work_dir / "extraction.yaml").unlink()

        phase = _make_extraction_phase(work_dir, source)
        with patch("pyqenc.phases.extraction._probe_streams_json",
                   return_value=_ffprobe_json(_video_json())):
            result = phase.run(dry_run=True)

        assert not stale.exists(), "unknown-currency files must be wiped"
        assert result.video_stream is not None
        assert result.video_stream.state is ArtifactState.ABSENT


# ---------------------------------------------------------------------------
# The video artifact: stream + per-frame index (Req 3, Correctness Property 3)
# ---------------------------------------------------------------------------

class TestVideoArtifact:
    """One Artifact[VideoStream] row; the index is its material component."""

    def test_state_tracks_index_presence(self, tmp_path: Path) -> None:
        """Bug prevented: the video row reporting COMPLETE while its single
        material component (the per-frame PTS index) is missing — downstream
        probe/merge would read a nonexistent file."""
        _, _, work_dir, source = _run_and_capture(
            tmp_path, _ffprobe_json(_video_json()),
        )
        # The execute run persisted the sidecar; the patched writer left no
        # index on disk — with a current sidecar the row must report ABSENT.
        index = work_dir / EXTRACTED_DIR / TIMESTAMPS_FILENAME

        phase = _make_extraction_phase(work_dir, source)
        with (patch("pyqenc.phases.extraction._probe_streams_json") as probe_mock,):
            absent = phase.run(dry_run=True)
        probe_mock.assert_not_called()  # current sidecar loads — no re-probe
        assert absent.video_stream is not None
        assert absent.video_stream.state == ArtifactState.ABSENT
        assert absent.timestamps_path is None

        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text("# timestamp format v2\n0\n", encoding="utf-8")
        phase2 = _make_extraction_phase(work_dir, source)
        with patch("pyqenc.phases.extraction._probe_streams_json"):
            complete = phase2.run(dry_run=True)
        assert complete.video_stream is not None
        assert complete.video_stream.state == ArtifactState.COMPLETE
        assert complete.timestamps_path == index

    def test_wanted_is_mode_not_filter(self, tmp_path: Path) -> None:
        """Bug prevented: the include/exclude filter gating the video row —
        timestamps extraction is mode-gated only (Req 3.3); a filter matching
        nothing must not silently drop the video artifact from the ledger."""
        work_dir, source = _make_work_and_source(tmp_path)
        phase = _make_extraction_phase(work_dir, source, exclude=".")

        with patch("pyqenc.phases.extraction._probe_streams_json",
                   return_value=_ffprobe_json(_video_json(), _audio_json())):
            result = phase.run(dry_run=True)

        assert result.video_stream is not None
        assert result.video_stream.wanted is True
        # The filter still deselects the audio rows — they stay internal.
        assert result.audio_streams == []
