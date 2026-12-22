# Advanced risk and signal advisory foundations

Tracks issues #388 (portfolio stress testing) and #391 (signal conflict resolver).

`scripts/advanced_risk_signal_advisors.py` provides a bounded deterministic scenario P&L calculation using externally supplied position notionals and basis-point shocks, plus the original direction blocker `resolve_signals`. Paper decisions for #391 go through `resolve_paper_signal_conflicts`, which calls `osiris_api.signal_conflict_resolver`.

That resolver is deterministic and fail-closed. It requires provenance, confidence, weight, horizon and expiry for each strategy and model. Opposing directions, ties, stale or future timestamps, invalid or non-finite weights and confidences, duplicate or ambiguous strategy ids, and insufficient consensus are refused with structured reasons. Weights and thresholds use `Decimal`. Every record sets `live_execution_authorized` to false. A heavier side does not outvote a conflicting signal.

These remain offline advisories. They do not place orders, connect to a broker, or authorize live trading. `LIVE_EXECUTION_ENABLED` stays false. Inputs are caller-supplied and not independently verified. This change is scaffolding. Issue #391 stays open until independent verification.

Tests:

- `python -m unittest discover -s scripts -p 'test_advanced_risk_signal_advisors.py'`
- from `services/quant-api`: `python -m pytest -q tests/test_signal_conflict_resolver.py`

## #391 policy v2 (`paper-signal-conflict-fail-closed-v2`)

Priorities and risk overrides can only restrict a decision, never create
one. If every signal carries an integer `priority` (0–1,000,000), the
highest-priority signals must agree with the elected direction or the book
is refused (`priority_conflict`); a partial priority book is refused
(`inconsistent_priority`), and priority never outvotes an opposing book. An
optional top-level `risk_override` (`veto` or `force_hold`, with id, reason,
and an issued/expires window covering `as_of_ms`) always refuses the elected
direction; a malformed, expired, or not-yet-active override also refuses —
a supplied risk control is never silently ignored, and no override can elect
buy or sell. Every record carries `record_sha256` binding its contents
(`verify_decision_record`). `SignalConflictLedger` adds in-process
idempotency (one `decision_id` binds one input hash; identical replays
return the stored record, conflicting reuse is refused and chained) and a
hash-chained audit trail (`verify_audit_chain`); it is bounded and fails
closed at capacity rather than evicting history. The research-lab and
prod-service confidence votes now require an explicit confidence (missing
confidence never defaults to maximum), reject boolean/string numbers and
unknown fields, and bound the book at 100 signals.

This is still scaffolding, not closure: durable ledger storage, wiring of
the ledger into a deployed path, and independent risk review of the
conflict/priority/override policy remain external. Issue #391 stays open.
