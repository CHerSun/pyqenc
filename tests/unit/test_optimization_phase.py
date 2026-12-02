"""Unit tests for OptimizationPhase selection and recovery currency.

Covers:
- Live selection: the fast exit (all winner pairs COMPLETE) computes the
  selection from the CURRENT tolerance over the persisted rows — tolerance
  changes cost nothing and are never persisted.
- Plan-scoped derivation (TODO §99): rows for strategies outside the run's
  plan never reach selection, display, or the rewritten sidecar.
- The per-pair ledger (presence-based to-test, both modes).
- Fixed-mode entry (cleanup guard, winner wipe, banner) and the fixed
  compared-run machinery (pruning, anchor, anchor targets).
"""

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock

import pytest

from pyqenc.app_config import AppConfig, load_app_config
from pyqenc.models import (
    ArtifactState,
    CleanupLevel,
    CropParams,
    EncodingPlan,
    Fingerprint,
    PhaseOutcome,
    QualityTarget,
    SizedFingerprint,
    Strategy,
    fingerprinter,
)
from pyqenc.phase import Artifact, PhaseRegistry
from pyqenc.phases.encoding import WinnerSidecar
from pyqenc.phases.job import JobPhase
from pyqenc.phases.optimization import (
    OptimizationPhase,
    OptimizationPhaseResult,
    current_optimization_sidecar,
    load_optimization_sidecar,
)
from pyqenc.quality_metrics import MetricStatKey, TargetedMetrics
from pyqenc.quality_metrics import MetricStatKey as _K
from pyqenc.quality_metrics import MetricType as _MT
from pyqenc.quality_metrics import StatisticType as _ST
from pyqenc.stream_model import ProbedFile
from pyqenc.summary_tables import StrategyRow
from pyqenc.utils.yaml_utils import save_model, write_yaml_atomic

_TOL = 5.0
"""The dominance/pruning tolerance used by pruning tests (the config default)."""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_QUALITY_TARGETS = [QualityTarget(identity=MetricStatKey.parse("vmaf-min"), value=93.0)]

_APP_CONFIG = load_app_config(default_only=True)

# Resolve a few specific strategies for use in tests.
_ALL_STRATEGIES = _APP_CONFIG.build_encoding_plan(optimize=True, measure=True).strategies
_STRATEGY_MAP = {s.display_name(): s for s in _ALL_STRATEGIES}

# Pick 3 well-known strategies that exist in the default config.
_S1 = next(s for s in _ALL_STRATEGIES if s.preset == "slow" and s.profile == "h265-aq")
_S2 = next(s for s in _ALL_STRATEGIES if s.preset == "slow" and s.profile == "h265")
_S3 = next(s for s in _ALL_STRATEGIES if s.preset == "slow" and s.profile == "h265-crisp")


def _tm(**pairs: float) -> TargetedMetrics:
    """Build a targeted map from sidecar-form keys (``_tm(vmaf_min=96.0)``)."""
    return TargetedMetrics({MetricStatKey.parse(key): value for key, value in pairs.items()})


def _make_job_phase(
    tmp_path: Path,
    strategies: list[Strategy],
    optimize: bool = True,
    tolerance: float = 5.0,
    force: bool = False,
    cleanup: CleanupLevel = CleanupLevel.NONE,
) -> tuple[JobPhase, Path, EncodingPlan]:
    """Create and run a JobPhase so that result is populated for downstream phases."""
    src = tmp_path / "source.mkv"
    src.write_bytes(b"\x00" * 1024)
    work_dir = tmp_path / "work"

    config = _APP_CONFIG.model_copy(deep=True)
    config.optimization.tolerance = tolerance
    plan = config.build_encoding_plan(optimize=optimize, measure=True,
        targets    = ["vmaf-min:93.0"],
        strategies = [f"{s.profile}+{s.preset}" for s in strategies],
    )

    job = JobPhase(
        config, {},
        source     = src,
        work_dir   = work_dir,
        force      = force,
        cleanup    = cleanup,
        no_metrics = True,
        collector  = MagicMock(),
    )
    job.run(dry_run=False)
    return job, work_dir, plan


def _make_phase(
    tmp_path: Path,
    strategies: list[Strategy],
    optimize: bool = True,
    tolerance: float = 5.0,
    force: bool = False,
    cleanup: CleanupLevel = CleanupLevel.NONE,
) -> tuple[OptimizationPhase, Path]:
    """Create an OptimizationPhase with pre-run Job/Probe/Chunking deps wired in.

    OptimizationPhase depends on Job, Probe, and Chunking; the uniform run()
    skeleton resolves those dependencies (via the shared walk) BEFORE any
    cached-reuse/tolerance branch. So the registry must carry all three with a
    completed result — each is a real phase instance whose public ``result`` is
    pre-set to a COMPLETED typed result (the walk then treats them as already
    run without mocking phase internals).
    """
    from pyqenc.phases.chunking import ChunkingPhase as _CP
    from pyqenc.phases.chunking import ChunkingPhaseResult
    from pyqenc.phases.job import JobPhase as _JP
    from pyqenc.phases.probe import ProbePhase as _PP
    from pyqenc.phases.probe import ProbePhaseResult

    job, work_dir, plan = _make_job_phase(
        tmp_path, strategies, optimize=optimize, tolerance=tolerance,
        force=force, cleanup=cleanup,
    )
    config = job._config  # already resolved AppConfig
    phases: PhaseRegistry = {_JP: job}

    probe = _PP(config, phases, collector=MagicMock(), crop_params=None, plan=plan)
    probe.result = ProbePhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "probe complete",
        plan      = plan,
        stream    = None,
    )
    phases[_PP] = probe

    chunking = _CP(config, phases, collector=MagicMock())
    chunking.result = ChunkingPhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "chunking complete",
        chunks    = [],
    )
    phases[_CP] = chunking

    phase = OptimizationPhase(config, phases=phases, collector=MagicMock())
    return phase, work_dir


def _persist_optimization(
    phase: OptimizationPhase,
    summary:    list[StrategyRow],
    *,
    test_chunks: list[str] | None = None,
) -> None:
    """Write an optimization.yaml whose keys MATCH the phase's live inputs.

    Built through the production composer from the phase's own dependency
    results (job source identity, probe facet, chunk set, plan) so no
    invalidation fires — the persisted ``summary`` is what the test varies.
    """

    job    = phase._phases[JobPhase]
    probe  = next(
        ph for cls, ph in phase._phases.items() if cls.__name__ == "ProbePhase"
    )
    chunking = next(
        ph for cls, ph in phase._phases.items() if cls.__name__ == "ChunkingPhase"
    )
    assert probe.result is not None and job.result is not None
    assert chunking.result is not None
    assert job.result is not None
    work_dir = job.result.work_dir
    work_dir.mkdir(parents=True, exist_ok=True)
    sidecar = current_optimization_sidecar(
        plan        = probe.result.plan,
        source      = job.result.file.payload.fingerprint,
        chunks      = fingerprinter.of_ids(
            a.payload.safe_name() for a in chunking.result.chunks
        ),
        probe       = probe.result.probe_fingerprint(),
        sampling    = phase._config.measurement.sampling,
        test_chunks = test_chunks if test_chunks is not None else ["chunk-001", "chunk-002"],
        summary     = summary,
    )
    save_model(work_dir / "optimization.yaml", sidecar)


def _seed_winner(
    work_dir: Path,
    strategy: Strategy,
    chunk,
    *,
    size_bytes: int = 64,
) -> None:
    """Fabricate a COMPLETE winner pair (file + result sidecar) on disk."""
    from pyqenc.constants import ENCODED_OUTPUT_DIR
    from pyqenc.stream_model import EncodedChunk as _EC

    strategy_dir = work_dir / ENCODED_OUTPUT_DIR / strategy.safe_name()
    strategy_dir.mkdir(parents=True, exist_ok=True)
    winner = strategy_dir / _EC.format_winner_file_name(chunk.safe_name())
    winner.write_bytes(b"x" * size_bytes)
    write_yaml_atomic(
        strategy_dir / _EC.format_winner_sidecar_name(chunk.safe_name()),
        WinnerSidecar(
            quality=Decimal(20),
            frame_count=24, metrics={}, targets_met=True,
        ).model_dump(exclude_none=True),
    )


def _wire_chunks(phase: OptimizationPhase, chunks: list) -> None:
    """Wire a real chunk set into the phase's ChunkingPhase dependency."""
    from pyqenc.phases.chunking import ChunkingPhaseResult
    chunking = next(
        ph for cls, ph in phase._phases.items() if cls.__name__ == "ChunkingPhase"
    )
    chunking.result = ChunkingPhaseResult(
        outcome   = PhaseOutcome.COMPLETED,
        message   = "chunking complete",
        chunks    = [Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks],
    )


def _make_results(sizes: list[int]) -> list[StrategyRow]:
    """Create StrategyRow list for S1, S2, S3 with given sizes."""
    strategies = [_S1, _S2, _S3]
    return [
        StrategyRow(strategy=s.display_name(), size_bytes=sz)
        for s, sz in zip(strategies, sizes)
    ]


# ---------------------------------------------------------------------------
# _apply_tolerance static method
# ---------------------------------------------------------------------------

