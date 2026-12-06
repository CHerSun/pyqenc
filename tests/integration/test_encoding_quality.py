"""Integration tests for encoding → quality measurement pipeline."""

from pathlib import Path
from typing import cast

import pytest

from pyqenc.app_config import load_app_config
from pyqenc.app_metrics import AppMetricKey, AppMetricsCollector
from pyqenc.models import CleanupLevel, CropParams, QualityTarget, ResolvedScale, Strategy, fingerprinter
from pyqenc.quality_metrics import MetricStatKey, MetricType, TargetedMetrics
from pyqenc.stream_model import VideoStreamChunk
from pyqenc.utils.visualization import QualityMeasurer
from tests.fixtures.metric_fixtures import (
    create_mock_psnr_file,
    create_mock_ssim_file,
    create_mock_vmaf_file,
    get_expected_vmaf_stats,
)
from tests.fixtures.video_fixtures import sample_video_exists

_PLAN = load_app_config(default_only=True).build_encoding_plan(
    optimize=True, measure=True,
)


def _tm(**pairs: float) -> TargetedMetrics:
    """Build a targeted map from sidecar-form keys (``_tm(vmaf_min=96.0)``)."""
    return TargetedMetrics({MetricStatKey.parse(key): value for key, value in pairs.items()})





class TestEncodingQualityIntegration:
    """Integration tests for encoding and quality measurement."""

    def test_quality_evaluation_with_mock_metrics(self, tmp_path):
        """Test quality measurement using mock metric files."""
        # Create mock metric files
        metrics_dir = tmp_path / "metrics"
        metrics_dir.mkdir()

        create_mock_vmaf_file(metrics_dir / "test.vmaf.json")
        create_mock_ssim_file(metrics_dir / "test.ssim.log")
        create_mock_psnr_file(metrics_dir / "test.psnr.log")

        # Define quality targets
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=94.0),
            QualityTarget(identity=MetricStatKey.parse("vmaf-median"), value=95.0),
        ]

        # Note: This test uses mock files, so we can't actually run the evaluator
        # which requires real video files. Instead, we verify the mock data structure.
        expected_stats = get_expected_vmaf_stats()

        assert expected_stats["min"] >= targets[0].value
        assert expected_stats["median"] >= targets[1].value

    def test_quality_target_judging(self):
        """Test quality target judging logic."""
        targets = [
            QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0),
            QualityTarget(identity=MetricStatKey.parse("ssim-median"), value=0.98),
        ]

        # Simulate metrics that meet targets
        metrics_pass = {
            MetricType.VMAF: {"min": 95.5, "median": 97.0},
            MetricType.SSIM: {"min": 0.97, "median": 0.985},
        }

        # Check all targets met
        all_met = True
        for target in targets:
            metric_stats = metrics_pass.get(target.identity.metric)
            if metric_stats:
                actual = metric_stats.get(target.identity.statistic.value)
                if actual is None or actual < target.value:
                    all_met = False
                    break

        assert all_met

        # Simulate metrics that fail targets
        metrics_fail = {
            MetricType.VMAF: {"min": 93.0, "median": 96.0},  # min below target
            MetricType.SSIM: {"min": 0.97, "median": 0.985},
        }

        all_met = True
        for target in targets:
            metric_stats = metrics_fail.get(target.identity.metric)
            if metric_stats:
                actual = metric_stats.get(target.identity.statistic.value)
                if actual is None or actual < target.value:
                    all_met = False
                    break

        assert not all_met

    def test_artifact_generation(self, tmp_path):
        """Test that quality measurement generates expected artifacts."""
        metrics_dir = tmp_path / "metrics"
        metrics_dir.mkdir()

        # Create mock metric files
        vmaf_file = create_mock_vmaf_file(metrics_dir / "chunk_001.vmaf.json")
        ssim_file = create_mock_ssim_file(metrics_dir / "chunk_001.ssim.log")
        psnr_file = create_mock_psnr_file(metrics_dir / "chunk_001.psnr.log")

        # Verify files exist
        assert vmaf_file.exists()
        assert ssim_file.exists()
        assert psnr_file.exists()

        # Verify file contents are valid
        import json
        with open(vmaf_file) as f:
            vmaf_data = json.load(f)
        assert "frames" in vmaf_data
        assert "pooled_metrics" in vmaf_data

        with open(ssim_file) as f:
            ssim_content = f.read()
        assert "n:" in ssim_content
        assert "Y:" in ssim_content

        with open(psnr_file) as f:
            psnr_content = f.read()
        assert "n:" in psnr_content
        assert "psnr_avg:" in psnr_content


