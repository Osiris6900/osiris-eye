"""P0 Rust risk authority + paper-broker credential gateway.

Exact-decimal veto (mark freshness, reference deviation, fill-time
cash/position) decided in Rust with a Python mirror pinned by shared
vectors; paper-broker credential held only by Rust with single-use
operator approval tokens. Bridge tests use fake binaries so the
Python suite needs no cargo; the real binaries are exercised by the
Rust integration tests.
"""
import hashlib
import json
import stat
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from osiris_api.control_plane.broker import AlpacaPaperBroker
from osiris_api.control_plane.database import Database, digest
from osiris_api.paper_broker_gateway import (
    gateway_consume_approval,
    gateway_submit_paper_order,
    paper_broker_gateway_status,
)
from osiris_api.paper_execution import (
    apply_paper_fill,
    authorize_paper_submission,
    initialize_paper_account,
    mark_to_market,
    submit_paper_order,
)
from osiris_api.risk import RiskLimits
from osiris_api.rust_exact_risk import (
    exact_decision,
    rust_exact_risk_status,
    rust_exact_risk_veto,
)

NOW = "2026-11-08T16:00:00+00:00"
FRESH = "2026-11-08T15:59:30+00:00"
EXACT_ENVS = ("OSIRIS_RUST_EXACT_RISK_BIN", "OSIRIS_RUST_EXACT_RISK_SHA256",
              "OSIRIS_RUST_EXACT_RISK_REQUIRED",
              "OSIRIS_RUST_EXACT_RISK_MAX_DEVIATION_BPS")
GATEWAY_ENVS = ("OSIRIS_PAPER_BROKER_GATEWAY_BIN",
                "OSIRIS_PAPER_BROKER_GATEWAY_SHA256",
                "OSIRIS_PAPER_BROKER_GATEWAY_REQUIRED",
                "OSIRIS_PAPER_BROKER_CREDENTIAL_FILE",
                "OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR",
                "OSIRIS_PAPER_BROKER_GATEWAY_CURL_BIN")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in EXACT_ENVS + GATEWAY_ENVS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "paper-exec.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    return path


def _install_fake(monkeypatch, tmp_path, name, body, bin_env, sha_env):
    binary = tmp_path / name
    binary.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(bin_env, str(binary))
    monkeypatch.setenv(sha_env, hashlib.sha256(binary.read_bytes()).hexdigest())
    return binary


def _exact_fake(monkeypatch, tmp_path, reason):
    approved = reason == "approved_for_simulation_only"
    verdict = {"schema": "osiris.risk-veto-eval.v1", "approved": approved,
               "reason": reason, "live_trading_authorized": False}
    return _install_fake(
        monkeypatch, tmp_path, "risk-veto-eval",
        f"import sys; sys.stdin.read(); print({json.dumps(verdict)!r})\n",
        "OSIRIS_RUST_EXACT_RISK_BIN", "OSIRIS_RUST_EXACT_RISK_SHA256")


def _material(**overrides):
    material = {
        "side": "BUY", "quantity": "1", "price": "100", "fee": "0",
        "cash": "10000", "held_quantity": "0", "position_notional": "0",
        "gross_exposure": "0", "max_order_notional": "1000",
        "max_position_notional": "5000", "max_gross_exposure": "10000",
        "mark_price": "100", "mark_age_seconds": "10",
        "max_mark_age_seconds": "300", "max_future_skew_seconds": "60",
        "max_deviation_bps": 2000,
    }
    material.update(overrides)
    return material


# --- exact-decimal conformance + bridge -----------------------------

def test_shared_exact_risk_vectors():
    fixture = (Path(__file__).resolve().parents[3]
               / "tests" / "exact_risk_conformance.csv")
    fields = ("side", "quantity", "price", "fee", "cash", "held_quantity",
              "position_notional", "gross_exposure", "max_order_notional",
              "max_position_notional", "max_gross_exposure", "mark_price",
              "mark_age_seconds", "max_mark_age_seconds",
              "max_future_skew_seconds")
    cases = 0
    for line in fixture.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("|")
        material = {field: (None if value == "absent" else value)
                    for field, value in zip(fields, parts)}
        material["max_deviation_bps"] = int(parts[15])
        assert exact_decision(material) == parts[16], line
        cases += 1
    assert cases >= 30


def test_exact_status_honest_and_required_fails_closed(monkeypatch):
    assert rust_exact_risk_status()["mode"] == "python_only"
    assert rust_exact_risk_veto(_material()) == (
        False, "rust_exact_risk_not_configured")
    monkeypatch.setenv("OSIRIS_RUST_EXACT_RISK_REQUIRED", "1")
    assert rust_exact_risk_veto(_material()) == (
        True, "rust_exact_risk_unavailable")


def test_exact_agreeing_verdicts(monkeypatch, tmp_path):
    _exact_fake(monkeypatch, tmp_path, "approved_for_simulation_only")
    assert rust_exact_risk_veto(_material()) == (False, "rust_verified")
    _exact_fake(monkeypatch, tmp_path, "stale_market_data")
    assert rust_exact_risk_veto(_material(mark_age_seconds="301")) == (
        True, "stale_market_data")


