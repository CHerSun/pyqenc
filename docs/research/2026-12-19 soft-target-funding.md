# Soft-target funding research

Research logbook for the **funding** side of quality targeting — the rule that
lets a soft target miss its bar when the passing targets' surpluses pay for
the miss — and for the **search** under funding, the routine that walks a
codec's quality range while a soft miss is in play. It follows the search
rework recorded in `2026-12-05 quality-search.md` and the funding spec of
2026-12-08. Measured December 2026 by replaying recorded chunk attempts of two
test sources; the search was replayed on the real `QualitySearch` with only
the scorer swapped.

Status (2026-12-19): research round one, no product change. Rulings below are
proposals awaiting the user's decision.

Status (2026-12-20): round two, on a uniform grid of real attempts ("Round
two" at the end). It re-measures round one on one chunk generation; where the
two differ, its numbers stand. Still no product change.

Status (2026-12-20, round three): early acceptance under funding, re-read
against the user's rulings of the day — the landing target and the
leftover-budget rule for soft targets. Still no product change.

Status (2026-12-20, round four): the user's formulation — soft targets as
hard targets on budget-shifted values, the search unchanged — meets the
landing target with fewer attempts than today; it supersedes the search
proposals of rounds one to three. Implemented the same day by
`.kiro/specs/2026-12-20 budget-shifted-soft-targets`.

Status (2026-12-20, round five): the budget of the production scorer — the
fixed-denominator mean of round one, every passing target feeding it — ships
with the shifted values in the same spec, which settles TODO 199. The knob
values stay as shipped by the user's ruling.

Status (2026-12-21): `funding_scale` defaults to 0.35, the funding level of
the previous rule; the note is at the end of round five.

## What is researched and why

Three questions, all raised from production logs:

1. **Is the funding verdict monotone?** A better measurement on every target
   must never turn a pass into a miss. An earlier defect of this kind (budget
   = the smallest voucher over all passing targets, soft ones included) was
   fixed by taking soft targets out of the budget — at the price that a target
   set made of soft targets alone funds nothing (TODO 199).
2. **Can the budget be the mean of the passing targets' vouchers?** A mean is
   the natural "pool" reading of funding and would restore all-soft sets. The
   open question is whether any mean stays monotone.
3. **Does softness degrade the search?** Soft walks were observed to spend
   many more attempts than hard ones, and to stop well before the cheapest
   passing quality.

Untouched by design: the voucher definition (surplus over the smaller of the
comparison range and the room above the bar), early acceptance, the winner
rule, granularity.

## Expected outcome

A budget rule that is monotone and funds all-soft sets; a cost rule that is
monotone; and a search that, under funding, spends about as many attempts as
under hard targets and finds the cheapest passing quality as often.

## Method

- **Data.** The attempt farm: 16,337 recorded attempts, 2,248 (chunk,
  strategy) ladders, two sources, six strategies. Every attempt carries all
  four metrics with every statistic, so any target set can be re-judged.
- **Verdict replay.** A rule is *monotone* when, for every pair of attempts of
  one ladder where one is at least as good on every target and strictly better
  on one, a pass never becomes a miss. Reported as flips per rule.
- **Search replay.** The real `QualitySearch` walk, the shipped scorer as the
  control, a candidate scorer injected at the one seam (`_score_attempt`).
  The re-implemented control matched the shipped scorer's sign on every point
  of 57-point curves.
- **Dense curves.** A farm ladder holds only the CRFs that were encoded. For
  the walk to visit any grid point, each target's value is interpolated
  linearly between its recorded neighbours and held flat outside the recorded
  span. Interpolation error against held-out real attempts is in H8; the flat
  span is an artifact and is reported wherever it matters.
- **Reference.** Brute force over the grid: the highest CRF that passes under
  the shipped scorer.
- **Target sets.** `high` (11 hard) and `high~` (the two vmaf targets soft)
  as shipped; all-soft sets of 3, 4 and 11 pairs for the TODO 199 question.

## Hypotheses

Each entry states the hypothesis, how it was tested, the result and the
reasoning that follows from it.

### H1 — The mean over the passing targets is monotone

- **Hypothesis.** Budget = mean of the vouchers of the passing targets (hard
  and soft) is a safe pooling rule.
- **Test.** Flip count on `high~` and on all-soft sets.
- **Result.** Refuted. 0 flips on `high~`; 9–16 on the all-soft 11-pair set,
  2 on an all-soft 3-pair set. The mechanism is in the denominator: when a
  soft target crosses its bar the set of passing targets gains one member
  whose voucher is near zero, so the mean drops on a strictly better
  measurement. A recorded case, all-soft 3 pairs: one passing target with a
  large voucher, budget 0.097 against cost 0.087 — funded; the next better
  attempt passes a second target with a small voucher, mean 0.062 against cost
  0.079 — a miss. `high~` escapes only because nine hard vouchers swamp two
  soft ones.
- **Reasoning.** A mean over a set whose membership changes is not monotone.
  The denominator must be fixed by the target set, not by the measurement.

### H2 — A mean with a fixed denominator is monotone

- **Hypothesis.** Budget = sum of the passing targets' vouchers divided by the
  number of targets (a missing target contributes nothing) cannot drop on a
  better measurement.
- **Test.** Flip count on every set; then an adversarial search of 60,000
  random target sets per configuration, including bars above the metric
  maximum, values clipped at the maximum, soft targets passing and the
  budget cap binding.
- **Result.** Confirmed for target sets with one target per metric-statistic
  pair: 0 flips on every farm set and 0 violations in 120,000 random sets.
  Refuted without that condition: with two bars on one pair (4–5 violations
  per 60,000) improving that one value moves several targets at once.
- **Reasoning.** Each voucher is non-decreasing in its own value and a target
  crossing its bar only adds a non-negative term, so the sum is monotone; the
  denominator does not move. A profile never repeats a pair, so the condition
  holds in practice — but the claim must be stated with it.

### H3 — The cost side must use max or sum

- **Hypothesis.** The cost of several soft misses can be their mean.
- **Test.** Flip count for max, mean and sum, under the shipped budget and
  under H2's.
- **Result.** Mean cost is non-monotone everywhere: 25 flips on `high~` with
  the shipped budget, 444 on the all-soft 11-pair set. Max and sum: 0 flips
  in every combination with a monotone budget.
- **Reasoning.** Same denominator effect — a soft target crossing its bar
  removes a term and shrinks the divisor. Max stays: it is monotone and it is
  what ships.

### H4 — The fixed-denominator mean restores all-soft target sets

- **Hypothesis.** Under H2 a set of soft targets alone funds again (TODO 199).
- **Test.** The real walk over 2,248 dense ladders for four all-soft sets;
  the winner classified as strict pass, funded, or no passing attempt.
- **Result.** Confirmed. Under the shipped rule the winner is funded on 0
  ladders of every set (the budget is empty without a hard target, so `~`
  behaves as a hard bar) and 49–84 ladders exhaust. Under H2 the winner is
  funded on 1,185–1,350 ladders and 7–17 exhaust. Attempts per walk are
  unchanged (mean 3.7–4.1 against 3.8–4.1).
- **Reasoning.** TODO 199 is a property of "only hard targets fund", not of
  softness itself. Note for reading such runs: with no hard target nothing
  fails the hard gate, so an attempt passes whenever every soft target passes
  strictly — an all-soft run looks healthy until a soft target actually
  misses.

### H5 — The funding level depends on the rule and the scale

- **Hypothesis.** The fixed-denominator mean is more generous than the
  smallest hard voucher at the same scale.
- **Test.** Every recorded attempt under `high~`; and soft against all-hard on
  the same ladders with the real walk.
- **Result.** Confirmed. Funded attempts: 1,341 shipped (scale 0.7, max 0.25);
  1,715 with the mean at 0.7; 1,586 at 0.5; 1,388 at 0.35. The median funded
  miss grows from 0.44 to 0.62 VMAF points (0.52 at 0.5); the worst stays at
  3.99, capped by `funding_max`. Against all-hard on the same ladder, soft
  rescues 64–68 ladders, lands at a higher CRF on 18–20 % and lower on none,
  for no extra attempts on average.
- **Reasoning.** A mean over n targets divides by n, so its level moves with
  the number of targets where the smallest voucher does not. The scale has to
  be re-chosen with the rule; about 0.5 reproduces today's level on `high~`.

### H6 — Under funding the search loses its estimate and crawls

- **Hypothesis.** Soft walks cost more attempts because the bracket step
  estimates the wrong boundary.
- **Test.** The walk's own step log on the ladders with the longest walks,
  then the count over all dense ladders.
- **Result.** Confirmed. The bracket step interpolates the earliest target
  crossing; under funding the pass/fail boundary is where cost equals budget.
  With a soft target far below its bar its crossing estimate lies behind the
  passing attempt, the proposal is clamped to the nearest grid point, and the
  walk advances half a CRF per attempt: `18 → 10 → 2 → 2.5 → 3 → … → 9.5`,
  18 attempts, on ladders where the hard walk needs 4. About 6 % of ladders
  pay 2 to 14 extra attempts; the rest are unchanged.
- **Reasoning.** The walk needs a curve that actually changes sign where
  passing ends. Under funding that curve is the funding margin.

### H7 — The walk also stops early

- **Hypothesis.** The crawl hides a second defect: the shipped walk often
  stops far above the cheapest passing quality.
- **Test.** Brute force over the grid against the walk's winner.
- **Result.** Confirmed. The shipped walk ends at the highest passing CRF on
  71.1 % of ladders; below it by a median of 0 and a 90th percentile of 2 CRF;
  by 12 CRF in the worst case. On 65 ladders the cheapest passing CRF is 2 or
  more above where the walk stopped, and the stopped attempt has no soft miss
  at all — funding was never engaged. The passing set is one contiguous band
  on every ladder, so the walk's one-boundary assumption holds.
- **Reasoning.** Adjacent pass and fail attempts end the search even when
  the pass is strict and far from the funding edge.

### H8 — The funding margin is the curve to interpolate

- **Hypothesis.** Interpolating budget − cost to its zero inside the bracket,
  when the failing attempt fails by funding, replaces the crawl with one
  bracket step.
- **Test.** A walk subclass overriding the bracket step only. The margin is
  used only when the failing attempt has no hard miss and at least one soft
  miss; without that condition it also fires where no funding is involved and
  cost up to 3 attempts on 24 ladders. Controls: the shipped walk, and the
  all-hard walk.
- **Result.** Confirmed. On 2,248 dense ladders under `high~`: mean attempts
  4.07 → 3.97 (the all-hard walk: 4.00), 99th percentile 10 → 8, worst 18 →
  12. Net 227 attempts saved: 77 ladders better, 24 worse by at most 3, none
  of the worse ones involving funding. No verdict changed. All 65 ladders with
  a different winner get a cheaper CRF that passes the shipped scorer (median
  +2.0 CRF); the walk ends at the highest passing CRF on 73.9 % of ladders.
  The margin is linear enough near the edge to interpolate: the second
  difference is 1.00 times the first at the median.
- **Reasoning.** This is the "unused budget in the score" idea made to work:
  in the score itself it changes nothing, because the walk reads only the
  score's sign on the passing side (a constant score and a wildly varying one
  give identical paths); as the bracket's curve it is exactly the distance to
  the funding edge.

