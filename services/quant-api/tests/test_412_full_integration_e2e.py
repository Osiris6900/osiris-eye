"""#412 full integration E2E acceptance suite (local, paper-only).

Proves the whole chain end-to-end with synthetic/keyless data honestly
labelled, using only production modules (the external market boundary
is the one replaced piece):

  keyless feed (licensed=False, peer relay not authorized)
    -> AI/momentum signal -> independent risk -> paper fill/ledger
    -> dashboard data path (pipeline status + RBAC dashboard)
  paper-signal v2 (HMAC, kill switch engaged by default, Rust
    verifier fail-closed when required) -> independent risk
  honest local evidence -> epic-412 evaluator must NOT close-ready

Nothing here is external acceptance: licensed feeds, independent
review and independent dashboard acceptance stay pending, and the
evaluator assertions below pin that this suite cannot over-claim.
``live_trading_authorized`` is False at every stage.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from osiris_api import paper_execution as ledger
from osiris_api.keyless_connection import KEYLESS_PROVIDERS, probe_keyless
from osiris_api.main import app
from osiris_api.market_gateway import MarketDataGateway
from osiris_api.paper_integration import PaperSignalRequest, observation_message
from osiris_api.paper_pipeline import run_paper_pipeline
from osiris_api.paper_pipeline_status import (
    get_paper_pipeline_status,
    record_pipeline_run,
)
from osiris_api.public_market_data import CoinbasePublicMarketDataAdapter
from osiris_api.research_lab.epic412 import TRACKS, evaluate_epic_412
from osiris_api.rust_trust_boundary import rust_verifier_status

SECRET = "test-secret-0123456789"


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "execution.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    # Configured broker inventory must exist (empty) before paper risk is
    # admitted; a configured-but-missing control store fails closed.
    from osiris_api.control_plane.database import Database
    Database(str(tmp_path / "control.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    ledger.initialize_paper_account("100000")
    return tmp_path


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _bars(now: datetime, closes=(100, 101, 102, 110)):
    start = now.replace(second=0) - timedelta(minutes=len(closes))
    return [
        {"symbol": "BTC-USD", "event_time": (start + timedelta(minutes=i)).isoformat(),
         "available_at": now.isoformat(), "open": float(px), "high": float(px),
         "low": float(px), "close": float(px), "volume": 10.0}
        for i, px in enumerate(closes)
    ]


def _run_pipeline(now: datetime):
    with patch.object(CoinbasePublicMarketDataAdapter, "fetch_bars",
                      return_value=_bars(now)):
        return run_paper_pipeline(quantity="2", fee="1", now=now,
                                  slippage_bps="100", strategy_id="momentum-v1")


class _FakeKeylessAdapter:
    """Synthetic bars standing in for the public endpoint; labelled as such
    by the probe's provenance, never presented as licensed/live data."""

    mode = "public"

    def __init__(self, bars=None, fail=False):
        self.bars, self.fail = bars, fail

    def fetch_bars(self, symbol, start, end):
        if self.fail:
            raise RuntimeError("upstream down")
        if self.bars is not None:
            return self.bars
        now = datetime.now(UTC)
        return [{"symbol": symbol,
                 "event_time": (now - timedelta(minutes=1)).isoformat(),
                 "available_at": now.isoformat(), "open": 100.0, "high": 101.0,
                 "low": 99.0, "close": 100.5, "volume": 1.0}]


def _gateway(provider, adapter):
    gateway = MarketDataGateway()
    _, _, asset, reference = KEYLESS_PROVIDERS[provider]
    gateway.register_adapter(provider, adapter,
                             supported_asset_classes=[asset],
                             entitlement_reference=reference)
    return gateway


def _digest(payload) -> str:
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, default=str).encode()).hexdigest()


# ---------------------------------------------------------------- feeds

@pytest.mark.parametrize("provider", sorted(KEYLESS_PROVIDERS))
def test_keyless_feeds_labelled_unlicensed_and_relay_denied(provider):
    result = probe_keyless(provider, gateway=_gateway(provider, _FakeKeylessAdapter()))
    assert result["connected"] is True and result["read_only"] is True
    assert result["access"] == "keyless" and result["mode"] == "public"
    assert result["licensed"] is False
    assert result["vendor_rights_verified"] is False
    assert result["redistribution_authorized"] is False
    assert result["relay_to_peers_authorized"] is False
    assert result["live_trading_authorized"] is False
    assert result["live_execution"] is False
    assert result["broker_order_submitted"] is False


def test_keyless_probe_fails_closed_never_fabricates_connection():
    for adapter in (_FakeKeylessAdapter(fail=True), _FakeKeylessAdapter(bars=[])):
        with pytest.raises(ValueError, match="keyless_connection_unavailable"):
            probe_keyless("binance-public", gateway=_gateway("binance-public", adapter))
        with pytest.raises(ValueError, match="keyless_connection_unavailable"):
            probe_keyless("stooq-daily", gateway=_gateway("stooq-daily", adapter))


# ------------------------------------------------- signal -> risk -> paper

