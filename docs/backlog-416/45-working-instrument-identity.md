# Package 45: working fills retain the approved instrument identity

A working paper order records an `instrument_id` in its original
`order_decided` event. New fills must resolve to that same identity. Looking
up the symbol alone is insufficient: after one listing expires, another
venue can reuse the symbol.

The fill reads the original decision using both the order's client ID and
its `risk_decision_id`. A missing identity refuses with
`instrument_binding_missing`; a different current identity refuses with
`instrument_identity_changed`. The refusal keeps the existing order,
remaining commitments, cash, positions and fills intact. Cancel the remainder
and submit a new order to obtain a new approval; the old approval is not
transferred to a replacement listing.

Current instrument checks still apply to every new fill. A metadata version
change for the same instrument is allowed only when its current status,
session, tick, lot and independent risk checks pass. The identity comparison
does not freeze a catalog hash or certify unchanged contract economics.

Depth simulation checks identity at both the captured-book time and decision
time before admitting a new snapshot or writing a mark. This also covers
`no_executable_liquidity` outcomes. Identity refusals roll back those depth
changes. Already committed fills and depth plans retain their idempotent
replay behavior, and cancellation remains available.

This guards new paper fills. It does not migrate or certify historical fills,
provide vendor security-master assurance, or enable live execution.
