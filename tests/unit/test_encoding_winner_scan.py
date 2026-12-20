"""Unit tests for winner-sidecar frame accounting (TODO §69).

Covers the persistence of ``frame_count`` in both encoding sidecars, the
end-of-run winner-sidecar scan that feeds the frame-preservation invariant
(per-strategy sums + skip-if-any-unknown semantics), the ``encoding.yaml``
aggregate round-trip, and the fast-exit re-assertion.
"""

from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock

import yaml

from pyqenc.app_config import load_app_config
from pyqenc.models import CropParams, FundingPolicy, PhaseOutcome, QualityTarget, fingerprinter
from pyqenc.phase import Artifact, ArtifactState, PhaseRegistry
from pyqenc.phases.encoding import (
    EncodingPhase,
    EncodingSidecar,
    LimiterSummary,
    LimiterSummaryRow,
    WinnerTally,
    _build_encoded_chunk,
    _scan_winner_sidecars,
    _winner_tallies,
    _write_attempt_sidecar,
    _write_winner_sidecar,
)
from pyqenc.phases.probe import ProbePhase, ProbePhaseResult
from pyqenc.quality_metrics import MeasuredMetrics, MetricStatKey, TargetedMetrics
from pyqenc.stream_model import (
    EncodedChunk,
    ExtendedVideoStream,
    File,
    VideoStream,
    VideoStreamChunk,
    VideoStreamInfo,
)
from pyqenc.utils.yaml_utils import load_model, save_model

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

_APP_CONFIG = load_app_config(default_only=True)
_ALL_STRATS = _APP_CONFIG.build_encoding_plan(optimize=True, measure=True).strategies

_STRATEGY = next(
    s for s in _ALL_STRATS
    if s.preset == "slow" and s.profile == "h265-aq"
)
_STRATEGY_B = next(
    s for s in _ALL_STRATS
    if s.preset == "slow" and s.profile == "h265"
)
_RESOLUTION = "1920x1080"
FUNDING = FundingPolicy(scale=1.0, maximum=1.0)
_TARGETS = [QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=93.0)]


def _mm(**pairs: float) -> MeasuredMetrics:
    """Build a full measured set from sidecar-form keys (``_mm(vmaf-min=96.0)``)."""
    return MeasuredMetrics({MetricStatKey.parse(key): value for key, value in pairs.items()})


def _tm(**pairs: float) -> TargetedMetrics:
    """Build a targeted map from sidecar-form keys (``_tm(vmaf-min=96.0)``)."""
    return TargetedMetrics({MetricStatKey.parse(key): value for key, value in pairs.items()})




def _make_chunk(cid_start: float, cid_end: float, tmp_path: Path) -> VideoStreamChunk:
    """A real VideoStreamChunk over a minimal extended stream."""
    return VideoStreamChunk(
        stream = ExtendedVideoStream(
            stream = VideoStream(
                file = File(path=tmp_path / "source.mkv"),
                info = VideoStreamInfo(
                    track_id=0, codec_name="hevc", fps=24.0,
                    fps_fraction=Fraction(24, 1), resolution=_RESOLUTION,
                    duration_seconds=100.0,
                ),
            ),
            frame_count=2400,
            crop=CropParams(),
        ),
        start_timestamp=cid_start,
        end_timestamp=cid_end,
        frame_count=24,
    )


def _make_winner(
    work_dir: Path,
    chunk:    VideoStreamChunk,
    strategy,
    quality: Decimal,
    frames:   int,
) -> EncodedChunk:
    """Materialize a winner on disk (mkv + result sidecar) and compose it.

    The composed payload mirrors the recovery composition (frame_count=0
    sentinel) — the scan reads counts from the sidecar, never the payload.
    ``frames=0`` persists the unknown sentinel.
    """
    strategy_dir = work_dir / "encoded" / strategy.safe_name()
    strategy_dir.mkdir(parents=True, exist_ok=True)
    winner = strategy_dir / EncodedChunk.format_winner_file_name(chunk.safe_name())
    winner.write_bytes(b"x" * 16)
    sidecar: dict = {
        "quality": str(quality),
        "metrics": {"vmaf-min": 94.5},
        "frame_count": frames,
    }
    (strategy_dir / EncodedChunk.format_winner_sidecar_name(chunk.safe_name())).write_text(
        yaml.safe_dump(sidecar), encoding="utf-8",
    )
    return _build_encoded_chunk(
        chunk=chunk, strategy=strategy,
        path=winner, frame_count=0,
    )