def test_exact_disagreement_and_tamper_veto(monkeypatch, tmp_path):
    # Rust claims approval where the mirror vetoes: disagreement.
    _exact_fake(monkeypatch, tmp_path, "approved_for_simulation_only")
    assert rust_exact_risk_veto(_material(mark_age_seconds="301")) == (
        True, "rust_exact_risk_disagreement")
    # Digest mismatch: binary replaced after pinning.
    binary = _exact_fake(monkeypatch, tmp_path, "approved_for_simulation_only")
    binary.write_text("#!/usr/bin/env python3\nprint('{}')\n", encoding="utf-8")
    assert rust_exact_risk_veto(_material()) == (
        True, "rust_exact_risk_unavailable")
    # Live-authorizing verdict is tamper, never a pass.
    verdict = {"schema": "osiris.risk-veto-eval.v1", "approved": True,
               "reason": "approved_for_simulation_only",
               "live_trading_authorized": True}
    _install_fake(monkeypatch, tmp_path, "risk-veto-eval",
                  f"import sys; sys.stdin.read(); print({json.dumps(verdict)!r})\n",
                  "OSIRIS_RUST_EXACT_RISK_BIN", "OSIRIS_RUST_EXACT_RISK_SHA256")
    assert rust_exact_risk_veto(_material()) == (
        True, "rust_exact_risk_unavailable")


# --- wiring into authorize / submit / fill --------------------------

def _init(cash="1000"):
    initialize_paper_account(cash, RiskLimits(
        max_order_notional=10_000, max_position_notional=10_000,
        max_daily_loss=1_000, max_gross_exposure=10_000))


def test_submit_deviation_veto_when_configured(db, monkeypatch, tmp_path):
    _init()
    mark_to_market({"BTC": "100"}, observed_at=FRESH, now=NOW)
    _exact_fake(monkeypatch, tmp_path, "reference_price_deviation_exceeded")
    result = submit_paper_order(
        client_order_id="dev-1", symbol="BTC", side="BUY", quantity="1",
        price="200", fee="0", observed_at=FRESH, now=NOW)
    assert result["status"] == "risk_rejected"
    assert result["reason"] == "reference_price_deviation_exceeded"


def test_submit_legacy_python_only_unchanged(db):
    _init()
    mark_to_market({"BTC": "100"}, observed_at=FRESH, now=NOW)
    result = submit_paper_order(
        client_order_id="legacy-1", symbol="BTC", side="BUY", quantity="1",
        price="200", fee="0", observed_at=FRESH, now=NOW)
    assert result["status"] == "filled"


def test_authorize_cash_veto_and_required_without_binary(db, monkeypatch, tmp_path):
    _init(cash="50")
    stamp = datetime.now(timezone.utc).isoformat()
    mark_to_market({"BTC": "100"}, observed_at=stamp, now=stamp)
    _exact_fake(monkeypatch, tmp_path, "insufficient_paper_cash")
    decision = authorize_paper_submission(
        client_order_id="auth-1", symbol="BTC", side="BUY",
        quantity=Decimal("1"), price=Decimal("100"))
    assert decision["approved"] is False
    assert decision["reason"] == "insufficient_paper_cash"
    assert decision["inputs"]["rust_exact_risk"]["mode"] == "rust_and_python"

    monkeypatch.delenv("OSIRIS_RUST_EXACT_RISK_BIN")
    monkeypatch.delenv("OSIRIS_RUST_EXACT_RISK_SHA256")
    monkeypatch.setenv("OSIRIS_RUST_EXACT_RISK_REQUIRED", "1")
    decision = authorize_paper_submission(
        client_order_id="auth-2", symbol="BTC", side="BUY",
        quantity=Decimal("1"), price=Decimal("10"))
    assert decision["approved"] is False
    assert decision["reason"] == "rust_exact_risk_unavailable"


def test_fill_deviation_veto_when_configured(db, monkeypatch, tmp_path):
    _init(cash="100000")
    mark_to_market({"BTC": "100"}, observed_at=FRESH, now=NOW)
    working = submit_paper_order(
        client_order_id="work-1", symbol="BTC", side="BUY", quantity="10",
        price="100", fee="0", observed_at=FRESH, now=NOW, working=True)
    assert working["status"] == "accepted"
    # Mark halves before the fill; fill at the old limit now deviates.
    mark_to_market({"BTC": "50"}, observed_at=FRESH, now=NOW)
    _exact_fake(monkeypatch, tmp_path, "reference_price_deviation_exceeded")
    with pytest.raises(ValueError, match="reference_price_deviation_exceeded"):
        apply_paper_fill(
            client_order_id="work-1", client_fill_id="fill-1",
            quantity="4", observed_at=FRESH, now=NOW)


# --- paper-broker credential gateway --------------------------------

