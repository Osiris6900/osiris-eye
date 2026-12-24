"""Paper/Data/Risk fail-closed regressions (#370/#377/#382/#383/#384/#386
#388/#389/#395/#396/#399 slice). Paper-only; keyless, licensed=false.

Finite-but-huge inputs must not publish Infinity/NaN risk numbers, a bare
caller reference must not launder estimates into "calibrated", caller
policy (SLA/ttl) must not disable breach/staleness checks, and caches /
stored payloads must stay bounded.
"""
import sqlite3
from datetime import datetime, timezone

import pytest

from osiris_api.command_centre_ops import evaluate_command_centre_ops
from osiris_api.data_store import MAX_PAYLOAD_BYTES, ResearchStore
from osiris_api.monte_carlo_engine import evaluate_monte_carlo
from osiris_api.portfolio_optimization import (
    estimate_covariance,
    optimize_portfolio,
)
from osiris_api.portfolio_var import evaluate_portfolio_var
from osiris_api.prod_services import liquidity_service
from osiris_api.prod_services.tca_service import tca_estimate

_OPT = {
    "expected_returns": {"A": 0.1, "B": 0.02},
    "covariance": {"A": {"A": 0.04, "B": 0.0}, "B": {"A": 0.0, "B": 0.01}},
}


def test_var_overflow_result_fails_closed():
    with pytest.raises(ValueError, match="not finite"):
        evaluate_portfolio_var({
            "returns_history": {"A": [1e308, -0.5] * 10},
            "weights": {"A": 1}})


def test_var_confidences_and_case_duplicate_assets_bounded():
    history = {"A": [0.01, -0.02] * 10}
    with pytest.raises(ValueError, match="confidences"):
        evaluate_portfolio_var({"returns_history": history,
                                "weights": {"A": 1},
                                "confidences": [0.95] * 21})
    with pytest.raises(ValueError, match="unique ignoring case"):
        evaluate_portfolio_var({
            "returns_history": {"A": [0.01] * 20, "a": [0.02] * 20},
            "weights": {"A": 0.5, "a": 0.5}})


def test_covariance_overflow_and_size_bounds_fail_closed():
    with pytest.raises(ValueError, match="-100%"):
        estimate_covariance({"A": [1e308, -1e308, 0.0]})
    with pytest.raises(ValueError, match="at most 64 assets"):
        estimate_covariance({f"A{i}": [0.01, 0.02, 0.03]
                             for i in range(65)})


def test_optimization_reference_does_not_launder_calibration():
    out = optimize_portfolio({**_OPT, "calibration_evidence_ref": "cal-1"})
    assert out["estimates_calibrated"] is False
    assert out["calibration_evidence_ref"] == "cal-1"
    assert out["calibration_evidence_independently_verified"] is False
    assert out["live_trading_authorized"] is False
    with pytest.raises(ValueError):
        optimize_portfolio({**_OPT, "calibration_evidence_ref": []})


def test_optimization_ignored_inputs_fail_closed():
    with pytest.raises(ValueError, match="not both"):
        optimize_portfolio({**_OPT, "returns_history": {
            "A": [0.01, 0.02, 0.03], "B": [0.01, 0.01, 0.01]}})
    with pytest.raises(ValueError, match="unknown assets"):
        optimize_portfolio({**_OPT, "bounds": {"ZZZ": [0.0, 0.5]}})
    with pytest.raises(ValueError, match="unknown fields"):
        optimize_portfolio({**_OPT, "live": True})
    with pytest.raises(ValueError, match="current_weights"):
        optimize_portfolio({**_OPT, "transaction_cost_bps": 10_000.0,
                            "current_weights": {"A": 1e308}})
    with pytest.raises(ValueError, match="expected_returns"):
        optimize_portfolio({**_OPT, "expected_returns":
                            {"A": 1e308, "B": 1e308}})


def test_monte_carlo_overflow_and_ignored_fields_fail_closed():
    with pytest.raises(ValueError, match="not finite"):
        evaluate_monte_carlo({"mode": "gaussian", "mu": 1e308,
                              "sigma": 1.0, "paths": 100, "periods": 2})
    with pytest.raises(ValueError, match="not used by mode"):
        evaluate_monte_carlo({"mode": "gaussian", "sigma": 0.02,
                              "returns_history": [0.01] * 20,
                              "paths": 100, "periods": 2})
    with pytest.raises(ValueError, match="seed"):
        evaluate_monte_carlo({"mode": "gaussian", "sigma": 0.02,
                              "seed": 10 ** 30, "paths": 100,
                              "periods": 2})
    with pytest.raises(ValueError, match="at most"):
        evaluate_monte_carlo({"mode": "block_bootstrap",
                              "returns_history": [0.01] * 100_001,
                              "paths": 100, "periods": 2})


def test_liquidity_cache_key_bounded_and_ttl_capped():
    liquidity_service._cache.clear()
    out = liquidity_service.amihud_with_cache(
        [0.01] * 50_000, [100.0] * 50_000)
    assert out["cached"] is False
    # Keys are fixed-size digests, never the retained caller arrays.
    assert all(isinstance(k, str) and len(k) == 64
               for k in liquidity_service._cache)
    again = liquidity_service.amihud_with_cache(
        [0.01] * 50_000, [100.0] * 50_000)
    assert again["cached"] is True
    assert again["amihud"] == out["amihud"]
    with pytest.raises(ValueError, match="ttl"):
        liquidity_service.amihud_with_cache([0.01], [100.0], ttl=1e308)


def test_command_centre_sla_cannot_disable_breach():
    incident = {"id": "I1", "component": "api", "severity": "critical",
                "status": "open", "opened_at_epoch_s": 0}
    with pytest.raises(ValueError, match="sla_seconds"):
        evaluate_command_centre_ops({
            "now_epoch_s": 10 ** 9, "incidents": [incident],
            "sla_seconds": {"critical": 1e308}})
    with pytest.raises(ValueError, match="ack_sla_seconds"):
        evaluate_command_centre_ops({
            "now_epoch_s": 10 ** 9, "incidents": [incident],
            "ack_sla_seconds": {"critical": 31 * 86400}})


def test_tca_evidence_text_and_sample_bounds():
    evidence = {
        "dataset_sha256": "a" * 64,
        "sample_count": 10 ** 30,
        "fitted_k": 0.5,
        "method": "m" * 100_000,
        "scope": "paper",
        "calibrated_at": datetime.now(timezone.utc).isoformat(),
    }
    out = tca_estimate(1000, 100000, 0.02, calibration_evidence=evidence)
    assert out["calibrated"] is False
    assert "sample_count_above_maximum" in out["calibration_reasons"]
    assert "method_missing_or_too_long" in out["calibration_reasons"]
    assert out["calibration_evidence"] is None
    assert out["live_trading_authorized"] is False


def test_data_store_oversized_stored_payload_fails_closed(tmp_path):
    store = ResearchStore(str(tmp_path / "obs.sqlite3"))
    store.put(dataset="d", record_key="k", source="keyless",
              event_time="2026-01-01T00:00:00Z",
              available_at="2026-01-01T00:00:00Z", payload={"x": 1})
    conn = sqlite3.connect(store.database_path)
    conn.execute("DROP TRIGGER observations_no_update")
    conn.execute("UPDATE observations SET payload_json=?",
                 ('{"x":"' + "y" * MAX_PAYLOAD_BYTES + '"}',))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="corrupt"):
        store.get("d", "keyless", "k")
