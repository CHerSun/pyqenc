# Requirements: Quality search

<!-- markdownlint-disable MD024 -->

- Created: 2026-12-05
- Completed: 2026-12-06

Replaces the V3 search (`2026-05-02 quality-search-v3`) and, with it, the whole
V1/V2/V3 lineage. Takes the point-record split of TODO §78 into this spec.
Research basis: `docs/quality-search-research.md`.

## Cross-Spec Notes

- `2026-05-02 quality-search-v3` — superseded entirely. The class it defines,
  the abstract base, the point record and the two helper functions are removed;
  this spec defines their single successor. That folder moves to `_archive/`.
- `crf-search-refactor` (archived) — its V1 and V2 classes, the point record
  and the clamp / interpolation helpers are removed with the lineage.
- `2026-10-27 metric-stat-identity` — left "the sentinel split of the point
  record to the V4 spec". Resolved here (Requirement 1.8): the new search
  keeps no boundary marker, so the split has nothing to split.
- `2026-10-02 fixed-quality` — unchanged. A collapsed quality range still
  gives a single-point search (one recorded attempt, then `None`). This spec
  relies on its Req 4: range endpoints are exact multiples of the granularity,
  so both endpoints are grid points.

## Introduction

Every attempt is a chunk encode plus a measurement, and the search runs for
every chunk of every strategy. V3 reaches the winner in about 4 attempts per
chunk and, after a passing attempt, often jumps to the point just below the
earlier miss — far from where the winner turns out to be. The research logbook
measured fourteen hypotheses on real encodes; this spec specifies the rule that
won.

The scorer (`_score_attempt`), the acceptance deltas, early acceptance and the
winner rule are untouched. Only point selection and stop logic change.

With the default opening the new search needs fewer attempts than V3 on every
encoder measured — x265 ultrafast under four target profiles (3.72 against
4.04 under `high`), x265 slow, NVENC and SVT-AV1 — and never lands far from
the winner after a passing attempt.

## Glossary

Project terms are those of `docs/glossary.md`; three are added by this spec.

- **quality search**: the per-chunk knob search, class `QualitySearch`.
- **attempt**: a recorded quality with its measured metrics and its score,
  held in one object of a class — never a tuple.
- **passing / failing attempt**: an attempt whose score is positive or zero /
  negative.
- **grid**: the quality values at exact granularity steps starting at the
  better endpoint. A **step** is one granularity unit; distances between
  attempts are counted in steps.
- **endpoint**: a bound of the quality range (`quality_better`,
  `quality_worse`). An endpoint is a grid point like any other: recorded or
  not recorded.
- **leftover**: the distance in steps from an attempt to an endpoint.
- **decision mode**: decided anew after every recorded attempt, from the
  recorded attempts alone. *3-point mode* while every recorded attempt fails,
  the better endpoint and at least three attempts are recorded and the best
  failing attempt is not the better endpoint. *2-point mode* otherwise.
- **best failing attempt**: the failing attempt with the highest score; among
  equal scores, the one nearest the better endpoint.
- **bracket** (new): the passing attempt nearest the worse endpoint, P, and
  the nearest failing attempt above it, F. Adjacent P and F mark the exact
  boundary.
- **crossing** (new): the quality where a target's straight line through two
  attempts reaches the target value. The **earliest crossing** of a bracket is
  the one nearest P among the targets that fail at F.
- **same-side step**: the step taken in 2-point mode while every recorded
  attempt is on one side — all passing or all failing. With a single recorded
  attempt it is the **opening step**.
- **back-step** (new): the single step toward better quality taken in 2-point
  mode once the better endpoint itself has failed.
- **3-point step**: the step taken in 3-point mode from the best failing
  attempt and its two neighbours.
- **max-step window**: the grid points at most one `quality_max_step` from
  the most recently recorded attempt; the whole grid when no max step is
  configured.

## Requirements

### Requirement 1: One search class with the current contract

#### Acceptance Criteria

1. The `pyqenc.quality` module shall define `QualitySearch` as the only
   quality search class.
2. The encoding phase shall construct the quality search as
   `QualitySearch(quality_better, quality_worse, quality_targets, granularity,
   quality_max_step=None)` from the strategy's codec and the run's targets.
3. If `granularity <= 0`, then the quality search shall raise `ValueError` at
   construction.
4. When no attempt has been recorded, the quality search shall report
   `attempts` 0, `best_quality` `None`, `best_metrics` `None` and
   `best_targets_met` `False`.
