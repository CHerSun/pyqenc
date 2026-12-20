# Design — Budget-shifted soft targets

## Goals

- One place builds the shifted values: the scorer.
- The step rules of the search do not change; they read an attempt's shifted
  values instead of its measured ones.
- Everything a user reads — log lines, tables, sidecars — keeps measured
  values.

## Non-goals

- The budget rule and its knobs (`funding_scale`, `funding_max`).
- A budget for target sets without a hard target (TODO 199).
- Any change to the step rules, the opening step or the acceptance deltas.

## The shifted value

```
shifted_t = measured_t + budget × comparison_range_t     for a soft target
shifted_t = measured_t                                   for a hard target
```

The budget is the attempt's budget as shipped: the smallest voucher of the
passing hard targets over their spans, times `funding_scale`, capped at
`funding_max`. It is computed once per attempt, from the measured values.

`shifted_t ≥ bar_t` holds exactly when `miss_t ≤ budget × comparison_range_t`
— when the miss fits the budget. So judging every target as hard on its
shifted value is the funded verdict, and the end of the funded region is an
ordinary crossing: a soft target already missing at the passing attempt is
funded there and has a positive shifted surplus to interpolate from.

## Changes in `pyqenc/quality.py`

| Member | Change |
|---|---|
| `_shifted_metrics(metrics, quality_targets, funding)` | New: the attempt's budget and its metrics with every soft target raised by it |
| `_judge_attempt` | Builds the shifted metrics, judges every target as hard on them, returns them with the score and the funded list |
| `_score_attempt` | Signature and errors unchanged; returns the score of `_judge_attempt` |
| `_Attempt` | Gains `shifted` beside `metrics` |
| `QualitySearch.record` | Stores `metrics` and `shifted` |
| `QualitySearch._bracket_step` | Reads `shifted` of the passing and the failing attempt |
| `QualitySearch._crossing_beyond` | Reads `shifted` of the previous and the nearest attempt |
| `QualitySearch.best_metrics` | Unchanged: reads `metrics` |
| `verdict`, `find_worst_target`, `failed_targets` | Unchanged: measured values |

Untouched, because they read only scores and depths: `_next_quality`,
`_step_from_passing`, `_same_side_step`, `_back_step`, `_three_point_step`,
`_propose`, `_best_depth`.

## Score values

| Attempt | Before | After |
|---|---|---|
| Hard miss | Σ deficit / range over the failing targets | The same: hard targets are not shifted |
| Unfunded soft miss | −Σ miss / range over the soft misses | Σ shifted deficit / range over the failing targets |
| Funded pass | Σ surplus / range − Σ miss / range | Σ shifted surplus / range |
| Early acceptance | Tightest margin within its delta, a soft miss by its distance to the bar | Tightest shifted surplus within its delta |

For a target set without a soft target every row is identical to before.

## Early acceptance

The tightest shifted surplus within its delta. For a funded soft target the
shifted surplus is the leftover budget in its points; for a soft target that
passes on measured values it is its surplus plus the whole budget, which is
wider than a delta whenever the budget is — hence Requirement 4.2. Hard
targets are judged exactly as before.

## Logging and errors

The search's debug lines print estimates as quality values; unchanged. The
encoding phase's lines read measured metrics through `best_metrics`,
`verdict` and `find_worst_target`; unchanged. A missing statistic raises
`ValueError` from the scorer as before, now while the shifted metrics are
built.

## Call sites

None outside `pyqenc/quality.py`: `encoding.py` and `merge.py` use `record`,
`best_quality`, `best_metrics`, `best_targets_met` and the static helpers,
whose contracts do not change.

## Documentation

- `docs/quality-targeting.md`: the funding section — shifted values and
  early acceptance at the funding edge; the all-soft paragraph stays open
  (TODO 199).
- `docs/architecture.md`: the search section says what the walk reads, and
  links the moved logbooks.
- `docs/glossary.md`: *shifted value* — a new term, for approval.
- `pyqenc/default_config.yaml`: one sentence in the funding comment.
- `docs/research/`: the two logbooks, moved with `git mv`; `AGENTS.md` carries
  the rule.

## Tests

- `tests/unit/test_quality.py`: the scorer's happy paths and error handling;
  the funding tests re-read on shifted values.
- `tests/test_quality_search_properties.py`: the walk's happy paths and the
  properties of Requirement 7.
- Tests that assert the old early acceptance on a soft miss change with the
  rule; each rewritten test names the condition it guards.

## Verification

- The three gates: `uvx ruff check`, `uvx ty check`, `uv run python -m pytest`.
- Trajectory replay: the production class walks the grid's 116 ladders and
  reproduces the research walk — 424 attempts, the same winner on every chunk.
- A live run of the sample on `h265+ultrafast` that reuses the grid's work
  directory: winners land on the funding edge; log lines and the limiter
  table keep their form.

## Version

0.53.0 — a minor bump: the spec flow.

## Cross-spec impact

Dated notes under Requirement 6 of `2026-12-08 soft-target-funding` and under
Requirements 5, 6 and 8 of `2026-12-05 quality-search`, pointing here. Both
specs stay active.