def _gateway_fake(monkeypatch, tmp_path, *, authorized=True,
                  reason="paper_broker_submitted", response=None):
    verdict = {"schema": "osiris.paper-broker-gateway.v1",
               "authorized": authorized, "reason": reason,
               "credential_fingerprint": "0123456789abcdef",
               "live_trading_authorized": False}
    body = (
        "import sys\n"
        "data = sys.stdin.buffer.read()\n"
        f"open({str(tmp_path / 'gateway-stdin.bin')!r}, 'wb').write(data)\n"
        f"print({json.dumps(verdict)!r})\n"
        + (f"print({json.dumps(response)!r})\n" if response is not None else "")
    )
    _install_fake(monkeypatch, tmp_path, "paper-broker-gateway", body,
                  "OSIRIS_PAPER_BROKER_GATEWAY_BIN",
                  "OSIRIS_PAPER_BROKER_GATEWAY_SHA256")
    credential = tmp_path / "credential.txt"
    credential.write_text("key=PKTESTKEY123456\nsecret=test-secret-value\n",
                          encoding="utf-8")
    monkeypatch.setenv("OSIRIS_PAPER_BROKER_CREDENTIAL_FILE", str(credential))
    monkeypatch.setenv("OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR", str(tmp_path))
    return credential


def _token(fingerprint):
    return {"token_id": "a" * 64, "order_fingerprint": fingerprint,
            "expires_at": 9999999999, "nonce": "b" * 32, "mac": "c" * 64}


def test_gateway_status_and_token_shape(monkeypatch, tmp_path):
    assert paper_broker_gateway_status()["mode"] == "python_credentials"
    _gateway_fake(monkeypatch, tmp_path)
    status = paper_broker_gateway_status()
    assert status["mode"] == "rust_gateway"
    assert status["credential_held_by_python"] is False
    # Token bound to another order never reaches the gateway.
    assert gateway_consume_approval(_token("d" * 64), "e" * 64) == (
        False, "approval_token_material_invalid")
    assert gateway_submit_paper_order(None, "e" * 64, {})[0] is False


def test_gateway_submit_never_sends_credential(monkeypatch, tmp_path):
    response = {"id": "broker-1", "status": "accepted"}
    _gateway_fake(monkeypatch, tmp_path, response=response)
    fingerprint = "f" * 64
    authorized, reason, body = gateway_submit_paper_order(
        _token(fingerprint), fingerprint, {"symbol": "TEST"})
    assert (authorized, reason, body) == (True, "paper_broker_submitted", response)
    sent = (tmp_path / "gateway-stdin.bin").read_bytes()
    assert b"PKTESTKEY" not in sent and b"test-secret" not in sent
    assert fingerprint.encode() in sent


def test_gateway_replay_refusal_propagates(monkeypatch, tmp_path):
    _gateway_fake(monkeypatch, tmp_path, authorized=False,
                  reason="approval_token_already_consumed")
    fingerprint = "f" * 64
    assert gateway_submit_paper_order(_token(fingerprint), fingerprint, {}) == (
        False, "approval_token_already_consumed", None)


def _open_paper_book(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB",
                       str(tmp_path / "paper.sqlite3"))
    initialize_paper_account("1000000", RiskLimits(), "86400", "120")
    stamp = datetime.now(timezone.utc).isoformat()
    mark_to_market({"TEST": "100"}, observed_at=stamp, now=stamp)


def test_broker_gateway_mode_requires_token(db, monkeypatch, tmp_path):
    _open_paper_book(monkeypatch, tmp_path)
    order = {"client_order_id": "order-1", "symbol": "TEST", "side": "BUY",
             "quantity": "3", "limit_price": "100"}
    response = {"id": "broker-1", "client_order_id": "order-1",
                "status": "accepted", "symbol": "TEST", "side": "buy",
                "qty": "3", "limit_price": "100", "type": "limit",
                "time_in_force": "day", "filled_qty": "0",
                "filled_avg_price": None}
    _gateway_fake(monkeypatch, tmp_path, response=response)
    broker = AlpacaPaperBroker(Database(str(tmp_path / "cp.sqlite3")),
                               enabled=True, gateway=True)
    assert broker.headers == {}
    context = {"limits": RiskLimits(), "position": 0, "gross": 0,
               "daily_pnl": 0, "kill_switch": False, "fresh": True}
    with pytest.raises(ValueError, match="approval_token_required"):
        broker.submit(order, **context)
    result = broker.submit(order, approval_token=_token(digest(order)),
                           **context)
    assert result["id"] == "broker-1"


def test_broker_gateway_required_refuses_python_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_PAPER_BROKER_GATEWAY_REQUIRED", "1")
    with pytest.raises(ValueError, match="paper_broker_gateway_required"):
        AlpacaPaperBroker(Database(str(tmp_path / "cp.sqlite3")),
                          {"key": "FIXTURE", "secret": "FIXTURE"}, enabled=True)
    with pytest.raises(ValueError, match="paper_credentials_must_not_enter_python"):
        AlpacaPaperBroker(Database(str(tmp_path / "cp2.sqlite3")),
                          {"key": "FIXTURE", "secret": "FIXTURE"},
                          enabled=True, gateway=True)
