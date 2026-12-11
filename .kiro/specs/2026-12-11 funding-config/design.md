# Design — funding knobs in config

- Created: 2026-12-11

## Shape

```
FundingPolicy(scale: float > 0, maximum: float in (0, 1.0])   # models.py, frozen
EncodingConfig.funding_scale / funding_max                    # required, bounded at load
EncodingPlan.funding: FundingPolicy                           # required, resolved once
budget = min(agg(vouchers) × scale, maximum)                  # scale first, cap after
```

`FundingScale` / `FundingMaximum` annotated types in `models.py` are the
single constraint source — the config fields and the policy share them,
so the bounds cannot drift between load-time validation and plan
construction.

## Threading

`build_encoding_plan` constructs the policy from the config; every
consumer reads `plan.funding`:

- `QualitySearch.__init__` (the walk's scorer) — required parameter;
- `QualitySearch.verdict` (the live-verdict static) — required parameter;
- the encoding attempt path, winner selection, winner-sidecar scan, and
  both merge verdict sites.

The module constants `_FUNDING_SCALE` / `_FUNDING_CAP` are deleted; the
aggregation kinds (`_FUNDING_BUDGET = "min"`, `_FUNDING_COST = "max"`)
stay developer constants per the original spec's remaining scope.

## Order semantics

Old: `min(agg, cap) × scale` — the scale moved the effective ceiling.
New: `min(agg × scale, maximum)` — the maximum is the absolute bound on
the normalized budget and no scale can lift it. At the shipped defaults
(1.0 / 1.0) both forms agree.

## Bycatch

`QualitySearch.funded_soft_misses` lost its last consumer in the
verdict-ownership rework (PR #44) and is removed here — this spec owns
the funding surface, and caller-less functions do not stay.

## Tests

- config: keys required (omission fails load), scale positive, maximum
  in (0, 1.0], plan carries the config values verbatim;
- order: scale shrinks the budget, maximum caps regardless of scale,
  maximum applies after scale (a capped-rich budget funds what the
  pre-scale aggregation could not);
- existing funding tests run under an identity policy (1.0 / 1.0) —
  values unchanged.
