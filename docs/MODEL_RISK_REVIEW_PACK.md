# Model-risk review pack (issue #369)

Process-level fixture and checker. A pack that passes the checker is **not**
model-risk approval, and it does not accept T11, T12, or T13.

## Build

```bash
python scripts/build_model_risk_review_pack.py \
  --output-dir /tmp/osiris-model-risk-review \
  --commit-sha "$(git rev-parse HEAD)"
python scripts/check_model_risk_review_pack.py \
  /tmp/osiris-model-risk-review/review-pack.json
```

The builder writes one synthetic fixture: a 17-point single-feature snapshot,
a frozen ridge artifact, a leakage-adjusted walk-forward with assumed costs
of 0/10/25 bps, and a pending limit proposal. `vendor_rights_claimed` is
false. `decision` is `pending`. `worktree_clean` records `git status
--porcelain` at build time and does not make a dirty or clean tree into
evidence.

Exit 0 from the checker means the file has the required shape and its hashes
bind. The printed result still has `independent_review_verified: false`,
`gates_accepted: false`, and `live_trading_authorized: false`. Setting
`t11_accepted`, shortening the blocker list, or changing `decision` makes the
checker exit 1.

## What the human reviewer receives

The pack names:

- `commit_sha`
- `snapshot_sha256`, `artifact_sha256`, `lineage_sha256`
- `report_sha256`
- `governance_sha256`
- four `BLOCKED` rows (T11, T12, T13, and the model-risk decision)

## BLOCKED (external / human)

Unblock only with all of the following. None of them can be produced by this
script.

1. **T11.** A named reviewer independent of the model author, the exact
   commit, and a genuine dataset whose source rights and point-in-time
   provenance that reviewer accepts. The fixture snapshot does not substitute.
2. **T12.** That reviewer examines `report_sha256`. Reserved labels must have
   been withheld by someone other than the model author. A written leakage
   review is required. Cost, turnover, impact, and borrow must be calibrated
   to the venue. The 0/10/25 bps schedule is an assumption.
3. **T13.** A named risk owner who is not the model author decides the numeric
   limits, concentration, drawdown stop, and escalation path against
   `governance_sha256`. Enforcing those limits in the paper gateway is a
   separate change after that decision.
4. **Model-risk decision.** A signed decision naming the commit and the three
   digests. It must not authorize live trading. The checker does not verify a
   signature or independence.

Until those exist, gates T11, T12, and T13 stay **Partial** and the release
inventory stays **3 evidenced / 14 partial / 3 remaining**. This file does not
change `docs/release-gate-status.json`.
