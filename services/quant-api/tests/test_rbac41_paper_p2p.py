"""Backend role-RBAC for the paper/P2P shared-token read routes.

Paper execution (16 GETs) plus the legacy ledger snapshot expose paper
cash, positions, P&L and reconciliation state, so they require the
control-plane ``research-read`` scope exactly like the #809 paper
pipeline status: anonymous/shared-token 401, viewer 403 (before query
validation), analyst 200, unconfigured RBAC 503 (fail closed).

The P2P registry reads (2 GETs) expose peer identity state, so they
require the ``operations`` scope: only an MFA session for
operator/security_admin reads them; a role token alone gets 403
``mfa_session_required``.

POSTs sharing these paths (broker-reconcile, reconciliation-report,
events ack, p2p challenge) keep the shared-token contract.
Paper-only throughout: nothing here authorizes live trading.
"""
import base64
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from osiris_api.control_plane.identity import totp
from osiris_api.main import app
from osiris_api.paper_execution import initialize_paper_account
from osiris_api.risk import RiskLimits

VIEWER = {"Authorization": "Bearer " + "fixture-viewer-token-rbac41"}
ANALYST = {"Authorization": "Bearer " + "fixture-analyst-token-rbac41"}
OPERATOR = {"Authorization": "Bearer " + "fixture-operator-token-rbac41"}
SECURITY = {"Authorization": "Bearer " + "fixture-security-token-rbac41"}
SHARED = {"Authorization": "Bearer " + "fixture-shared-api-token-rbac41"}
AS_OF = "2026-11-23T04:30:00+00:00"

PAPER_GETS = [
    ("/paper/execution/snapshot", None),
    ("/paper/execution/capital", {"as_of": AS_OF}),
    ("/paper/execution/collateral", {"as_of": AS_OF}),
    ("/paper/execution/counterparties", {"as_of": AS_OF}),
    ("/paper/execution/asset-exposure", {"as_of": AS_OF}),
    ("/paper/execution/strategy-pnl", None),
    ("/paper/execution/attribution", {"as_of": AS_OF}),
    ("/paper/execution/reconcile", None),
    ("/paper/execution/reconciliation-report", None),
    ("/paper/execution/broker-reconcile", None),
    ("/paper/execution/market-data-quality", None),
    ("/paper/execution/surveillance", None),
    ("/paper/execution/event-bus", None),
    ("/paper/execution/events/paper.orders", {"consumer": "rbac41"}),
    ("/paper/execution/events/paper.orders/replay", {"consumer": "rbac41"}),
    ("/paper/execution/routes", None),
    ("/paper/ledger/snapshot", None),
]
P2P_GETS = ["/p2p/status", "/p2p/nodes"]


@pytest.fixture
def rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.setenv("OSIRIS_API_TOKEN", "fixture-shared-api-token-rbac41")
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY",
                       base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB",
                       str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH",
                       str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-rbac41",
        "analyst": "fixture-analyst-token-rbac41",
        "operator": "fixture-operator-token-rbac41",
        "security_admin": "fixture-security-token-rbac41",
    }))
    initialize_paper_account("100000", RiskLimits(
        max_order_notional=100_000, max_position_notional=100_000,
        max_daily_loss=100_000, max_gross_exposure=100_000))
    return TestClient(app, raise_server_exceptions=False)


def _session(client, role_headers):
    seed = client.post(
        "/control-plane/auth/enroll", headers=role_headers).json()["secret"]
    login = client.post("/control-plane/auth/login", headers=role_headers,
                        json={"code": totp(seed, int(time.time() // 30))})
    assert login.status_code == 200, login.text
    return {"Authorization": "Session " + login.json()["session_token"]}


@pytest.mark.parametrize("path,params", PAPER_GETS)
def test_paper_gets_require_research_read(rbac, path, params):
    assert rbac.get(path, params=params).status_code == 401
    assert rbac.get(path, params=params, headers=SHARED).status_code == 401
    assert rbac.get(path, params=params, headers=VIEWER).status_code == 403
    result = rbac.get(path, params=params, headers=ANALYST)
    assert result.status_code == 200, (path, result.text)
    body = result.json()
    if isinstance(body, dict):
        assert body.get("live_trading_authorized") is not True


def test_paper_viewer_denied_before_validation(rbac):
    # Missing required query params must not turn a denial into a 422
    # that leaks the parameter contract.
    assert rbac.get("/paper/execution/capital", headers=VIEWER).status_code == 403
    assert rbac.get("/paper/execution/events/paper.orders").status_code == 401
    assert rbac.get(
        "/paper/execution/events/paper.orders", headers=VIEWER).status_code == 403


def test_paper_gets_fail_closed_when_rbac_unconfigured(rbac, monkeypatch):
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    for path in ("/paper/execution/snapshot", "/paper/ledger/snapshot"):
        assert rbac.get(path, headers=ANALYST).status_code == 503
        assert rbac.get(path).status_code == 503
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(
        {"analyst": "fixture-analyst-token-rbac41"}))
    monkeypatch.delenv("OSIRIS_CONTROL_DB")
    assert rbac.get(
        "/paper/execution/snapshot", headers=ANALYST).status_code == 503


@pytest.mark.parametrize("path", P2P_GETS)
def test_p2p_gets_require_operations_mfa_session(rbac, path):
    assert rbac.get(path).status_code == 401
    assert rbac.get(path, headers=SHARED).status_code == 401
    for role in (VIEWER, ANALYST, OPERATOR, SECURITY):
        denied = rbac.get(path, headers=role)
        assert denied.status_code == 403, (path, denied.text)
        assert denied.json()["detail"] == "mfa_session_required"
    # A viewer MFA session still lacks the operations scope.
    viewer_session = _session(rbac, VIEWER)
    denied = rbac.get(path, headers=viewer_session)
    assert denied.status_code == 403
    assert denied.json()["detail"] == "permission_denied"
    for role in (OPERATOR, SECURITY):
        result = rbac.get(path, headers=_session(rbac, role))
        assert result.status_code == 200, (path, result.text)
        assert result.json()["live_execution"] is False


def test_p2p_gets_fail_closed_when_rbac_unconfigured(rbac, monkeypatch):
    session = _session(rbac, OPERATOR)
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    for path in P2P_GETS:
        assert rbac.get(path, headers=session).status_code == 503
        assert rbac.get(path).status_code == 503


def test_posts_sharing_rbac_paths_keep_shared_token_contract(rbac):
    # Method-aware exemption: POSTs are not exempted by the GET RBAC.
    for path, body in [
        ("/paper/execution/broker-reconcile", {}),
        ("/paper/execution/reconciliation-report", None),
        ("/paper/execution/events/paper.orders/ack",
         {"consumer_id": "rbac41", "seq": 1}),
        ("/p2p/challenge", None),
    ]:
        assert rbac.post(path, json=body).status_code == 401, path
        assert rbac.post(path, json=body, headers=ANALYST).status_code == 401, path
        assert rbac.post(path, json=body, headers=SHARED).status_code != 401, path
