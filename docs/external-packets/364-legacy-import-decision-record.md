# Legacy paper-history import — decision record (#364)

> **DECIDED: Option C (full history replay)** — owner Hayat, 2026-12-22.
> No import has been performed yet: no real legacy DB is present in the
> repository, and the gated import code (PR #634) must merge first.
> Default until §3 evidence is retained and reviewed: **no import runs**.
> Background: `docs/workstreams/CANONICAL_PAPER_ACCOUNT.md` — the canonical
> execution ledger is authoritative when `OSIRIS_PAPER_EXECUTION_DB` is set;
> the legacy synthetic database is retained separately and labelled
> `legacy_synthetic`; "importing a separate legacy history remains an
> explicit migration decision requiring its own reconciliation evidence."
> This record is that decision form. Default until signed: **no import** —
> balances are never added together and history is never silently replayed.

## 1. Inventory of the legacy data (fill from inspection, not memory)

- Legacy DB path/alias: __________  SHA-256 of file bytes: __________
- Schema/version: __________  Date range of orders/fills: __________
- Counts: orders ______ fills ______ positions ______ cash balance ______
- Provenance: how was this history generated (synthetic / paper / unknown)?
  __________  Any real-money or broker data mixed in? ☐ no ☐ yes → stop,
  escalate; do not import.
- Canonical ledger at decision time: path/alias __________, SHA-256 __________

## 2. Options considered

| Option | Consequence | Chosen? |
| --- | --- | --- |
| A. Archive only (retain file + hash, never import) | History preserved for audit; canonical account unaffected | ☐ |
| B. Import as opening balances only (cash/positions, no fill history) | Simpler reconciliation; P&L history discontinuous — must be labelled | ☐ |
| C. Full history import (orders/fills replayed into canonical ledger) | Continuous history; highest risk of double-counting/idempotency collisions | ☑ |
| D. Discard (delete after retention period: __________) | Irreversible; requires explicit owner acknowledgement below | ☐ |

## 3. If B or C: migration evidence required before the import runs

- [ ] Dry-run on a **copy** of the canonical DB; before/after snapshots hashed
- [ ] Idempotency: re-running the import produces zero additional rows
- [ ] Reconciliation: imported cash/positions/P&L tie to legacy totals;
      canonical totals change by exactly the imported amounts, nothing else
- [ ] Timestamp policy for fills lacking execution timestamps (canonical
      ledger keeps unknown timestamps null — do not invent them): __________
- [ ] Rollback plan (restore pre-import canonical snapshot): __________
- [ ] Imported rows permanently labelled with source (`legacy_import`, date,
      source hash) so they are never mistaken for live paper execution
- [ ] Independent reviewer of dry-run diff: name/date __________

## 4. Decision

- Decision: ☐ A archive ☐ B opening balances ☑ C full import ☐ D discard
- Rationale: owner chose full history replay for a continuous paper record.
- Owner signature/date: Hayat, 2026-12-22 (recorded from owner instruction)
- Reviewer signature/date (required for B/C/D): ____________________ (pending)
- `live_trading_authorized` remains `false`; this decision concerns paper
  history only. ☑ acknowledged

### Execution prerequisites (all must hold before apply)

1. Gated import code merged (PR #634 / merge-train replacement) and CI green.
2. Real legacy DB supplied by owner; §1 inventory filled from inspection
   (path, SHA-256, counts, provenance; any real-money data → stop).
3. Canonical ledger uninitialized (full-history apply refuses otherwise),
   pre-import snapshot taken for rollback.
4. §3 dry-run evidence retained and independently reviewed.

Dry-run (read-only, writes nothing):

```sh
python scripts/legacy_paper_import.py --legacy-db <LEGACY_DB_PATH> \
  --option full_history
```

Apply (only after prerequisites 1-4):

```sh
OSIRIS_LEGACY_IMPORT_DECISION=364-option-c-2026-12-22 \
python scripts/legacy_paper_import.py --legacy-db <LEGACY_DB_PATH> \
  --option full_history --apply \
  --decision-id 364-option-c-2026-12-22 \
  --expected-sha256 <SHA256_FROM_SECTION_1> \
  --confirm IMPORT_LEGACY_PAPER_HISTORY
```

Imported orders are permanently labelled `reason=legacy_import` with
`limits_evaluated=false` (asserted in
`services/quant-api/tests/test_legacy_import_364.py`).

#364's independent-acceptance remainder stays open until this decision is
signed and, for B/C, the §3 evidence is retained and reviewed.

## 5. Mechanism (implemented; decision above is still blank)

Both import options are implemented behind the no-import default in
`osiris_api.legacy_paper_import` with operator CLI
`scripts/legacy_paper_import.py` (dry-run plan by default; see
`docs/workstreams/CANONICAL_PAPER_ACCOUNT.md`). Signing B or C above is one
flip: record the §1 inventory hash, set `OSIRIS_LEGACY_IMPORT_DECISION` to the
decision id, and run the CLI with `--apply`, that id, `--expected-sha256` and
the confirmation literal. The §3 evidence items are enforced by the tool
(dry-run, idempotency, exact reconciliation, permanent `legacy_import`
labelling, single-transaction rollback) except the independent reviewer,
who must still review the dry-run plan before `--apply`. Signing A or D
requires no code change: the legacy ledger is already frozen archive once the
canonical ledger is configured.