def test_full_chain_keyless_signal_risk_paper_dashboard(account):
    now = _now()
    result = _run_pipeline(now)

    # Feed stage: keyless provenance rides on the result itself.
    provenance = result["market"]["feed_provenance"]
    assert provenance["provider"] == "coinbase-public"
    assert provenance["access"] == "keyless"
    assert provenance["licensed"] is False
    assert provenance["relay_to_peers_authorized"] is False
    assert provenance["live_trading_authorized"] is False
    # Licence labelling is bound into the lineage hash chain.
    source_stage = result["lineage"]["chain"][0]["record"]
    assert source_stage["feed_licensed"] is False
    assert source_stage["feed_relay_to_peers_authorized"] is False

    # AI/momentum signal -> independent risk -> paper fill.
    assert result["strategy"]["side"] == "BUY"
    assert result["workflow"]["risk"]["approved_for_paper"] is True
    assert result["workflow"]["risk"]["limits_evaluated"] is True
    assert result["order"]["status"] == "filled"
    assert result["reconciliation"]["passed"] is True
    assert result["live_trading_authorized"] is False
    assert result["broker_order_submitted"] is False
    assert ledger.snapshot()["fill_count"] == 1

    # Dashboard data path: same canonical book, same honest labelling.
    status = get_paper_pipeline_status()
    assert status["live_trading_authorized"] is False
    assert status["risk"] == "pass" and status["order"] == "filled"
    assert status["cash"] == result["account"]["cash"] == ledger.snapshot()["cash"]
    assert status["reconciliation"]["passed"] is True
    labelling = status["feed_provenance"]
    assert labelling["access"] == "keyless"
    assert labelling["licensed"] is False
    assert labelling["vendor_rights_verified"] is False
    assert labelling["relay_to_peers_authorized"] is False
    assert labelling["live_trading_authorized"] is False

    # Idempotent replay of the same candle: no second fill.
    replay = _run_pipeline(now)
    assert replay["replayed"] is True
    assert ledger.snapshot()["fill_count"] == 1


def test_dashboard_labelling_fails_closed_on_claimed_or_missing_licence(account):
    """A recorded run claiming licensed=True (or carrying no provenance)
    must never surface on the dashboard as licensed/entitled."""
    base = {
        "pipeline_run_id": "pipeline-tampered", "schema": "osiris.paper_pipeline.v1",
        "symbol": "BTC-USD", "provider": "coinbase",
        "decision_time": _now().isoformat(),
        "workflow": {"risk": {"approved_for_paper": True},
                     "paper_order_intent": {"symbol": "BTC-USD", "side": "BUY"}},
        "order": {"client_order_id": "pipeline-tampered", "status": "filled"},
        "live_trading_authorized": False,
    }
    for market in (
        {"observed_at": _now().isoformat(), "max_age_seconds": 300,
         "feed_provenance": {"provider": "coinbase-public", "access": "keyless",
                             "licensed": True, "vendor_rights_verified": True,
                             "relay_to_peers_authorized": True}},
        {"observed_at": _now().isoformat(), "max_age_seconds": 300},  # legacy
    ):
        record_pipeline_run({**base, "market": market})
        labelling = get_paper_pipeline_status()["feed_provenance"]
        assert labelling["licensed"] is False
        assert labelling["vendor_rights_verified"] is False
        assert labelling["redistribution_authorized"] is False
        assert labelling["relay_to_peers_authorized"] is False
        assert labelling["live_trading_authorized"] is False


# ------------------------------------------- paper-signal v2 + kill switch

def _signed(**overrides):
    payload = {"schema": "osiris.paper-signal.v2", "peer_id": "peer-a",
               "instrument": "BTC-USD", "observed_at": int(time.time()),
               "price": 100.0, "signal": 0.8, "quantity": 1.0,
               "current_position_notional": 0.0, "daily_pnl": 0.0}
    payload.update(overrides)
    wire = PaperSignalRequest(**payload, signature="0" * 64)
    payload["signature"] = hmac.new(
        SECRET.encode(), observation_message(wire), hashlib.sha256).hexdigest()
    return payload


@pytest.fixture
def signal_env(monkeypatch):
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", SECRET)
    monkeypatch.setenv("OSIRIS_TRUSTED_PEERS", "peer-a")
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_SHA256", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_REQUIRED", raising=False)
    return monkeypatch


def test_kill_switch_engaged_by_default_blocks_valid_signal(signal_env):
    signal_env.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    body = TestClient(app).post(
        "/integration/paper-signal", json=_signed(quantity=1.01)).json()
    assert body["approved"] is False and body["reason"] == "kill_switch_active"
    assert body["mode"] == "paper_only"
    assert body["live_trading_authorized"] is False


