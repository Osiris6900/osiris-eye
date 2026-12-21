# Research experiment lineage — phase 1

Tracks issues #392 (feature lineage) and #400 (experiment registry).

`scripts/research_experiment_lineage.py` computes deterministic SHA-256 fingerprints for caller-supplied experiment identifiers, source commit hashes, dataset hashes, parameter maps and time windows. It rejects duplicate IDs, identical experiments and malformed metadata. Run `python -m unittest discover -s scripts -p 'test_research_experiment_lineage.py'`.

**Not yet implemented:** persistent registry, signed data provenance, point-in-time joins, training/serving parity, actual experiment execution, verified source commits, model review or risk authorization. No trading path is connected. This initial step is deliberately in-memory and fail-closed on malformed metadata.

Parameters must use JSON values and string object keys, with at most 20 nesting levels, 10,000 visited values and 65,536 encoded bytes. Non-string keys are rejected rather than silently coerced into ambiguous fingerprints.

## Phase 2 (#400, round 5)

Implemented, still offline/paper-only (`live_trading_authorized=false`):

- **Persistent registry** (`PersistentExperimentRegistry`): append-only
  hash-chained JSONL store; loading recomputes fingerprints and chain
  links and fails closed on corrupt/reordered/edited/truncated lines;
  duplicate IDs/fingerprints rejected across restarts; registration
  re-reads under a file lock and appends each batch in one write + fsync.
- **Verified source commits** (`verify_commit_in_repo`,
  `require_verified_commits=True`): the commit must exist as a commit
  object in a local git repo (strict 40-hex, no shell, fail-closed).
  Proves local existence only — not review, CI or deployment.
- **Signed data provenance** (`make/verify_provenance_attestation`,
  `provenance_key=...`): HMAC-SHA256 attestation binding dataset hash to
  source + capture time. Shared-secret provenance, **not** an independent
  signature or licence/entitlement proof; `dataset_independently_verified`
  stays `False`.
- **Point-in-time joins** (`point_in_time_join`): latest value whose event
  and availability times are both ≤ decision time; lookahead/revised-data
  leakage, missing, ambiguous-tie and stale values reject the whole join.
  Validates supplied timestamps; cannot prove them true.
- **Training/serving parity** (`check_training_serving_parity`): exact
  name/order/dtype/transform-version schema match with schema fingerprints.
- **Registry hardening**: `experiment_id_for` canonicalizes (int-key/tuple/
  NaN coercion collisions rejected; v2 IDs unchanged); production JSON
  registry records carry a `record_sha256` seal verified on load/read,
  full-length keys must hash to their config, unknown fields fail closed,
  writers reload under an inter-process lock (no lost records), failed
  persists roll back memory; control-plane verification recomputes the
  request fingerprint and pins status/provenance/shape/timestamp so a
  resealed record cannot change requester/status/provenance. Seals are
  tamper evidence, not signatures — a full-file rewrite can reseal.

**Still not implemented / external:** independent model/registry review,
production deployment evidence, licensed dataset provenance/entitlements,
independent (asymmetric, third-party) signing, verified remote/CI source
attestation, actual experiment execution beyond the bounded local
backtest registry. No trading path is connected.
