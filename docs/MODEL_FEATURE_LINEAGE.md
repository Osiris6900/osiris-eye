# Frozen model / feature lineage (issue #369, gate T11)

Process-level binding between a verified feature snapshot and one ridge
artifact. This document describes engineering behavior. It is not T11
acceptance, an independent leakage review, or a blinded holdout.

## What the record freezes

`osiris_api.model_feature_lineage.freeze_model_feature_lineage` accepts only a
digest-checked single-entity feature snapshot from `FeatureStore`. It builds
training rows whose feature values are the snapshot vectors. Each trained
label must be available at least `label_gap_ms` after the decision time
(`label_available_strictly_after_decision_by_gap`). Fitting uses the existing
`ModelService.train` chronological holdout, including its rejection of a
training label that is available at or after the holdout start.

The stored record hashes the snapshot, the label list, the training rows, and
the artifact. An identical request replays that record. A different request
for the same model id is rejected. Verification reloads the snapshot and the
artifact and fails closed if either digest moved. `live_execution` and
`live_trading_authorized` stay false. `t11_accepted` stays false.

`reproduce_frozen_lineage` refits on a scratch database in this process. A
match is local reproducibility only.

## Reserved tail

`reserve_tail` drops the last snapshot rows from fitting and marks them
unscored. The caller may pass `{"withheld": true}` for those rows or may pass
real labels. The record states which happened in
`reserved_labels_visible_to_freezer`. `blinded_holdout` stays false either
way: this process cannot certify that a different party holds the labels.

## What this does not prove

- The snapshot is not a licensed or genuine candidate dataset unless the
  caller supplies one and an independent party accepts its provenance.
- Seeing a label gap in this process is not an independent leakage review.
- A withheld tail is not a blinded holdout.
- The model holdout inside `ModelService.train` is not an untouched final
  out-of-sample report. Walk-forward cost and turnover evaluation is a
  separate harness.
- No risk budget is approved here.

## BLOCKED (external / human)

Independent lifecycle acceptance for T11 still needs:

1. A named reviewer, independent of the model author, and a written scope.
2. The exact candidate commit, snapshot id, `snapshot_sha256`,
   `artifact_sha256`, and `lineage_sha256` the reviewer examined.
3. A genuine dataset whose source rights and point-in-time provenance the
   reviewer accepts. A fixture snapshot does not substitute.
4. Confirmation that any reserved labels were withheld from the fitting
   process by someone other than the model author.
5. A signed decision that explicitly does **not** authorize live trading.

Until that decision exists, gate T11 stays **Partial** and
`acceptance_satisfied` stays false. This file does not change
`docs/release-gate-status.json`.
