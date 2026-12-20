# Funding knobs in config

- Created: 2026-12-11
- Status: approved (user ruling 2026-12-11), implementation in flight

## Context

The soft-target funding mechanism (spec 2026-12-08 soft-target-funding,
Req 8) shipped its numeric knobs — budget scale and cap — as module
constants, deliberately outside config pending live-run evidence. The
evidence landed (min-budget matrix, scale ladder, 2026-12-09/10): the
scale trades dark-chunk landings against structural-chunk funding, and
the user ruled the knobs user-tunable. This spec supersedes Req 8 of the
2026-12-08 spec for the numeric values; the aggregation kinds (budget
`min`, cost `max`) remain developer constants.

Related: the same ruling renamed the target-profile layout — default
profiles ship hard targets only, `*-forgiving` variants carry the double
vmaf softness (user's config edit, not part of this implementation).

## Requirements

1. The config schema shall accept `encoding.funding_scale` (positive
   float) and `encoding.funding_max` (float in (0, 1.0]) — required keys
   with no in-code defaults.
2. The scorer shall compute the funding budget as
   `min(aggregated_vouchers × funding_scale, funding_max)` — the scale
   applies to the aggregation first, the maximum caps the scaled value.
   *Superseded in part 2026-12-20 (spec 2026-12-20 budget-shifted-soft-targets):
   the aggregation is the mean over every target of the passing targets'
   normalized surpluses, hard and soft targets alike; the scale and the
   maximum keep their order.*
3. The values shall reach the scorer only through the encoding plan's
   funding policy; no phase shall read the raw config keys downstream of
   plan building.
4. A run whose config omits either key shall fail at config load with a
   validation error.
5. All-hard target sets shall be unaffected by either value (the budget
   never gates an empty cost set).
