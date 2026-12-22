# Durable research-lab storage (Team AI)

Issues: #400 #399 #397 #396 #395 #394 #393 #392 #391 #389 #388
(#386 already had a durable SQLite calendar store; the prod-services
#400 registry already persisted to JSON).

## Audit finding

The production research-lab HTTP surface kept the #400 experiment
registry, #397 replay guard, #391 signal-conflict ledger and the
strategy registry in process memory: a restart lost experiment
records, re-admitted replayed message ids, and reset the
hash-chained audit ledgers to genesis. Stateless computations
(#388 stress, #389 TCA, #392 lineage, #393 drift, #394 shadow,
#395 attribution, #396 liquidity, #399 command snapshot) left no
durable run record.

## What changed

`services/quant-api/src/osiris_api/research_lab/durable_store.py`
adds one append-only, hash-chained SQLite event log
(WAL, `synchronous=FULL`, `BEGIN IMMEDIATE` appends, whole-chain
verification on load, unique-key idempotence with conflict refusal,
tamper fails closed) plus durable wrappers for the experiment
registry, replay guard, signal ledger and strategy registry. The
router records stateless runs idempotently (keyed by input+result
hash) in per-issue namespaces.

## Production configuration

```bash
export OSIRIS_RESEARCH_LAB_DB_PATH=/persistent/data/osiris_research_lab.sqlite3
```

Deployments must mount persistent storage at that path and back it
up; the file is the audit history. A production-like `OSIRIS_ENV`
without the path fails closed with
`503 durable_storage_not_configured` on stateful routes instead of
silently using process memory. Development without the path keeps
the historical in-memory behaviour. Operators can check
`GET /research-lab/gated/durable-storage/status` (RBAC-gated) for
the honest configured/valid/head-hash state.

## Honest limits

The hash chain is tamper evidence, not a signature: anyone who can
rewrite the whole file can re-chain it. This does not substitute
for an independent reviewer, a vendor data licence, a second host,
or owner sign-off, and no issue is closed by this change.
Paper-only throughout: `live_trading_authorized=false` everywhere.
