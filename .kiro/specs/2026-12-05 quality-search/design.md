# Design: Quality search

<!-- markdownlint-disable MD024 -->

- Created: 2026-12-05
- Completed: 2026-12-06

Implements `requirements.md` in this folder. Research basis and the measured
reason for every choice: `docs/quality-search-research.md`.

## Goals

- Reach the same winner as before in fewer attempts on every encoder, preset
  and target profile.
- After a passing attempt, never land far from the winner.
- No constant tuned to one encoder or one target profile: the start is the
  codec default, the first jump is half of the leftover.
- One class, one contract, no research switches.

## Non-goals

- The scorer, the acceptance deltas, early acceptance and the winner rule stay
  as they are (TODO §177 stays open).
- No CLI or config option selects a search algorithm.
- No move to a new module: the search stays in `pyqenc/quality.py`; module
  structure is TODO §92's subject.
- No adaptive start and no start per target profile (both rejected by the
  research).

## Reference implementation

The class every number in the research logbook was measured with is the
handoff reference for this port: the benchmark's search class, file `v4.py` in
the research scratch folder. The local environment notes
(`.kiro/steering/environment.md`) record that folder; it also holds the
benchmark's measured attempts and result files, the oracle of the trajectory
replay under Verification.

It is a handoff reference only, not something to preserve: nothing of it is
copied into the repository. The production class is written to this spec and
differs from it in:

- no research switches — the same-side policy, the 3-way policy, the flat
  fallback, the predictor, the first-jump fraction and the back-step policy are
  gone; only the winning path remains;
- a repeated or an off-grid quality raises `AssertionError` (the reference
  raised `ValueError` on a repeat and rounded an off-grid quality);
- one debug line per decision (the reference logged nothing);
- descriptive member names, and attempts held in a class (the reference used
  tuples).

## Decision flow

The decision mode is read at the top of every `record()` call that is not done
yet, from the recorded attempts alone.

```mermaid
flowchart TD
    R["record(quality, metrics)"] --> Z{"score == 0?"}
    Z -- yes --> W["winner; return None"]
    Z -- no --> P{"any passing attempt?"}
    P -- yes --> F{"failing attempt above the nearest pass?"}
    F -- yes --> ADJ{"adjacent?"}
    ADJ -- yes --> N1["return None"]
    ADJ -- no --> B["2-point mode: bracket step"]
    F -- no --> WE{"worse endpoint recorded?"}
    WE -- yes --> N2["return None"]
    WE -- no --> SW["2-point mode: same-side step toward the worse endpoint"]
    P -- no --> BE{"better endpoint recorded?"}
    BE -- no --> SB["2-point mode: same-side step toward the better endpoint"]
    BE -- yes --> M3{"3-point mode?"}
    M3 -- yes --> T["3-point mode: 3-point step"]
    M3 -- no --> BSK{"another attempt recorded, back-step not taken?"}
    BSK -- yes --> K["2-point mode: back-step"]
    BSK -- no --> N3["return None"]
    B --> R2["next attempt"]
    SW --> R2
    SB --> R2
    K --> R2
    T --> R2
```

The back-step is a 2-point step like the others and has no link to the 3-point
step. It only adds a record; the next `record()` call decides the mode again
from the records. A back-step leads to 3-point mode only when the attempt it
added scores higher than the better endpoint.

Every step ends in the same selection: the untried grid point of the step's
interval nearest the estimate, restricted to the max-step window when one is
configured. When a step finds no candidate, the search is done and returns
`None`.

## The grid

Attempts are handled as integer depths. Depth 0 is the better endpoint, depth
`_worse_depth` the worse endpoint, one depth is one granularity step, and a
larger depth is a lower quality. The grid's origin is `_lower_endpoint`, the
smaller of the two endpoint values.

| Conversion | Definition |
| --- | --- |
| `_index_of(quality)` | `(quality − lower endpoint) / granularity`, as an integer |
| `_depth_of(quality)` | The index counted from `_better_index`, signed by `_depth_sign` |
| `_quality_at(depth)` | The inverse of `_depth_of` |

Both endpoints are grid points (fixed-quality spec, Req 4), and the encoding
loop feeds the first quality granularity-quantized, so every recorded quality
is on the grid.

Estimates are floats in depth units; only the chosen proposal is converted
back to a `Decimal` quality.

