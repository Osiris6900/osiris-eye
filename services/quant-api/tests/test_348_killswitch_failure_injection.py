"""#348/T16 kill-switch failure injection: every failure fails closed.

Covers the gaps between the existing suites: an explicitly engaged
operator switch must block broker *approval* (not only internal fills),
a failing risk service / audit write / ledger must never approve or
release, and release RBAC must fail closed on malformed admin config
and on authenticated roles without ``activate_kill_switch``.
PAPER-ONLY: nothing here authorizes live trading.
"""
import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from osiris_api import paper_execution
from osiris_api.main import app
from osiris_api.paper_execution import (
    apply_paper_fill,
    authorize_paper_submission,
    initialize_paper_account,
    mark_to_market,
    set_kill_switch,
    snapshot,
    submit_paper_order,
)

NOW = "2026-11-11T16:00:00+00:00"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "exec.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    initialize_paper_account("100000")
    return tmp_path


def _order(key, **extra):
    return submit_paper_order(
        client_order_id=key, symbol="BTC", side="BUY", quantity="1",
        price="100", observed_at=NOW, now=NOW, **extra)


def _authorize(key="auth-1"):
    return authorize_paper_submission(
        client_order_id=key, symbol="BTC", side="BUY",
        quantity=Decimal("1"), price=Decimal("100"))


def test_env_engaged_blocks_broker_approval_not_only_fills(db, monkeypatch):
    stamp = datetime.now(timezone.utc).isoformat()
    mark_to_market({"BTC": "100"}, observed_at=stamp, now=stamp)
    assert _authorize("before")["approved"] is True
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "engaged")
    decision = _authorize("during")
    assert decision["approved"] is False
    assert decision["reason"] == "kill_switch_active"
    assert decision["inputs"]["kill_switch_active"] is True
    assert decision["inputs"]["persisted_kill_switch"] is False
    assert decision["live_execution"] is False
    assert decision["broker_order_submitted"] is False
    # Garbage values fail closed on the approval path too.
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "banana")
    assert _authorize("garbage")["approved"] is False
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    assert _authorize("after")["approved"] is True


def test_engaged_blocks_working_fill_and_new_approval(db, monkeypatch):
    assert _order("working", working=True)["status"] == "accepted"
    set_kill_switch(True)
    with pytest.raises(ValueError, match="kill_switch_active"):
        apply_paper_fill(client_order_id="working", client_fill_id="f1",
                         quantity="1", observed_at=NOW, now=NOW)
    assert _order("new")["status"] == "risk_rejected"
    assert snapshot()["fill_count"] == 0
    assert snapshot()["kill_switch_active"] is True


@pytest.mark.parametrize("available", [False, None, 0, 1, "yes"])
def test_risk_service_not_literal_true_rejects(db, available):
    rejected = _order(f"risk-{available!r}", risk_service_available=available)
    assert rejected["status"] == "risk_rejected"
    assert rejected["reason"] == "risk_service_unavailable"
    assert snapshot()["fill_count"] == 0


def test_risk_check_exception_rejects_order_and_approval(db, monkeypatch):
    def explode(**kwargs):
        raise RuntimeError("risk service down")

    monkeypatch.setattr(paper_execution, "check_execution", explode)
    rejected = _order("explode")
    assert rejected["status"] == "risk_rejected"
    assert rejected["reason"] == "risk_service_unavailable"
    decision = _authorize("explode-auth")
    assert decision["approved"] is False
    assert decision["reason"] == "risk_service_unavailable"
    assert snapshot()["fill_count"] == 0


def test_audit_failure_during_release_keeps_switch_engaged(db, monkeypatch):
    set_kill_switch(True)
    original = paper_execution._append_audit

    def failing_audit(*args, **kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(paper_execution, "_append_audit", failing_audit)
    with pytest.raises(RuntimeError, match="audit store down"):
        set_kill_switch(False)
    monkeypatch.setattr(paper_execution, "_append_audit", original)
    # The failed release rolled back: still engaged, orders still blocked.
    assert snapshot()["kill_switch_active"] is True
    assert _order("still-blocked")["reason"] == "kill_switch_active"
    assert snapshot()["fill_count"] == 0
    # Once the audit store recovers the release succeeds normally.
    assert set_kill_switch(False)["kill_switch_active"] is False
    assert _order("released")["status"] == "filled"


def test_audit_failure_during_engage_is_not_silent(db, monkeypatch):
    original = paper_execution._append_audit
    monkeypatch.setattr(
        paper_execution, "_append_audit",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit down")))
    with pytest.raises(RuntimeError, match="audit down"):
        set_kill_switch(True)
    monkeypatch.setattr(paper_execution, "_append_audit", original)
    # No partial state: the persisted switch is exactly as before and a
    # retry engages cleanly (the failure is loud, never a fake engage).
    assert snapshot()["kill_switch_active"] is False
    assert set_kill_switch(True)["kill_switch_active"] is True
    assert _order("blocked")["reason"] == "kill_switch_active"


def test_ledger_unavailable_never_approves(db, monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path))  # a directory
    decision = _authorize("no-ledger")
    assert decision["approved"] is False
    assert decision["reason"] == "risk_service_unavailable"
    assert decision["live_execution"] is False
    with pytest.raises((sqlite3.Error, ValueError, OSError)):
        _order("no-ledger-order")
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB")
    assert _authorize("unconfigured")["approved"] is False


TOKENS = {
    "operator": "operator-token-123456",
    "security_admin": "security-token-123456",
    "risk_officer": "risk-token-12345",
}


def _client(tmp_path, monkeypatch, admin_tokens):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "exec.sqlite3"))
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    if admin_tokens is None:
        monkeypatch.delenv("OSIRIS_ADMIN_TOKENS", raising=False)
    else:
        monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", admin_tokens)
    initialize_paper_account("1000")
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/paper/execution/kill-switch",
                       json={"active": True}).status_code == 200
    return client


def _release(client, token):
    return client.post(
        "/paper/execution/kill-switch", json={"active": False},
        headers={"X-Osiris-Admin-Authorization": f"Bearer {token}"})


@pytest.mark.parametrize("admin_tokens", [
    "{not json",
    json.dumps(["risk_officer"]),
    json.dumps({"superuser": "superuser-token-123456"}),
    json.dumps({"risk_officer": "short"}),
    json.dumps({"risk_officer": "shared-token-1234567",
                "viewer": "shared-token-1234567"}),
    None,
])
def test_release_fails_closed_on_malformed_admin_config(
        tmp_path, monkeypatch, admin_tokens):
    client = _client(tmp_path, monkeypatch, admin_tokens)
    denied = _release(client, TOKENS["risk_officer"])
    assert denied.status_code == 503
    assert snapshot()["kill_switch_active"] is True


@pytest.mark.parametrize("role", ["operator", "security_admin"])
def test_release_denied_for_roles_without_kill_permission(
        tmp_path, monkeypatch, role):
    client = _client(tmp_path, monkeypatch, json.dumps(TOKENS))
    denied = _release(client, TOKENS[role])
    assert denied.status_code == 403
    assert snapshot()["kill_switch_active"] is True
    released = _release(client, TOKENS["risk_officer"])
    assert released.status_code == 200
    assert snapshot()["kill_switch_active"] is False
    assert released.json()["live_execution"] is False
