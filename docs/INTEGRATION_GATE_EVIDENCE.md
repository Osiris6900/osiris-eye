# Integration gate evidence, honest TCA labels, experiment IDs (R3)

Paper-only throughout: `live_trading_authorized` / `live_execution_enabled`
remain `false` in every response below. No signoff or calibration evidence is
fabricated by this change; where evidence is absent, the gate blocks and the
label says so.

## 1. `POST /platform/integration/paper-gate` — evidence-bound (BREAKING)

Previously the caller self-asserted `signature_verified`,
`authorized_source`, `license_authorized`, `approved_for_paper`,
`risk_approved`, and `kill_switch: false`, and freshness was measured
against a caller-supplied `as_of` with a caller-widenable
`max_age_seconds` (up to 86400) and no bound on event age. Any caller could
allow itself, including replaying an ancient event with `as_of` set near it.

Now each approval is an HMAC-SHA256 **attestation** verified server-side:

```json
{"role": "observation|license|model_approval|risk_approval",
 "actor": "...", "subject": "...", "artifact_sha256": "<64 hex>",
 "issued_at": "<aware ISO-8601>", "expires_at": "<aware ISO-8601>",
 "signature": "<64 hex>"}
```

- Placement: `observation.evidence`, `observation.license_evidence`,
  `intent.model_evidence`, top-level `risk_evidence`.
- Signed form (`osiris_api.integration_gate.attestation_message`):
  `osiris.integration-gate.v2|role|actor|subject|artifact_sha256|issued_us|expires_us`
  (epoch microseconds, UTC). `attestation_signature(secret, att)` is the
  signer helper for trusted actors.
- Subject binding: observation/license subject = `observation.source`;
  model/risk subject = `intent.model_id`. The observation signer must be
  the source itself. Model approver and risk approver must differ
  (separation of duties).
- Artifact binding (R5, BREAKING): `observation.instrument` and
  `intent.instrument` are required, must match (`instrument_mismatch`
  otherwise), and are bound into the digests. Observation
  `artifact_sha256` must equal the server-recomputed
  `observation_artifact_hash(source, instrument, event_time,
  available_at, price)` over canonical
  `osiris.observation.v3|source|instrument|event_us|available_us|price:.8f`;
  risk `artifact_sha256` must equal
  `intent_artifact_hash(model_id, instrument, quantity, max_notional)`
  over `osiris.paper-intent.v3|model_id|instrument|quantity:.8f|max_notional:.8f`.
  The pre-v3 digests bound no instrument (an attestation priced for one
  instrument could be presented for another) and are rejected
  fail-closed with no legacy fallback. Golden vectors:
  `tests/contracts/observation_artifact_v3.json`, reproduced
  byte-for-byte by Python and the Rust p2p-node
  (`observation_artifact_hash`/`intent_artifact_hash` in
  `services/p2p-node/src/paper_signal.rs`). Tampering with
  instrument/source/timestamps/price/quantity after signing
  invalidates the evidence. The same server kill switch also gates
  `POST /integration/paper-signal` (see `docs/PAPER_SIGNAL_CONTRACT.md`). License/model
  artifact hashes identify the external artifact the trusted actor signed
  for; the gate does not fetch it.
- Freshness: issued not in the future (>5s skew), not expired, lifetime
  ≤600s (observation) / ≤86400s (others), all against the **server clock**.
- Event age: `as_of`, `available_at`, and `event_time` ages and the
  event→available lag are all bounded by
  `min(max_age_seconds, 300)` against server time. `as_of` in the future
  blocks. Effective bound is echoed as `effective_max_age_seconds`.
- Replay: an observation attestation that passes is single-use.
- Kill switch: server-side `OSIRIS_PAPER_KILL_SWITCH` must be explicitly
  `disengaged`/`off`/`false`/`0`; unset or anything else = engaged. The
  request `kill_switch` field can only engage it further.
- Required server config (else `trust_not_configured`, blocked):
  `OSIRIS_INTEGRATION_GATE_SECRET` (≥16 chars),
  `OSIRIS_INTEGRATION_TRUSTED_SOURCES` (CSV),
  `OSIRIS_INTEGRATION_TRUSTED_ACTORS` (CSV, license/model/risk actors).

