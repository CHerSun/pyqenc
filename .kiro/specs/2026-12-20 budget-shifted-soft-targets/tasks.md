# Tasks — Budget-shifted soft targets

- [x] 1. Research logbooks under `docs/research/`, the rule in `AGENTS.md` (Requirement 6.4, 6.5)
- [x] 2. Scorer: `_shifted_metrics` builds the budget — the mean of the passing targets' surpluses over their spans, scaled and capped — and the shifted values; `_judge_attempt` judges every target as hard on them and returns them; `_score_attempt` keeps its signature; `_FUNDING_BUDGET`, `_funding_budget` and `_MIN_PASS_SCORE` are removed (Requirement 1, 2)
- [x] 3. Search: the attempt record keeps the shifted values; `record()`, the bracket step and the same-side crossing read them; `best_metrics` and the static helpers stay on measured values (Requirement 3, 4)
- [x] 4. Tests: the scorer's happy paths and error handling, the walk's happy paths and the properties; a target set of soft targets alone; tests of the old early acceptance on a soft miss and of the old budget rewritten (Requirement 7)
- [x] 5. Docs: `docs/quality-targeting.md`, `docs/cli-reference.md`, `docs/architecture.md`, `docs/glossary.md` (*shifted value*, *budget*, *cost*; *voucher* retired), the bundled config's funding comment (Requirement 6.1–6.3)
- [x] 6. Specs: dated notes under Requirements 3, 6 and 10 of `2026-12-08 soft-target-funding`, Requirement 2 of `2026-12-11 funding-config` and Requirements 5, 6 and 8 of `2026-12-05 quality-search`; the research logbook's rounds four and five
- [x] 7. `TODO.md`: drop the items this spec settles
- [x] 8. Version 0.53.0
- [x] 9. Gates: `uvx ruff check`, `uvx ty check`, `uv run python -m pytest`
- [x] 10. Grid trajectory replay through the production class: 116 ladders on three target sets — 427, 420 and 445 attempts — the research winners
- [x] 11. Live run on the sample: `h265+ultrafast`, targets `high~`, the grid's work directory
- [x] 12. Merged-output state: `WinnerTally` on `EncodingPhaseResult` from both encoding paths; the merge phase's verdict, report and marks read it; its tests (Requirement 8)
- [x] 13. `funding_scale` defaults to 0.35; the bundled config's example runs on it (Requirement 6.3)
- [x] 14. Review this spec against the three earlier specs; fill `- Completed:`
