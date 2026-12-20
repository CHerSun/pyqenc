# Quality search research

Research logbook for the rework of the per-chunk **quality search** — the routine
that walks a codec's quality range to find each chunk's **winner**. It replaces
the previous search (V3); the implementation is specified under
`.kiro/specs/` as `quality-search`. Measured December 2026 on two test sources
with real chunk encodes.

## What is researched and why

Every attempt is a full chunk encode plus a measurement, and the search runs for
every chunk of every strategy. The previous search (V3) needed about 4 attempts
per chunk and showed two defects in production logs: it re-tried neighbours that
score identically and then walked back, and after a passing attempt it jumped to
a point next to the earlier miss, far from where the winner turned out to be.

The research question: which point-selection rule reaches the same winner in the
fewest attempts, and stays robust across encoders, presets and target profiles.

Untouched by design: the scorer (`_score_attempt`), the acceptance deltas,
early acceptance, the winner rule, granularity, quality range and max step.

## Expected outcome

Fewer attempts per chunk to the same winner on every encoder, with no jump that
lands far from the winner, and no constant tuned to one encoder or one target
profile. A mean near 3.5 attempts looked plausible against V3's 4.0.

## Method

- **Measured oracle.** The real `ChunkEncoder.encode_chunk` with only the search
  object swapped. Attempts are cached per (chunk, strategy, quality), so every
  candidate sees the same chunks and the same measurements; only points a
  candidate needs that nobody measured yet are encoded.