# ---------------------------------------------------------------------------
# Sidecar persistence
# ---------------------------------------------------------------------------

class TestSidecarFrameCount:

    def test_metrics_sidecar_persists_frame_count(self, tmp_path: Path) -> None:
        """The per-attempt sidecar carries the attempt's frame count."""
        attempt = tmp_path / "chunk.q18.0.mkv"
        _write_attempt_sidecar(
            attempt, _mm(vmaf_min=94.5), 3, 2400,
            fingerprinter.of_text("test-probe"),
        )
        data = yaml.safe_load(attempt.with_suffix(".yaml").read_text(encoding="utf-8"))
        assert data["frame_count"] == 2400

    def test_metrics_sidecar_writes_zero_for_unknown_frame_count(self, tmp_path: Path) -> None:
        """An unknown count is persisted as the 0 sentinel (no None in yaml)."""
        attempt = tmp_path / "chunk.q18.0.mkv"
        _write_attempt_sidecar(
            attempt, _mm(vmaf_min=94.5), 3, 0,
            fingerprinter.of_text("test-probe"),
        )
        data = yaml.safe_load(attempt.with_suffix(".yaml").read_text(encoding="utf-8"))
        assert data["frame_count"] == 0


class TestWinnerTargetedSubset:
    """The winner sidecar's metrics subset is mode-aware (Req 25; found empty
    in fixed mode on the 2026-10-09 real run — the anchor never elected)."""

    _FULL: ClassVar[dict[str, float]] = {
        "vmaf-min": 91.0, "vmaf-p10": 95.0, "vmaf-median": 96.5, "vmaf-max": 99.0,
        "vmaf-std": 1.2, "psnr-p10": 45.0, "psnr-median": 48.0, "ssim-min": 97.0,
    }

    def test_search_persists_the_target_keys_only(self) -> None:
        """A searched plan narrows the winner's metrics to the configured
        targets' identities — the judging keys, nothing else."""
        plan = load_app_config(default_only=True).build_encoding_plan(
            optimize=True, measure=True,
            strategies=["h265-aq+slow"],
            targets=["vmaf-median:96.0", "psnr-p10:43.0"],
        )
        subset = plan.targeted(_mm(**self._FULL))
        assert sorted(key.display_name() for key in subset) == ["psnr-p10", "vmaf-median"]

    def test_fixed_persists_the_comparison_stat_set(self) -> None:
        """Bug guarded: fixed mode judges with no target set (the anchor is
        derived FROM winner metrics) — the old filter wrote ``{}`` and the
        whole fixed chain ran dataless (no anchor, no Pareto data, no
        limiter table)."""
        plan = load_app_config(default_only=True).build_encoding_plan(
            optimize=True, measure=True,
            strategies=["h265-aq+slow"],
            targets=[],
            quality=(Decimal("18"), Decimal("18")),
        )
        subset = plan.targeted(_mm(**self._FULL))
        assert sorted(key.display_name() for key in subset) == [
            "psnr-median", "psnr-p10", "vmaf-median", "vmaf-p10",
        ]

    def test_result_sidecar_persists_frame_count(self, tmp_path: Path) -> None:
        """The winner result sidecar carries the winning attempt's count."""
        _write_winner_sidecar(
            tmp_path, "chunk",
            Decimal("18.0"), _tm(vmaf_min=94.5), 2400,
        )
        data = yaml.safe_load(
            (tmp_path / EncodedChunk.format_winner_sidecar_name("chunk")).read_text(encoding="utf-8"),
        )
        assert data["frame_count"] == 2400


# ---------------------------------------------------------------------------
# The winner-sidecar scan
# ---------------------------------------------------------------------------

