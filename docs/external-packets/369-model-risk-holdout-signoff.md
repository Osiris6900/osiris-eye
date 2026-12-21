# Model-risk holdout custody + signoff — #369

> **BLANK / UNSIGNED.** No model is approved by this file.
> Existing material first: `docs/MODEL_RISK_REVIEW_PACK.md` (pack builder +
> checker, and the four BLOCKED rows), `docs/MODEL_RISK_GOVERNANCE.md`
> (pending limit proposal), `docs/MODEL_OOS_HARNESS.md`. The synthetic pack
> is a fixture; this packet adds the blinded-holdout custody protocol and
> the signer form those docs require but do not provide.

## 1. Roles (must be three different people; record before any evaluation)

- Model author: ____________________
- Holdout custodian (withholds labels; not the author): ____________________
- Independent model-risk reviewer (not author or custodian): ____________________
- Risk owner for limits (not the author): ____________________

## 2. Freeze record (before holdout is touched)

- Commit SHA (40 hex): ____________________
- Dataset identity + source rights reference (see vendor packet): __________
- Point-in-time provenance statement: ____________________
- Snapshot SHA-256: __________  Model artifact SHA-256: __________
  Lineage SHA-256: __________  Feature definitions version: __________
- Train/validation/holdout split rule + date boundaries: __________
- Holdout label location + access control (custodian only): __________
- Pre-registered evaluation: metrics __________, baselines __________,
  cost/turnover/impact/borrow assumptions __________, pass/fail criteria
  fixed **before** unblinding: __________
- Number of permitted holdout evaluations: ______ (each extra look must be
  logged below with reason; silent re-runs invalidate the holdout)

## 3. Custody log

| Date (UTC) | Event (seal / access / unblind / re-seal) | By whom | Holdout hash before/after |
| --- | --- | --- | --- |
| | | | |

Leakage checks performed (feature timestamps ≤ decision time, no future
corporate actions, survivorship handling, label overlap): __________

## 4. Pack build (fixture mechanics — real pack must bind the frozen hashes above)

```bash
python3 scripts/build_model_risk_review_pack.py \
  --output-dir /tmp/osiris-model-risk-review \
  --commit-sha "$(git rev-parse HEAD)"
python3 scripts/check_model_risk_review_pack.py \
  /tmp/osiris-model-risk-review/review-pack.json
```

Checker exit 0 = shape/hash binding only; it always reports
`independent_review_verified: false` and rejects acceptance bits. The
builder's synthetic snapshot and 0/10/25 bps costs are assumptions, not
venue calibration.

## 5. Reviewer decision (blank until signed)

- Report SHA-256 examined: __________  Governance SHA-256 examined: __________
- Walk-forward/OOS results vs pre-registered criteria: __________
- Cost sensitivity conclusion: __________  Residual risks: __________
- Decision: ☐ approved for paper-only use ☐ conditional (conditions: ______)
  ☐ rejected
- This decision does **not** authorize live trading: ☐ acknowledged
- Reviewer signature / organization / date: ____________________

## 6. Risk-owner limit decision (blank until signed)

- Numeric limits decided (order/position/gross, concentration, drawdown
  stop, daily loss budget): ____________________
- Escalation path + who may approve exceptions: ____________________
- Note: `enforced_by_paper_gateway` stays false until a separate change
  adopts these numbers after this decision (`docs/MODEL_RISK_GOVERNANCE.md`).
- Risk owner signature / date: ____________________

T11/T12/T13 stay Partial until §§1–6 are genuinely complete with a real,
rights-cleared dataset and independently reviewed evidence.