def test_signal_risk_replay_and_stale_paths_fail_closed(signal_env):
    signal_env.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    client = TestClient(app)
    ok_payload = _signed(quantity=1.02)
    ok = client.post("/integration/paper-signal", json=ok_payload).json()
    assert ok["approved"] is True and ok["mode"] == "paper_only"
    assert ok["live_trading_authorized"] is False
    # Single-use: exact replay is rejected.
    replay = client.post("/integration/paper-signal", json=ok_payload).json()
    assert replay["approved"] is False and replay["reason"] == "observation_replayed"
    # Independent risk still binds an authenticated signal.
    big = client.post("/integration/paper-signal",
                      json=_signed(quantity=200.0)).json()
    assert big["approved"] is False
    assert big["reason"] == "max_order_notional_exceeded"
    # Stale observation and abstaining signal never approve.
    stale = client.post("/integration/paper-signal", json=_signed(
        quantity=1.03, observed_at=int(time.time()) - 120)).json()
    assert stale["approved"] is False
    assert stale["reason"] == "stale_or_future_observation"
    abstain = client.post("/integration/paper-signal",
                          json=_signed(quantity=1.04, signal=0.0)).json()
    assert abstain["approved"] is False
    assert abstain["reason"] == "research_signal_abstains"
    for body in (replay, big, stale, abstain):
        assert body["live_trading_authorized"] is False


def test_rust_verifier_required_but_unconfigured_fails_closed(signal_env):
    signal_env.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    signal_env.setenv("OSIRIS_RUST_VERIFIER_REQUIRED", "1")
    status = rust_verifier_status()
    assert status["configured"] is False and status["required"] is True
    assert status["mode"] == "python_only"  # honestly never claimed Rust-verified
    body = TestClient(app).post(
        "/integration/paper-signal", json=_signed(quantity=1.05)).json()
    assert body["approved"] is False
    assert body["reason"] == "rust_verifier_unavailable"
    assert body["live_trading_authorized"] is False


# ------------------------------------------------------------ RBAC dashboard

def test_dashboard_rbac_viewer_denied_analyst_sees_canonical_book(account, monkeypatch):
    _run_pipeline(_now())
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(
        {"viewer": "viewer-token-412", "analyst": "analyst-token-412"}))
    client = TestClient(app)
    viewer = client.get("/control-plane/dashboard",
                        headers={"Authorization": "Bearer viewer-token-412"})
    assert viewer.status_code == 200
    body = viewer.json()
    assert body["role"] == "viewer" and body["research_access"] == "denied"
    assert body["paper"] is None and body["risk"] is None
    assert body["pipeline"] is None and body["portfolio"] is None
    assert body["live_trading_authorized"] is False
    assert client.get("/admin/paper/status", headers={
        "Authorization": "Bearer viewer-token-412"}).status_code == 403
    analyst = client.get("/control-plane/dashboard",
                         headers={"Authorization": "Bearer analyst-token-412"})
    assert analyst.status_code == 200
    assert analyst.json()["live_trading_authorized"] is False
    assert ledger.snapshot()["cash"] in analyst.text


# -------------------------------------- honest evidence cannot over-claim

def test_local_chain_evidence_is_not_close_ready(account):
    """Feed the evaluator evidence derived from this actual local run,
    honestly sourced as local/synthetic: every track must stay blocked
    on external acceptance (licensed feeds, independent review,
    second host, independent dashboard acceptance)."""
    now = _now()
    result = _run_pipeline(now)
    status = get_paper_pipeline_status()
    cash = float(ledger.snapshot()["cash"])
    checks = {
        "ai_signal": {"feature_ts": now.timestamp() - 60,
                      "decision_ts": now.timestamp(), "oos_evaluated": False},
        "independent_risk": {"position_limits_enforced": True,
                             "stale_feed_rejected": True,
                             "kill_switch_tested": True,
                             "idempotency_tested": True,
                             "audit_trail_present": True},
        "paper_e2e": {"ordered_qty": 2, "filled_qty": 2,
                      "ledger_pnl": cash - 100000.0,
                      "dashboard_pnl": float(status["cash"]) - 100000.0,
                      "failure_injection_tested": True},
        # Keyless is not licensed: entitlement is honestly unverified.
        "licensed_feeds": {"entitlement_verified": False,
                           "deny_on_missing_rights_tested": True},
        "p2p_network": {"independent_hosts": 1, "nat_relay_tested": False,
                        "outage_recovery_tested": False,
                        "authenticated_telemetry": False},
        "operator_dashboard": {"api_backed": True,
                               "unknown_state_explicit": True,
                               "synthetic_presented_as_live": False},
    }
    evidence = {
        track: {"live_trading_authorized": False, "age_seconds": 0,
                "source": "local",
                "artifact_sha256": _digest({"track": track, "run": result["pipeline_run_id"]}),
                "checks": checks[track]}
        for track in TRACKS
    }
    verdict = evaluate_epic_412(evidence)
    assert verdict["close_ready"] is False
    assert verdict["evidenced_tracks"] == 0
    assert verdict["live_trading_authorized"] is False
    for track in TRACKS:
        assert "external_acceptance_not_attested" in \
            verdict["tracks"][track]["blockers"], track
    assert "vendor_entitlement_not_verified" in \
        verdict["tracks"]["licensed_feeds"]["blockers"]
    assert "fewer_than_two_independent_hosts" in \
        verdict["tracks"]["p2p_network"]["blockers"]