## State

| Member | Type | Content |
| --- | --- | --- |
| `_targets` | `list[QualityTarget]` | The run's targets. |
| `_granularity` | `Decimal` | The grid step. |
| `_lower_endpoint` | `Decimal` | The smaller of the two endpoint values; the grid's origin. |
| `_worse_depth` | `int` | The depth of the worse endpoint: the number of steps in the range. |
| `_better_index` | `int` | The index of the better endpoint, counted from `_lower_endpoint`. |
| `_depth_sign` | `int` | `+1` when the depth grows with the quality value, `-1` otherwise. |
| `_max_steps` | `int | None` | The max step in steps; `None` when not configured. |
| `_attempts_by_depth` | `dict[int, _Attempt]` | Recorded attempts by depth, in record order. |
| `_accepted_depth` | `int | None` | Depth of the early-accepted attempt; `None` until one is. |
| `_back_step_taken` | `bool` | Whether the back-step was taken. |
| `_finished` | `bool` | Whether the search is done. |

The most recently recorded attempt is the last key of
`_attempts_by_depth`; the class keeps no separate nullable field for it.

## The attempt class

```python
@dataclass(frozen=True)
class _Attempt:
    metrics: TargetedMetrics
    score: float
```

A class, not a tuple: both fields are named and both are required — an
attempt is always a measurement together with its score. The search keeps no
boundary marker. The endpoints are depths (`0` and `_worse_depth`), recorded
or not, so there is no sentinel record to split off: this consumes TODO §78.
An early-accepted attempt is an ordinary attempt whose score is `0.0`;
`_accepted_depth` says which one. No other record carries score `0.0`.

## Steps

| Method | Requirement | Estimate | Interval |
| --- | --- | --- | --- |
| `record(quality, metrics)` | 2 | — | — |
| `_bracket_step(passing_depth, failing_depth)` | 5.3 | Earliest crossing over the targets failing at F | P to F |
| `_same_side_step(direction)` | 6 | One attempt: half of the leftover. Two or more: nearest crossing toward worse, farthest toward better; the endpoint when no target gives one | Nearest attempt to endpoint |
| `_back_step()` | 7.1 | Midpoint between the better endpoint and its nearest attempt | Endpoint to that attempt |
| `_three_point_step()` | 8 | Parabola vertex, else midpoint of the larger gap | L to U, or the larger gap |
| `_propose(estimate, depth_from, depth_to)` | 3.4, 3.5 | — | — |

`direction` is one of the two class constants `_TOWARD_WORSE` (`1`) and
`_TOWARD_BETTER` (`-1`). P, F, L, B and U are the attempts the requirements
define.

`_next_quality()` only dispatches, in the order of the flow chart;
`_in_three_point_mode()` and `_best_depth()` serve it. The opening step is the
same-side step's form for a single recorded attempt.
`_earliest_crossing(passing_depth, failing_depth)` serves the bracket step,
`_crossing_beyond(previous_depth, nearest_depth, farthest)` the same-side
step. `_best_depth()` serves the four reported properties. `find_worst_target`
and `failed_targets` are carried over as static methods without change.

### Selection

```text
candidates = untried depths of [depth_from, depth_to]
if a max step is configured: keep those within one max step of the last attempt
if candidates is empty:
    candidates = untried depths of the max-step window
if candidates is empty: return None
return the candidate nearest the estimate; among equals, the larger depth
```

The larger depth is the quality nearer the worse endpoint: at equal score it
is the smaller file. The fallback matters when a max step cuts the whole
interval off, and when the back-step's interval holds no untried point (the
nearest attempt adjacent to the endpoint); the search then continues from the
nearest untried point.

### Crossing

For a target with signed distances `dP` at the passing attempt and `dF` at the
failing one, the line through them reaches the target at
`P + dP / (dP − dF) · (F − P)`. Inside a bracket `dP ≥ 0 > dF`, so the
denominator is positive and every target failing at F gives a crossing.

For the same-side step the same line is read through the two nearest attempts
`f` and `n`: a target votes only when its distance has the same sign at both
and is nearer to zero at `n`.

### Parabola

