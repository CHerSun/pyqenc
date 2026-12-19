# Soft-target funding research

Research logbook for the **funding** side of quality targeting — the rule that
lets a soft target miss its bar when the passing targets' surpluses pay for
the miss — and for the **search** under funding, the routine that walks a
codec's quality range while a soft miss is in play. It follows the search
rework recorded in `quality-search-research.md` and the funding spec of
2026-12-08. Measured December 2026 by replaying recorded chunk attempts of two
test sources; the search was replayed on the real `QualitySearch` with only
the scorer swapped.

Status (2026-12-19): research round one, no product change. Rulings below are
proposals awaiting the user's decision.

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
