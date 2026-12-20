# Tasks — Budget-shifted soft targets

- [x] 1. Research logbooks under `docs/research/`, the rule in `AGENTS.md` (Requirement 6.4, 6.5)
- [x] 2. Scorer: `_shifted_metrics` builds the shifted values; `_judge_attempt` judges every target as hard on them and returns them; `_score_attempt` keeps its signature (Requirement 1, 2)
- [x] 3. Search: the attempt record keeps the shifted values; `record()`, the bracket step and the same-side crossing read them; `best_metrics` and the static helpers stay on measured values (Requirement 3, 4)
- [x] 4. Tests: the scorer's happy paths and error handling, the walk's happy paths and the properties; tests of the old early acceptance on a soft miss rewritten (Requirement 7)
- [x] 5. Docs: `docs/quality-targeting.md`, `docs/architecture.md`, `docs/glossary.md` (*shifted value*), the bundled config's funding comment (Requirement 6.1–6.3)
- [x] 6. Specs: dated notes under Requirement 6 of `2026-12-08 soft-target-funding` and Requirements 5, 6 and 8 of `2026-12-05 quality-search`; the research logbook's status line
- [x] 7. `TODO.md`: drop the items this spec settles
- [x] 8. Version 0.53.0
- [x] 9. Gates: `uvx ruff check`, `uvx ty check`, `uv run python -m pytest`
- [x] 10. Grid trajectory replay through the production class: 116 ladders, 424 attempts, the research winners
- [x] 11. Live run on the sample: `h265+ultrafast`, targets `high~`, the grid's work directory
- [x] 12. Review this spec against the two earlier specs; fill `- Completed:`