### H9 — How far the replay can be trusted

- **Hypothesis.** The findings about CRF 2–10 rest on extrapolated ground.
- **Test.** Where the recorded span of each ladder reaches, and how exact
  interpolation is against held-out real attempts.
- **Result.** Confirmed, and bounded. CRF 2 is recorded on 0.4 % of ladders
  and CRF 6 on 17 %; 82–98 % of ladders have nothing recorded there. Of the
  ladders that still crawl under H8's walk, 138 of 152 crawl on the flat
  extrapolated span; on ladders where every visited CRF was really encoded the
  crawl is 11 ladders shipped against 6 with H8 — halved, not removed. Against
  held-out real attempts (`h265+ultrafast`, 1,168 ladders): interpolation
  between grid points spaced 6 CRF gets the pass/miss verdict wrong on 4.2 %
  of them, spacing 4 on 1.9 %, spacing 3 on 0.9 %. Predicting an attempt from
  its immediate recorded neighbours is still wrong on 2.8 %, because 27 % of
  ladders have a target that truly rises at a worse CRF — almost always a
  `min` statistic (`vmaf-min` on 17 % of ladders).
- **Reasoning.** No grid beats the 2.8 % noise floor; spacing 3 sits at the
  knee of the curve. A uniform grid of real attempts on one source removes the
  flat-span artifact and is the next step before any product change.