- **Comparison.** Paired against V3 on the same chunks: mean attempts, the count
  of chunks better / worse / equal (W/L/T), a two-sided sign test, and a
  class-weighted mean (each source's production mix of opening classes) with a
  paired bootstrap 95 % interval.
- **Boundary.** For each chunk, q* is the highest passing quality measured and
  F* the first miss above it. Where a landed point sits relative to them is
  given in steps of one granularity unit.
- **Data.** Source A: 108 chunks. Source B: 805 chunks, sampled 135 (all
  strata) or 60. Targets are the `high` target profile (11 targets) unless a
  section says otherwise.
- **Encoders.** x265 ultrafast, x265 slow (source A only), NVENC CQ preset 7,
  SVT-AV1 preset 4.

## Hypotheses

Each entry states the hypothesis, how it was tested, the result and the
reasoning that follows from it.

### H1 — V3's jump after a pass is frequent and structural

- **Hypothesis.** After a passing attempt, V3's next point often lands next to
  the earlier miss instead of near the winner.
- **Test.** Census of every logged V3 search (1,789 searches across four
  presets): where the next point lands after a pass and after a fail, relative
  to the search's own winner. Replay of V3's rule on 244 measured bracket steps
  to find the cause.
- **Result.** After a pass (1,111 steps) the next point sits next to the old
  miss in 37 % of steps, 4 steps from the winner; 25 % of pass steps land both
  next to the old miss and at least 3 steps from the winner. After a fail (1,163
  steps) no step lands that far. Cause: V3 interpolates on the target with the
  smallest surplus at the new point, without checking that this target fails at
  the miss; when it passes at both points the estimate falls outside the bracket
  and is clamped one step below the miss (26 of 134 replayed pass steps).
- **Reasoning.** The interpolation must follow targets that actually fail at the
  miss, and among them the one that crosses first.

### H2 — Extrapolate on every same-side step

- **Hypothesis.** With two results on the same side, extrapolating to the
  predicted crossing beats binary halving; a rule that extrapolates only once and
  then jumps to the endpoint is simpler.
- **Test.** x265 ultrafast, 243 chunks.
- **Result.** V3 4.04. Extrapolate every step 3.77; extrapolate once 3.88; jump
  to the endpoint 3.86; extrapolate with a half-leftover floor 3.89. Head to head,
  plain extrapolation beats extrapolate-once on 38 chunks and loses 9.
- **Reasoning.** Extrapolate on every same-side step.

### H3 — Two same-side results with no usable crossing

- **Hypothesis.** When the curve between two same-side points is flat or
  reversed, the endpoint is the only informative next point.
- **Test.** x265 ultrafast, 243 chunks (three chunks show identical metrics at
  CRF 18, 24 and 27: no slope at all).
- **Result.** "No usable crossing → the endpoint in one step" takes those chunks
  from 7 attempts to 3: 3.72 against 3.77 (73/7/163 against V3, class-weighted
  −0.38 [−0.44, −0.31]).
- **Reasoning.** Keep the endpoint as the fallback.

### H4 — The 3-way step when everything fails and the best point is interior

- **Hypothesis.** A parabola through the best point and its two neighbours finds
  a narrow passing hump faster than splitting the largest gap.
- **Test.** NVENC, 120 chunks, CQ range widened to 0–34.
- **Result.** V3 4.92. Parabola 3.90 (53/1/66, max 6); largest gap 4.00–4.17
  with up to 12 attempts. On a pilot chunk with an interior maximum the
  parabola needs 5 attempts, the largest gap 12, V3 9. On x265 the 3-way step
  never triggers: the curves are monotone.
- **Reasoning.** The 3-way step is rare and cheap; the parabola is the step.

### H5 — A better crossing predictor

- **Hypothesis.** A least-squares parabola per target, or the mean of the
  passing-side and failing-side extrapolations, predicts the crossing better than
  the straight line through two points.
- **Test.** Same chunks, default opening.
- **Result.** x265: parabola 3.71, two-sided 3.79, straight line 3.72. NVENC:
  4.17, 4.08 against 3.90.
- **Reasoning.** No gain over the straight line on either encoder.

### H6 — When the one back-step belongs

- **Hypothesis.** After the better endpoint itself failed and everything fails, the
  search takes one step back before looking for a hump. The step belongs to
  2-point mode only: it is skipped once the best point is off the endpoint and at
  least three points exist, because then the 3-way step owns the search.
- **Test.** Variants: always; the larger gap beside the best point; the open gap
  below the best point; 2-point only.
- **Result.** 2-point-only is identical to "always" on all 243 x265 chunks; on
  NVENC it saves one attempt on 3 of 120 chunks with the same winner. The
  beside-best variant recovers 4 missed passes of a rejected opening but costs 3
  attempts on an interior-maximum chunk.
- **Reasoning.** One back-step, in 2-point mode only, by point count.

### H7 — A start point at the median boundary

- **Hypothesis.** Under `high` on x265 ultrafast the boundary median is CRF 12,
  so starting at 12 instead of the codec default 18 saves attempts; the size of
  the first jump matters too.
- **Test.** x265 ultrafast, 243 chunks; then the same openings re-scored on
  three other target sets; then AV1 and x265 slow.
- **Result.** `high`: start 12 with a first jump of ±6 gives 3.35 against 3.72
  from the default start (136/10/97 against V3). Jumps of ±4, ±4.8 and ±8 give
  3.38, 3.42 and 3.42: the jump size is noise, the start is the lever. Other
  target sets, start 12 against the default start: `medium` −0.07, `low` +0.38,
  single target +0.99. AV1: −0.30 (boundary median 12 as well). x265 slow:
  +0.15 (boundary median 17.5).
- **Reasoning.** The best fixed start is the target set's boundary median, which
  moves with the target profile and the encoder. The codec default is the
  robust start; a tuned start is not.

### H8 — The start at the profile's nominal quality

- **Hypothesis.** Each target profile is calibrated at a known quality, so
  starting there beats the codec default.
- **Test.** `medium` from 22, single target from 25, `low` from 26; first jump
  a quarter of the range.
- **Result.** 3.91, 4.08 and 4.16 against the default opening's 3.66, 4.07 and
  3.66.
- **Reasoning.** Never better. The nominal quality fits the slow preset only.

### H9 — The first jump as a fixed fraction of the range

- **Hypothesis.** Half of the leftover is one choice among many; some fraction
  of the whole range is better.
- **Test.** Fractions from 1/8 to 1/2 on both encoders and four target sets.
- **Result.** No stable winner. x265 `high`: a first jump of half the whole
  range gives 4.05 against 3.72. `medium` and the single target: no significant
  difference. `low`: one eighth is better (3.50 against 3.66, 57/27/159). NVENC:
  one eighth gives 3.85 but 14 losses against V3; half the range (17 CQ) misses
  4 passes outright.
- **Reasoning.** Half of the leftover is the middle ground; nothing beats it
  everywhere.

### H10 — An adaptive start

- **Hypothesis.** The first point of each chunk is the running median of the
  winners found so far: the self-scaling form of H7.
- **Test.** x265 ultrafast, chunks in chronological order.
- **Result.** 3.30 on source A and 3.44 on source B, equal to the fixed start.
- **Reasoning.** Rejected without adoption: after a restart or a target change
  the start drifts, so cached attempts stop being reused.

### H11 — Push the crossing estimate toward the miss

- **Hypothesis.** A miss costs less than a short pass (a miss usually ends the
  search), so moving the estimate toward the miss saves attempts.
- **Test.** Offline re-scoring of the first bracket step with the estimate moved
  by 0, 15, 30 and 50 % of the remaining bracket toward the miss.
- **Result.** Landings within one step of the boundary: 88 %, 70 %, 40 %, 32 %
  on x265; 71 % and 59 % (0 and 15 %) on NVENC. Exact hits fall from 102 to 40.
- **Reasoning.** The unbiased estimate is the best one.

### H12 — Size the first jump from the first point's score

- **Hypothesis.** The acceptance deltas are the typical change per step, so one
  measured point already tells its distance to the boundary.
- **Test.** 3,059 measured x265 points.
- **Result.** For a passing point the estimate is within two steps 89 % of the
  time. For a failing point it overshoots: median +2 steps, third quartile +8.
  SSIM's delta is about 1.5 times its measured per-step change on this encoder.
- **Reasoning.** Not usable on the failing side; not pursued.

### H13 — Early acceptance stops one step short of the boundary

- **Hypothesis.** V4 lands one step below q* more often than V3, which costs
  file size.
- **Test.** Winner sizes on both sources.
- **Result.** Source A: one step short in 11 chunks against V3's 3, +0.6 % of
  the video. Source B: −0.1 %.
- **Reasoning.** The deltas belong to the metrics and the scorer, not to the
  search (TODO §177).

### H14 — The default opening holds on other encoders

- **Hypothesis.** The rule with the codec-default start beats V3 on a slow
  preset and on AV1, and shows none of V3's jumps.
- **Test.** x265 slow on source A (108 chunks); SVT-AV1 preset 4 on 120 chunks;
  census of landed points on every encoder.
- **Result.** x265 slow: V3 3.62 → 3.30 (31/1/76). AV1: 4.08 → 3.81 (34/5/81).
  V3's far jump after a pass: 20 % of its pass steps on x265 ultrafast, 28 % on
  x265 slow; V4: none on any encoder.
- **Reasoning.** Confirmed.

## Summary

### The rule

Points live on the codec's granularity grid between the better endpoint and the
worse endpoint.

1. Start at the codec default quality. After it, step half of the leftover
   toward the endpoint the result points to.
2. A passing point with a miss above it: step to the earliest target crossing.
   For each target that fails at the miss, the straight line through its signed
   distances at the two points crosses the target at
   `P + dP / (dP − dF) · (F − P)`; take the crossing nearest the passing point.
3. All passing: walk toward the worse endpoint. One point → half of the leftover;
   two or more → the nearest extrapolated target crossing; no usable crossing →
   the endpoint in one step.
4. All failing: the same walk toward the better endpoint, but the farthest crossing.
5. Better endpoint reached and failing: one step back to the midpoint between the
   endpoint and its nearest tried point, in 2-point mode only.
6. 3-point mode (all failing, best point interior): a parabola through the best
   point and its neighbours, its vertex when concave and inside; otherwise the
   midpoint of the larger gap beside the best point.
7. Every proposal snaps to the grid, never repeats a tried point, stays in range
   and within one max step of the last point.

### Accepted and rejected

| Decision | Outcome |
| --- | --- |
| Extrapolation on every same-side step | accepted |
| Edge as the fallback when no crossing is usable | accepted |
| Straight-line crossing through two points | accepted |
| Parabola as the 3-way step | accepted |
| One back-step, 2-point mode only | accepted |
| Codec-default start, half of the leftover | accepted |
| Extrapolate once, then the endpoint | rejected |
| Jump to the endpoint from the first same-side step | rejected |
| Parabola or two-sided predictor | rejected |
| Start at CRF 12 | rejected: follows the target set |
| Start at the profile's nominal quality | rejected |
| First jump as a fraction of the range | rejected: no stable winner |
| Adaptive start | rejected: restarts lose cached attempts |
| Crossing estimate pushed toward the miss | rejected |
| First jump sized from the first point's score | rejected |

### Results

Mean attempts per chunk, V3 → V4 with the default opening. Losses is the number
of chunks where V4 needed more attempts than V3.

| Encoder | Targets | Chunks | V3 | V4 | Losses |
| --- | --- | --- | --- | --- | --- |
| x265 ultrafast | `high` | 243 | 4.04 | 3.72 | 7 |
| x265 ultrafast | `medium` | 243 | 4.11 | 3.66 | 2 |
| x265 ultrafast | `low` | 243 | 3.92 | 3.66 | 3 |
| x265 ultrafast | single target | 243 | 4.07 | 4.07 | 0 |
| x265 slow | `high` | 108 | 3.62 | 3.30 | 1 |
| NVENC CQ | `high` | 120 | 4.92 | 3.90 | 1 |
| SVT-AV1 | `high` | 120 | 4.08 | 3.81 | 5 |

- With a single target V4 equals V3 on every chunk: the gain comes from picking
  the earliest-crossing target, which needs several targets.
- Winners are the same as V3's except where early acceptance stops one step
  short (H13): x265 ultrafast 237 of 243, NVENC 92 of 120 (28 of the rest are
  bit-identical neighbours), AV1 118 of 120, x265 slow 104 of 108.
- V3's jump after a pass (next to the old miss and at least 3 steps from the
  winner, H1) occurs after 20 % of its passes on x265 ultrafast and 28 % on x265
  slow; V4 never lands 3 or more steps from the winner after a pass on any
  encoder tested.
