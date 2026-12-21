"""R3 regressions: integration-gate evidence binding, honest TCA label,
collision-safe experiment IDs. Paper-only; no fabricated signoffs."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from osiris_api import integration_gate
from osiris_api.main import app
from osiris_api.prod_services import experiment_service, tca_service
from osiris_api.research_lab import registry

client = TestClient(app)
SECRET = "r3-test-secret-at-least-16-chars"
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def gate_env(monkeypatch):
    monkeypatch.setenv("OSIRIS_INTEGRATION_GATE_SECRET", SECRET)
    monkeypatch.setenv("OSIRIS_INTEGRATION_TRUSTED_SOURCES", "verified-peer")
    monkeypatch.setenv(
        "OSIRIS_INTEGRATION_TRUSTED_ACTORS", "licensor-1,model-approver,risk-approver")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    monkeypatch.setattr(integration_gate, "_server_now", lambda: NOW, raising=False)
    if hasattr(integration_gate, "_seen_signatures"):
        integration_gate._seen_signatures.clear()


def _att(role, actor, subject, artifact, issued=NOW - timedelta(seconds=10),
         expires=NOW + timedelta(seconds=240), secret=SECRET):
    att = {"role": role, "actor": actor, "subject": subject,
           "artifact_sha256": artifact,
           "issued_at": issued.isoformat(), "expires_at": expires.isoformat()}
    att["signature"] = integration_gate.attestation_signature(secret, att)
    return att


def signed_request():
    event, avail = NOW - timedelta(seconds=2), NOW - timedelta(seconds=1)
    obs_hash = integration_gate.observation_artifact_hash(
        "verified-peer", "BTC-USD", event, avail, 100.0)
    intent_hash = integration_gate.intent_artifact_hash(
        "research-v1", "BTC-USD", 2.0, 300.0)
    return {
        "observation": {
            "source": "verified-peer", "instrument": "BTC-USD",
            "event_time": event.isoformat(), "available_at": avail.isoformat(),
            "price": 100.0,
            "evidence": _att("observation", "verified-peer", "verified-peer", obs_hash),
            "license_evidence": _att("license", "licensor-1", "verified-peer", "a" * 64),
        },
        "intent": {
            "model_id": "research-v1", "instrument": "BTC-USD",
            "quantity": 2.0, "max_notional": 300.0,
            "model_evidence": _att("model_approval", "model-approver",
                                   "research-v1", "b" * 64),
        },
        "risk_evidence": _att("risk_approval", "risk-approver",
                              "research-v1", intent_hash),
        "as_of": NOW.isoformat(), "max_age_seconds": 30, "kill_switch": False,
    }


def legacy_boolean_request():
    """Pre-R3 payload: every approval self-asserted as a boolean."""
    return {
        "observation": {
            "source": "verified-peer", "instrument": "BTC-USD",
            "signature_verified": True,
            "authorized_source": True, "license_authorized": True,
            "event_time": (NOW - timedelta(seconds=2)).isoformat(),
            "available_at": (NOW - timedelta(seconds=1)).isoformat(),
            "price": 100.0},
        "intent": {"model_id": "research-v1", "instrument": "BTC-USD",
                   "approved_for_paper": True,
                   "quantity": 2.0, "max_notional": 300.0},
        "as_of": NOW.isoformat(), "max_age_seconds": 30,
        "kill_switch": False, "risk_approved": True,
    }


def post(payload):
    r = client.post("/platform/integration/paper-gate", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


# --- integration gate: self-asserted booleans no longer grant ---

def test_self_asserted_booleans_blocked():
    out = post(legacy_boolean_request())
    assert out["paper_intent_allowed"] is False
    assert out["live_execution_enabled"] is False
    assert any("evidence_missing" in r for r in out["reasons"])


def test_signed_evidence_allows_paper_only():
    out = post(signed_request())
    assert out["paper_intent_allowed"] is True, out
    assert out["live_execution_enabled"] is False
    assert out["order_submitted"] is False
    assert out["live_trading_authorized"] is False


def test_forged_signature_blocked():
    p = signed_request()
    p["risk_evidence"] = _att("risk_approval", "risk-approver", "research-v1",
                              integration_gate.intent_artifact_hash(
                                  "research-v1", "BTC-USD", 2.0, 300.0),
                              secret="attacker-secret-0123456789")
    out = post(p)
    assert out["paper_intent_allowed"] is False
    assert "risk_not_approved" in out["reasons"]


def test_tampered_price_breaks_artifact_binding():
    p = signed_request()
    p["observation"]["price"] = 1.0  # cheaper notional under old evidence
    out = post(p)
    assert out["paper_intent_allowed"] is False
    assert "untrusted_observation" in out["reasons"]


def test_tampered_quantity_breaks_risk_binding():
    p = signed_request()
    p["intent"]["quantity"] = 3.0
    out = post(p)
    assert out["paper_intent_allowed"] is False
    assert "risk_not_approved" in out["reasons"]


def test_expired_and_future_evidence_blocked():
    p = signed_request()
    p["intent"]["model_evidence"] = _att(
        "model_approval", "model-approver", "research-v1", "b" * 64,
        issued=NOW - timedelta(hours=2), expires=NOW - timedelta(seconds=1))
    assert post(p)["paper_intent_allowed"] is False
    p = signed_request()
    p["observation"]["license_evidence"] = _att(
        "license", "licensor-1", "verified-peer", "a" * 64,
        issued=NOW + timedelta(hours=1), expires=NOW + timedelta(hours=2))
    assert post(p)["paper_intent_allowed"] is False


def test_untrusted_actor_and_subject_mismatch_blocked():
    p = signed_request()
    p["intent"]["model_evidence"] = _att(
        "model_approval", "mallory", "research-v1", "b" * 64)
    assert post(p)["paper_intent_allowed"] is False
    p = signed_request()
    p["intent"]["model_evidence"] = _att(
        "model_approval", "model-approver", "other-model", "b" * 64)
    assert post(p)["paper_intent_allowed"] is False


def test_separation_of_duties_risk_vs_model():
    p = signed_request()
    p["risk_evidence"] = _att(
        "risk_approval", "model-approver", "research-v1",
        integration_gate.intent_artifact_hash(
        "research-v1", "BTC-USD", 2.0, 300.0))
    out = post(p)
    assert out["paper_intent_allowed"] is False
    assert any("separation_of_duties" in r for r in out["reasons"])


def test_missing_trust_config_fails_closed(monkeypatch):
    monkeypatch.delenv("OSIRIS_INTEGRATION_GATE_SECRET")
    out = post(signed_request())
    assert out["paper_intent_allowed"] is False
    assert "trust_not_configured" in out["reasons"]


def test_server_kill_switch_caller_cannot_disengage(monkeypatch):
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH")  # default: engaged
    out = post(signed_request())  # caller kill_switch=False
    assert out["paper_intent_allowed"] is False
    assert "kill_switch_active" in out["reasons"]


def test_replayed_observation_blocked():
    assert post(signed_request())["paper_intent_allowed"] is True
    out = post(signed_request())
    assert out["paper_intent_allowed"] is False
    assert any("replay" in r for r in out["reasons"])


# --- integration gate: bounded event age against server clock ---

def test_ancient_event_with_matching_as_of_blocked():
    """Replay from last year with as_of set near the event: previously allowed."""
    p = legacy_boolean_request()
    old = NOW - timedelta(days=365)
    p["observation"]["event_time"] = old.isoformat()
    p["observation"]["available_at"] = (old + timedelta(seconds=1)).isoformat()
    p["as_of"] = (old + timedelta(seconds=2)).isoformat()
    p["max_age_seconds"] = 86400
    out = post(p)
    assert out["paper_intent_allowed"] is False
    assert any("stale" in r for r in out["reasons"])


def test_old_event_fresh_available_at_blocked():
    p = signed_request()
    event = NOW - timedelta(hours=6)
    avail = NOW - timedelta(seconds=1)
    p["observation"]["event_time"] = event.isoformat()
    p["observation"]["available_at"] = avail.isoformat()
    p["observation"]["evidence"] = _att(
        "observation", "verified-peer", "verified-peer",
        integration_gate.observation_artifact_hash(
            "verified-peer", "BTC-USD", event, avail, 100.0))
    p["max_age_seconds"] = 86400  # caller cannot widen past server cap
    out = post(p)
    assert out["paper_intent_allowed"] is False
    assert any("stale" in r for r in out["reasons"])
    assert out["effective_max_age_seconds"] <= 300


def test_future_as_of_blocked():
    p = signed_request()
    p["as_of"] = (NOW + timedelta(hours=1)).isoformat()
    assert post(p)["paper_intent_allowed"] is False


# --- TCA honest label ---

def test_tca_default_is_uncalibrated_research():
    out = tca_service.tca_calibrated(1000, 100000, 0.02)
    assert out["impact_bps"] > 0
    assert out["calibrated"] is False
    assert "uncalibrated" in out["calibration_status"]
    assert out["live_trading_authorized"] is False


def _evidence(**over):
    ev = {"dataset_sha256": "c" * 64, "sample_count": 500, "fitted_k": 0.42,
          "method": "ols_log_participation", "scope": "XNYS:TEST",
          "calibrated_at": datetime.now(timezone.utc).isoformat()}
    ev.update(over)
    return ev


def test_tca_calibrated_only_with_consistent_evidence():
    out = tca_service.tca_calibrated(1000, 100000, 0.02, k=0.42,
                                     calibration_evidence=_evidence())
    assert out["calibrated"] is True
    assert out["calibration_independently_verified"] is False
    assert out["calibration_evidence"]["dataset_sha256"] == "c" * 64


@pytest.mark.parametrize("ev,k", [
    (_evidence(), 0.5),                                   # k != fitted_k
    (_evidence(sample_count=3), 0.42),                    # too few samples
    (_evidence(dataset_sha256="not-a-hash"), 0.42),
    (_evidence(calibrated_at="2020-01-01T00:00:00+00:00"), 0.42),  # stale
    (_evidence(calibrated_at="2999-01-01T00:00:00+00:00"), 0.42),  # future
    ({"calibrated": True}, 0.42),                         # self-asserted only
    ("yes", 0.42),
])
def test_tca_bad_evidence_stays_uncalibrated(ev, k):
    out = tca_service.tca_calibrated(1000, 100000, 0.02, k=k,
                                     calibration_evidence=ev)
    assert out["calibrated"] is False
    assert "uncalibrated" in out["calibration_status"]
    assert out["calibration_reasons"]


# --- experiment IDs: full hash, legacy migration ---

def test_experiment_ids_are_full_sha256():
    reg = registry.ExperimentRegistry()
    out = reg.record({"lr": 0.1}, {"sharpe": 1.2})
    expected = hashlib.sha256(
        json.dumps({"lr": 0.1}, sort_keys=True).encode()).hexdigest()
    assert out["experiment_id"] == expected
    assert len(out["experiment_id"]) == 64
    assert out["experiment_id_version"] == 2
    assert out["legacy_experiment_id"] == expected[:16]
    assert reg.get(expected)["metrics"] == {"sharpe": 1.2}
    assert reg.get(expected[:16])["metrics"] == {"sharpe": 1.2}  # unambiguous legacy


def test_prod_registry_migrates_legacy_store(tmp_path):
    cfg = {"lr": 0.1}
    legacy = hashlib.sha256(
        json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
    path = tmp_path / "e.json"
    path.write_text(json.dumps({legacy: {
        "config": cfg, "metrics": {"sharpe": 1.2},
        "operator": "op", "recorded_at": 1.0}}))
    reg = experiment_service.ProductionExperimentRegistry(str(path))
    out = reg.record(cfg, {"sharpe": 1.2}, "op")
    assert len(out["experiment_id"]) == 64
    assert out["already_recorded"] is True
    stored = json.loads(path.read_text())
    assert out["experiment_id"] in stored and legacy not in stored
    with pytest.raises(ValueError):
        reg.record(cfg, {"sharpe": 9.9}, "op")  # immutability preserved


def test_legacy_prefix_collision_does_not_merge_distinct_configs(tmp_path):
    """A legacy key whose config differs must not be treated as the same
    experiment (that is exactly the 64-bit truncation collision)."""
    cfg = {"lr": 0.1}
    legacy = hashlib.sha256(
        json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
    path = tmp_path / "e.json"
    path.write_text(json.dumps({legacy: {
        "config": {"lr": 9.9}, "metrics": {"sharpe": 0.1},
        "operator": "op", "recorded_at": 1.0}}))
    reg = experiment_service.ProductionExperimentRegistry(str(path))
    out = reg.record(cfg, {"sharpe": 1.2}, "op")  # must not raise / merge
    assert out["already_recorded"] is False
    assert reg.get(out["experiment_id"])["config"] == cfg
    assert reg.get(legacy) is not None  # ambiguous now? legacy exact key wins