## Summary

### Proposed rule

```
voucher_t   = surplus_t / min(comparison_range, metric max − bar)   for a passing target
budget      = min( Σ vouchers / number of targets × funding_scale, funding_max )
cost        = max over soft misses of miss / comparison_range
funded      = no hard miss  and  cost ≤ budget
```

The budget counts hard and soft passing targets alike, divides by the number
of targets, and a missing target contributes nothing.

### Proposed search change

In the bracket step, when the failing attempt has no hard miss and at least
one soft miss, propose the zero of the straight line through the funding
margins (budget − cost) of the two bracket attempts instead of the earliest
target crossing.

### Accepted and rejected

- Accepted: max (or sum) for the cost; the fixed-denominator mean for the
  budget; the funding margin as the bracket curve.
- Rejected: mean over the passing targets; the smallest voucher over passing
  hard and soft targets (122 flips on `high~` under the current voucher);
  mean cost; the margin used wherever the failing attempt has no hard miss.

### Results

| | shipped | proposed |
|---|---|---|
| flips on `high~` / all-soft sets | 0 / funds nothing | 0 / 0 |
| funded attempts under `high~` | 1,341 | 1,715 (scale 0.7), 1,586 (scale 0.5) |
| all-soft sets, winner funded (of 2,248) | 0 | 1,185–1,350 |
| attempts per walk, mean / worst | 4.07 / 18 | 3.97 / 12 |
| ends at the highest passing CRF | 71.1 % | 73.9 % |

### Open

- Re-validate H6–H8 on a uniform grid of real attempts before any product
  change.
- The scale for the mean rule: about 0.5 for today's level on `high~`, or 0.7
  to fund about 28 % more.
- The early stop of H7 remains on the ladders where it occurs.

## Round two — the uniform grid

### What is researched and why