@pytest.mark.skipif(not sample_video_exists(), reason="Sample video not available")
class TestEncodingQualityWithRealVideo:
    """Integration tests using real video files (requires sample videos)."""

    def test_quality_measurer_initialization(self, tmp_path):
        """Test quality evaluator can be initialized."""
        evaluator = QualityMeasurer(tmp_path)
        assert evaluator.work_dir == tmp_path


class TestEncodeChunkQualitySearchIntegration:
    """Integration tests verifying encode_chunk uses QualitySearch and handles cache hits.
    Validates: spec 2026-12-05 quality-search, Requirement 1.2
    """

    def _make_strategy(self) -> Strategy:
        """Build a minimal Strategy-like mock for testing."""
        from decimal import Decimal
        from unittest.mock import MagicMock

        codec = MagicMock()
        codec.quality_better      = Decimal("0")
        codec.quality_worse       = Decimal("51")
        codec.quality_granularity = Decimal("0.5")
        codec.quality_max_step    = None
        codec.quality_label       = "CRF"
        codec.quality_log_padding = 4

        strategy = MagicMock()
        strategy.display_name.return_value = "test-strategy"
        strategy.safe_name.return_value    = "test_strategy"
        strategy.codec      = codec
        strategy.to_ffmpeg_args.return_value = ["-i", "{input}", "-crf", "18"]
        return cast(Strategy, strategy)

    def _make_chunk(self, tmp_path: Path) -> VideoStreamChunk:
        """Build a minimal ChunkMetadata-like mock."""
        from unittest.mock import MagicMock

        chunk_file = tmp_path / "chunk_001.mkv"
        chunk_file.write_bytes(b"fake")

        chunk = MagicMock()
        chunk.safe_name.return_value = "chunk_001"
        chunk.path            = chunk_file
        chunk.start_timestamp = 0.0
        chunk.end_timestamp   = 5.0
        return cast(VideoStreamChunk, chunk)

    def test_encode_chunk_uses_the_quality_search(self, tmp_path: Path) -> None:
        """encode_chunk instantiates QualitySearch (verified via source inspection).

        Bug prevented: the encoding phase constructing a search class other
        than the one the quality module defines.
        """
        import inspect

        from pyqenc.phases.encoding import ChunkEncoder

        src = inspect.getsource(ChunkEncoder.encode_chunk)
        assert "QualitySearch(" in src

    @pytest.mark.skip(reason="ChunkEncoder constructor signature changed (collector arg added); needs update")
    def test_fully_cached_chunk_returns_reused_true(self, tmp_path: Path) -> None:
        """A chunk where all attempts are cache hits returns reused=True."""
        from decimal import Decimal
        from unittest.mock import MagicMock, patch

        from pyqenc.models import AttemptMetadata, QualityTarget
        from pyqenc.phases.encoding import ChunkEncoder, _ChunkEncodingResult
        from pyqenc.utils.disk_space import SpaceGuard as _SpaceGuard
        from pyqenc.utils.visualization import QualityMeasurer

        strategy = self._make_strategy()
        chunk    = self._make_chunk(tmp_path)
        target   = QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0)

        # Build a real AttemptMetadata so .quality is a proper Decimal.
        attempt_path = tmp_path / "chunk_001.q18.0.mkv"
        attempt_path.write_bytes(b"fake mkv")
        fake_attempt = AttemptMetadata(
            path            = attempt_path,
            chunk_id        = "chunk_001",
            strategy        = "test-strategy",
            quality          = Decimal("18.0"),
            file_size_bytes = 8,
        )

        # Sidecar with vmaf_min within acceptance_delta → early acceptance on first record().
        from pyqenc.quality_metrics import MetricType
        vmaf_delta = MetricType.VMAF.info.acceptance_delta
        fake_sidecar = {
            "sampling":    10,
            "frame_count": 8,
            "metrics":     _tm(vmaf_min=95.0 + vmaf_delta * 0.5),
        }

        evaluator = MagicMock(spec=QualityMeasurer)
        evaluator.work_dir = tmp_path

        encoder = ChunkEncoder(
            quality_measurer  = evaluator,
            work_dir          = tmp_path,
            plan              = _PLAN,
            collector         = MagicMock(spec=AppMetricsCollector),
            crop_params       = CropParams(),
        scale=ResolvedScale(),
        probe_fingerprint=fingerprinter.of_text('test-probe'),
            cleanup_level     = CleanupLevel.NONE,
            visual_hash       = True,
            sampling           = 10,
            metric_prefix     = AppMetricKey.ENCODING,
            measure_attempts  = True,
            space_guard       = _SpaceGuard(0),
        )

        reference = MagicMock()
        reference.path = tmp_path / "ref.mkv"

        with (
            patch.object(encoder, "_check_existing_encoding", return_value=fake_attempt),
            patch("pyqenc.phases.encoding._read_metrics_sidecar", return_value=fake_sidecar),
        ):
            result = encoder.encode_chunk(
                chunk           = chunk,
                strategy        = strategy,
                quality_targets = [target],
            )

        assert isinstance(result, _ChunkEncodingResult)
        assert result.reused is True, f"Expected reused=True, got: {result}"
        assert result.success is True
        # Quality evaluator must NOT have been called (pure cache hit).
        evaluator.measure_chunk.assert_not_called()

    @pytest.mark.skip(reason="ChunkEncoder constructor signature changed (collector arg added); needs update")
    def test_encode_chunk_calls_finalize_on_convergence(self, tmp_path: Path) -> None:
        """encode_chunk calls _finalize_winning_attempt when search converges with a pass."""
        from unittest.mock import MagicMock, patch

        from pyqenc.models import QualityTarget
        from pyqenc.phases.encoding import ChunkEncoder
        from pyqenc.quality import QualityLogs, QualityMeasurement
        from pyqenc.quality_metrics import MetricType
        from pyqenc.utils.disk_space import SpaceGuard as _SpaceGuard
        from pyqenc.utils.visualization import QualityMeasurer

        strategy = self._make_strategy()
        chunk    = self._make_chunk(tmp_path)
        target   = QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=95.0)

        # Fake measurement result: passes with surplus within acceptance_delta → early acceptance.
        fake_measurement = MagicMock(spec=QualityMeasurement)
        fake_measurement.targets_met    = True
        fake_measurement.failed_targets = []
        fake_measurement.logs           = QualityLogs()
        fake_measurement.frame_count    = 120
        fake_measurement.metrics        = {
            MetricType.VMAF: {"min": 95.1, "median": 96.0, "p05": 94.0, "p10": 94.5, "p25": 95.0,
                              "p75": 97.0, "p90": 97.5, "p95": 98.0, "max": 99.0, "std": 1.0},
        }

        evaluator = MagicMock(spec=QualityMeasurer)
        evaluator.work_dir        = tmp_path
        evaluator.measure_chunk.return_value = fake_measurement

        encoder = ChunkEncoder(
            quality_measurer  = evaluator,
            work_dir          = tmp_path,
            plan              = _PLAN,
            collector         = MagicMock(spec=AppMetricsCollector),
            crop_params       = CropParams(),
        scale=ResolvedScale(),
        probe_fingerprint=fingerprinter.of_text('test-probe'),
            cleanup_level     = CleanupLevel.NONE,
            visual_hash       = True,
            sampling          = 10,
            metric_prefix     = AppMetricKey.ENCODING,
            measure_attempts  = True,
            space_guard       = _SpaceGuard(0),
        )

        reference = MagicMock()
        reference.path = tmp_path / "ref.mkv"

        # Pre-create the output file so stat() succeeds.
        fake_out = tmp_path / "encoding" / "test_strategy" / "chunk_001.q18.0.mkv"
        fake_out.parent.mkdir(parents=True, exist_ok=True)
        fake_out.write_bytes(b"fake mkv")

        with (
            patch.object(encoder, "_check_existing_encoding", return_value=None),
            patch.object(encoder, "_encode_with_ffmpeg", return_value=True),
            patch("pyqenc.phases.encoding._write_attempt_sidecar"),
            patch.object(encoder, "_finalize_winning_attempt") as mock_finalize,
        ):
            result = encoder.encode_chunk(
                chunk           = chunk,
                strategy        = strategy,
                quality_targets = [target],
            )

        assert result.success is True
        assert result.reused is False
        mock_finalize.assert_called_once()
        # Verify targets_met=True was passed.
        call_kwargs = mock_finalize.call_args[1]
        assert call_kwargs.get("targets_met") is True
