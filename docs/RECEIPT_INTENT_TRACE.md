# Receipt → ledger → paper intent trace

Issue #367 asks for one trace across an authenticated Rust receipt, the Python
ledger, and the paper OMS. `execute_receipted_observation` now writes that
link into the canonical paper database before it archives the pipeline
decision.

| Id | Meaning |
| --- | --- |
| `event_id` | Verified receipt event stored by the Python consumer |
| `ledger_correlation_id` | SHA-256 of `(message_id, recipient_peer_id, envelope_sha256)` |
| `paper_intent_id` | SHA-256 of that correlation plus the strategy, observation, economics, intent status, and durable order state |
| `paper_order_trace_id` | Existing `receipt-paper-…` client order id |

The same receipt and economics return the original row. A different outcome
for that pair fails closed. One verified receipt also yields at most one
submitted paper order across strategies: before an approved intent reaches
the OMS, `claim_receipt_paper_order` atomically claims the `event_id` in the
canonical paper database (`receipt_paper_order_claims`), so the same receipt
under a different strategy fails closed with `receipt_order_already_claimed`
instead of minting a second fill, including against a submitted trace written
before claims existed. A risk-blocked or hold intent submits nothing and does
not consume the receipt; a claim is consumed even if the OMS then rejects the
order. `tests/test_receipt_ledger_paper_e2e_367.py` covers the full
single-host chain — persisted ledger row, duplicate redelivery, one filled
order, exact cash/position/unrealized deltas, reconciliation fields, replay,
second-strategy refusal and the blocked failure trace. That suite is
single-host (local socketpair, kernel peer credentials); two-host delivery
evidence remains pending/external and is not claimed here. A risk block is
stored as `BLOCKED_BY_RISK` /
`not_submitted` and does not create a fill. `live_execution` and
`broker_order_submitted` are fixed false. A second paper-writer token cannot
insert another row while the current lease is unexpired.

Replaying a saved decision does not re-authorize it. The durable intent stays
the first committed outcome. Current risk is still reported beside that
history by the existing receipt path. A decision saved before intent traces
existed is traced on replay from its original workflow status and order
state (never current risk), or fails closed if that material is missing.
Stored traces are fully revalidated on read — amounts must be canonical,
a blocked/held intent cannot carry a submitted order state, and sender and
recipient must differ — so recomputing the unkeyed digests over tampered
fields does not make a forged row readable. The retained-artifact verifier
(`scripts/verify_receipt_paper_artifact.py`) likewise recomputes the ledger
correlation and paper intent ids and binds them to the receipt, the order
economics and the origin fingerprint; the stage binder and cross-module
checker refuse duplicate traces/ids, symlinked stage files and integer
lookalikes for boolean claims.

## Single-runner evidence

```bash
python scripts/run_single_runner_receipt_intent.py --output /tmp/receipt-intent.json
python scripts/verify_receipt_intent_artifact.py --artifact /tmp/receipt-intent.json
```

The harness delivers one verified event twice over a local socketpair, keeps
one acknowledged ledger row, fills one paper intent, blocks a second strategy
with the kill switch, and re-reads both files from a new Python process. The
report schema is `osiris.single-runner-receipt-intent.v1`. Its evidence class
is `single-runner-process`. `rust_e2ee_exercised` is false. `t19_gate_accepted`
stays false.

This does not replace `scripts/run_receipt_paper_acceptance.py`, which runs two
local Rust E2EE nodes. That script now requires the same intent chain on the
recovered buy, the sell, the replay, and the kill-switch block. It still does
not accept T19.

After that Rust run is retained from CI, a person can split each filled trace
into the three stage files the #182 checker reads:

```bash
python scripts/bind_single_runner_receipt_manifest.py \
  --artifact receipt-paper.json \
  --ci-run-url https://github.com/Osiris6900/osiris-eye/actions/runs/<id> \
  --output-dir /tmp/receipt-stages
python scripts/check_cross_module_acceptance.py \
  /tmp/receipt-stages/trace-0/manifest.json \
  --evidence-dir /tmp/receipt-stages/trace-0
```

The binder refuses this socketpair report. It does not download CI and it does
not invent the run URL. A manifest that passes the shape check is still
single-runner evidence from two local Rust processes. `t19_gate_accepted`
stays false. Do not relabel it as independent-host acceptance.

## BLOCKED (external / human)

T19 stays Partial. The release inventory stays 3 evidenced / 14 partial / 3
remaining. Unblock work a person has to do:

1. Run `scripts/run_receipt_paper_acceptance.py` on the exact candidate SHA in
   CI. Download the artifact bytes and record that downloaded SHA-256. The
   single-runner file above is not that artifact.
2. Provide at least two independent hosts, not one CI runner, for the same
   receipt-delivery and ledger-restart proof. Record the host topology, the
   duration, and the downloaded logs.
3. Place the three stage files and one real Actions run URL where
   `scripts/check_cross_module_acceptance.py` can read them. The checker must
   still be allowed to leave `t19_gate_accepted` false.
4. Obtain the independent operational acceptance named in #367 and the T19
   reviewer signoff named in #348. A green local test cannot supply that
   signature.

Live trading stays disabled. `OSIRIS_ENABLE_LIVE_EXECUTION` refuses this path.