Round one closed on H9: its findings rested on a cache that mixes chunk
generations and strategies, and on flat ground beyond the recorded span. The
open point was a uniform grid of real attempts. The grid exists now; round two
re-reads the three questions of round one on it and adds the two that the
first reading raised: what the grid-interpolated attempt is worth, and where
under funding the search actually loses.

Expected outcome: the grid predicted from its own points as exactly as the
encoder allows; the verdict rules and the search findings of round one
confirmed, corrected or replaced by numbers from one population.

### Grid and method

- **Data.** One source, 116 chunks, one strategy (`h265+ultrafast`), ten
  fixed-quality passes at CRF 2, 5, 8, …, 26, 30 — spacing 3 with both range
  endpoints — run one after another on one tool version. Every chunk carries
  all ten points (1,160 attempts). With the attempts recorded earlier for the
  same chunks: 3,215 attempts on 116 ladders, every statistic measured on
  every frame.
- **Interpolation test.** Each off-grid attempt is predicted by a straight
  line between its grid neighbours and compared with its recorded verdict.
  The floor is the same prediction from the attempt's nearest recorded
  neighbours.
- **Verdict and search replay.** As in round one: flips over strictly better
  pairs; the real `QualitySearch` walk with the scorer swapped at
  `_score_attempt` and the bracket step overridden in a subclass.
- **Reference.** Brute force over the grid: the highest CRF that passes under
  the rule in question. A winner is weighed in CRF and in bytes (the size of
  its recorded attempt; between recorded CRFs the size is interpolated
  logarithmically).
- **Target sets.** `high` and `high~` as in round one; the all-soft sets of
  3, 4 and 11 pairs. Policy scale 0.7, maximum 0.25.

### H10 — Interpolation on the real grid is at the noise floor

- **Hypothesis.** An attempt interpolated between grid points 3 CRF apart is
  as exact as the encoder allows.
- **Test.** The 2,055 off-grid attempts inside the range, each predicted from
  its grid neighbours; against the floor (nearest recorded neighbours, at
  most 1.5 CRF apart) on the 1,450 that have such neighbours; and against two
  coarser grids made of the same points.
- **Result.** Confirmed. Under `high~` the pass/miss verdict is wrong on 10
  of 2,055 attempts (0.5 %): 4 accepted that truly miss, 6 rejected that
  truly pass; 9 of the 10 lie within 0.05 of the funding edge. The floor is
  wrong on 10 of 1,450 (0.7 %). The value error has a median of 0.25 % of a
  comparison range and a 99th percentile of 3.0 %; the floor's are 0.27 % and
  2.8 %. Every second grid point (gap 6): 1.0 % wrong, twice the value error.
  Four points (gap 9–10): 1.8 %, four times. The last interval (26–30, gap 4)
  gets all of its 72 attempts right. Under all-hard `high` the wrong verdicts
  are 1.4 %, 1.7 % and 3.4 %.
- **Reasoning.** Round one's 0.9 % against a 2.8 % floor was the mixed cache.
  On one chunk generation nothing is left to gain below spacing 3; for a
  slower strategy, spacing 6 costs one attempt in a hundred.

### H11 — The encoder is monotone across the grid

- **Hypothesis.** A target that rises at a worse CRF — round one's noise —
  is rare on one chunk generation.
- **Test.** Every pair of adjacent grid points: 116 ladders × 9 steps × 11
  targets.
- **Result.** Confirmed. VMAF, SSIM and VIF never rise. 112 ladders are
  monotone in every target. The other 4 are chunks whose frames re-encode
  bit-identically over most of the range: PSNR sits at its identical-frames
  sentinel (100) from CRF 2 to 20, drops to about 94 dB at 23 and returns to
  the sentinel at 26 — one rising step per PSNR statistic on each, 0.3 of the
  PSNR range, far above every PSNR bar. These 4 ladders are left out of every
  value-error figure of this round; their verdicts count.
- **Reasoning.** The non-monotone `min` statistics of round one belonged to
  attempts of different chunk generations sharing a window. A verdict rule
  does not need to guard against a rising curve here.

### H12 — The verdict rules and the funding level, re-measured

- **Hypothesis.** Round one's verdict results hold on one population.
- **Test.** As H1–H5: flips over strictly better pairs, funded attempts over
  every recorded attempt, winners on the all-soft sets.
- **Result.** Confirmed. Flips: the shipped rule 0 and the fixed-denominator
  mean 0 on every set (about 45,000 pairs each); the smallest voucher over
  passing targets 27 on `high~` and 64–159 on the all-soft sets. Funded
  attempts under `high~`: shipped 196 of 3,215; the mean 281 at scale 0.7
  (+43 %), 248 at 0.5, 208 at 0.35. On the all-soft sets the shipped rule
  funds no winner at all (one ladder per set exhausts the range without a
  passing attempt); the mean at scale 0.7 funds 70–77 of 116 winners, at a
  mean of 3.6–4.7 attempts against 3.7–3.8 shipped, worst 15 on the set of
  three `p10` pairs and 10–12 on the others.
