# Advanced risk and signal advisory foundations

Tracks issues #388 (portfolio stress testing) and #391 (signal conflict resolver).

`scripts/advanced_risk_signal_advisors.py` provides a bounded deterministic scenario P&L calculation using externally supplied position notionals and basis-point shocks, plus the original direction blocker `resolve_signals`. Paper decisions for #391 go through `resolve_paper_signal_conflicts`, which calls `osiris_api.signal_conflict_resolver`.

That resolver is deterministic and fail-closed. It requires provenance, confidence, weight, horizon and expiry for each strategy and model. Opposing directions, ties, stale or future timestamps, invalid or non-finite weights and confidences, duplicate or ambiguous strategy ids, and insufficient consensus are refused with structured reasons. Weights and thresholds use `Decimal`. Every record sets `live_execution_authorized` to false. A heavier side does not outvote a conflicting signal.

These remain offline advisories. They do not place orders, connect to a broker, or authorize live trading. `LIVE_EXECUTION_ENABLED` stays false. Inputs are caller-supplied and not independently verified. This change is scaffolding. Issue #391 stays open until independent verification.

Tests:

- `python -m unittest discover -s scripts -p 'test_advanced_risk_signal_advisors.py'`
- from `services/quant-api`: `python -m pytest -q tests/test_signal_conflict_resolver.py`
