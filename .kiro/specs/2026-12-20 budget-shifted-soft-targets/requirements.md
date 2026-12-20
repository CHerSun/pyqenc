# Budget-shifted soft targets

<!-- markdownlint-disable MD024 -->

- Created: 2026-12-20
- Completed: 2026-12-20

## Cross-Spec Notes

**Supersedes in part:**

- `2026-12-08 soft-target-funding` — Requirement 3: the budget is the mean
  over every target of the passing targets' normalized surpluses, hard and
  soft alike, instead of the smallest passing hard surplus. Requirement 6:
  early acceptance no longer counts a soft miss's distance to its bar but its
  distance to the funding edge. The score values of a passing or failing
  attempt with a soft target change; the verdict does not. Requirement 10:
  the merge phase applies no funding verdict to a merged output.
- `2026-12-11 funding-config` — Requirement 2: the aggregation inside
  `min(aggregation × funding_scale, funding_max)` is that mean; the scale and
  the maximum keep their order.
- `2026-12-05 quality-search` — Requirements 5.3, 6.4 and 8: a crossing and
  the three-point step are computed on the values the search judges; for a
  soft target that is its shifted value, not its measured one.

**Related, not superseded:** the verdict, the cost, the leftover range and
the two knobs of `2026-12-08 soft-target-funding` and `2026-12-11
funding-config`; every step rule of `2026-12-05 quality-search` beyond the
values it reads.

## Context

Under soft targets the quality search stopped short of the cheapest passing
quality, and a target set without a hard target could not fund at all. On a
uniform grid of real attempts (one source, one encoder preset, 116 chunks)
26 of the chunks ended 1 to 12 granularity steps early and the winners were
2.7 % larger than the best passing attempts. Two causes:

- early acceptance asked whether a soft miss was within its `acceptance_delta`
  of the bar — but for a soft target the edge is the funding edge, which can
  lie several steps on;
- the bracket had no usable crossing for a soft target that already missed
  at the passing attempt, and the walk moved one granularity per attempt.

One formulation removes both (rounds two to four of
`docs/research/2026-12-19 soft-target-funding.md`): raise every soft target's
measured value by the attempt's budget, in the target's own points, and treat
the result exactly like a hard target — for the verdict, the crossing, the
extrapolation and the acceptance delta.

The third problem had one cause: only hard targets fed the budget, so a set
without one had none. Averaging the passing targets' surpluses over every
target (round five of the same logbook) removes it and keeps the budget
monotone.

Replayed on the grid, the unchanged search then lands within one step of the
best passing quality on every chunk with 3.62 attempts per chunk against
3.79 before and 3.68 under all-hard targets; a set of eleven soft targets
lands within one step on every chunk. The user approved the approach on
2026-12-20 and set the default `funding_scale` to 0.35 on 2026-12-21.

One report was wrong under soft targets all along: the merge phase judged
the whole video by the funding rule and reported every soft target below
its bar as unfunded at merge level, and marked the strategy as a miss.
Funding is decided per attempt; a whole-video statistic has no budget of its
own, so that report could never read otherwise. The merged output's state is
now read from the chunks' winners, which the encoding phase already counts
(user ruling 2026-12-20: the miss mark belongs only to a strategy that truly
missed something, never to one funded).

## Terms

- **Shifted value** — a soft target's measured value plus the attempt's
  budget in that metric's points (`budget × comparison_range`): the value the
  scorer and the search judge in its place. A hard target's shifted value is
  its measured value.
- **Budget** — the passing targets' normalized surpluses, each the surplus
  over the smaller of the comparison range and the leftover range, summed and
  divided by the number of targets, scaled by `funding_scale` and capped at
  `funding_max`.
- Soft target, cost, leftover range, funded pass, bracket, crossing,
  back-step — as defined by the two earlier specs and `docs/glossary.md`.

## Requirements

### Requirement 1: Shifted values

1. When a target is soft, the scorer shall judge it on its shifted value.
2. The scorer shall compute an attempt's budget from the measured values as
   the mean over the targets of the passing targets' normalized surpluses,
   scaled by `funding_scale` and capped at `funding_max`. A target that
   misses shall yield nothing and still count.
3. Hard and soft targets shall feed the budget alike: a target set with no
   hard target shall fund from its passing soft targets by the same rule.
