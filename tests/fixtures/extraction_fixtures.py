"""A real extraction phase over the real tools, for tests that need the
artifacts extraction actually produces."""

from pathlib import Path

from pyqenc.app_config import load_app_config
from pyqenc.app_metrics import NoOpAppMetricsCollector
from pyqenc.models import ArtifactState, CleanupLevel, PhaseOutcome, SizedFingerprint
from pyqenc.phase import Artifact, PhaseRegistry
from pyqenc.phases.extraction import ExtractionPhase, ExtractionPhaseResult
from pyqenc.phases.job import JobPhase, JobPhaseResult
from pyqenc.stream_model import ProbedFile
from pyqenc.utils.long_path import LongPath

_STUB_FP = SizedFingerprint(token="0" * 32, size=64)
"""Stub source identity — the phases key their sidecars on it."""


def run_extraction(source: Path, work_dir: Path) -> ExtractionPhaseResult:
    """Run the real extraction phase over ``source`` — real ffprobe, real
    index writer — through the public ``run()`` entry point, with the job
    dependency's result pre-set to a completed typed result.

    Args:
        source:   The source video file.
        work_dir: The pipeline's working directory for the run.

    Returns:
        The phase's result; ``timestamps_path`` is the per-frame index when
        the video artifact is complete.
    """
    config    = load_app_config(default_only=True)
    collector = NoOpAppMetricsCollector()
    job = JobPhase(
        config, {},
        source      = source,
        work_dir    = work_dir,
        force       = False,
        cleanup     = CleanupLevel.NONE,
        no_metrics  = True,
        collector   = collector,
    )
    job.result = JobPhaseResult(
        file       = Artifact(payload=ProbedFile(fingerprint=_STUB_FP, path=LongPath(source)),
                              state=ArtifactState.COMPLETE),
        outcome    = PhaseOutcome.COMPLETED,
        message    = "job complete",
        force      = False,
        config     = config,
        work_dir   = work_dir,
        cleanup    = CleanupLevel.NONE,
        no_metrics = True,
    )
    registry: PhaseRegistry = {JobPhase: job}
    phase = ExtractionPhase(config, registry, video_required=True, collector=collector)
    return phase.run(dry_run=False)
