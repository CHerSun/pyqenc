# Design — Budget-shifted soft targets

## Goals

- One place builds the shifted values: the scorer.
- The step rules of the search do not change; they read an attempt's shifted
  values instead of its measured ones.
- Everything a user reads — log lines, tables, sidecars — keeps measured
  values.
- One budget rule for every target set: a set without a hard target funds
  like any other.

## Non-goals

- The meaning and the order of the two knobs (`funding_scale`,
  `funding_max`) and the value of the maximum.
- Any change to the step rules, the opening step or the acceptance deltas.

## The budget

```
share_t  = surplus_t / min(comparison_range_t, metric max − bar_t)    for a passing target
budget   = min( Σ share_t / number of targets × funding_scale, funding_max )
```

Every passing target feeds the budget, hard or soft; a target that misses
yields nothing and still counts in the division. The fixed denominator keeps
the budget monotone — it only grows when a measurement improves. Taking the
smallest passing surplus did not: once soft targets fed it, one barely above
its bar collapsed the budget. With no hard target at all the passing soft
targets are the budget, so a set of soft targets alone funds. A single soft
target has nothing to fund it and behaves as a hard one.

On the grid (116 chunks, the shipped soft profile, the shifted search) the
default knobs 0.35 / 0.25 give 3.62 attempts per chunk (420), every chunk
within one step of the best passing quality, and a best passing size 12.8 %
below the all-hard profile. The scale is the lever for how deep funding
goes: at 0.7 the same rule gives 15.6 %, at 0.2 9.8 %, with attempts and
landing barely moving. The user set the default to 0.35 (2026-12-21) — the
funding level of the previous budget rule, which allowed 12.1 % at 0.7 /
0.25. One source and one preset stand behind these numbers.

## The shifted value

```
shifted_t = measured_t + budget × comparison_range_t     for a soft target
shifted_t = measured_t                                   for a hard target
```

The budget is computed once per attempt, from the measured values.

`shifted_t ≥ bar_t` holds exactly when `miss_t ≤ budget × comparison_range_t`
— when the miss fits the budget. So judging every target as hard on its
shifted value is the funded verdict, and the end of the funded region is an
ordinary crossing: a soft target already missing at the passing attempt is
funded there and has a positive shifted surplus to interpolate from.

## Merged-output state

Funding is decided per attempt. The merged output is the concatenation of the
chunks' winners, so its state is read from them, not judged by a budget on
whole-video statistics:

```
miss   = a hard target below its bar on the merged output
       or a winner below its targets (the strategy's winner tally)
funded = a soft target below its bar on the merged output, no winner below its targets
met    = nothing below its bar
```

- The encoding phase's result carries one `WinnerTally` per strategy —
  passed, funded, missed — folded from the winning-limiter summaries its scan
  already builds, and from the persisted summaries on a fully-reused run. The
  phase's own `SUBOPTIMAL` outcome is the same count summed over strategies.
- The merge phase reads only that tally. Its verdict judges hard targets on
  the merged output with `QualitySearch.verdict` and fails the strategy on a
  missed winner; it backs the summary table's mark.
- `_report_targets_state` speaks once per strategy after the `Merged` line: a
  warning for a miss, a note for the funded case, nothing for a strategy that
  meets every target strictly. The report takes the tally as an argument, so
  it reads no dependency.
- The completion line marks a soft target below its bar under funding `≈`
  and a truly missed target `✘`.

The merge phase never reads a winner sidecar: what it needs about the chunks
arrives on the encoding phase's result.

## Changes in `pyqenc/phases/encoding.py` and `pyqenc/phases/merge.py`