4. When no target is soft, the scorer and the quality search shall produce
   the same scores, steps and winners as before this spec.

### Requirement 2: Verdict and score

1. The scorer shall return a non-negative score exactly when every target's
   shifted value reaches its bar; otherwise it shall return a negative score.
2. For a passing attempt the scorer shall return the sum over the targets of
   shifted surplus divided by comparison range.
3. For a failing attempt the scorer shall return the sum over the failing
   targets of shifted deficit divided by comparison range.
4. The verdict taxonomy shall keep reading measured values: a passing attempt
   with at least one soft target below its bar is a funded pass.
5. `_score_attempt` shall keep its signature and its errors.

### Requirement 3: The search judges shifted values

1. When the quality search records an attempt, it shall keep that attempt's
   measured metrics and its shifted values.
2. The quality search shall compute every crossing from the shifted values.
3. The quality search shall report the winner's measured metrics as
   `best_metrics`.
4. `verdict`, `find_worst_target` and `failed_targets` shall keep reading
   measured values.

### Requirement 4: Early acceptance

1. The scorer shall return `0.0` when the tightest target's shifted surplus is
   within that target's `acceptance_delta`.
2. Where an attempt's budget is positive, a soft target that reaches its bar
   on measured values shall not on its own cause early acceptance.

### Requirement 5: Reports

1. The encoding phase's attempt lines, result lines, winning-limiter
   distribution and frame counts shall keep reporting measured values.

### Requirement 6: Documentation

1. `docs/quality-targeting.md` and `docs/architecture.md` shall describe the
   shifted values, the budget rule and the early acceptance of Requirement 4.
2. `docs/glossary.md` shall define *shifted value*, *budget* and *cost*, and
   shall retire *voucher*.
3. The bundled config's funding comment shall state the budget rule and say
   that the search judges a soft target on its shifted value; the config
   shall ship `funding_scale` 0.35 and `funding_max` 0.25.
4. Research logbooks shall live under `docs/research/` as
   `YYYY-MM-DD <topic>.md`; the two existing ones shall move there.
5. `AGENTS.md` shall state that rule for research logbooks.

### Requirement 7: Tests

1. The tests of target sets without a soft target shall pass unchanged.
2. The test suite shall cover as happy paths: a bracket whose passing attempt
   is funded and whose failing attempt fails a hard target steps to the
   shifted crossing; an attempt at the funding edge is early-accepted; the
   winner's reported metrics are the measured ones; a target set of soft
   targets alone funds a missing target from a passing one, elects the
   funded attempt as met, and funds nothing when every target misses; a
   missing target keeps its share of the average.
3. The test suite shall check as properties, for generated curves and target
   sets: the reported winner meets its targets exactly when its measured
   metrics score non-negative; with a positive budget an attempt whose soft
   targets all pass on measured values and whose hard targets all exceed
   their `acceptance_delta` does not score `0.0`; a target set without a hard
   target judges like the same set with one; a passing soft target funds a
   missing one exactly while its cost fits the budget.
4. The test suite shall keep the error handling of a missing statistic in
   `_score_attempt` and `record()`.

### Requirement 8: Merged-output state

1. The encoding phase's result shall carry, per strategy, its winners by
   outcome — strictly passing, funded, below their targets — from the
   winning-limiter summaries on the processing path and from the persisted
   ones on a fully-reused run.
2. The merge phase shall judge hard targets on the merged output's metrics
   and shall apply no funding there.
3. A soft target below its bar on the merged output's metrics shall fail the
   strategy only when one of its winners is below its targets.
4. The merge phase shall report as a warning a strategy with a hard target
   missed on the merged output or with a winner below its targets, naming
   the chunks below their targets and every target below its bar; it shall
   report as a note a strategy whose soft targets are below their bars while
   every winner met its targets, naming the chunks by funding; it shall
   report nothing for a strategy that meets every target strictly.
5. The miss mark on the completion line and the summary table shall appear
   only for a truly missed target; a soft target below its bar under funding
   shall carry the approximate indicator on the completion line and no miss
   mark on the table.
6. The test suite shall cover as happy paths: the winner tally folded per
   strategy and carried on both encoding paths; the three reports; the
   verdict with funded soft targets, with a hard target missed and with a
   winner below its targets; the completion line's marks.
