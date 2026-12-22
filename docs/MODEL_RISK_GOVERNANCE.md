# Risk-budget governance records (issue #369, gate T13)

Process-level proposal. It does not accept T13.

`osiris_api.model_risk_governance.propose_risk_governance` stores one pending
limit proposal for a frozen lineage and one leakage-adjusted walk-forward
report. The report digest is checked. The proposal records:

- order, position, and gross notionals, with order ≤ position ≤ gross
- a strategy risk budget that cannot exceed gross exposure
- a single-name concentration cap and a drawdown stop, each in `(0, 1]`
- a daily loss budget that must be positive
- exception policy `no_exceptions_without_independent_approval` only

`approver` stays null. `approval_status` stays `pending_independent_review`.
`self_approval_permitted`, `independent_risk_approval`, `t13_accepted`, and
`live_trading_authorized` stay false. Rewriting those bits fails closed.

An identical proposal replays. A different limit set for the same model id
conflicts.

Paper-research promotion additionally requires the reviewer's signing
key to be registered by a registrar distinct from the reviewer, the
model author, and this proposal's proposer (see
`docs/MODEL_OOS_HARNESS.md`). That is a process-level separation-of-duties
mechanic with a test/operator key; it is not independent risk approval,
and `external_reviewer_identity_verified` stays false pending a real
external reviewer.

## Paper gateway

`enforced_by_paper_gateway` is false. `risk.py` and the paper order path do
not read this record. A proposal cannot loosen or replace the existing
pretrade checks, and it cannot authorize an order. Adopting the numbers as
enforced limits waits on the independent risk decision below.

## BLOCKED (external / human)

Independent T13 acceptance still needs:

1. A named risk owner who is not the model author, and a written scope.
2. The exact commit, `lineage_sha256`, `report_sha256`, and
   `governance_sha256` that owner examined.
3. A decision on the numeric limits, concentration, drawdown stop, and the
   no-exception policy, including who may escalate.
4. A separate change, after that decision, if those limits are to be enforced
   by the paper gateway. This record does not do that.
5. Confirmation that the decision does not authorize live trading.

Until that decision exists, gate T13 stays **Partial**. This file does not
change `docs/release-gate-status.json`.