5. The quality search shall expose `find_worst_target` and `failed_targets` as
   static methods with their current signatures and results; the encoding phase
   and the merge phase shall call them on `QualitySearch`.
6. The quality search lineage — the abstract base class, the V2 and V3
   classes, the point record and the clamp / interpolation helpers — shall be
   removed from `pyqenc.quality` without aliases.
7. `_score_attempt` shall keep its signature, its result and its errors.
8. The quality search shall hold each recorded attempt in a class whose
   metrics are required, and shall have no boundary-marker type.

### Requirement 2: Recording an attempt

#### Acceptance Criteria

1. When `record(quality, metrics)` is called, the quality search shall score
   the attempt with `_score_attempt` against its targets, keep the attempt
   and return the next quality to encode or `None` when the search is done.
2. If a target's metric-statistic pair is absent from `metrics`, then the
   quality search shall raise `ValueError` naming the quality.
3. If `record()` is called with a quality that is already recorded or that is
   not a grid point, then the quality search shall raise `AssertionError`:
   the encoding loop only records what the search proposed.
4. If the attempt's score is `0.0`, then the quality search shall make it the
   winner and return `None` (early acceptance).
5. When the search is done, the quality search shall return `None` from every
   later `record()` call without recording the attempt.
6. Where the quality range is collapsed to one value, the quality search shall
   record the single attempt and return `None`.

### Requirement 3: Proposals

#### Acceptance Criteria

1. The quality search shall propose only grid points inside the quality range,
   and shall never propose a recorded quality.
2. The quality search shall give the same results for a quality range whose
   better endpoint is its higher value (bitrate-like codecs) as for one whose
   better endpoint is its lower value.
3. Where a max step is configured, the quality search shall never propose a
   quality farther than one max step from the most recently recorded attempt.
4. When choosing among candidate grid points, the quality search shall take
   the one nearest to its estimate; among equals, the one nearer the worse
   endpoint.
5. The candidates of a step shall be the untried grid points of the step's
   interval, restricted to the max-step window where one is configured. If
   there are none, the candidates shall be the untried grid points of the
   max-step window. If there are none either, the quality search shall return
   `None`.

### Requirement 4: Decision mode

#### Acceptance Criteria

1. The quality search shall decide its decision mode anew after every recorded
   attempt, from the recorded attempts alone.
2. The quality search shall be in 3-point mode while every recorded attempt
   fails, the better endpoint and at least three attempts are recorded and the
   best failing attempt is not the better endpoint, and in 2-point mode
   otherwise.
3. In 3-point mode the quality search shall take the 3-point step
   (Requirement 8).
4. In 2-point mode the quality search shall take the bracket step, a
   same-side step or the back-step (Requirements 5 to 7).
5. The back-step shall belong to 2-point mode only and shall not depend on the
   3-point step; the quality search shall enter 3-point mode after a
   back-step only through the attempt that back-step adds.

### Requirement 5: Bracket step

#### Acceptance Criteria

1. While at least one recorded attempt passes, the quality search shall take
   as P the passing attempt nearest the worse endpoint and, when failing
   attempts exist above P, as F the nearest failing attempt above P.
2. If P and F are adjacent grid points, then the quality search shall return
   `None`.
3. While F exists and is not adjacent to P, the quality search shall step to
   the grid point between P and F nearest the earliest crossing: the smallest,
   over the targets that fail at F, of `P + dP / (dP − dF) · (F − P)`, where
   `dP` and `dF` are the target's signed distances to its value at P and at F.
4. If no failing attempt exists above P and the worse endpoint itself is
   recorded, then the quality search shall return `None`.
5. If no failing attempt exists above P and the worse endpoint is not
   recorded, then the quality search shall take a same-side step toward the
   worse endpoint (Requirement 6).

   > Superseded in part 2026-12-20 (spec 2026-12-20 budget-shifted-soft-targets):
   > `dP` and `dF` — and the signed distances of Requirement 6 — are taken from
   > each attempt's *shifted values*, a soft target's measured value plus the
   > attempt's budget in the metric's points; the scores of Requirement 8 are
   > judged on them.

### Requirement 6: Same-side step

#### Acceptance Criteria

1. While no recorded attempt fails above the passing attempt nearest the worse
   endpoint and the worse endpoint is not recorded, the quality search shall
   take a same-side step toward the worse endpoint, estimated from the
   recorded passing attempts only.
2. While every recorded attempt fails and the better endpoint is not recorded,
   the quality search shall take a same-side step toward the better endpoint.