class TestApplyTolerance:
    """Tests for the tolerance selection logic in isolation."""

    def test_zero_tolerance_selects_best_only(self) -> None:
        results = _make_results([100, 110, 120])
        selected = OptimizationPhase._apply_tolerance(results, 0.0)
        assert len(selected) == 1
        assert selected[0] == _S1.display_name()

    def test_tolerance_includes_within_threshold(self) -> None:
        results = _make_results([100, 104, 120])
        selected = OptimizationPhase._apply_tolerance(results, 5.0)
        assert _S1.display_name() in selected
        assert _S2.display_name() in selected
        assert _S3.display_name() not in selected

    def test_tolerance_100_selects_all(self) -> None:
        results = _make_results([100, 150, 200])
        selected = OptimizationPhase._apply_tolerance(results, 100.0)
        assert len(selected) == 3

    def test_empty_results_returns_empty(self) -> None:
        assert OptimizationPhase._apply_tolerance([], 5.0) == []

    def test_zero_size_results_excluded(self) -> None:
        """Strategies with size_bytes=0 (failed) are excluded."""
        results = [
            StrategyRow(strategy=_S1.display_name(), size_bytes=0),
            StrategyRow(strategy=_S2.display_name(), size_bytes=100),
        ]
        selected = OptimizationPhase._apply_tolerance(results, 5.0)
        assert _S1.display_name() not in selected
        assert _S2.display_name() in selected

    def test_exact_threshold_boundary_included(self) -> None:
        """A strategy exactly at the threshold (100% * (1 + tol/100)) is included."""
        results = _make_results([100, 105, 200])
        selected = OptimizationPhase._apply_tolerance(results, 5.0)
        assert _S1.display_name() in selected
        assert _S2.display_name() in selected


# ---------------------------------------------------------------------------
# Fast exit: live selection over persisted rows (the only sanctioned reader)
# ---------------------------------------------------------------------------

class TestFastExitLiveSelection:
    """All winner pairs COMPLETE → REUSED with the selection computed live.

    Bug guarded (supersedes the old tolerance-reapply class): a tolerance
    change used to be persisted-decision currency — a cheap re-select
    execution plus a sidecar rewrite. Selection is now a pure derivation
    from the current tolerance over the persisted rows: a change costs
    nothing (no phase work, no write).
    """

    def _setup(self, tmp_path: Path, tolerance: float):
        strategies = [_S1, _S2, _S3]
        phase, work_dir = _make_phase(tmp_path, strategies, tolerance=tolerance)
        chunks = [
            _make_chunk(float(i * 10), float((i + 1) * 10), tmp_path)
            for i in range(2)
        ]
        _wire_chunks(phase, chunks)
        for s in strategies:
            for chunk in chunks:
                _seed_winner(work_dir, s, chunk)
        _persist_optimization(
            phase, _make_results([100, 104, 120]),
            test_chunks=[c.safe_name() for c in chunks],
        )
        return phase, work_dir

    def test_tolerance_applied_live(self, tmp_path: Path) -> None:
        """Tolerance 25% selects all three — recomputed live, no re-encoding."""
        phase, _ = self._setup(tmp_path, tolerance=25.0)
        result = phase.run(dry_run=False)
        assert result.outcome is PhaseOutcome.REUSED
        assert [s.display_name() for s in result.selected_strategies] == [
            s.display_name() for s in [_S1, _S2, _S3]
        ]

    def test_zero_tolerance_selects_best_only(self, tmp_path: Path) -> None:
        phase, _ = self._setup(tmp_path, tolerance=0.0)
        result = phase.run(dry_run=False)
        assert result.outcome is PhaseOutcome.REUSED
        assert result.selected_strategies == [_S1]

    def test_fast_exit_writes_nothing(self, tmp_path: Path) -> None:
        """The fast exit is read-only — the sidecar stays byte-identical."""
        phase, work_dir = self._setup(tmp_path, tolerance=10.0)
        sidecar = work_dir / "optimization.yaml"
        before = sidecar.read_bytes()
        phase.run(dry_run=False)
        assert sidecar.read_bytes() == before

    def test_missing_winner_keeps_work_pending(self, tmp_path: Path) -> None:
        """Presence rules: a strategy without complete pairs is to-test."""
        strategies = [_S1, _S2, _S3]
        phase, work_dir = _make_phase(tmp_path, strategies, tolerance=5.0)
        chunks = [_make_chunk(0.0, 10.0, tmp_path)]
        _wire_chunks(phase, chunks)
        for s in (strategies[0], strategies[1]):
            _seed_winner(work_dir, s, chunks[0])
        _persist_optimization(
            phase, _make_results([100, 104, 120]),
            test_chunks=[c.safe_name() for c in chunks],
        )
        result = phase.run(dry_run=True)
        assert result.outcome is PhaseOutcome.PENDING


# ---------------------------------------------------------------------------
# §99: selection derives from live, plan-scoped state — never stale rows
# ---------------------------------------------------------------------------