With `left_gap = B − L`, `right_gap = U − B`,
`left_slope = (sB − sL) / left_gap` and
`curvature = ((sU − sB) / right_gap − left_slope) / (U − L)`, the parabola
through the three scores has its vertex at
`(L + B) / 2 − left_slope / (2 · curvature)`. It is concave when
`curvature < 0`. Half a step is the class constant `_VERTEX_TOLERANCE`: a
vertex within half a step of the best attempt is that attempt.

## Logging

Each step logs one debug line: the step taken, what it was computed from and
the proposal, for example
`QualitySearch: bracket step between 12 (pass) and 18 (miss): earliest crossing 13.4 (vmaf-p10) -> 13.5`.
The encoding phase's INFO lines are untouched.

## Errors

| Condition | Behavior | Requirement |
| --- | --- | --- |
| `granularity <= 0` | `ValueError` at construction | 1.3 |
| A target's metric-statistic pair missing from `metrics` | `ValueError` naming the quality | 2.2 |
| A quality recorded twice, or not a grid point | `AssertionError` | 2.3 |
| Search done, `record()` called again | `None`, nothing recorded | 2.5 |

Duplicates and off-grid qualities cannot arise: the encoding loop encodes and
records only what the search proposed, on the grid. They are programming
errors, hence the assertion (`type-contracts.md`).

## Removals

From `pyqenc/quality.py`: `QualitySearchBase`, `QualitySearch` (V1),
`QualitySearchV2`, `QualitySearchV3`, `QualityPoint`, `_clamp_to_range`,
`_compute_proportional_candidate`. `_score_attempt` stays.

## Call sites

- `pyqenc/phases/encoding.py`: the import, the construction of the search,
  and four `find_worst_target` calls move from `QualitySearchBase` to
  `QualitySearch`.
- `pyqenc/phases/merge.py`: one `failed_targets` call likewise.

## Documentation

- `docs/architecture.md`: the search section describes `QualitySearch` and its
  steps and links the research logbook; the table of implementations goes.
- `docs/glossary.md`: the quality search entry names `QualitySearch`;
  *bracket*, *crossing* and *back-step* are added.
- `TODO.md`: the search rework item (§51, with its research snapshot) goes
  with the code it asked for; the point-record split item (§78) goes as
  consumed by Requirement 1.8.

## Tests

Black-box through `record()` and the reported state (`agent-testing.md`).

- `tests/unit/test_quality.py`: the scorer tests stay. The V1, V2 and V3
  classes, the drop-in tests for them and the V3 internals tests go. New: happy
  paths and error handling for `QualitySearch`.
- `tests/test_quality_search_properties.py`: the scorer property stays; the
  V1 and V2 convergence classes go. New Hypothesis properties over generated
  curves — per target a linear or bent metric function over depth, with
  optional noise and an optional interior hump that passes only in a narrow
  band:
  - every proposal is an untried grid point inside the range, and with a max
    step within one max step of the previous attempt;
  - the search finishes within `_worse_depth + 1` attempts and stays done;
  - the winner follows Requirement 10, and a passing attempt is never reported
    as unmet;
  - on a straight curve the winner is the passing grid point nearest the worse
    endpoint, or the better endpoint when nothing passes;
  - the same curve gives the same walk whichever endpoint is the better one.
- Happy path for the hand-off between the two steps: a curve that fails
  everywhere except in a narrow interior band. The endpoint fails, the search
  takes the back-step, and the record of that attempt is what brings the
  search into 3-point mode.
- `tests/integration/test_encoding_quality.py`: the encode-chunk integration
  tests run against `QualitySearch`.

## Verification

1. The three gates: `uvx ruff check`, `uvx ty check`, `uv run python -m pytest`.
2. Trajectory replay: every benchmark trajectory recorded during the research
   (x265 ultrafast under four target sets, NVENC, SVT-AV1, x265 slow — over a
   thousand chunk searches) is fed to the production class with the measured
   metrics of each attempt; the proposed sequence must be identical.
3. One live run of the pipeline on a measured source, in the research work
   directory so every recorded attempt is reused.

## Cross-spec impact

- `2026-05-02 quality-search-v3`: a successor note goes into its Cross-Spec
  Notes and the folder moves to `_archive/`.
- `crf-search-refactor` (archived): a successor note records that its classes
  are removed.
- `2026-10-27 metric-stat-identity`: a note records that the sentinel split it
  deferred is resolved by removal.