| Member | Change |
|---|---|
| `WinnerTally`, `_winner_tallies` | New: the winners by outcome, per strategy, folded from the limiter summaries |
| `EncodingPhaseResult.tallies` | New: strategy display name → its `WinnerTally`, on the processing and the reused path |
| `EncodingPhase._make_result` | Takes the tallies; the `SUBOPTIMAL` outcome sums their misses |
| `MergePhase._live_verdict` | Takes the strategy name; hard targets on the merged output, a missed winner fails the strategy |
| `MergePhase._report_targets_state` | Replaces `_log_missed_targets_warning`: warning, note or silence per strategy |
| `MergePhase._fmt_inline_metrics` | Takes whether a winner is below its targets; marks a funded soft reading `≈` |
| `MergePhase._render_merge_summary` | The table's verdict comes from `_live_verdict` |

## Changes in `pyqenc/quality.py`

| Member | Change |
|---|---|
| `_shifted_metrics(metrics, quality_targets, funding)` | New: the attempt's metrics with every soft target raised by its budget — the mean of the passing targets' surpluses over their spans, scaled and capped |
| `_FUNDING_BUDGET`, `_funding_budget` | Removed: the budget aggregation is no longer a switchable constant |
| `_MIN_PASS_SCORE` | Removed: a passing score is a sum of non-negative shifted surpluses, and a sum of zero early-accepts first — the sign carrier has no case left |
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

None outside `pyqenc/quality.py` for the scorer: `encoding.py` and `merge.py`
use `record`, `best_quality`, `best_metrics`, `best_targets_met` and the
static helpers, whose contracts do not change. The merged-output state
(Requirement 8) is carried on `EncodingPhaseResult`, which the merge phase
already consumes.

## Documentation

- `docs/quality-targeting.md`: the funding section — the budget rule, shifted
  values and early acceptance at the funding edge; a set of soft targets
  alone funds from the ones that pass; how the merged output's state is read.
- `docs/cli-reference.md`: the soft-target paragraph states the budget rule.
- `docs/architecture.md`: the search section says what the walk reads, the
  merge section how the merged output's verdict is derived; links the moved
  logbooks.
- `docs/glossary.md`: *shifted value* — a new term, for approval; *budget*
  and *cost* become entries of their own; *voucher* is retired; the
  approximate indicator also marks a soft reading under funding.
- `pyqenc/default_config.yaml`: the funding comment states the mean budget,
  its example runs on the default scale, and `funding_scale` is 0.35.
- `docs/research/`: the two logbooks, moved with `git mv`; `AGENTS.md` carries
  the rule.

## Tests

- `tests/unit/test_quality.py`: the scorer's happy paths and error handling;
  the funding tests re-read on shifted values; a target set of soft targets
  alone.
- `tests/test_quality_search_properties.py`: the walk's happy paths and the
  properties of Requirement 7.
- `tests/unit/test_encoding_winner_scan.py`, `tests/unit/test_encoding_phase.py`:
  the winner tally folded per strategy and carried on both encoding paths.
- `tests/unit/test_merge_mkvmerge.py`: the three reports, the verdict and
  the completion line's marks (Requirement 8).
- Tests that assert the old early acceptance on a soft miss or the old budget
  change with the rule; each rewritten test names the condition it guards.

## Verification

- The three gates: `uvx ruff check`, `uvx ty check`, `uv run python -m pytest`.
- Trajectory replay: the production class walks the grid's 116 ladders and
  reproduces the research walk on three target sets at the default knobs —
  the all-hard profile (427 attempts), the shipped soft profile (420) and
  every target soft (445) — with the same path, attempt count and winner on
  every chunk.
- A live run of the sample on `h265+ultrafast` that reuses the grid's work
  directory: winners land on the funding edge; log lines and the limiter
  table keep their form.

## Version

0.53.0 — a minor bump: the spec flow.

## Cross-spec impact

Dated notes under Requirements 3, 6 and 10 of `2026-12-08
soft-target-funding`, under Requirement 2 of `2026-12-11 funding-config`,
and under Requirements 5, 6 and 8 of `2026-12-05 quality-search`, pointing
here. The three specs stay active.
