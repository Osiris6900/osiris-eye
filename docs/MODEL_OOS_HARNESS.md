# Leakage-adjusted walk-forward (issue #369, gate T12)

Process-level diagnostic. It does not accept T12.

`osiris_api.model_oos_harness.run_leakage_adjusted_walk_forward` runs only on
rows already frozen by `freeze_model_feature_lineage`. The snapshot hash, label
hash, label gap, ridge, and reserved tail must match that record. A changed
label list is rejected.

## Evaluation

- Folds are anchored. Each test window is refit from prior rows only.
- A training row whose label is available at or after the test start is purged.
- If purging leaves fewer than `train_min` rows, the run fails closed and
  returns no report.
- Test windows do not overlap. The first candidate prefix has one extra row
  so a single boundary label can be purged and still leave `train_min` rows.
- Position is long one unit when the refit prediction is positive, otherwise
  flat. Each fold starts flat and liquidates on the last test interval.
- Turnover cost is `cost_bps_per_unit_turnover` times absolute position change,
  including that liquidation. The bps values are caller assumptions.

The single frozen artifact's own holdout is not this report. The field
`frozen_holdout_is_not_this_report` stays true. In-sample metrics are not
reported.

## Baselines

Every fold and the aggregate also report cost-matched baselines under the
identical bps schedule and fold boundaries: `always_long` (pays entry plus
terminal liquidation each fold) and `always_flat` (net return 0), plus
`strategy_minus_always_long` per cost level. A positive strategy return that
does not beat always-long is visible as such; baselines are diagnostics, not
acceptance criteria, and no pass/fail threshold is encoded.

## Unscored rows

The reserved tail is excluded from every fold. A remainder that does not fill
a test window is also unscored. Neither is a blinded holdout.
`blinded_holdout` stays false. `t12_accepted` stays false.
`live_trading_authorized` stays false.

## Not modeled

Quoted spread, market impact, borrow, funding, and venue fees are not applied.
`calibrated_execution_costs` stays false. The existing quote-archive diagnostic
in `ridge_oos_costs.py` is unchanged and remains a post-capture study of a
different sample.

## BLOCKED (external / human)

Independent T12 acceptance still needs:

1. A reviewer who did not fit the model, examining a named commit and the
   report's `report_sha256`.
2. A genuine dataset and a label set that reviewer accepts as point-in-time.
3. A holdout whose labels were withheld from both the freezer and this harness
   by someone other than the model author.
4. A written leakage review, not merely this purge rule.
5. Cost, turnover, impact, and borrow figures the reviewer accepts as
   calibrated to the venue. The bps schedule in this harness does not
   substitute.

Until that decision exists, gate T12 stays **Partial**. This file does not
change `docs/release-gate-status.json`.