- **Reasoning.** The scale that keeps today's funding level on `high~` is
  about 0.35, not the 0.5 of round one; 0.7 buys 43 % more funded attempts.

### H13 — Under funding the search loses size, not attempts

- **Hypothesis.** Soft targets degrade the search mainly by extra attempts.
- **Test.** The shipped walk under `high` and under `high~` on the same 116
  ladders; every winner against the ladder's highest passing CRF.
- **Result.** Refuted. Attempts: 3.79 against 3.68 (99th percentile 8 against
  6, worst 10 against 7). But the walk ends at the highest passing CRF on 74 %
  of the ladders against 92 %, and the winners are 2.6 % heavier than the best
  passing attempts (all-hard: 0.4 %). 30 ladders stop short — by a median of
  1.0 CRF, by up to 6.0 — and 29 of them end the same way: early acceptance.
  A funded attempt whose soft miss is within its `acceptance_delta` is
  accepted, though the funded region runs on to the funding edge.
- **Reasoning.** The deltas are calibrated to the metric's change per step, so
  an accepted attempt should sit about two steps from the edge. For a passing
  target it does; for a funded miss the edge is the funding edge, and the
  distance to it is the unused budget, not the delta.

### H14 — Early acceptance must measure the room to the funding edge

- **Hypothesis.** Accepting a funded attempt only near the funding edge
  removes the extra size for few attempts.
- **Test.** Four modes on the bracket of H15. *Bar* — as specified: every
  target within its delta. *Pass-only* — a soft miss never accepts. *Edge* —
  pass-only, plus a funded attempt whose room to the funding edge, in the
  points of its binding soft target, is within that target's delta. *Strict*
  — a funded attempt never accepts.
- **Result.** Confirmed. Shipped budget, `high~`:

  | early acceptance | attempts, mean / 99th / worst | ends at the best CRF | winners over the best |
  |---|---|---|---|
  | bar, shipped walk (as shipped today) | 3.79 / 8 / 10 | 74.1 % | +2.63 % |
  | pass-only | 3.70 / 7 / 7 | 81.0 % | +1.76 % |
  | edge | 3.68 / 7 / 7 | 82.8 % | +1.47 % |
  | strict | 3.78 / 7 / 7 | 83.6 % | +1.46 % |

- **Reasoning.** Edge dominates the shipped behaviour on both axes: fewer
  attempts and winners 1.1 % lighter. Strict says the same thing in fewer
  words for a tenth of an attempt more. What remains above the all-hard
  0.4 % is early acceptance by a *surplus* on a flat curve — the rule as it
  always was.

### H15 — The funding margin is the bracket's curve wherever it changes sign

- **Hypothesis.** H8's walk removes the crawl.
- **Test.** The worst ladders of H8's walk, attempt by attempt.
- **Result.** Partly. H8 used the margin only when the failing attempt fails
  by funding. The ladders that still crawl — 10, 8, 7 and 7 attempts — have
  a passing attempt that is *already funded* and a failing one that fails a
  hard target. There H8 fell back to the shipped step, which interpolates a
  soft target that already misses at the passing attempt: its crossing lies
  behind the passing point and the walk moves one granularity per attempt.
  Using the margin whenever it changes sign across the bracket — the passing
  attempt's room positive, the failing one's negative, whatever the failing
  attempt fails by — and counting a target crossing only for targets that
  pass at the passing attempt: mean 3.56, 99th percentile 6, worst 7 — the
  all-hard tail (3.68 / 6 / 7); 413 attempts against 440. Winners do not
  change; early acceptance is untouched here. Rejected on the same ladders:
  halving the distance of a failing attempt that stays in the bracket (the
  regula-falsi anti-stall rule) — mean 4.00, worst 13.

### Summary of round two

Proposed search change, replacing the one of round one: in the bracket step
interpolate the funding margin whenever it changes sign across the bracket,
else the earliest crossing among the targets that pass at the passing attempt;
and accept early a funded attempt only when its room to the funding edge is
within its binding target's delta.

`high~`, shipped budget, 116 ladders:

| | today | proposed | all-hard |
|---|---|---|---|
| attempts per walk, mean / 99th / worst | 3.79 / 8 / 10 | 3.68 / 7 / 7 | 3.68 / 6 / 7 |
| ends at the highest passing CRF | 74.1 % | 82.8 % | 92.2 % |
| winners over the best passing attempts | +2.63 % | +1.47 % | +0.38 % |

With the fixed-denominator mean at scale 0.7 and both search changes: 3.80 /
7 / 7 attempts, 85.3 %, +2.02 %; the winners are 3.7 % lighter than under the
shipped budget and 11.5 % lighter than all-hard.

### Open after round two

- The winner rule: among passing attempts the smallest score wins, and a
  funded attempt's score carries its cost. On 1 of 116 ladders a strict pass
  0.5 CRF below a funded pass is chosen.