Breaking changes: the five self-asserted booleans are removed (old payloads
still parse but block with `*_evidence_missing`); deployments must configure
the env above and disengage the kill switch explicitly; observation
attestations cannot be reused. Response adds `live_trading_authorized`,
`server_time`, `effective_max_age_seconds`, `kill_switch`, and an `evidence`
summary; existing fields/reason names (`untrusted_observation`,
`data_not_licensed`, `model_not_approved`, `risk_not_approved`,
`stale_observation`, `point_in_time_violation`, `kill_switch_active`,
`notional_limit`) are preserved, with specific `*_evidence_*` reasons added.

## 2. TCA label — calibrated only with evidence (BREAKING label)

`tca_service.tca_calibrated` (kept as a compatibility alias of the new
`tca_estimate`; route `/prod-services/execution/tca/calibrated` kept, plus
`/execution/tca/estimate`) previously returned `"calibrated": true` for a
textbook square-root heuristic. Now:

- No/invalid evidence → `"calibrated": false`,
  `calibration_status: "uncalibrated_research_heuristic"`, explicit
  `calibration_label` and `calibration_reasons`.
- `calibrated: true` only with consistent `calibration_evidence`:
  `dataset_sha256` (64 hex), `sample_count` ≥ 100, `fitted_k` equal to the
  `k` actually used, non-empty `method` and `scope`, aware `calibrated_at`
  within the last 180 days and not in the future.
- Even then `calibration_independently_verified: false`: evidence is
  caller-supplied and checked for consistency, not verified against a
  calibration registry (none exists yet). Dropping that qualifier requires
  such a registry — external work, not claimed here.

## 3. Experiment IDs — full hash v2 (BREAKING value, compatible lookup)

`research_lab.registry.ExperimentRegistry` and
`prod_services.experiment_service.ProductionExperimentRegistry` truncated the
config SHA-256 to 16 hex chars (64 bits; birthday collisions merge distinct
experiments). `experiment_id` is now the full 64-char hash with
`experiment_id_version: 2` and `legacy_experiment_id` (the old prefix).

- Persisted stores keyed by truncated IDs migrate on re-record of the same
  config (re-keyed to the full hash, immutability preserved).
- A truncated key whose stored config differs is treated as a collision:
  it is left untouched and the new experiment gets its own full-hash key
  instead of merging.
- `get()` accepts the full ID, an exact legacy key, or a legacy prefix only
  when it matches exactly one full ID (`ambiguous_legacy_experiment_id`
  otherwise). Callers persisting IDs should store the v2 value.

## 4. Rust mirror of attestation verification (risk-kernel)

`crates/risk-kernel/src/attestation.rs` verifies the same attestations
in Rust for native consumers: identical canonical signed form, role
lifetime bounds (600s observation / 86400s others), 5s issued-in-future
skew, expiry against a caller-supplied server clock (epoch
microseconds), server-recomputed observation/intent artifact hashes,
constant-time signature/artifact comparison, the >=16-char secret rule
(`trust_not_configured`, signature unchecked), and single-use
observation claims with the same 10,000-entry fail-closed cap. Reason
codes are byte-identical to the Python gate's. SHA-256/HMAC are
implemented in-crate to keep the kernel zero-dependency; correctness is
pinned by FIPS 180-4 / RFC 4231 known answers and by
`tests/integration_gate_attestation_vectors.csv`, a golden-vector file
consumed by both the Rust test and
`services/quant-api/tests/test_attestation_vectors.py` (valid, tamper,
wrong-key, expiry, lifetime, role/subject/actor/artifact mismatch,
malformed, artifact-recompute and claim/replay cases). Divergences:
Rust takes epoch microseconds directly (timezone-awareness is a Python
parse-layer check), malformed fields report `*_evidence_malformed`
where Python returns HTTP 422, and the secret-length rule counts bytes
rather than characters (stricter for non-ASCII). Paper-only:
verification never authorizes live trading.