class TestScanWinnerSidecars:

    def test_per_strategy_sums(self, tmp_path: Path) -> None:
        """Two strategies over the same chunks: each sums its own winners."""
        chunks = [_make_chunk(0.0, 10.0, tmp_path), _make_chunk(10.0, 20.0, tmp_path)]
        encoded = {
            _STRATEGY: [
                _make_winner(tmp_path, c, _STRATEGY, Decimal("18.0"), 100 + i)
                for i, c in enumerate(chunks)
            ],
            _STRATEGY_B: [
                _make_winner(tmp_path, c, _STRATEGY_B, Decimal("20.0"), 200 + i)
                for i, c in enumerate(chunks)
            ],
        }

        scan = _scan_winner_sidecars(
            tmp_path, encoded,
            [_STRATEGY.display_name(), _STRATEGY_B.display_name()],
            _TARGETS, FUNDING,
        )

        assert scan.frames_known is True
        assert scan.frame_totals() == {
            _STRATEGY.display_name(): 201,   # 100 + 101
            _STRATEGY_B.display_name(): 401, # 200 + 201
        }

    def test_zero_count_marks_unknown(self, tmp_path: Path) -> None:
        """A winner sidecar with the 0 sentinel → frames_known=False (skip semantics)."""
        chunk = _make_chunk(0.0, 10.0, tmp_path)
        encoded = {_STRATEGY: [_make_winner(
            tmp_path, chunk, _STRATEGY, Decimal("18.0"), 0,
        )]}

        scan = _scan_winner_sidecars(tmp_path, encoded, [_STRATEGY.display_name()], _TARGETS, FUNDING)

        assert scan.frames_known is False
        assert scan.frames == {}

    def test_missing_count_key_marks_unknown(self, tmp_path: Path) -> None:
        """A sidecar predating the field (no key) → frames_known=False."""
        chunk = _make_chunk(0.0, 10.0, tmp_path)
        winner = _make_winner(tmp_path, chunk, _STRATEGY, Decimal("18.0"), 240)
        sidecar_path = (
            tmp_path / "encoded" / _STRATEGY.safe_name()
            / EncodedChunk.format_winner_sidecar_name(chunk.safe_name())
        )
        data = yaml.safe_load(sidecar_path.read_text(encoding="utf-8"))
        del data["frame_count"]
        sidecar_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        encoded = {_STRATEGY: [winner]}

        scan = _scan_winner_sidecars(tmp_path, encoded, [_STRATEGY.display_name()], _TARGETS, FUNDING)

        assert scan.frames_known is False
        assert scan.frames == {}

    def test_missing_sidecar_marks_unknown(self, tmp_path: Path) -> None:
        """A winner without its result sidecar → frames_known=False."""
        chunk = _make_chunk(0.0, 10.0, tmp_path)
        winner = _make_winner(tmp_path, chunk, _STRATEGY, Decimal("18.0"), 100)
        # Remove the sidecar the helper wrote.
        (tmp_path / "encoded" / _STRATEGY.safe_name()
         / EncodedChunk.format_winner_sidecar_name(chunk.safe_name())).unlink()
        encoded = {_STRATEGY: [winner]}

        scan = _scan_winner_sidecars(tmp_path, encoded, [_STRATEGY.display_name()], _TARGETS, FUNDING)

        assert scan.frames_known is False

    def test_frame_accounting_runs_without_targets(self, tmp_path: Path) -> None:
        """Frames are target-independent: no targets → summaries None, sums live."""
        chunk = _make_chunk(0.0, 10.0, tmp_path)
        encoded = {_STRATEGY: [_make_winner(
            tmp_path, chunk, _STRATEGY, Decimal("18.0"), 240,
        )]}

        scan = _scan_winner_sidecars(tmp_path, encoded, [_STRATEGY.display_name()], [], FUNDING)

        assert scan.summaries is None
        assert scan.frames_known is True
        assert scan.frame_totals() == {_STRATEGY.display_name(): 240}

    def test_limiter_summaries_still_built(self, tmp_path: Path) -> None:
        """The limiter table path is unchanged by the frame accounting."""
        chunk = _make_chunk(0.0, 10.0, tmp_path)
        encoded = {_STRATEGY: [_make_winner(
            tmp_path, chunk, _STRATEGY, Decimal("18.0"), 240,
        )]}

        scan = _scan_winner_sidecars(tmp_path, encoded, [_STRATEGY.display_name()], _TARGETS, FUNDING)

        assert scan.summaries is not None
        [group] = scan.summaries
        assert group.strategy == _STRATEGY.display_name()
        assert group.chunks == 1
        assert group.rows[0].limiter == MetricStatKey.parse("vmaf-min")
        assert group.rows[0].passed == 1
        # Passing rows record the worst-target surplus (94.5 vs target 93.0).
        assert group.rows[0].med_surplus == 1.5

    def test_limiter_table_renders_surplus_and_percentages(
        self, tmp_path: Path, caplog,
    ) -> None:
        """The limiter table shows the pass surplus beside the count (mirroring
        the miss deficit) and a per-strategy Passed/missed percentage row."""
        import logging as _logging
        from decimal import Decimal as _Decimal

        from pyqenc.app_metrics import NoOpAppMetricsCollector
        from pyqenc.models import PhaseOutcome
        from pyqenc.phases.encoding import EncodingPhase, LimiterSummary, LimiterSummaryRow
        from pyqenc.phases.probe import ProbePhase, ProbePhaseResult

        config = load_app_config(default_only=True)
        plan = config.build_encoding_plan(optimize=True, measure=True,
            strategies=["h265-aq+slow"], targets=["ssim-median:90.0"],
        )
        probe = ProbePhase(
            config, {}, collector=NoOpAppMetricsCollector(), crop_params=None, plan=plan,
        )
        probe.result = ProbePhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="stub", plan=plan,
        )
        phase = EncodingPhase(
            config, {ProbePhase: probe}, collector=NoOpAppMetricsCollector(),
        )
        summaries = [LimiterSummary(
            strategy = "h265-aq+slow",
            chunks   = 107,
            rows     = [
                LimiterSummaryRow(
                    limiter="ssim-median", passed=97, missed=2,
                    med_deficit=-0.1, med_surplus=1.4, med_quality=_Decimal("18.0"),
                ),
                LimiterSummaryRow(
                    limiter="ssim-p10", passed=3, missed=5,
                    med_deficit=-0.2, med_surplus=0.9, med_quality=_Decimal("18.0"),
                ),
            ],
        )]
        with caplog.at_level(_logging.INFO, logger="pyqenc.phases.encoding"):
            phase._log_limiter_summary(summaries, plan.targets)

        text = caplog.text
        assert "97 (+1.4)" in text          # pass count with median surplus
        assert "2 (-0.1)" in text           # miss count with median deficit
        assert "Passed 93.5% · funded 0.0% · missed 6.5%" in text

    def test_empty_winners_is_known_empty(self, tmp_path: Path) -> None:
        """No winners at all → nothing pending, nothing unknown."""
        scan = _scan_winner_sidecars(tmp_path, {}, [_STRATEGY.display_name()], _TARGETS, FUNDING)
        assert scan.summaries is None
        assert scan.frames_known is True
        assert scan.frame_totals() == {}