class TestSelectionFromLiveState:
    """Rows for strategies outside the run's plan never reach selection.

    Bug guarded (TODO §99, live 2026-10-05): the execution path merged
    persisted rows unscoped, ranked a stale smallest-size strategy first,
    selected it, and the silent name-drop then left Encoding with an empty
    selection. Rows outside the plan are now unread on every path.
    """

    def test_stale_rows_never_selected_on_fast_exit(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Plan-scoped fast exit: a tiny stale row cannot win selection and
        is not even displayed."""
        plan_strategies = [_S1, _S3]
        phase, work_dir = _make_phase(tmp_path, plan_strategies, tolerance=5.0)
        chunks = [_make_chunk(0.0, 10.0, tmp_path), _make_chunk(10.0, 20.0, tmp_path)]
        _wire_chunks(phase, chunks)
        for s in plan_strategies:
            for chunk in chunks:
                _seed_winner(work_dir, s, chunk)
        # Stale table from a previous run's strategy set: the old bug picked
        # the tiny stale row ("smallest size") and crashed downstream.
        _persist_optimization(
            phase,
            [
                StrategyRow(strategy=_S2.display_name(), size_bytes=100),
                StrategyRow(strategy="h264+veryslow", size_bytes=110),
                StrategyRow(strategy=_S1.display_name(), size_bytes=200),
                StrategyRow(strategy=_S3.display_name(), size_bytes=300),
            ],
            test_chunks=[c.safe_name() for c in chunks],
        )

        with caplog.at_level(logging.INFO, logger="pyqenc.phases.optimization"):
            result = phase.run(dry_run=False)

        assert result.outcome is PhaseOutcome.REUSED
        assert result.selected_strategies == [_S1]
        assert _S2.display_name() not in caplog.text
        assert "h264+veryslow" not in caplog.text

    def test_processing_rewrites_table_without_stale_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Bug guarded (laundering): the mid-run save used to persist the
        unfiltered cache back — stale rows survived into the new sidecar.
        The final table now derives from the live ledger, plan-scoped."""
        from unittest.mock import MagicMock as _MM

        from pyqenc.phases.encoding import _EncodingResult

        strategies = [_S1, _S2, _S3]
        phase, work_dir = _make_phase(tmp_path, strategies, tolerance=5.0)
        chunks = [_make_chunk(0.0, 10.0, tmp_path), _make_chunk(10.0, 20.0, tmp_path)]
        _wire_chunks(phase, chunks)
        # Winners already on disk for S1/S2; S3 is pending this run.
        for s in (strategies[0], strategies[1]):
            for chunk in chunks:
                _seed_winner(work_dir, s, chunk, size_bytes=100 if s is _S1 else 105)
        _persist_optimization(
            phase,
            [
                StrategyRow(strategy="h264+veryslow", size_bytes=90),
                StrategyRow(strategy=_S1.display_name(), size_bytes=200),
                StrategyRow(strategy=_S2.display_name(), size_bytes=210),
            ],
            test_chunks=[c.safe_name() for c in chunks],
        )

        async def _fake_parallel(**_kwargs: object) -> _EncodingResult:
            for chunk in chunks:
                _seed_winner(work_dir, _S3, chunk, size_bytes=150)
            return _EncodingResult()

        monkeypatch.setattr(
            "pyqenc.phases.optimization._make_encoder", lambda **_kw: _MM(),
        )
        monkeypatch.setattr(
            "pyqenc.phases.optimization._encode_pairs", _fake_parallel,
        )

        result = phase.run(dry_run=False)

        assert result.outcome is PhaseOutcome.COMPLETED
        plan_names = {s.display_name() for s in strategies}
        assert {s.display_name() for s in result.selected_strategies} <= plan_names
        persisted = load_optimization_sidecar(work_dir / "optimization.yaml")
        assert persisted is not None
        assert {r.strategy for r in persisted.summary} == plan_names
        # Sizes derive from the live winner files (2 chunks x seeded bytes).
        by_name = {r.strategy: r for r in persisted.summary}
        assert by_name[_S1.display_name()].size_bytes == 200
        assert by_name[_S3.display_name()].size_bytes == 300

    def test_missing_table_rows_derive_only(self, tmp_path: Path) -> None:
        """All pairs complete but the table misses a plan strategy → sizes
        derive live from the ledger, a fresh table is saved, nothing encodes
        (COMPLETED without any encoder mocks is itself the proof)."""
        plan_strategies = [_S1, _S2]
        phase, work_dir = _make_phase(tmp_path, plan_strategies, tolerance=5.0)
        chunks = [_make_chunk(0.0, 10.0, tmp_path), _make_chunk(10.0, 20.0, tmp_path)]
        _wire_chunks(phase, chunks)
        for s in plan_strategies:
            for chunk in chunks:
                _seed_winner(work_dir, s, chunk, size_bytes=100 if s is _S1 else 110)
        # Table covers only S1 — S2's row is missing.
        _persist_optimization(
            phase,
            [StrategyRow(strategy=_S1.display_name(), size_bytes=1)],
            test_chunks=[c.safe_name() for c in chunks],
        )

        result = phase.run(dry_run=False)

        assert result.outcome is PhaseOutcome.COMPLETED
        assert result.selected_strategies == [_S1]  # 200 vs 220 at 5% tolerance
        persisted = load_optimization_sidecar(work_dir / "optimization.yaml")
        assert persisted is not None
        by_name = {r.strategy: r for r in persisted.summary}
        assert by_name[_S1.display_name()].size_bytes == 200
        assert by_name[_S2.display_name()].size_bytes == 220

    def test_missing_sidecar_wipes_winners(self, tmp_path: Path) -> None:
        """No sidecar → winner currency is unknown → conservative wipe +
        replay from attempts (the pairs become pending again)."""
        from pyqenc.constants import ENCODED_OUTPUT_DIR

        plan_strategies = [_S1, _S2]
        phase, work_dir = _make_phase(tmp_path, plan_strategies, tolerance=5.0)
        chunks = [_make_chunk(0.0, 10.0, tmp_path)]
        _wire_chunks(phase, chunks)
        for s in plan_strategies:
            _seed_winner(work_dir, s, chunks[0])
        assert (work_dir / ENCODED_OUTPUT_DIR).exists()

        result = phase.run(dry_run=True)

        assert result.outcome is PhaseOutcome.PENDING
        assert not (work_dir / ENCODED_OUTPUT_DIR / _S1.safe_name()).exists()


# ---------------------------------------------------------------------------
# Selection belt — programmatically-impossible states, caught at assembly
# ---------------------------------------------------------------------------

class TestSelectionBelt:
    """Contract asserts in ``_make_result``: selection ⊆ plan, non-empty on success."""

    def test_selection_outside_plan_raises(self, tmp_path: Path) -> None:
        phase, _ = _make_phase(tmp_path, [_S1, _S2])
        phase._selected_names = ["not-a-strategy"]
        with pytest.raises(AssertionError, match="escaped the plan"):
            phase._make_result(PhaseOutcome.COMPLETED, [], "message")

    def test_empty_selection_raises_on_success(self, tmp_path: Path) -> None:
        phase, _ = _make_phase(tmp_path, [_S1, _S2])
        phase._selected_names = []
        with pytest.raises(AssertionError, match="at least one strategy"):
            phase._make_result(PhaseOutcome.COMPLETED, [], "message")

    def test_failed_result_allows_empty_selection(self, tmp_path: Path) -> None:
        phase, _ = _make_phase(tmp_path, [_S1, _S2])
        result = phase._make_result(PhaseOutcome.FAILED, [], "error")
        assert result.selected_strategies == []


# ---------------------------------------------------------------------------
# All-strategies mode
# ---------------------------------------------------------------------------

class TestAllStrategiesMode:
    """Tests for all-strategies mode (optimize=False)."""

    def test_returns_all_configured_strategies(self, tmp_path: Path) -> None:
        strategies = [_S1, _S2, _S3]
        phase, _ = _make_phase(tmp_path, strategies, optimize=False)
        result = phase.run(dry_run=False)

        assert result.is_complete is True
        assert sorted(s.display_name() for s in result.selected_strategies) == sorted(s.display_name() for s in strategies)

    def test_no_winners_in_all_strategies_mode(self, tmp_path: Path) -> None:
        """All-strategies mode runs no test encodes — no winner rows, no
        aggregated records on the result (they stay in optimization.yaml)."""
        phase, _ = _make_phase(tmp_path, [_S1, _S2], optimize=False)
        result = phase.run(dry_run=False)

        assert result.winners == []

    def test_no_optimize_logs_teaching_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Search + --no-optimize: the all-strategies path states its effect —
        every strategy fully encodes and is kept (fixed mode logs its own
        skip line; a single strategy needs no line — its count speaks)."""
        with caplog.at_level(logging.INFO, logger="pyqenc.phases.optimization"):
            phase, _ = _make_phase(tmp_path, [_S1, _S2], optimize=False)
            phase.run(dry_run=True)
        assert "no elimination" in caplog.text
        assert "encodes the full video" in caplog.text


class TestMeasureOptOut:
    """The fixed-mode optimization-phase skip: measurements kept on both
    sides of the flag where a consumer exists, skipped where none does.

    ``--no-optimize`` skips the phase entirely (nothing eliminates — no
    anchor, attempts encode unmeasured, merged measurement remains); the
    measurement opt-out additionally skips the degenerate single-strategy
    population, while a multi-strategy elimination still runs its own
    measured test population (§123 keeps the anchor for measured runs).
    """

    _SKIP_MESSAGE = "all-strategies mode — skipping optimization"

    def _run_fixed(
        self,
        tmp_path: Path,
        *,
        optimize: bool,
        measure: bool,
        strategy_names: list[str],
    ):
        phase, _, _ = _make_fixed_phase(
            tmp_path, strategy_names=strategy_names,
            optimize=optimize, measure=measure,
        )
        return phase.run(dry_run=True)

    def test_no_measure_no_optimize_skips_phase(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="pyqenc.phases.optimization"):
            result = self._run_fixed(
                tmp_path, optimize=False, measure=False,
                strategy_names=["h265-aq+slow", "h264+slow"],
            )
        assert result.message == self._SKIP_MESSAGE
        assert "no strategy decision is needed" in caplog.text
        assert "pyqenc measure" in caplog.text

    def test_no_measure_single_strategy_skips_phase(self, tmp_path: Path) -> None:
        result = self._run_fixed(
            tmp_path, optimize=True, measure=False,
            strategy_names=["h265-aq+slow"],
        )
        assert result.message == self._SKIP_MESSAGE

    def test_no_measure_optimize_multi_runs_phase(self, tmp_path: Path) -> None:
        """A strategy decision is wanted — the test population runs even
        under the measurement opt-out (dominance + anchor need it)."""
        result = self._run_fixed(
            tmp_path, optimize=True, measure=False,
            strategy_names=["h265-aq+slow", "h264+slow"],
        )
        assert result.message != self._SKIP_MESSAGE

    def test_measure_no_optimize_skips_phase(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """``--no-optimize`` skips the phase on measured runs too: nothing
        eliminates, so no anchor exists and attempts encode unmeasured —
        the skip line says so, and the merged-output measurement remains."""
        with caplog.at_level(logging.INFO, logger="pyqenc.phases.optimization"):
            result = self._run_fixed(
                tmp_path, optimize=False, measure=True,
                strategy_names=["h265-aq+slow", "h264+slow"],
            )
        assert result.message == self._SKIP_MESSAGE
        assert "no elimination" in caplog.text
        assert "unmeasured" in caplog.text
        assert "merged-output measurement remains" in caplog.text


# ---------------------------------------------------------------------------
# The per-pair ledger (Req 8 — Correctness Property 5)
# ---------------------------------------------------------------------------

def _make_chunk(cid_start: float, cid_end: float, tmp_path: Path):
    """A real VideoStreamChunk over a minimal extended stream."""
    from fractions import Fraction

    from pyqenc.stream_model import (
        ExtendedVideoStream,
        VideoStream,
        VideoStreamChunk,
        VideoStreamInfo,
    )
    return VideoStreamChunk(
        stream=ExtendedVideoStream(
            stream=VideoStream(
                file=ProbedFile(fingerprint=_STUB_SOURCE_FP, path=tmp_path / "source.mkv"),
                info=VideoStreamInfo(
                    track_id=0, codec_name="hevc", fps=24.0,
                    fps_fraction=Fraction(24, 1), resolution="1920x1080",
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


class TestPairLedger:
    def _phase_with_chunks(
        self,
        tmp_path: Path,
        n_strategies: int,
        chunks: list,
    ):
        """Wire a real chunk set into the phase's ChunkingPhase dependency.

        ``chunks`` are used verbatim as the test set (no random selection):
        the persisted-selection path in ``_resolve_test_chunks`` reads them
        back by id.
        """
        phase, work_dir = _make_phase(tmp_path, [_S1, _S2, _S3][:n_strategies])
        _wire_chunks(phase, chunks)
        # Persist the full chunk set as the test selection so recovery is
        # deterministic (the fresh random pick stays covered by the e2e run).
        _persist_optimization(
            phase, [],
            test_chunks=[c.safe_name() for c in chunks],
        )
        return phase, work_dir, chunks

    def test_fresh_ledger_counts_attempts_not_strategies(self, tmp_path: Path, caplog) -> None:
        """Bug guarded (Req 8.1): the recovery line counting per-strategy
        records instead of winning attempts — 3 test chunks x 3 strategies
        is 9 attempts to produce, and the line must say so."""
        import logging as _logging

        chunks = [_make_chunk(float(i * 10), float((i + 1) * 10), tmp_path) for i in range(3)]
        phase, _, _ = self._phase_with_chunks(tmp_path, 3, chunks)
        with caplog.at_level(_logging.INFO):
            result = phase.run(dry_run=True)

        assert result.outcome == PhaseOutcome.PENDING
        assert any(
            "Recovery: 9 total, 9 wanted (0 complete, 0 partial, 9 absent) — nothing to reuse"
            in r.message
            for r in caplog.records
        ), [r.message for r in caplog.records if "Recovery" in r.message]

    def test_ledger_size_is_chunks_times_strategies(self, tmp_path: Path) -> None:
        """Correctness Property 5: ledger size == |test chunks| x |strategies|;
        row states are per-pair and presence-based."""
        chunks = [_make_chunk(float(i * 10), float((i + 1) * 10), tmp_path) for i in range(2)]
        phase, _, chunks = self._phase_with_chunks(tmp_path, 3, chunks)
        recovery = phase._recover()
        assert len(recovery.artifacts) == 6
        assert all(
            a.state == ArtifactState.ABSENT for a in recovery.artifacts
        )
        assert {a.payload.strategy.display_name() for a in recovery.artifacts} == {
            _S1.display_name(), _S2.display_name(), _S3.display_name(),
        }
        assert {a.payload.chunk.safe_name() for a in recovery.artifacts} == {
            c.safe_name() for c in chunks
        }

    def test_complete_only_when_winner_on_disk(self, tmp_path: Path) -> None:
        """Bug guarded (Req 8.2): a row aggregated as cached while its winner
        is missing on disk — the attempt would silently re-run or, worse, be
        reported as produced."""
        chunks = [_make_chunk(0.0, 10.0, tmp_path)]
        phase, work_dir, chunks = self._phase_with_chunks(tmp_path, 1, chunks)
        recovery = phase._recover()
        assert all(a.state == ArtifactState.ABSENT for a in recovery.artifacts)
        assert recovery.pending is True

        # Fabricate the winner (file + result sidecar) for the single pair.
        from decimal import Decimal

        from pyqenc.constants import ENCODED_OUTPUT_DIR
        from pyqenc.stream_model import EncodedChunk as _EC
        from pyqenc.utils.yaml_utils import write_yaml_atomic

        chunk = chunks[0]
        strat = _S1
        strategy_dir = work_dir / ENCODED_OUTPUT_DIR / strat.safe_name()
        strategy_dir.mkdir(parents=True, exist_ok=True)
        winner = strategy_dir / _EC.format_winner_file_name(chunk.safe_name())
        winner.write_bytes(b"x" * 16)
        write_yaml_atomic(
            strategy_dir / _EC.format_winner_sidecar_name(chunk.safe_name()),
            WinnerSidecar(
                quality=Decimal(20),
                frame_count=24, metrics={}, targets_met=True,
            ).model_dump(exclude_none=True),
        )

        phase2, _, _ = self._phase_with_chunks(tmp_path, 1, chunks)
        recovery2 = phase2._recover()
        assert [a.state for a in recovery2.artifacts] == [ArtifactState.COMPLETE]
        # The pair is complete, but the persisted table carries no rows —
        # sizes/selection must be re-derived, so work IS pending.
        assert recovery2.pending is True



# ---------------------------------------------------------------------------
# Fixed-mode entry: cleanup guard, winner wipe, banner (Req 5-7)
# ---------------------------------------------------------------------------

from decimal import Decimal

from pyqenc.constants import ENCODED_OUTPUT_DIR

_STUB_SOURCE_FP = SizedFingerprint(token="0" * 32, size=64)
"""Stub source identity — phases read the job File's fingerprint."""



def _make_fixed_phase(
    tmp_path: Path,
    *,
    strategy_names: list[str],
    cleanup: CleanupLevel = CleanupLevel.NONE,
    optimize: bool = True,
    measure: bool = True,
) -> tuple[OptimizationPhase, Path, EncodingPlan]:
    """An OptimizationPhase harness whose run plan pins the knob via -q semantics.

    The override is applied exactly as ``_build_config`` applies it: passed to
    ``build_encoding_plan`` together with the strategy patterns —
    ``plan.fixed_quality`` derives True for every matched strategy.
    """
    from pyqenc.phases.chunking import ChunkingPhase as _CP
    from pyqenc.phases.chunking import ChunkingPhaseResult
    from pyqenc.phases.job import JobPhase as _JP
    from pyqenc.phases.probe import ProbePhase as _PP
    from pyqenc.phases.probe import ProbePhaseResult



    config = _APP_CONFIG.model_copy(deep=True)
    plan = config.build_encoding_plan(optimize=optimize, measure=measure,
        strategies = strategy_names,
        quality    = (Decimal("18"), Decimal("18")),
    )
    assert plan.fixed_quality, "harness must derive a fixed run"

    src = tmp_path / "source.mkv"
    src.write_bytes(b"\x00" * 1024)
    work_dir = tmp_path / "work"

    job = JobPhase(
        config, {},
        source     = src,
        work_dir   = work_dir,
        force      = False,
        cleanup    = cleanup,
        no_metrics = True,
        collector  = MagicMock(),
    )
    job.run(dry_run=False)
    phases: PhaseRegistry = {_JP: job}

    probe = _PP(config, phases, collector=MagicMock(), crop_params=None, plan=plan)
    probe.result = ProbePhaseResult(
        outcome=PhaseOutcome.COMPLETED, message="stub", plan=plan, stream=None,
    )
    phases[_PP] = probe

    chunking = _CP(config, phases, collector=MagicMock())
    chunking.result = ChunkingPhaseResult(outcome=PhaseOutcome.COMPLETED, message="stub", chunks=[])
    phases[_CP] = chunking

    phase = OptimizationPhase(config, phases=phases, collector=MagicMock())
    return phase, work_dir, plan


def _seed_encoded_winner(work_dir: Path, strategy: Strategy) -> Path:
    """Create an ``encoded/<strategy>/`` winner (file + sidecar) to observe wipes."""
    strategy_dir = work_dir / ENCODED_OUTPUT_DIR / strategy.safe_name()
    strategy_dir.mkdir(parents=True, exist_ok=True)
    winner = strategy_dir / "chunk-001.1920x1080.q18.mkv"
    winner.write_bytes(b"x" * 32)
    (strategy_dir / "chunk-001.1920x1080.yaml").write_text("quality: 18\n", encoding="utf-8")
    return strategy_dir


class TestRunBoundaryGuard:
    """Fixed + cleanup >= INTERMEDIATE is a run-configuration contradiction,
    validated at the plan boundary (api) — never a phase skip (Req 55)."""

    @staticmethod
    def _plan(fixed: bool) -> EncodingPlan:
        if fixed:
            return _APP_CONFIG.build_encoding_plan(optimize=True, measure=True,
                strategies=["h265-aq+slow"],
                quality=(Decimal(18), Decimal(18)),
            )
        return _APP_CONFIG.build_encoding_plan(optimize=True, measure=True,
            targets=["vmaf-min:93.0"], strategies=["h265-aq+slow", "h264+slow"],
        )

    @pytest.mark.parametrize("level", [CleanupLevel.INTERMEDIATE, CleanupLevel.ALL])
    def test_guard_rejects_fixed_plus_cleanup(self, level: CleanupLevel) -> None:
        from pyqenc.api import _validate_run_configuration

        with pytest.raises(ValueError, match="re-derivation substrate"):
            _validate_run_configuration(self._plan(fixed=True), level)

    def test_guard_passes_fixed_without_cleanup(self) -> None:
        from pyqenc.api import _validate_run_configuration

        _validate_run_configuration(self._plan(fixed=True), CleanupLevel.NONE)

    def test_guard_never_applies_to_searched_runs(self) -> None:
        from pyqenc.api import _validate_run_configuration

        _validate_run_configuration(self._plan(fixed=False), CleanupLevel.ALL)

    def test_guard_ignores_audio_only_runs(self) -> None:
        """A planless (audio-only) closure has no fixed run to contradict."""
        from pyqenc.api import _validate_run_configuration

        _validate_run_configuration(None, CleanupLevel.ALL)


class TestWinnerWipeSemantics:
    """Winner wipes are CONDITION-driven now: the §99 unknown-currency wipe
    (sidecar missing + winners present) is mode-independent; a CURRENT
    sidecar wipes nothing (the pending gate alone decides — O-1/O-2).

    Fixed runs no longer take an all-strategies skip path (§123), so these
    exercise the search-mode skip path — the ladder semantics are shared.
    """

    def test_missing_sidecar_wipes_on_searched_runs_too(self, tmp_path: Path) -> None:
        """The conservative §99 wipe fires on the skip path too — searched
        winners without a sidecar are unknown currency."""
        phase, work_dir = _make_phase(tmp_path, [_S1], optimize=False, force=False)
        seeded = _seed_encoded_winner(work_dir, _S1)
        phase.run(dry_run=False)
        assert not seeded.exists()

    def test_current_sidecar_wipes_nothing_on_rerun(self, tmp_path: Path) -> None:
        """O-2: a rerun with the SAME keys performs no invalidation —
        winners stay (the pending gate decides reuse)."""
        phase, work_dir = _make_phase(tmp_path, [_S1], optimize=False, force=False)
        seeded = _seed_encoded_winner(work_dir, _S1)
        # First run persists the current keys (§99 wipes the seeded winner —
        # so seed again after the sidecar exists).
        phase.run(dry_run=False)
        seeded = _seed_encoded_winner(work_dir, _S1)

        phase2, _ = _make_phase(tmp_path, [_S1], optimize=False, force=False)
        phase2.run(dry_run=False)

        assert seeded.exists(), "same keys + current sidecar → no wipe"

    def test_wipe_skipped_on_dry_run(self, tmp_path: Path) -> None:
        phase, work_dir = _make_phase(tmp_path, [_S1], optimize=False, force=False)
        _seed_encoded_winner(work_dir, _S1)
        phase.run(dry_run=True)
        # A dry run changes nothing — the wipe waits for the executing run.
        assert (work_dir / ENCODED_OUTPUT_DIR).exists()


class TestStrategyFingerprintWipe:
    """Req 39's letter: the permission-gated args wipe removes ONLY the
    changed strategies' attempts and winners — the §99 cascade must not
    fire afterwards (2026-10-08 audit minor, promoted to a fix)."""

    def test_only_changed_strategy_wiped(self, tmp_path: Path) -> None:
        from pyqenc.phases.job import JobPhase as _JP
        from pyqenc.phases.optimization import (
            SearchOptimizationSidecar,
            current_optimization_sidecar,
        )

        # force=True grants the permission the fatal band demands.
        phase, work_dir = _make_phase(
            tmp_path, [_S1, _S2], optimize=True, force=True,
        )
        chunks = [_make_chunk(0.0, 10.0, tmp_path), _make_chunk(10.0, 20.0, tmp_path)]
        _wire_chunks(phase, chunks)
        for strategy in (_S1, _S2):
            for chunk in chunks:
                _seed_winner(work_dir, strategy, chunk)

        # Persist a sidecar whose keys match the run EXCEPT S1's args
        # fingerprint (simulating S1's codec args having changed since).
        job      = phase._phases[_JP]
        probe    = next(
            ph for cls, ph in phase._phases.items() if cls.__name__ == "ProbePhase"
        )
        chunking = next(
            ph for cls, ph in phase._phases.items() if cls.__name__ == "ChunkingPhase"
        )
        assert job.result is not None and probe.result is not None
        assert chunking.result is not None
        stale = current_optimization_sidecar(
            plan        = probe.result.plan,
            source      = job.result.file.payload.fingerprint,
            chunks      = fingerprinter.of_ids(
                a.payload.safe_name() for a in chunking.result.chunks
            ),
            probe       = probe.result.probe_fingerprint(),
            sampling    = phase._config.measurement.sampling,
            test_chunks = [c.safe_name() for c in chunks],
            summary     = [],
        )
        data = stale.model_dump()
        data["strategies"][_S1.display_name()] = Fingerprint(token="f" * 32).model_dump()
        save_model(
            work_dir / "optimization.yaml",
            SearchOptimizationSidecar.model_validate(data),
        )

        s1_dir = work_dir / "encoded" / _S1.safe_name()
        s2_dir = work_dir / "encoded" / _S2.safe_name()
        assert s1_dir.exists() and s2_dir.exists()

        phase.run(dry_run=False)  # encode of S1's pairs fails on fake media

        assert not s1_dir.exists(), "changed strategy's winners must be wiped"
        assert s2_dir.exists(), "unchanged strategy's winners must SURVIVE (Req 39)"
        for path in s2_dir.glob("*.mkv"):
            assert path.exists()


class TestFixedQualityBanner:
    """One prominent WARNING banner per fixed run; never on searched runs (Req 5)."""

    def _banner_count(self, caplog: pytest.LogCaptureFixture) -> int:
        return caplog.text.count("FIXED QUALITY MODE")

    def test_banner_single_strategy(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="pyqenc.phases.optimization"):
            phase, _, _ = _make_fixed_phase(tmp_path, strategy_names=["h265-aq+slow"])
            phase.run(dry_run=False)
        assert self._banner_count(caplog) == 1
        assert "CRF=18" in caplog.text
        assert "per-chunk quality search disabled" in caplog.text
        assert "NOT comparable across encoder families" in caplog.text
        # Single strategy: no every-survivor-encodes line.
        assert "fully encode the video" not in caplog.text

    def test_banner_multi_strategy_heads_up(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="pyqenc.phases.optimization"):
            phase, _, _ = _make_fixed_phase(
                tmp_path, strategy_names=["h265-aq+slow", "h264+slow"],
            )
            phase.run(dry_run=True)
        assert self._banner_count(caplog) == 1
        assert "every surviving strategy will fully encode the video" in caplog.text

    def test_banner_emitted_at_warning_level(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        phase, _, _ = _make_fixed_phase(tmp_path, strategy_names=["h265-aq+slow"])
        phase.run(dry_run=False)
        banner_records = [r for r in caplog.records if "FIXED QUALITY MODE" in r.getMessage()]
        assert banner_records and all(r.levelno == logging.WARNING for r in banner_records)

    def test_banner_promises_final_check_only_when_measuring(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The merged-output measurement line is a promise the run must keep —
        present when the run measures, dropped on the opt-out (merge
        measurement is skipped entirely, so no final check is promised)."""
        with caplog.at_level(logging.WARNING, logger="pyqenc.phases.optimization"):
            phase, _, _ = _make_fixed_phase(tmp_path, strategy_names=["h265-aq+slow"])
            phase.run(dry_run=False)
        assert self._banner_count(caplog) == 1
        assert "final quality check" in caplog.text

    def test_banner_drops_final_check_line_when_opted_out(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="pyqenc.phases.optimization"):
            phase, _, _ = _make_fixed_phase(
                tmp_path, strategy_names=["h265-aq+slow"], measure=False,
            )
            phase.run(dry_run=False)
        assert self._banner_count(caplog) == 1
        assert "final quality check" not in caplog.text

    def test_banner_notes_unmeasured_attempts_when_elimination_still_measures(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Optimize + multiple strategies under the opt-out: the elimination
        still runs on its own measured test population while attempts encode
        unmeasured — the banner states that implied behavior in place of the
        dropped final-check promise."""
        with caplog.at_level(logging.WARNING, logger="pyqenc.phases.optimization"):
            phase, _, _ = _make_fixed_phase(
                tmp_path,
                strategy_names=["h265-aq+slow", "h264+slow"], measure=False,
            )
            phase.run(dry_run=True)
        assert self._banner_count(caplog) == 1
        assert "attempts encode unmeasured" in caplog.text
        assert "test population" in caplog.text
        assert "final quality check" not in caplog.text

    def test_no_banner_on_searched_runs(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        phase, _ = _make_phase(tmp_path, [_S1, _S2], optimize=False, force=False)
        phase.run(dry_run=False)
        assert self._banner_count(caplog) == 0

    def test_banner_lists_per_strategy_knobs_when_not_uniform(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Collapsed config profiles of different values (no -q): the banner
        # falls back to a per-strategy fixed-knob listing.
        from pyqenc.phases.chunking import ChunkingPhase as _CP
        from pyqenc.phases.chunking import ChunkingPhaseResult
        from pyqenc.phases.probe import ProbePhase as _PP
        from pyqenc.phases.probe import ProbePhaseResult

        config_dict = _APP_CONFIG.model_dump()
        config_dict["profiles"]["h265-aq"]["quality_range"] = [18.0, 18.0]
        config_dict["profiles"]["h264"]["quality_range"] = [20.0, 20.0]
        config_dict["encoding"]["strategies"] = ["h265-aq", "h264"]
        config = AppConfig.model_validate(config_dict)
        plan = config.build_encoding_plan(optimize=True, measure=True)
        assert plan.fixed_quality

        src = tmp_path / "source.mkv"
        src.write_bytes(b"\x00" * 1024)
        job = JobPhase(
            config, {}, source=src, work_dir=tmp_path / "work", force=False,
            cleanup=CleanupLevel.NONE, no_metrics=True, collector=MagicMock(),
        )
        job.run(dry_run=False)
        phases: PhaseRegistry = {JobPhase: job}
        probe = _PP(config, phases, collector=MagicMock(), crop_params=None, plan=plan)
        probe.result = ProbePhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="stub", plan=plan, stream=None,
        )
        phases[_PP] = probe
        chunking = _CP(config, phases, collector=MagicMock())
        chunking.result = ChunkingPhaseResult(outcome=PhaseOutcome.COMPLETED, message="stub", chunks=[])
        phases[_CP] = chunking

        phase = OptimizationPhase(config, phases=phases, collector=MagicMock())
        with caplog.at_level(logging.WARNING, logger="pyqenc.phases.optimization"):
            phase.run(dry_run=False)
        assert "knob pinned (h265-aq+slow: CRF=18.0, h264+veryslow: CRF=20.0)" in caplog.text

# ---------------------------------------------------------------------------
# Fixed compared-run optimization: pruning, anchor, anchor targets (Req 8)
# ---------------------------------------------------------------------------

def _result(
    name: str,
    size: int,
    metrics: Mapping[MetricStatKey, float] | dict[str, float],
) -> StrategyRow:
    """A StrategyRow with metrics (the fixed-mode pruning input).

    ``metrics`` arrive in the persisted (stringly) form or as a typed
    targeted map — both validate through the row's own boundary (string
    keys parse into pairs; a role instance passes through).
    """
    return StrategyRow.model_validate(
        {"strategy": name, "size_bytes": size, "metrics": metrics},
    )


class TestDominancePruning:
    """Pareto dominance pruning — selection removes only dominated strategies."""

    _M: ClassVar[TargetedMetrics] = _tm(vmaf_median=91.0, vif_median=84.0)

    def test_h264_pruned_by_h265(self) -> None:
        """Strictly-worse (bigger AND lower metrics) strategy is pruned."""
        results = [
            _result("h265+slow", 1000, _tm(vmaf_median=93.0, vif_median=90.0)),
            _result("h264+slow", 1200, _tm(vmaf_median=91.5, vif_median=85.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["h265+slow"]

    def test_av1_vs_h265_both_survive(self) -> None:
        """Smaller-but-worse vs bigger-but-better — neither dominates."""
        results = [
            _result("av1+slow", 1000, _tm(vmaf_median=91.0, vif_median=84.0)),
            _result("h265+slow", 1400, _tm(vmaf_median=93.0, vif_median=90.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == [
            "av1+slow", "h265+slow",
        ]

    def test_exact_duplicates_coexist(self) -> None:
        """Equal size and equal metrics both directions — no strict inequality,
        no dominance, both survive."""
        results = [
            _result("a+slow", 1000, dict(self._M)),
            _result("b+slow", 1000, dict(self._M)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow", "b+slow"]

    def test_size_tie_metric_advantage_dominates(self) -> None:
        """Equal size, better metrics on one — the better one dominates."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=90.0)),
            _result("b+slow", 1000, _tm(vmaf_median=91.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["b+slow"]

    def test_failed_strategies_excluded(self) -> None:
        """size_bytes == 0 (failed encodes) never survives."""
        results = [
            _result("a+slow", 0, {}),
            _result("b+slow", 1000, _tm(vmaf_median=91.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["b+slow"]

    def test_metric_key_mismatch_incomparable(self) -> None:
        """Partial measurements cannot be honestly compared — both survive."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=91.0)),
            _result("b+slow", 1400, _tm(vmaf_median=93.0, vif_median=90.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow", "b+slow"]

    def test_all_measured_metrics_evaluated(self) -> None:
        """Dominance needs advantage on every compared statistic — a single
        deficit blocks the prune even when every other compared stat wins."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=93.0, vif_median=83.5)),
            _result("b+slow", 1400, _tm(vmaf_median=91.0, vif_median=84.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow", "b+slow"]

    def test_stability_stats_do_not_sway_dominance(self) -> None:
        """std/max-style statistics are outside the comparison set — a
        strategy that wins only those stays dominated."""
        results = [
            _result("a+slow", 1000, {
                "vmaf_p10": 90.0, "vmaf_median": 93.0, "vmaf_std": 1.0, "vmaf_max": 95.0,
            }),
            _result("b+slow", 1400, {
                "vmaf_p10": 88.0, "vmaf_median": 91.0, "vmaf_std": 2.0, "vmaf_max": 99.0,
            }),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow"]

    def test_near_tie_within_both_tolerances_prunes(self) -> None:
        """§97/Req 9: near-ties inside the tolerances count as equal — given
        no meaningful deficit, the strictly-cheaper one dominates (size is
        the tiebreak; the 2026-10-09 real-data shape)."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=91.0)),
            _result("b+slow", 1010, _tm(vmaf_median=91.05)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow"]

    def test_equal_size_near_equal_stats_coexist(self) -> None:
        """At equal size with ±stats inside the tolerances both directions —
        mutual near-duplicates coexist (size cannot break the tie)."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=93.0, vif_median=83.9)),
            _result("b+slow", 1000, _tm(vmaf_median=91.0, vif_median=84.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow", "b+slow"]

    def test_deficit_within_acceptance_delta_no_longer_blocks(self) -> None:
        """A deficit smaller than the metric's acceptance_delta (VIF 0.15)
        no longer blocks pruning — the tolerance is the 'good enough' bar."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=93.0, vif_median=83.9)),
            _result("b+slow", 1400, _tm(vmaf_median=91.0, vif_median=84.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow"]

    def test_deficit_beyond_acceptance_delta_blocks(self) -> None:
        """A deficit clearly beyond the acceptance_delta still blocks — a
        median surplus never covers a floor deficit (no compensation)."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=93.0, vif_median=83.5)),
            _result("b+slow", 1400, _tm(vmaf_median=91.0, vif_median=84.0)),
        ]
        assert OptimizationPhase._dominance_survivors(results, _TOL) == ["a+slow", "b+slow"]


class TestAnchorSelection:
    """The anchor is chosen AFTER pruning, from survivors (Req 8.2)."""

    def test_smallest_survivor_anchors(self) -> None:
        results = [
            _result("av1+slow", 1000, _tm(vmaf_median=91.0)),
            _result("h265+slow", 1400, _tm(vmaf_median=93.0)),
        ]
        survivors = OptimizationPhase._dominance_survivors(results, _TOL)
        assert OptimizationPhase._select_anchor(
            results, ["av1+slow", "h265+slow"], survivors,
        ) == "av1+slow"

    def test_dominated_size_minimum_not_anchor(self) -> None:
        """The overall size minimum can itself be dominated (equal size,
        worse metrics) — pruning first guarantees the anchor is on the front."""
        results = [
            _result("a+slow", 900, _tm(vmaf_median=80.0)),
            _result("b+slow", 900, _tm(vmaf_median=85.0)),
            _result("c+slow", 1200, _tm(vmaf_median=90.0)),
        ]
        survivors = OptimizationPhase._dominance_survivors(results, _TOL)
        assert survivors == ["b+slow", "c+slow"]
        assert OptimizationPhase._select_anchor(
            results, ["a+slow", "b+slow", "c+slow"], survivors,
        ) == "b+slow"

    def test_size_tie_breaks_by_resolved_order(self) -> None:
        """Exact-duplicate survivors at equal size: resolved order decides."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_median=91.0)),
            _result("b+slow", 1000, _tm(vmaf_median=91.0)),
        ]
        survivors = OptimizationPhase._dominance_survivors(results, _TOL)
        assert survivors == ["a+slow", "b+slow"]
        assert OptimizationPhase._select_anchor(
            results, ["b+slow", "a+slow"], survivors,
        ) == "b+slow"

    def test_unmeasured_survivor_cannot_anchor(self) -> None:
        results = [
            _result("a+slow", 1000, {}),
            _result("b+slow", 1400, _tm(vmaf_median=91.0)),
        ]
        survivors = OptimizationPhase._dominance_survivors(results, _TOL)
        assert OptimizationPhase._select_anchor(
            results, ["a+slow", "b+slow"], survivors,
        ) == "b+slow"

    def test_stability_only_survivor_cannot_anchor(self) -> None:
        """A survivor measured only on stats outside the comparison set has
        empty anchor targets — it must not anchor over a compared survivor."""
        results = [
            _result("a+slow", 1000, _tm(vmaf_std=1.5, vmaf_max=98.0)),
            _result("b+slow", 1400, _tm(vmaf_p10=88.0, vmaf_median=91.0)),
        ]
        survivors = OptimizationPhase._dominance_survivors(results, _TOL)
        assert OptimizationPhase._select_anchor(
            results, ["a+slow", "b+slow"], survivors,
        ) == "b+slow"

    def test_no_measured_survivors_no_anchor(self) -> None:
        results = [_result("a+slow", 1000, {})]
        assert OptimizationPhase._select_anchor(results, ["a+slow"], ["a+slow"]) is None


class TestAnchorTargets:
    """The anchor targets mirror the anchor's min-aggregated metrics (Req 8.3)."""

    def test_comparison_stats_only_sorted(self) -> None:
        """The anchor targets carry only the fixed-mode comparison statistics (p10,
        median) per metric — stability/shape stats stay out."""
        anchor = _result(
            "av1+slow", 1000,
            {
                "vif_p10": 81.0, "vif_median": 84.0, "vif_max": 92.0,
                "vmaf_p10": 88.5, "vmaf_median": 91.2, "vmaf_std": 1.0,
            },
        )
        targets = OptimizationPhase._anchor_targets_from(anchor)
        assert [(t.identity.metric, t.identity.statistic, t.value) for t in targets] == [
            (_MT.VMAF, _ST.P10, 88.5),
            (_MT.VMAF, _ST.MEDIAN, 91.2),
            (_MT.VIF, _ST.P10, 81.0),
            (_MT.VIF, _ST.MEDIAN, 84.0),
        ]

    def test_none_anchor_empty_set(self) -> None:
        assert OptimizationPhase._anchor_targets_from(None) == []


class TestAggregateStrategyMetrics:
    """Min-across-test-chunks aggregation from winner result sidecars."""

    def test_min_across_chunks(self, tmp_path: Path) -> None:
        from pyqenc.phases.encoding import _build_encoded_chunk
        from pyqenc.stream_model import EncodedChunk

        chunks = [_make_chunk(0.0, 10.0, tmp_path), _make_chunk(10.0, 20.0, tmp_path)]
        strategy = _S1
        encoded_chunks: dict[str, list[EncodedChunk]] = {}
        for i, chunk in enumerate(chunks):
            name = EncodedChunk.format_winner_file_name(chunk.safe_name())
            strategy_dir = tmp_path / "encoded" / strategy.safe_name()
            strategy_dir.mkdir(parents=True, exist_ok=True)
            (strategy_dir / name).write_bytes(b"x" * (100 * (i + 1)))
            # Result sidecar naming: the winner stem swap.
            save_model(
                strategy_dir / EncodedChunk.format_winner_sidecar_name(chunk.safe_name()),
                WinnerSidecar(
                    quality = Decimal(20),
                    frame_count = 24,
                    metrics = _tm(vmaf_median=91.0 + i, vif_median=84.0 - i),
                    targets_met = True,
                ),
            )
            encoded_chunks.setdefault(strategy.display_name(), []).append(
                _build_encoded_chunk(
                    chunk=chunk, strategy=strategy,
                    path=strategy_dir / name,
                    frame_count=24,
                )
            )

        phase, _, _ = _make_fixed_phase(tmp_path, strategy_names=["h265-aq+slow"])
        mins = phase._aggregate_strategy_metrics(
            tmp_path, chunks, strategy, encoded_chunks[strategy.display_name()],
        )
        assert mins == TargetedMetrics({
            _K(_MT.VMAF, _ST.MEDIAN): 91.0,
            _K(_MT.VIF, _ST.MEDIAN): 83.0,
        })

    def test_missing_sidecar_chunk_contributes_nothing(self, tmp_path: Path) -> None:
        from pyqenc.phases.encoding import _build_encoded_chunk
        from pyqenc.stream_model import EncodedChunk as _EC

        chunk = _make_chunk(0.0, 10.0, tmp_path)
        strategy = _S1
        strategy_dir = tmp_path / "encoded" / strategy.safe_name()
        strategy_dir.mkdir(parents=True, exist_ok=True)
        mkv = strategy_dir / _EC.format_winner_file_name(chunk.safe_name())
        mkv.write_bytes(b"x" * 100)
        # No sidecar next to the winner.
        encoded_chunks = {
            strategy.display_name(): [
                _build_encoded_chunk(
                    chunk=chunk, strategy=strategy,
                    path=mkv, frame_count=24,
                ),
            ],
        }
        phase, _, _ = _make_fixed_phase(tmp_path, strategy_names=["h265-aq+slow"])
        assert phase._aggregate_strategy_metrics(
            tmp_path, [chunk], strategy, encoded_chunks[strategy.display_name()],
        ) == TargetedMetrics()
class TestFixedComparedExecute:
    """The fixed compared-run execute path end to end (mocked encoder pool).

    Scenario (the design table): av1-analog smallest with lower metrics,
    h265-analog bigger with better metrics, h264-analog biggest with metrics
    strictly between — dominated by the h265-analog. Survivors are the first
    two; the anchor is the smallest survivor; the anchor targets mirror the
    anchor's min-aggregated metrics; tolerance is never consulted.
    """

    def _run_scenario(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        tolerance: float,
        sizes: dict[str, tuple[int, int]],
        metrics: dict[str, dict[str, float]],
    ) -> tuple[OptimizationPhaseResult, Path]:
        """Run a fixed compared optimization with fabricated test winners.

        The encoder pool is replaced by a stub that seeds each strategy's
        winner files + result sidecars (post-wipe) and returns the composed
        encoded-chunk map — sizes come from the fabricated files, metrics
        from the sidecars.
        """
        from pyqenc.phases.encoding import (
            _build_encoded_chunk,
            _EncodingResult,
        )
        from pyqenc.stream_model import EncodedChunk as _EC

        strategy_names = ["h265-aq", "h265", "h265-crisp"]
        phase, work_dir, plan = _make_fixed_phase(
            tmp_path, strategy_names=[f"{n}+slow" for n in strategy_names],
            optimize=True,
        )
        phase._config.optimization.tolerance = tolerance

        chunks = [_make_chunk(float(i * 10), float((i + 1) * 10), tmp_path) for i in range(2)]
        from pyqenc.phases.chunking import ChunkingPhaseResult
        chunking = next(
            ph for cls, ph in phase._phases.items() if cls.__name__ == "ChunkingPhase"
        )
        chunking.result = ChunkingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="stub",
            chunks=[Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks],
        )
        # Persist the full chunk set as the test selection (deterministic).
        _persist_optimization(
            phase, [],
            test_chunks=[c.safe_name() for c in chunks],
        )

        strategies = plan.strategies

        def _seed_and_compose() -> _EncodingResult:
            result = _EncodingResult()
            for chunk_idx, chunk in enumerate(chunks):
                for strategy in strategies:
                    display = strategy.display_name()
                    per_chunk = sizes[display][chunk_idx]
                    strategy_dir = work_dir / "encoded" / strategy.safe_name()
                    strategy_dir.mkdir(parents=True, exist_ok=True)
                    mkv = strategy_dir / _EC.format_winner_file_name(chunk.safe_name())
                    mkv.write_bytes(b"x" * per_chunk)
                    write_yaml_atomic(
                        strategy_dir / _EC.format_winner_sidecar_name(chunk.safe_name()),
                        {"quality": "18.0", "targets_met": True, "frame_count": 24, "metrics": metrics[display]},
                    )
                    result.encoded_chunks.setdefault(display, []).append(
                        _build_encoded_chunk(
                            chunk=chunk, strategy=strategy,
                            path=mkv, frame_count=24,
                        )
                    )
            return result

        async def _fake_parallel(**_kwargs: object) -> _EncodingResult:
            return _seed_and_compose()

        monkeypatch.setattr(
            "pyqenc.phases.optimization._make_encoder", lambda **_kw: MagicMock(),
        )
        monkeypatch.setattr(
            "pyqenc.phases.optimization._encode_pairs", _fake_parallel,
        )
        result = phase.run(dry_run=False)
        return result, work_dir

    _SCENARIO_SIZES: ClassVar[dict[str, tuple[int, int]]] = {
        # chunk file sizes; totals: h265-aq 1000 (anchor), h265 1400, h265-crisp 1600
        "h265-aq+slow":     (500, 500),
        "h265+slow":        (700, 700),
        "h265-crisp+slow":  (800, 800),
    }
    _SCENARIO_METRICS: ClassVar[dict[str, dict[str, float]]] = {
        # Compared stats (p10, median) carry the dominance structure:
        # h265 beats h265-crisp on every compared stat at smaller size
        # (dominates it); h265-aq is smallest with the weakest metrics
        # (incomparable with both). std/max are noise outside the set.
        "h265-aq+slow": {
            "vmaf_p10": 87.0, "vmaf_median": 91.0, "vmaf_std": 1.1, "vmaf_max": 96.0,
            "vif_p10": 81.0, "vif_median": 84.0, "vif_max": 91.0,
        },
        "h265+slow": {
            "vmaf_p10": 89.5, "vmaf_median": 93.1, "vmaf_std": 1.0, "vmaf_max": 95.0,
            "vif_p10": 87.5, "vif_median": 90.3, "vif_max": 92.0,
        },
        "h265-crisp+slow": {
            "vmaf_p10": 88.5, "vmaf_median": 92.0, "vmaf_std": 2.0, "vmaf_max": 99.0,
            "vif_p10": 83.0, "vif_median": 85.0, "vif_max": 94.0,
        },
    }

    def test_pruning_anchor_targets_and_persistence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        result, work_dir = self._run_scenario(
            tmp_path, monkeypatch,
            tolerance=5.0,
            sizes=self._SCENARIO_SIZES,
            metrics=self._SCENARIO_METRICS,
        )
        assert result.outcome is PhaseOutcome.COMPLETED

        survivor_names = [s.display_name() for s in result.selected_strategies]
        assert survivor_names == ["h265-aq+slow", "h265+slow"]

        # The anchor is the smallest survivor; the anchor targets mirror its
        # min-aggregated COMPARED stats only (sorted) — std/max stay out.
        assert result.anchor == "h265-aq+slow"
        assert [(t.identity.metric, t.identity.statistic, t.value) for t in result.anchor_targets] == [
            (_MT.VMAF, _ST.P10, 87.0),
            (_MT.VMAF, _ST.MEDIAN, 91.0),
            (_MT.VIF, _ST.P10, 81.0),
            (_MT.VIF, _ST.MEDIAN, 84.0),
        ]

        # The sidecar persists facts only — selection/anchor are live
        # derivations and the anchor targets re-derive from
        # strategy_results on read (no anchor_targets field).
        persisted = load_optimization_sidecar(work_dir / "optimization.yaml")
        assert persisted is not None
        assert not hasattr(persisted, "anchor_targets")
        # The per-strategy records keep the FULL aggregated metrics for reuse
        # (data retention — re-selecting the comparison set never re-measures).
        by_name = {r.strategy: r for r in persisted.summary}
        aq = by_name["h265-aq+slow"].metrics
        assert aq[_K(_MT.VMAF, _ST.MEDIAN)] == 91.0
        assert aq[_K(_MT.VMAF, _ST.STD)] == 1.1
        # Re-derivation from the persisted facts reproduces the anchor targets verbatim.
        anchor_result = next(
            r for r in persisted.summary if r.strategy == result.anchor
        )
        assert [
            (t.identity.metric, t.identity.statistic, t.value)
            for t in OptimizationPhase._anchor_targets_from(anchor_result)
        ] == [
            (_MT.VMAF, _ST.P10, 87.0),
            (_MT.VMAF, _ST.MEDIAN, 91.0),
            (_MT.VIF, _ST.P10, 81.0),
            (_MT.VIF, _ST.MEDIAN, 84.0),
        ]

    def test_size_tolerance_does_not_rescue_stat_dominance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A 100% size tolerance opens the size dimension completely — a
        strategy dominated on STATISTICS still prunes (no compensation)."""
        result, _ = self._run_scenario(
            tmp_path, monkeypatch,
            tolerance=100.0,
            sizes=self._SCENARIO_SIZES,
            metrics=self._SCENARIO_METRICS,
        )
        survivor_names = [s.display_name() for s in result.selected_strategies]
        assert "h265-crisp+slow" not in survivor_names

    def test_comparison_table_rendered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="pyqenc.phases.optimization"):
            self._run_scenario(
                tmp_path, monkeypatch,
                tolerance=5.0,
                sizes=self._SCENARIO_SIZES,
                metrics=self._SCENARIO_METRICS,
            )
        text = caplog.text
        # Convention lines: mode-native basis line, then the legend (Req 2.9).
        assert "anchor: ◎  h265-aq+slow" in text
        assert "Δ vs anchor" in text and "size Δ% vs best size" in text
        assert "≈ negligible" in text and "◀ selected" in text and "size tolerance 5%" in text
        # Anchor row: ◆-marked absolutes as sub-column pairs.
        assert "◆ 87.0 | 91.0" in text and "◆ 81.0 | 84.0" in text
        # Non-anchor rows: paired deltas + the folded size %Δ.
        assert "+2.5 | +2.1" in text  # h265 vmaf Δp10 | Δmed vs anchor
        assert "(+40.0%)" in text
        # Dominator attribution is a below-table detail line, not a column.
        assert "pruned: h265-crisp+slow — dominated by h265+slow" in text
        # The old furniture is gone: no survivors line, no status column.
        assert "Survivors (Pareto front)" not in text
        assert "passed" not in text and "Selected strategies:" not in text


class TestFixedReuseFromPersisted:
    """Fixed reuse re-derives pruning/anchor/targets from persisted results."""

    def test_reuse_reselects_by_pruning_without_reencoding(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        strategy_names = ["h265-aq+slow", "h265+slow"]
        phase, work_dir, plan = _make_fixed_phase(
            tmp_path, strategy_names=strategy_names, optimize=True,
        )
        from pyqenc.stream_model import EncodedChunk as _EC

        chunks = [_make_chunk(0.0, 10.0, tmp_path), _make_chunk(10.0, 20.0, tmp_path)]
        from pyqenc.phases.chunking import ChunkingPhaseResult
        chunking = next(
            ph for cls, ph in phase._phases.items() if cls.__name__ == "ChunkingPhase"
        )
        chunking.result = ChunkingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="stub",
            chunks=[Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks],
        )

        # Seed complete winners on disk (dry-run performs no wipe) and the
        # persisted results they correspond to.
        for strategy in plan.strategies:
            strategy_dir = work_dir / "encoded" / strategy.safe_name()
            strategy_dir.mkdir(parents=True, exist_ok=True)
            for chunk in chunks:
                mkv = strategy_dir / _EC.format_winner_file_name(chunk.safe_name())
                mkv.write_bytes(b"x" * 64)
                write_yaml_atomic(
                    strategy_dir / _EC.format_winner_sidecar_name(chunk.safe_name()),
                    {"quality": "18.0", "targets_met": True, "metrics": {}},
                )
        _persist_optimization(
            phase,
            [
                _result("h265-aq+slow", 1000, _tm(vmaf_median=91.0)),
                _result("h265+slow", 1400, _tm(vmaf_median=93.0)),
            ],
            test_chunks=[c.safe_name() for c in chunks],
        )

        with caplog.at_level(logging.INFO, logger="pyqenc.phases.optimization"):
            result = phase.run(dry_run=True)

        assert result.outcome is PhaseOutcome.REUSED
        assert [s.display_name() for s in result.selected_strategies] == [
            "h265-aq+slow", "h265+slow",
        ]
        assert [(t.identity.metric, t.identity.statistic, t.value) for t in result.anchor_targets] == [
            (_MT.VMAF, _ST.MEDIAN, 91.0),
        ]
        assert "anchor: ◎  h265-aq+slow" in caplog.text


class TestFixedAlwaysRuns:
    """§123: measured fixed runs always run the test population and elect an
    anchor — the single-strategy skip is gone and the anchor machinery
    behaves identically to any compared fixed run. (`--no-optimize` skips
    the phase again: nothing eliminates, so no anchor can exist.)"""

    def test_single_strategy_fails_loudly_without_chunks(self, tmp_path: Path) -> None:
        """No all-strategies skip: a single fixed strategy proceeds into
        optimization and fails loudly when no chunks exist (previously the
        skip returned REUSED)."""
        phase, _work_dir, _ = _make_fixed_phase(
            tmp_path, strategy_names=["h265-aq+slow"], optimize=True,
        )
        result = phase.run(dry_run=False)
        assert result.outcome is PhaseOutcome.FAILED
        assert result.anchor_targets == []
        assert result.anchor is None

    def test_single_strategy_elects_itself_anchor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A single-strategy fixed run tests, elects its only strategy as
        anchor, and derives the anchor targets from its test metrics."""
        from pyqenc.phases.encoding import _build_encoded_chunk, _EncodingResult
        from pyqenc.stream_model import EncodedChunk as _EC

        phase, work_dir, plan = _make_fixed_phase(
            tmp_path, strategy_names=["h265-aq+slow"], optimize=True,
        )
        chunks = [_make_chunk(0.0, 10.0, tmp_path)]
        from pyqenc.phases.chunking import ChunkingPhaseResult
        chunking = next(
            ph for cls, ph in phase._phases.items() if cls.__name__ == "ChunkingPhase"
        )
        chunking.result = ChunkingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="stub",
            chunks=[Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks],
        )
        _persist_optimization(phase, [], test_chunks=[c.safe_name() for c in chunks])
        strategy = plan.strategies[0]
        strategy_dir = work_dir / "encoded" / strategy.safe_name()
        strategy_dir.mkdir(parents=True, exist_ok=True)
        mkv = strategy_dir / _EC.format_winner_file_name(chunks[0].safe_name())
        mkv.write_bytes(b"x" * 500)
        write_yaml_atomic(
            strategy_dir / _EC.format_winner_sidecar_name(chunks[0].safe_name()),
            {"quality": "18.0", "targets_met": True, "frame_count": 24,
             "metrics": {"vmaf_p10": 87.0, "vmaf_median": 91.0}},
        )

        async def _fake_parallel(**_kwargs: object) -> _EncodingResult:
            result = _EncodingResult()
            result.encoded_chunks[strategy.display_name()] = [
                _build_encoded_chunk(chunk=chunks[0], strategy=strategy, path=mkv, frame_count=24)
            ]
            return result

        monkeypatch.setattr(
            "pyqenc.phases.optimization._make_encoder", lambda **_kw: MagicMock(),
        )
        monkeypatch.setattr(
            "pyqenc.phases.optimization._encode_pairs", _fake_parallel,
        )
        result = phase.run(dry_run=False)

        assert result.outcome is PhaseOutcome.COMPLETED
        assert result.anchor == strategy.display_name()
        assert [(t.identity.metric, t.identity.statistic, t.value) for t in result.anchor_targets] == [
            (_MT.VMAF, _ST.P10, 87.0), (_MT.VMAF, _ST.MEDIAN, 91.0),
        ]

    def test_partial_retest_derives_untested_rows_from_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A partial re-test (one strategy pending, the others' winners
        complete on disk) must derive EVERY strategy's row — the encode
        pool's return covers only the re-tested strategy; the post-pool
        ledger is the single complete source. Regression: rows built from
        the pool map alone came back empty for the untested strategies and
        selection collapsed onto the re-tested one (found live 2026-10-12:
        a rerun after pruning re-selected only the pruned strategy)."""
        from pyqenc.phases.encoding import _build_encoded_chunk, _EncodingResult
        from pyqenc.stream_model import EncodedChunk as _EC

        phase, work_dir, plan = _make_fixed_phase(
            tmp_path, strategy_names=["h265-aq+slow", "h265+slow"], optimize=True,
        )
        chunks = [_make_chunk(0.0, 10.0, tmp_path)]
        from pyqenc.phases.chunking import ChunkingPhaseResult
        chunking = next(
            ph for cls, ph in phase._phases.items() if cls.__name__ == "ChunkingPhase"
        )
        chunking.result = ChunkingPhaseResult(
            outcome=PhaseOutcome.COMPLETED, message="stub",
            chunks=[Artifact(payload=c, state=ArtifactState.COMPLETE) for c in chunks],
        )
        _persist_optimization(phase, [], test_chunks=[c.safe_name() for c in chunks])

        # Strategy A: complete winner on disk (the previous run's investment).
        kept = plan.strategies[0]
        kept_dir = work_dir / "encoded" / kept.safe_name()
        kept_dir.mkdir(parents=True, exist_ok=True)
        for chunk in chunks:
            mkv = kept_dir / _EC.format_winner_file_name(chunk.safe_name())
            mkv.write_bytes(b"x" * 500)
            write_yaml_atomic(
                kept_dir / _EC.format_winner_sidecar_name(chunk.safe_name()),
                {"quality": "18.0", "targets_met": True, "frame_count": 24,
                 "metrics": {"vmaf_median": 95.0}},
            )

        # Strategy B: the pending re-test — the pool seeds it and its return
        # map covers B ONLY (the bug condition: A's winners exist solely on
        # disk, invisible to the pool's return).
        pending = plan.strategies[1]
        pending_dir = work_dir / "encoded" / pending.safe_name()
        pending_dir.mkdir(parents=True, exist_ok=True)

        async def _fake_parallel(**_kwargs: object) -> _EncodingResult:
            result = _EncodingResult()
            # A is NOT re-tested; only B lands in the pool's return (the bug
            # condition: A's winners exist solely on disk).
            mkv_b = pending_dir / _EC.format_winner_file_name(chunks[0].safe_name())
            mkv_b.write_bytes(b"x" * 600)
            write_yaml_atomic(
                pending_dir / _EC.format_winner_sidecar_name(chunks[0].safe_name()),
                {"quality": "18.0", "targets_met": True, "frame_count": 24,
                 "metrics": {"vmaf_median": 93.0}},
            )
            result.encoded_chunks[pending.display_name()] = [
                _build_encoded_chunk(chunk=chunks[0], strategy=pending, path=mkv_b, frame_count=24)
            ]
            return result

        monkeypatch.setattr(
            "pyqenc.phases.optimization._make_encoder", lambda **_kw: MagicMock(),
        )
        monkeypatch.setattr(
            "pyqenc.phases.optimization._encode_pairs", _fake_parallel,
        )
        result = phase.run(dry_run=False)

        assert result.outcome is PhaseOutcome.COMPLETED
        # Both strategies' rows carry their disk facts — and the smaller,
        # better-kept strategy dominates the pending one.
        persisted = load_optimization_sidecar(work_dir / "optimization.yaml")
        assert persisted is not None
        rows = {r.strategy: r for r in persisted.summary}
        assert rows[kept.display_name()].size_bytes == 500
        assert rows[kept.display_name()].metrics[_K(_MT.VMAF, _ST.MEDIAN)] == 95.0
        assert rows[pending.display_name()].size_bytes == 600
        assert [s.display_name() for s in result.selected_strategies] == [kept.display_name()]
