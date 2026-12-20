# Soft-target funding

<!-- markdownlint-disable MD024 -->

- Created: 2026-12-08
- Completed: 2026-12-09

## Context

Six design rounds (2026-11-16 .. 2026-12-08) explored per-target strictness for
quality targets: a global composite mode was rejected in favor of a per-target
softness marker, then shaped into a funding balancer and validated by offline
simulation over 913 recorded chunks across two sources
(`D:\_encoding\tmp\scenes-research\scripts\soft_score_sim*.py`). Final rulings:
mean budget, max cost, linear price, per-target miss allowance, caps at 1.0,
extended early acceptance. The user approved implementation on a branch for
live-run testing before any merge to main (2026-12-08).

Goal: soften the skew when a single metric cannot be reached (walk parks at the
CRF floor for one unreachable stat) — not size reduction as such.

## Terms

- **Soft target** — a target whose bar may be missed by a fundable amount
  (marked `~`). Targets without the marker are **hard**.
- **Voucher** — one passing target's normalized surplus
  (`surplus / comparison_range`, capped at 1.0).
- **Budget** — the aggregation of vouchers available to fund misses.
- **Cost** — the aggregation of a soft target's normalized shortfall
  (`shortfall / comparison_range`).
- **Allowance** — the per-soft-target worst tolerable miss:
  `max(1, min(comparison_range, 100 − bar))` raw points.
- **Funded pass** — an attempt whose hard targets all pass and whose total
  cost does not exceed its total budget.

## Requirements

1. The CLI shall accept a `~` prefix on a raw pair's value
   (`vmaf-p10:~95.3`) — and the same form in `target_profiles` entries —
   marking the target soft; bare values shall remain hard.
2. `QualityTarget` shall round-trip the soft marker through
   `parse` / `targets_as_strings` so sidecars and plan fingerprints
   distinguish soft from hard targets.
3. When every hard target passes and every soft miss stays within its
   allowance, the scorer shall compute two normalized numbers —
   **cost** = max over soft shortfalls, **budget** = mean over capped
   vouchers, capped at 1.0 — and shall return a non-negative score iff
   `cost <= budget`.
   *Superseded 2026-12-18 (user ruling): budget = min over passing hard
   targets of `surplus / min(comparison_range, metric max − bar)` — no 1.0
   cap; every soft miss is a cost.*
   *Superseded 2026-12-20 (spec 2026-12-20 budget-shifted-soft-targets):
   budget = mean over every target of the passing targets'
   `surplus / min(comparison_range, metric max − bar)`, hard and soft targets
   alike — a missing target yields nothing and still counts; each soft miss
   must fit the budget on its own.*
4. If a soft target's shortfall exceeds its allowance, the scorer shall
   treat the attempt as failing that target (structural miss, unfundable).
   *Removed 2026-12-18 (user ruling): no allowance — a soft miss is fundable
   while its cost fits the budget; `funding_max` alone bounds the depth.*
5. If any hard target fails, the scorer shall return a negative score
   regardless of the vouchers (no budget applies).
6. The scorer shall return `0.0` (early acceptance) when every target is
   within its `acceptance_delta` of its bar on its allowed side — surplus
   for passing targets, shortfall for soft missing targets.
   *Superseded 2026-12-20 (spec 2026-12-20 budget-shifted-soft-targets): the
   tightest target's SHIFTED surplus — a soft target's measured value plus
   the attempt's budget in the metric's points — so a funded miss is
   accepted by its distance to the funding edge, not to its bar. The score
   values of Requirement 3 change with it; the verdict does not.*
7. When no target is soft, the scorer shall reproduce the pre-funding score
   values exactly (all-hard compatibility).
8. The funding aggregations (budget kind, cost kind, budget scale) shall be
   module constants, adjustable without any user-facing config surface
   (developer experiments only).
   *Superseded 2026-12-20 (spec 2026-12-20 budget-shifted-soft-targets): no
   aggregation constant remains — the budget is the mean of Requirement 3 and
   the cost is carried by the shifted values themselves.*
9. The encoding phase shall mark funded attempts and winners with the
   approximate-indicator glyph (distinct from pass and miss) and shall count
   funded chunks as a third state in the winning-limiter distribution.
10. The merge phase shall apply the funding verdict to live merged-output
    verdicts; funded misses shall not raise the missed-targets warning,
    while unfunded and beyond-allowance misses shall.
    *Superseded 2026-12-20 (spec 2026-12-20 budget-shifted-soft-targets,
    Requirement 8): the merge phase applies no funding verdict to a merged
    output — funding is decided per attempt. Hard targets are judged on the
    merged output; a soft target below its bar fails a strategy only when
    one of its winners is below its targets, which the encoding phase's
    result counts per strategy.*
11. A funded winner's sidecar shall record `targets_met: true`.