# ---------------------------------------------------------------------------
# encoding.yaml aggregate round-trip
# ---------------------------------------------------------------------------

class TestEncodingSidecarTotals:

    def test_round_trip(self, tmp_path: Path) -> None:
        """frames persists into encoding.yaml and loads back."""
        path = tmp_path / "encoding.yaml"
        save_model(path, EncodingSidecar(
            summary=[],
            frames={_STRATEGY.display_name(): 9526},
        ))

        loaded = load_model(path, EncodingSidecar)

        assert loaded is not None
        assert loaded.frames == {_STRATEGY.display_name(): 9526}

    def test_file_missing_keys_loads_absent(self, tmp_path: Path) -> None:
        """A file missing the aggregate keys fails validation → absent
        (display degrades only — the file carries no keys, Req 24)."""
        path = tmp_path / "encoding.yaml"
        path.write_text("{}", encoding="utf-8")

        assert load_model(path, EncodingSidecar) is None


# ---------------------------------------------------------------------------
# Fast-exit re-assertion
# ---------------------------------------------------------------------------

def _make_encoding_phase(tmp_path: Path, probe_frames: int) -> EncodingPhase:
    """An EncodingPhase wired to a completed ProbePhase with a known frame count."""
    probe = ProbePhase(
        _APP_CONFIG, {}, collector=MagicMock(), crop_params=None,
        plan=_APP_CONFIG.build_encoding_plan(optimize=True, measure=True),
    )
    probe.result = ProbePhaseResult(
        outcome = PhaseOutcome.COMPLETED,
        message = "probe complete",
        plan    = _APP_CONFIG.build_encoding_plan(optimize=True, measure=True),
        stream  = Artifact(
            payload = ExtendedVideoStream(
                stream = VideoStream(
                    file = File(path=tmp_path / "source.mkv"),
                    info = VideoStreamInfo(
                        track_id=0, codec_name="hevc", fps=24.0,
                        fps_fraction=Fraction(24, 1), resolution=_RESOLUTION,
                    ),
                ),
                frame_count = probe_frames,
                crop        = CropParams(),
            ),
            state = ArtifactState.COMPLETE,
        ),
    )
    phases: PhaseRegistry = {ProbePhase: probe}
    return EncodingPhase(_APP_CONFIG, phases, collector=MagicMock())


