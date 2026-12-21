# Legacy paper-history import — decision record (#364)

> **BLANK / UNDECIDED.** No import has been approved or performed.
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
| C. Full history import (orders/fills replayed into canonical ledger) | Continuous history; highest risk of double-counting/idempotency collisions | ☐ |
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

## 4. Decision (blank until signed)

- Decision: ☐ A archive ☐ B opening balances ☐ C full import ☐ D discard
- Rationale: ____________________
- Owner signature/date: ____________________
- Reviewer signature/date (required for B/C/D): ____________________
- `live_trading_authorized` remains `false`; this decision concerns paper
  history only. ☐ acknowledged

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
