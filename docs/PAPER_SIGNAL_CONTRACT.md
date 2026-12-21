# Paper-signal HMAC contract — `osiris.paper-signal.v2`

Cross-service contract between quant-api (verifier), the Rust p2p-node
(signer/verifier library) and the web app (canonical form + verifier).
Paper-only: a valid signature attests an observation for the paper risk
gate. It never authorizes live trading; every quant-api response carries
`"mode": "paper_only"` and `"live_trading_authorized": false`.

## Endpoint

`POST /integration/paper-signal` on quant-api. Trust configuration:

- `OSIRIS_OBSERVATION_HMAC_KEY` — shared HMAC secret, **at least 16
  characters** (counted in Unicode code points on every side). Shorter
  or missing means `trust_not_configured`, fail-closed. The staging
  config checker enforces the same bound.
- `OSIRIS_TRUSTED_PEERS` — comma-separated allowlist of `peer_id`s.
  Empty/missing means `trust_not_configured`.
- `OSIRIS_PAPER_KILL_SWITCH` — the same server-side paper kill switch
  the integration gate checks. **Engaged by default**: unless the
  operator explicitly sets it to `disengaged`/`off`/`false`/`0`, even a
  validly signed signal is rejected `kill_switch_active` (before the
  single-use claim, so the signature is not burned). No caller field
  can disengage it; unknown fields are HTTP 422.

Never ship the secret to a browser. The web signer's existence is for
local tooling, tests and contract parity only.

## Request fields

| Field | Type | Bounds |
|---|---|---|
| `schema` | string | required, exactly `osiris.paper-signal.v2` |
| `peer_id` | string | 1–128 chars, `[A-Za-z0-9._:-]` |
| `instrument` | string | 1–64 chars, `[A-Za-z0-9._:-]` |
| `observed_at` | integer | epoch seconds, 0 … 4102444800 (2100-01-01Z) |
| `price` | number | finite, `0 < price ≤ 1e15` |
| `signal` | number | finite, `-1 ≤ signal ≤ 1` |
| `quantity` | number | finite, `0 < quantity ≤ 1e15` |
| `current_position_notional` | number | finite, `0 ≤ x ≤ 1e15`, default 0 |
| `daily_pnl` | number | finite, `|x| ≤ 1e15`, default 0 |
| `signature` | string | 64 lowercase hex chars |

Unknown fields are rejected (HTTP 422), never silently ignored: an
unsigned field one implementation ignores and another acts on is schema
drift. Booleans and numeric strings are not valid numbers. The
magnitude caps keep the fixed 8-decimal canonical form byte-identical
in Python, Rust and JavaScript (JS `Number.toFixed` switches to
exponential notation at 1e21) and sit far above the risk limits, so no
approvable paper signal is excluded. `|` is the canonical separator,
so it can never appear inside `peer_id`/`instrument`.

## Canonical message and signature

```
osiris.paper-signal.v2|{peer_id}|{instrument}|{observed_at}|{price:.8f}|{signal:.8f}|{quantity:.8f}|{current_position_notional:.8f}|{daily_pnl:.8f}
```

- Fixed 8-decimal formatting, UTF-8, no trailing newline. Rounding is
  half-to-even on the exact binary value (Python `format` and Rust
  `format!` agree; e.g. `1/512 = 0.001953125` → `0.00195312`, pinned by
  the `rounding_tie_half_even` vector). JavaScript `toFixed` rounds
  ties up instead, so the web implementation must not use it raw.
- `-0.0` canonicalizes to `0.00000000` (Python/Rust would otherwise
  emit `-0.00000000`; JavaScript emits `0.00000000`). A tiny negative
  that merely rounds to zero keeps its sign (`-0.00000000`) on every
  side; only exact `-0.0` is normalized.
- `signature = lowercase_hex(HMAC-SHA256(secret_utf8, canonical_utf8))`,
  compared in constant time.
- Every risk-relevant field is signed, including `quantity`,
  `current_position_notional` and `daily_pnl`.

Golden vectors: `tests/contracts/paper_signal_v2.json` (test-only
secret). Python, Rust and TypeScript tests all consume this one file
and must reproduce `canonical_message` and `signature` byte-for-byte.
The same file carries `negative_vectors` (payloads that must not parse
or must not verify: unknown/`schema_` fields, booleans, numeric
strings, nulls, separator/unicode/overlong ids, out-of-range numbers,
uppercase/short/newline-terminated signatures, tampered risk fields),
`secret_vectors` (length counted in code points, astral characters
included) and `freshness_vectors` (inclusive 30s/5s boundaries),
consumed by the Python and Rust tests with identical expectations.
NaN/Infinity cannot be written in strict JSON and are covered by
per-language tests. Changing the format requires a new schema version
and new vectors.

