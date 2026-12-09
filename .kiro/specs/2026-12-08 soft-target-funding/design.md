# Design — soft-target funding

- Created: 2026-12-08
- Completed: 2026-12-09

## Decision rule

For one attempt's normalized metrics against the target set:

```
voucher_t  = min(surplus_t / comparison_range, 1.0)          for every passing target
cost_s     = shortfall_s / comparison_range                  for a soft miss within allowance
budget     = min(mean(vouchers), 1.0) * scale
cost       = max(costs)
pass       = no hard miss  and  no beyond-allowance soft miss  and  cost <= budget
```

Two normalized numbers decide (Req 3): total cost vs total budget. No
per-voucher funding — the count of targets cannot skew the verdict beyond the
capped mean. Aggregation kinds, the scale, and the caps live as module
constants in `pyqenc/quality.py` (`_FUNDING_BUDGET`, `_FUNDING_COST`,
`_FUNDING_SCALE`, `_FUNDING_CAP`), developer-adjustable only (Req 8).

Evidence (simulation, 913 chunks / 2 sources): mean/max lands skewed chunks in
the 9–12 band (never above 12 recorded), worst funded miss −5.0, one case
deeper than 4.5 points; the allowance blocks known structural-collapse chunks;
unfundable dark content stays below bar.

## Score semantics (V4 contract preserved)

`_score_attempt` keeps the existing three-valued contract; only the pass side
widens:

- `0.0` — early acceptance: the tightest target sits within its
  `acceptance_delta` of its bar **on its allowed side** (surplus for passing,
  shortfall for a funded soft miss).
- positive — pass, funded included. Value: `Σ surplus/range − Σ shortfall/range`
  (uncapped, as before); a funded attempt whose net rounds to zero returns a
  minimal positive constant (sign carrier).
- negative — fail: hard miss, beyond-allowance soft miss, or unfunded
  (`cost > budget`); value: the summed normalized deficits, soft shortfalls
  included, so best-fail ranking keeps its meaning.

All-hard target sets reproduce the previous values term for term (Req 7) —
costs are empty and the budget never gates.

The walk internals of `QualitySearch` are untouched: crossings read strict
per-target state at failing attempts only, and a funded attempt scores
non-negative, so it participates as a passing point. `best_targets_met`
(score >= 0) therefore reports funded winners as met.

## Seams

| Site | Change |
| --- | --- |
| `models.py` `QualityTarget` | `soft: bool = False`; `parse` strips a leading `~` off the value; `targets_as_strings` re-emits it |
| `quality.py` `_score_attempt` | the rule above; funding constants at module top |
| `quality.py` `QualitySearch.funding_verdict` (new static) | missing key => fail; otherwise `_score_attempt >= 0` over the narrowed set |
| `quality.py` `QualitySearch.funded_soft_misses` (new static) | in-allowance soft misses with raw shortfalls — presentation input |
| `encoding.py` attempt verdict | `funding_verdict` replaces the strict `failed_targets` call |
| `encoding.py` presentation | attempt line `≈ funded`; winner line `funded ≈` status; limiter scan/table gain a funded bucket and column |
| `merge.py` `_live_verdict` | `funding_verdict` |
| `merge.py` missed-targets warning | skips in-allowance soft misses when the funding verdict passes |

`failed_targets` and `find_worst_target` stay strict/per-target — they answer
"which bar is not met", not "does the attempt pass".

## Presentation

- Attempt line: `≈ funded` replaces `✘ miss`/`✅ pass` when the verdict passes
  with at least one funded miss; per-target marks stay strict (a funded miss
  still shows `✘` on its stat — the overall verdict carries the funding).
- Winner line: `funded ≈` status at INFO for winners with funded misses.
- Winning-limiter distribution: rows gain a `fund ≈` count between pass and
  miss, median funded deficit parenthesized; the closing totals include the
  funded share. `LimiterSummaryRow` gains `funded`/`med_fund_deficit` fields
  with defaults (old `encoding.yaml` sidecars load unchanged).
- SUBOPTIMAL escalation: funded winners count as met — no escalation (only
  unfunded misses do, as before).

## Compatibility and invalidation

Bare targets behave identically to today (Req 7) — the bundled profiles ship
no `~`, so default runs are byte-for-byte unaffected. Marking a target soft
changes `targets_as_strings`, hence the plan fingerprint: prior merged
outputs and optimization sidecars invalidate on a soft-targets re-run — the
intended run-once semantics.

## Tests

Black-box per the testing rules; happy/property/error structure:

- parse: `~` marker parses, round-trips through `targets_as_strings`; garbage
  values raise `ValueError`.
- scorer (extends the existing sign-contract class): funded pass positive;
  unfunded negative; beyond-allowance negative; hard miss negative with rich
  vouchers; soft miss within `acceptance_delta` returns `0.0`; all-hard
  values unchanged (existing suite must stay green untouched).
- properties (Hypothesis, via the public `QualitySearch`/`funding_verdict`):
  no hard miss is ever funded; beyond-allowance never funded; budget respects
  the caps; verdict agrees with the walk's `best_targets_met`.
- error: missing metric key raises through `record`; verdict treats it as
  failure.

## Verification

Three gates (`ruff`, `ty`, non-e2e `pytest`), then the live run on a junctioned
work dir (user-driven, `high` profile cloned to `high-soft` with `~` on
vmaf-p10/vmaf-min) — the branch exists for that test; no PR until it convinces.

## Open items

- User-facing budget tuning knob: agreed in principle, placement near the
  targets in config — deferred until live-run evidence (not in this spec).
- Glossary approval for: soft target, voucher, budget, cost, allowance,
  funded pass (added to docs/glossary.md with this branch; the PR flags them).