- Early acceptance by a surplus on a flat curve costs 1.5 % of winner size
  under `high~` and 0.4 % under all-hard.
- The scale of the mean rule is the user's choice: about 0.35 keeps today's
  level on `high~`, 0.7 funds 43 % more.
- One source and one fast preset. Slower strategies and other sources are
  not measured.

## Round three — early acceptance under funding

### What is researched and why

Round two left 1.5 % of winner size on the table under `high~` and 0.4 %
under all-hard, all of it early acceptance stopping short (H13, H14). The
user's rulings of 2026-12-20 set the target and the rule:

- Early acceptance is designed to accept within one granularity step of the
  edge. Six CRF (H13's worst case) is a defect, not a tolerance.
- The winner must land within 1–2 granularity steps of the best passing CRF
  on 100 % of the ladders (CRF/CQ codecs), preferably within 1 — without more
  attempts per chunk.
- Under soft targets early acceptance is judged by the LEFTOVER BUDGET
  (budget − cost); for hard targets it stays the pure delta.

Expected outcome: the landing target met, at today's attempts.

### Method

As round two, on the same 116 ladders, with the sign-change bracket of H15.
The early-acceptance rule is rebuilt around the two rulings. Soft-side
conditions, each a reading of "the leftover budget":

- *never* — the soft side never accepts; only a passing hard target within
  its delta does.
- *delta* — the leftover budget, in the points of the binding soft target,
  is within that target's delta.
- *slope* — the leftover budget is within a given number of steps of the
  funding edge by the chunk's own measured change per step (taken from the
  nearest earlier attempt).

A strictly passing soft target never accepts by its own surplus. The two
conditions combine as OR: the next step fails if a hard target runs out or
the budget does.

### H16 — The delta is asked about the wrong edge

- **Hypothesis.** The acceptance delta interferes with soft scoring.
- **Test.** The 30 ladders of H13, attempt by attempt.
- **Result.** Confirmed, two ways. (1) A funded attempt's soft miss within
  its delta is accepted, though the funded region runs on to the funding
  edge — 29 of the 30 ladders, up to 6 CRF short. (2) A strictly passing
  soft target within its delta is accepted for the same reason in H14's
  pass-only: its first misses are still funded, so no edge is near. The
  delta answers "is this target within one typical step of its bar?" — right
  for a hard target, whose bar is the edge; wrong for a soft one.
- **Reasoning.** For a soft target the edge is the funding edge, and the
  distance to it is the leftover budget, not the delta.

### H17 — The rule lands within one step on every ladder

- **Hypothesis.** Hard targets by their delta and soft targets by the
  leftover budget land within 1–2 steps on 100 % of the ladders.
- **Test.** The three soft-side conditions, the measured-step one at 2, 1.5
  and 1 steps; shipped budget and the fixed-denominator mean.
- **Result.** Confirmed; the price is attempts. `high~`, shipped budget:

  | soft-side condition | attempts, mean / total | within 1 step | on the best CRF | winners over the best |
  |---|---|---|---|---|
  | as shipped (every target by its delta) | 3.56 / 413 | 82.8 % | 74.1 % | +2.63 % |
  | never | 4.26 / 494 | 100 % | 98.3 % | +0.07 % |
  | leftover by the measured step, 2 steps | 3.84 / 445 | 99.1 % | 87.1 % | +0.22 % |
  | leftover by the measured step, 1 step | 4.04 / 469 | 100 % | 95.7 % | +0.13 % |
  | leftover in the binding target's delta | 4.10 / 476 | 100 % | 96.6 % | +0.10 % |

  Today's shipped walk takes 3.79 (440). With the fixed-denominator mean at
  scale 0.7: 3.96 (459) at 2 steps and 4.01 (465) at 1 step, both 100 %
  within one step.
- **Reasoning.** The target is met at +0.25 attempts per chunk over today's
  soft walk (+0.36 over all-hard). The extra attempts buy the edge instead
  of trusting the typical step: of 116 ladders, 27 take 1–5 more (the ones
  where today's acceptance stopped short), 11 take 1–5 fewer (the bracket of
  H15), 78 are unchanged. At today's attempt count (3.84) one ladder in 116
  lands four steps short.

### H18 — All-hard already meets the landing target

- **Hypothesis.** The all-hard walk needs the same treatment.
- **Result.** Refuted. With the pure delta the all-hard walk lands within 2
  steps on every ladder that has a passing attempt and within 1 step on 114
  of 116, at 3.68 attempts; the one ladder without a passing attempt cannot
  be placed. Its 92 % "on the best CRF" is early acceptance's own tolerance:
  7 ladders one step short, 1 two steps short. Switching early acceptance
  off entirely gives 98.3 % at 4.16 attempts; judging hard targets by the
  measured step gives 93.1 % at 3.71. Neither is worth more than the ruling
  that hard targets keep the pure delta.
