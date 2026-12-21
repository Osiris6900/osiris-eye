# Vendor entitlement request checklist — #386 / #392 / #396 / #377 (+ T09)

> **BLANK / NO ENTITLEMENT CLAIMED.** No vendor contract exists by virtue of
> this file. Existing material first: `docs/release/T09_VENDOR_RIGHTS_CHECKLIST.md`
> (evidence required before real vendor admission),
> `docs/evidence/feed-licence-signoff.schema.json`,
> `scripts/check_vendor_entitlement_evidence.py` (metadata shape/dates only;
> never authenticates a vendor or admits a feed). API accessibility is not
> a licence; redistribution rights are never inferred. This packet maps
> each blocked issue to the specific data rights that must be requested.
> One copy per vendor; contracts stay in private operator storage — commit
> references and SHA-256 hashes only, never credentials or contract text.

## 1. Per-issue data-rights needs (tick what this vendor would supply)

| Issue | Data needed | Rights questions that must be answered in writing |
| --- | --- | --- |
| #386 global market calendar | Exchange sessions, holidays, DST, halt windows per venue | ☐ venues covered list ☐ update frequency / correction policy ☐ derived-data publication allowed? ☐ attribution required? |
| #392 feature store / lineage | Historical + point-in-time datasets feeding features; corporate actions | ☐ point-in-time / as-of semantics guaranteed? ☐ survivorship-bias handling ☐ retention after contract end ☐ training-use rights ☐ derived feature redistribution |
| #396 liquidity intelligence | Spread, order-book depth, impact inputs with timestamps | ☐ depth levels entitled ☐ delayed vs real-time ☐ display vs non-display use ☐ stale-data/heartbeat terms ☐ redistribution of derived liquidity metrics |
| #377 data quality engine | Multi-source observations for stale/duplicate/outlier/conflict checks | ☐ multiple vendors may be compared/retained side-by-side? ☐ benchmark/derived quality scores publishable? ☐ per-source provenance fields supplied |
| T09 general feed admission | Any real market/macro/news feed | ☐ internal research vs paper vs live use (live stays unauthorized regardless) ☐ geographic/user limits ☐ revocation/expiry behaviour |

## 2. Request record (one per vendor)

- Vendor: __________  Product/feed: __________  Issues served: __________
- Legal contracting entity: __________  Contract reference (private): __________
- Term: start __________ expiry __________  Renewal/revocation terms: __________
- Markets/instruments entitled: __________  Exclusions: __________
- Permitted uses confirmed in writing: ☐ internal analysis ☐ paper trading
  ☐ derived-data publication ☐ third-party redistribution (each separate;
  unticked = not permitted)
- Delivery: ☐ API ☐ stream ☐ files; credentials custody (secret manager ref): ______
- Cost + who approved spend: __________ (no purchase is authorized by this form)
- Vendor written confirmation obtained: ☐ date ______ reference ______
- Agreement SHA-256 (bytes in private storage): __________
- Legal/compliance reviewer name/date: __________

## 3. Admission checks before any code flag is flipped

- [ ] Entitlement record written and checked:
      `python3 scripts/check_vendor_entitlement_evidence.py path/to/record.json --as-of <YYYY-MM-DD>`
      (shape/dates only — passing does not establish rights)
- [ ] Expiry/revocation behaviour tested: feed fails closed when entitlement
      lapses or is revoked; stale-data gate rejects out-of-entitlement symbols
- [ ] Provenance fields (source, entitlement ref, timestamps) flow into
      lineage records for #392/#377 consumers
- [ ] Signoff captured per `docs/evidence/feed-licence-signoff.schema.json`
      (commit SHA, signer, date, per-vendor redistribution decision,
      `live_trading_authorized: false`)
- [ ] Keyless/public sources currently in use re-checked against their terms
      (public availability ≠ redistribution right)

T09 stays Remaining, and #386/#392/#396/#377 keep their entitlement blocker,
until each needed vendor row above is contracted, confirmed in writing, and
independently reviewed.