3. While exactly one attempt feeds the step (the opening step), the quality
   search shall estimate the point half of the leftover to the endpoint and
   at least one step away from that attempt, with the interval running from
   the attempt to the endpoint.
4. While two or more attempts feed the step, the quality search shall estimate
   from the two nearest the endpoint, `f` (the farther one) and `n` (the
   nearest): for every target whose signed distance has the same sign at `f`
   and at `n` and lies nearer to zero at `n`, the crossing of the straight
   line through them, which lies beyond `n`. Toward the worse endpoint the
   estimate shall be the crossing nearest to `n`; toward the better endpoint
   the crossing farthest from `n`.
5. If no target gives a crossing beyond `n` (a flat or reversed curve), then
   the quality search shall estimate the endpoint itself.
6. While two or more attempts feed the step, the step's interval shall run
   from `n` to the endpoint, both included.

### Requirement 7: Back-step

#### Acceptance Criteria

1. While every recorded attempt fails, the better endpoint and at least one
   further attempt are recorded, the search is in 2-point mode and the
   back-step was not taken yet, the quality search shall take the back-step:
   the grid point nearest the midpoint between the better endpoint and its
   nearest recorded attempt.
2. While every recorded attempt fails, the better endpoint and at least one
   further attempt are recorded, the search is in 2-point mode and the
   back-step was already taken, the quality search shall return `None`.
3. The quality search shall take the back-step at most once.
4. If the better endpoint is the only recorded attempt and it fails, then the
   quality search shall return `None`.

### Requirement 8: 3-point step

#### Acceptance Criteria

1. While the search is in 3-point mode and the best failing attempt has
   recorded attempts on both sides, the quality search shall consider the
   nearest recorded attempt below the best (L), the best (B) and the nearest
   above it (U).
2. If U and L are at most two steps apart, then the quality search shall
   return `None`.
3. If the parabola through the scores at L, B and U is concave, its vertex
   lies strictly between L and U and lies at least half a step away from B,
   then the quality search shall step to the grid point between L and U
   nearest the vertex.
4. If the parabola is concave and its vertex lies within half a step of B,
   then the quality search shall return `None`.
5. Otherwise the quality search shall step to the grid point nearest the
   midpoint of the larger gap beside B, the gap toward the better endpoint
   when the gaps are equal.

### Requirement 9: Done

#### Acceptance Criteria

1. When no step of Requirements 5 to 8 applies, the quality search shall
   return `None`.

### Requirement 10: Winner

#### Acceptance Criteria

1. While an attempt scored `0.0`, the quality search shall report it as the
   winner.
2. Otherwise, while at least one recorded attempt passes, the quality search
   shall report as winner the passing attempt with the smallest score; among
   equal scores, the one nearest the worse endpoint.
3. If no attempt passes, the quality search shall report as winner the best
   failing attempt.
4. The quality search shall report the winner's metrics as `best_metrics` and
   whether the winner passes as `best_targets_met`.

### Requirement 11: Logging

#### Acceptance Criteria

1. When the quality search selects a next quality, it shall log one debug line
   naming the step taken, the inputs it was computed from and the proposal.
2. The encoding phase's attempt and result lines shall not change.

### Requirement 12: Documentation

#### Acceptance Criteria

1. `docs/architecture.md` shall describe the quality search as this spec
   defines it and shall link the research logbook.
2. `docs/glossary.md` shall define *bracket*, *crossing* and *back-step* as in
   this spec, and shall name `QualitySearch` as the quality search.
3. `TODO.md` shall no longer hold the search rework item or the point-record
   split item.

### Requirement 13: Tests

#### Acceptance Criteria

1. The test suite shall exercise the quality search black-box through
   `record()` and its reported state, per `agent-testing.md`.
2. The test suite shall keep the scorer tests and shall drop the tests of the
   removed classes.
3. The test suite shall cover as happy paths: a linear curve converging on its
   boundary, V3's pass-side case (a first miss, a pass, and a next proposal
   near the boundary rather than below the first miss), an all-passing walk to
   the worse endpoint, and an all-failing search taking the back-step and, once
   the attempt it adds makes the best interior, a 3-point step.
4. The test suite shall check as properties, for generated metric curves:
   no repeated or off-grid or out-of-range proposal, the max-step limit, a
   finish within a bounded number of attempts, `None` forever once done, the
   winner rule, and a passing attempt never being reported as unmet.
5. The test suite shall cover as error handling: non-positive granularity,
   a missing metric, a repeated quality and an off-grid quality.