- **Reasoning.** The remaining misses under all-hard are not an acceptance
  defect.

### Rejected in round three

- AND between the hard and the soft condition (a funded attempt at the
  funding edge is not accepted unless a hard target is also tight): 100 %
  within one step at 4.26–4.30 attempts.
- A strictly passing soft target as an acceptance trigger (H14's pass-only).
- Clamping the funding-edge estimate to lie at or beyond the first soft
  crossing: fixes some ladders, costs as many, no net change.

### Open after round three

- Whether +0.25 attempts per chunk is the right price for 100 % within one
  step under soft targets, or 2 steps at today's attempt count.
- The scale of the mean rule, as before.
- Still one source and one fast preset.

## Round four — soft targets as hard targets on budget-shifted values

### What is researched and why

Round three met the landing target at +0.25 attempts per chunk. The user's
formulation removes the special cases that cost them: add the budget, in the
target's own points, to every soft target's measured value and treat the
result exactly like a hard target — verdict, crossing, extrapolation and
acceptance delta alike. The budget shrinks as the quality knob worsens, so
the shifted curve should interpolate as a line. Also in this round: what an
exact landing does to the funding realized per rule and scale.

Expected outcome: 100 % within one step at no more attempts than today.

### Method

```
adjusted_t = measured_t + budget × comparison_range_t      (soft targets only)
```

The UNMODIFIED shipped `QualitySearch`, fed the shifted curve, every target
treated as hard. The budget is the rule's own (shipped: the smallest passing
hard voucher; fixed-denominator mean as in round one), scaled and capped as
before. Same 116 ladders. Winner sizes are compared on the 115 chunks that
have a passing attempt under all-hard; the one chunk that only soft funding
can rescue is reported apart.

### H19 — The shifted values carry the search to the edge

- **Hypothesis.** With soft targets shifted by the budget, the shipped search
  lands within one step without special cases.
- **Test.** `high~`, shipped budget at scale 0.7 and cap 0.25, against
  today's walk, round three's rule and the all-hard walk.
- **Result.** Confirmed, and better than every earlier variant:

  | | attempts, mean / 99th / worst | within 1 step | on the best CRF | winners over the best |
  |---|---|---|---|---|
  | all-hard | 3.68 / 6 / 7 | 99.1 % | 93.0 % | +0.38 % |
  | today | 3.79 / 8 / 10 | 82.6 % | 73.9 % | +2.72 % |
  | round three | 4.04 / 7 / 8 | 100 % | 95.7 % | +0.14 % |
  | shifted values | 3.66 / 5 / 5 | 100 % | 98.3 % | +0.04 % |

- **Reasoning.** The edge of the funded region is a crossing of the shifted
  value, so the ordinary bracket step finds it — including the two cases
  that crawled in rounds two and three: a soft target already missing at the
  passing attempt is funded there and has a proper crossing, and the shifted
  crossing can never precede the raw one. The same holds for the same-side
  and three-point steps, which round three left untouched; hence fewer
  attempts than its delta-based acceptance (4.10). Acceptance is the tightest
  shifted surplus within its delta: for a funded target the leftover budget
  in its points, for a strictly passing one the whole budget, which never
  triggers. The search itself does not change.

### H20 — An exact landing raises the funding realized at the same knobs