## Versioning: the old format is rejected

The pre-v2 format had no `schema` field and no schema prefix in the
canonical message. It is **rejected fail-closed with no legacy
fallback**: a missing/wrong `schema` is HTTP 422, and a signature over
the old canonical message fails verification
(`invalid_observation_signature`) even if the v2 `schema` field is
present. Signers must upgrade atomically with the verifier.

## Freshness, single-use, responses

- `observed_at` must be within 30 s in the past and 5 s in the future
  (`stale_or_future_observation`).
- Each signature is single-use inside its freshness window; a second
  submission returns `observation_replayed`. The replay cache is
  **per-process**: a multi-worker deployment must pin this endpoint to
  one worker or move the cache to shared storage, otherwise the same
  signed observation could be accepted once per worker. Entries expire
  at `observed_at + 35s`, the cache holds at most 10000 live
  signatures and fails closed when full, and a signature is claimed
  before the risk checks, so a risk-rejected signal stays consumed
  (the kill switch is checked before the claim, so a
  `kill_switch_active` rejection does not burn the signature).
  The Rust `ReplayGuard::verify_and_claim` mirrors the endpoint's
  check order (signature → freshness → claim) and reason strings;
  bare Rust `verify` is signature-only and must not be used alone to
  accept observations.
- Other rejection reasons: `trust_not_configured`, `kill_switch_active`, `untrusted_peer`,
  `invalid_observation_signature`, `invalid_notional`,
  `research_signal_abstains` (signal ≤ 0), plus the risk-gate reasons
  (`max_order_notional_exceeded`, `max_position_notional_exceeded`,
  `daily_loss_limit_reached`, …). Approval is
  `approved_for_simulation_only`. Rejections return HTTP 200 with
  `approved: false`; malformed requests return HTTP 422.

## Implementations

| Side | Entry points |
|---|---|
| Python (quant-api verifier + signer) | `osiris_api.paper_integration`: `PaperSignalRequest`, `observation_message`, `sign_paper_signal`, `verify_paper_signal` |
| Rust (p2p-node library) | `osiris_p2p_node::paper_signal::PaperSignal::{validate, canonical_message, sign, verify, is_fresh, verify_at}`, `ReplayGuard::verify_and_claim` |
| TypeScript (web) | `apps/web/src/paperSignal.ts`: `canonicalPaperSignalMessage`, `signPaperSignal`, `verifyPaperSignal` |

## Known gaps and divergences

- **Kill switch / allowlist**: the quant-api endpoint checks the
  trusted-peer allowlist, but neither it nor the Rust verifier consults
  the P2P ingestion kill switch (`OSIRIS_P2P_INGEST_ENABLED`) or the
  paper-execution kill switch. A valid, fresh, first-use signal from a
  trusted peer can therefore be `approved_for_simulation_only` while
  ingestion is switched off. Paper-only, so no live order can result,
  but operators must not treat the kill switch as covering this
  endpoint until that gating lands.
- **Duplicate JSON keys**: Rust serde rejects them; Python's JSON layer
  keeps the last value. The signature still binds whichever fields
  survive parsing, so this cannot widen what a captured signature
  authorizes, but strict parsers and quant-api disagree on acceptance.
- **TypeScript**: `toFixed` tie rounding (above) and `null` for the
  optional `current_position_notional`/`daily_pnl` being treated as
  the default `0` (Python/Rust reject null) are web-side divergences;
  the shared vectors pin the Python/Rust behaviour.

## Related contract: `osiris.observation.v1` bounds

The P2P observation envelope is validated twice: at the Rust transport
layer (`services/p2p-node/src/observation.rs`) and again at Python
ingestion (`osiris_api.p2p_ingestion.validate_observation_contract`).
Ingestion is deliberately stricter (payload ≤ 16 KiB vs 1 MiB at
transport) — that direction is fail-closed layering. Two bounds differ
the other way and producers must respect the tighter one to cross the
mesh: `provider` ≤ 64 bytes (Rust) vs ≤ 200 chars (Python), and
`instrument` ≤ 64 bytes (Rust) vs ≤ 64 chars after stripping (Python).
`payload_sha256` is canonical **lowercase** hex on both sides;
uppercase digests are rejected, because record keys embed the declared
digest and one payload must not mint two identities.