class TestReassertFramePreservation:

    def test_matching_totals_stay_silent(self, tmp_path: Path, caplog) -> None:
        import logging

        phase = _make_encoding_phase(tmp_path, probe_frames=9526)
        with caplog.at_level(logging.WARNING):
            phase._reassert_frame_preservation(EncodingSidecar(
                summary=[],
                frames={_STRATEGY.display_name(): 9526},
            ))
        assert not [r for r in caplog.records if "disagree" in r.message]

    def test_mismatching_totals_warn(self, tmp_path: Path, caplog) -> None:
        import logging

        phase = _make_encoding_phase(tmp_path, probe_frames=9526)
        with caplog.at_level(logging.WARNING):
            phase._reassert_frame_preservation(EncodingSidecar(
                summary=[],
                frames={_STRATEGY.display_name(): 9000},
            ))
        assert any(
            "disagree" in r.message and "source=9526" in r.message
            for r in caplog.records
        )

    def test_unknown_totals_stay_silent(self, tmp_path: Path, caplog) -> None:
        import logging

        phase = _make_encoding_phase(tmp_path, probe_frames=9526)
        with caplog.at_level(logging.WARNING):
            phase._reassert_frame_preservation(EncodingSidecar(
                summary=[], frames={},
            ))
            phase._reassert_frame_preservation(None)
        assert not [r for r in caplog.records if "disagree" in r.message]


class TestWinnerTallies:
    """The per-strategy winner tally folded from the limiter summaries (spec
    2026-12-20 budget-shifted-soft-targets, Req 8.1).

    Bug guarded: the merge phase could not tell a strategy that met its
    targets through funding from one with a winner below its targets — the
    counts existed only inside the limiter table.
    """

    @staticmethod
    def _row(stat: str, **counts: int) -> LimiterSummaryRow:
        return LimiterSummaryRow(
            limiter=MetricStatKey.parse(stat), med_quality=Decimal("18.0"), **counts,
        )

    def test_folds_every_limiter_row_into_its_strategy(self) -> None:
        """The rows of one strategy sum into one tally; strategies stay apart."""
        summaries = [
            LimiterSummary(strategy="a", chunks=4, rows=[
                self._row("vmaf-min", passed=2, missed=0, funded=1),
                self._row("psnr-min", passed=0, missed=1),
            ]),
            LimiterSummary(strategy="b", chunks=1, rows=[
                self._row("ssim-min", passed=0, missed=0, funded=1),
            ]),
        ]
        tallies = _winner_tallies(summaries)
        assert tallies == {
            "a": WinnerTally(passed=2, funded=1, missed=1),
            "b": WinnerTally(funded=1),
        }
        assert tallies["a"].total == 4
        assert tallies["b"].total == 1

    def test_nothing_to_show_gives_no_tally(self) -> None:
        """Without a summary there is nothing to fold."""
        assert _winner_tallies(None) == {}
        assert _winner_tallies([]) == {}
