# Owner decisions — 2026-12-23

Recorded 2026-12-23 (Asia/Kolkata) for Osiris6900/osiris-eye.
Owner: Hayat (GitHub Osiris6900).

Owner's words, verbatim:

> "License ka bola keyless ghost code dalo all network me / Reviewer. Iski
> koi jarurat nahi hai mujhe / Mari Hnn hai" (meri haan hai — my yes).

## Decision 1 — Licence: keyless ghost data everywhere, own-node only

- For the owner's own use, the network runs on keyless ghost/public data
  sources across the whole network; no vendor licence will be purchased
  for this use.
- Honest labelling stays everywhere, unchanged:
  `licensed=false`, `vendor_rights_verified=false`,
  `redistribution_authorized=false`, `relay_to_peers_authorized=false`.
- Own-node only: each node fetches its own keyless data. Keyless data is
  **not** relayed or redistributed to peers, and this decision does not
  create, imply, or substitute for a vendor licence.
- Licence-gated acceptance items therefore remain unsatisfied wherever an
  issue requires a real vendor licence; those issues stay open (see
  "Honest limits" below).

## Decision 2 — Reviewer: not needed for the owner's use

- The owner does not need an independent reviewer for his own use of the
  system, and none will be commissioned for that purpose.
- This is **not** a reviewer sign-off and must never be recorded as one:
  no fake sign-off, no self-review dressed as independent review.
- Reviewer-gated acceptance items remain unsatisfied; those issues stay
  open honestly until/unless genuine independent review evidence exists.

## Decision 3 — Owner haan (yes): paper limits and deployment

- The owner gives his haan (yes) for paper limits and paper deployment of
  the system for his own use.
- PAPER-ONLY, always: `live_trading_authorized=false`. This haan does
  not authorize live trading, live orders, or real-money execution in
  any form.
- Scope is the owner's own paper use; it is not a production/live
  deployment acceptance and does not satisfy acceptance items that
  require real deployment evidence beyond paper use.

## Honest limits — what these decisions do not change

- Delivery gates unchanged: **3 Implemented / 14 Partial / 3 Remaining**
  (T06/T09/T20).
- Issue close-readiness unchanged: **0/33 close-ready**. No issue is
  closed by this record; external acceptance items (independent host,
  independent reviewer, vendor licence, owner signoff beyond paper use,
  real deployment) remain exactly as they were.
- Keyless ghost data remains unlicensed (`licensed=false`) with peer
  relay/redistribution unauthorized, however widely it is wired in.
- If the owner's use later needs peer relay, redistribution, independent
  review, or anything beyond paper trading, that needs its own new
  decision — and, where applicable, a real licence, a real reviewer,
  and separate explicit authorization. Nothing here pre-authorizes it.