- **Hypothesis** (the user's). Reaching the CRF precisely changes the scale
  calibration too.
- **Test.** Best passing size per rule and scale on the 115 common chunks,
  against all-hard.
- **Result.** Confirmed. Today's rule at 0.7 / 0.25 allows −12.1 %; today's
  search realizes −9.7 % of it (2.7 % over the best attempts, 28 funded
  winners); the exact landing realizes all of it (44 funded winners). Best
  passing size against all-hard, by scale:

  | scale | 0.2 | 0.3 | 0.35 | 0.5 | 0.7 |
  |---|---|---|---|---|---|
  | shipped budget | −6.5 % | −8.4 % | −8.7 % | −10.6 % | −12.1 % |
  | fixed-denominator mean | −9.8 % | −12.2 % | −12.8 % | −14.6 % | −15.6 % |

  Attempts stay at 3.61–3.72 and the landing at 100 % within one step
  throughout (one ladder one step beyond under the mean at 0.3). The lowest
  winner VMAF p10 follows the cap: 94.4 at scale 0.2, 92.3 at 0.7.
- **Reasoning.** The knobs keep their meaning; what changes is that the
  search now delivers what they allow. A scale that reproduces today's
  realized saving is about 0.4 for the shipped rule; the fixed-denominator
  mean at 0.3 funds what the shipped rule funds at 0.7.

### H21 — All-soft sets land exactly too

- **Test.** The four all-soft sets of round one under the fixed-denominator
  mean at 0.7: today's walk against the shifted values.
- **Result.** Today's walk overshoots the best passing attempts by 15–27 %,
  lands within one step on 29–66 % of the ladders and needs up to 10–15
  attempts. Shifted: within one step on 100 % (99.1 % on one set), no
  overshoot, at most 5–6 attempts, mean attempts 3.84–4.25 against
  3.60–4.70. Under the shipped budget all-soft sets still fund nothing: the
  budget rule decides that, not the formulation.

### Summary after round four

Proposed: soft targets enter the scorer as hard targets on budget-shifted
values; the search stays as it is. With the fixed-denominator mean budget
(scale of the user's choice) the verdict is monotone, all-soft sets fund,
and under soft targets the walk spends fewer attempts than under all-hard
while landing within one step on every chunk. This bears on TODO 198
(scoring decoupled from the search: the search sees hard targets only) and
TODO 199 (all-soft sets).

Open: the scale; one source and one fast preset; bitrate-based codecs are
outside the landing target by the user's ruling.

## Round five — the mean budget in the production scorer

### What is researched and why

The review of the implementing pull request (2026-12-20) set the scope: the
purpose is to fix all-soft sets together with the search under soft targets,
so the budget rule ships with the shifted values instead of staying the
hard-targets-only minimum. The working terms *voucher* and *allowance* are
retired with it — the rule has a budget, a cost and the shifted values. This
round verifies the production scorer (the branch's `quality.py`, nothing
injected) against the research walk of round four on three target sets.

Expected outcome: the same paths, attempt counts and winners as the research
walk on every chunk.

### Method

Reference: the research harness raises every soft target's value by the
fixed-denominator mean budget by hand and feeds the pre-change search
(0.52.0), every target hard — the walk of round four. Candidate: the
production `QualitySearch` of the branch, fed the measured values and the
soft targets. Same 116 ladders, shipped knobs 0.7 / 0.25.

### H22 — The production scorer is the research rule

- **Hypothesis.** Judging every target as hard on its shifted value inside
  the scorer reproduces the research walk exactly, at any mix of soft
  targets.
- **Test.** The all-hard profile, the shipped soft profile and every target
  of the profile soft.
- **Result.** Confirmed: no mismatch in path, attempt count or winner on any
  of the 348 walks.

  | target set | attempts, mean / 99th / worst | within 1 step | on the best CRF | winners over the best | best passing size vs all-hard |
  |---|---|---|---|---|---|
  | all-hard, 11 hard | 3.68 / 6 / 7 (427) | 99.1 % | 93.0 % | +0.38 % | — |
  | shipped soft profile, 2 soft of 11 | 3.65 / 5 / 5 (423) | 100 % | 99.1 % | +0.04 % | −15.6 % |
  | every target soft, 11 soft | 4.02 / 5 / 5 (466) | 100 % | 100 % | +0.00 % | −39.0 % |

  Winners under the shipped soft profile: 70 strict passes, 46 funded, no
  miss; the one chunk that no attempt passes under all-hard is funded. Under
  all soft: 4 strict, 112 funded. Sizes against all-hard on the 115 chunks
  that have an all-hard pass.
- **Reasoning.** The all-hard profile is the pre-change walk unchanged: with
  no soft target no value is shifted and the budget is never read. The
  all-soft set shows how permissive softness is once every target can fund
  every other — a set like that is the user's explicit choice.

### Unit level

The properties added with the implementation: a set without a hard target
judges like the same set with one; a passing soft target funds a missing one
exactly while its cost fits the budget; and improving a measurement never
flips a pass to a miss (round one's property, now over the mean rule with
passing soft targets feeding it). A property the spec first listed — with a
zero budget a soft target set walks exactly like the same targets marked hard
— was dropped: the budget is zero only where nothing passes, so it has no
instance that is both natural and informative (a lone soft target that barely
passes does not walk like a hard one — its own surplus delays early
acceptance).

### Summary after round five

Settled: the shifted values and the fixed-denominator mean budget ship
together (spec `2026-12-20 budget-shifted-soft-targets`); TODO 198 and
TODO 199 are closed by it.

Settled 2026-12-21: `funding_scale` defaults to 0.35, `funding_max` stays
0.25 — the funding level of the previous rule (12.8 % below all-hard on this
source, where that rule allowed 12.1 % at its 0.7). Through the production
class at 0.35: 420 attempts, every chunk within one step, 112 of 116 on the
best passing attempt; the lowest winner vmaf-p10 92.6. The scale is the
lever for how deep funding goes — 0.2 gives 9.8 %, 0.7 gives 15.6 % — while
attempts and landing barely move. One source and one fast preset stand
behind it.

Still open: one source and one fast preset for the scale (a second source
is the check).

Settled the same day outside the research: the merged-output report. The
merge phase had judged the whole video by the funding rule — a whole-video
statistic has no budget, so its soft bars always read "unfunded at merge
level" — and marked a funded strategy as a miss. It now reads the chunks'
outcome from the encoding phase's per-strategy winner tally (spec
`2026-12-20 budget-shifted-soft-targets`, Requirement 8).
