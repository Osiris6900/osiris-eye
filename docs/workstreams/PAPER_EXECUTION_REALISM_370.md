# Paper execution realism — #370 re-audit (main 33f07a2)

PAPER-ONLY. `live_trading_authorized=false` everywhere. Nothing here is venue
calibration, a broker fee schedule, or independent acceptance evidence.

## Acceptance criteria status

| Criterion | Status | Evidence |
| --- | --- | --- |
| Spread/depth/market impact across assets | Partial | Displayed-depth fills (`paper_depth_execution.py`, Coinbase book, participation-capped, latency/freshness guards, no refill of unchanged volume); depth impact estimate (`control_plane/depth.py`, exact rational, truncation reported); NEW conservative per-asset-class profiles + sqrt-participation impact scenario engine (`paper_execution_realism.py`, crypto/equity, unknown class fails closed). Venue/queue calibration still external. |
| Fees | Partial | Ledger charges explicit order/fill fees exactly, fee allocation capped at order fee (`paper_execution.py`); NEW profile fee floors (bps + minimum, rounded up) and pipeline disclosure flagging below-floor fee/slippage assumptions (`paper_pipeline.py` market.realism). Real broker schedule comparison external. |
| Margin and borrow assumptions | Met (conservative) / external for real schedules | Cash-only fully-funded book: `paper_collateral.py` margin_loan=0, shorts refused, scenario engine rejects sells beyond holdings (`insufficient_position_borrow_unavailable`) and buys needing margin. No margin/borrow model is claimed; a real schedule requires an authorized paper broker. |
| Reconcile broker-paper OMS where authorized | External | Worksheet exists and is blank/not run: `docs/external-packets/370-paper-broker-reconciliation-worksheet.md`. No authorized paper account has been provided. |
| Scenario tests | Met (local) | `test_paper_execution_realism_370.py` (spread/impact monotonicity, participation cap partial/reject, unknown depth, cash-including-fees, borrow, fee>proceeds, invalid inputs, floor disclosure, depth entry caps) plus existing depth/pipeline/collateral/stress suites. |
| Conservative assumptions | Partial | Depth entry caps tightened (participation ≤2500bps, latency ≥50ms; replay unchanged for historical books); profile floors disclosed in pipeline results. Pipeline defaults are now the conservative floor fee + half-spread slippage (unspecified != zero); explicit caller-chosen zero fee/slippage remains an explicit scenario, flagged not hidden. Scenario engine also rejects stale books / below-minimum latency when book age/latency are supplied, and order terms refuse tampered stale-book scenarios. Defaults are uncalibrated. |
| Negative balances and rejection paths | Met (local) | `_apply`/`_submit_new_order` reject insufficient cash/position/fee>proceeds; collateral reports breach; scenario engine never returns negative cash/position. |

## External remainder (exact owner action)

1. Owner authorizes a named paper/sandbox broker account (never live),
   records authorization + credential custody in the #370 worksheet §0.
2. Operator runs worksheet §2 scenarios against that account, retains
   sanitized exports + hashes, records deviations from assumed
   spread/depth/impact/fee/margin behaviour (§1 vs §3).
3. Independent reviewer signs the capture; only then may T14/T15 move.
   Calibration parameters in `paper_execution_realism.py` must be replaced
   by measured values with provenance, not tuned to pass.

Close-ready: **no** — broker-paper reconciliation and venue calibration are
external and not run.
