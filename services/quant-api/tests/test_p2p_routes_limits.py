"""HTTP behavior for bounded identity enrollment, using isolated registry state.

Status/nodes GETs require the operations scope (MFA session for
operator/security_admin); challenge/enroll POSTs keep their contract.
"""
import base64
import json
import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import osiris_api.p2p_identity as identity
import osiris_api.p2p_routes as routes
from osiris_api.control_plane.api import router as control_plane_router
from osiris_api.control_plane.identity import totp
from p2p_client_fixture import generate_node_identity, sign_enrollment_challenge


@pytest.fixture
def registry_client(tmp_path, monkeypatch):
    registry = identity.P2PIdentityRegistry(str(tmp_path / "identity.sqlite3"))
    monkeypatch.setattr(routes, "identity_registry", registry)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY",
                       base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(
        {"operator": "fixture-operator-token-rbac41"}))
    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(control_plane_router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield registry, client


def operator_session(client):
    """Real MFA session: enroll TOTP, log in, return Session header."""
    role = {"Authorization": "Bearer " + "fixture-operator-token-rbac41"}
    # A bare role token is not enough for operations scope.
    assert client.get("/p2p/status", headers=role).status_code == 403
    seed = client.post("/control-plane/auth/enroll", headers=role).json()["secret"]
    login = client.post("/control-plane/auth/login", headers=role,
                        json={"code": totp(seed, int(time.time() // 30))})
    assert login.status_code == 200, login.text
    return {"Authorization": "Session " + login.json()["session_token"]}


def enrollment_payload(client):
    node = generate_node_identity()
    challenge = client.post("/p2p/challenge").json()
    return {
        "public_key": node["public_key"],
        "signature": sign_enrollment_challenge(
            node["private_key"], challenge["challenge_id"], challenge["nonce"], node["node_id"]
        ),
        "challenge_id": challenge["challenge_id"],
    }


def test_challenge_exhaustion_returns_retryable_429(registry_client, monkeypatch):
    _, client = registry_client
    monkeypatch.setattr(identity, "MAX_ACTIVE_CHALLENGES", 1)
    assert client.post("/p2p/challenge").status_code == 200
    response = client.post("/p2p/challenge")
    assert response.status_code == 429
    assert response.headers["retry-after"] == "300"
    assert response.json() == {"detail": "challenge_capacity_exceeded"}


def test_enrollment_capacity_returns_429_without_consuming_challenge(registry_client, monkeypatch):
    registry, client = registry_client
    monkeypatch.setattr(identity, "MAX_ENROLLED_NODES", 0)
    payload = enrollment_payload(client)
    response = client.post("/p2p/enroll", json=payload)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "300"
    assert response.json() == {"detail": "node_registry_capacity_exceeded"}
    monkeypatch.setattr(identity, "MAX_ENROLLED_NODES", 1)
    assert client.post("/p2p/enroll", json=payload).status_code == 200
    assert registry.status()["node_count"] == 1


def test_used_enrollment_challenge_is_client_error(registry_client):
    _, client = registry_client
    payload = enrollment_payload(client)
    assert client.post("/p2p/enroll", json=payload).status_code == 200
    response = client.post("/p2p/enroll", json=payload)
    assert response.status_code == 422
    assert response.json() == {"detail": "challenge_missing_or_already_used"}


@pytest.mark.parametrize("endpoint,method", [
    ("/p2p/challenge", "create_challenge"), ("/p2p/enroll", "enroll"),
])
def test_unexpected_registry_value_error_hides_internal_details(registry_client, monkeypatch, endpoint, method):
    registry, client = registry_client
    payload = enrollment_payload(client) if method == "enroll" else None

    def fail(*args):
        raise ValueError("database /private/operator/identity.sqlite3 contains internal details")

    monkeypatch.setattr(registry, method, fail)
    response = client.post(endpoint, json=payload)
    assert response.status_code == 500
    assert response.json() == {"detail": "identity_registry_error"}
    assert "/private/operator" not in response.text


def test_invalid_request_and_node_listing_preserve_research_boundary(registry_client):
    _, client = registry_client
    assert client.post("/p2p/enroll", json={}).status_code == 422
    assert client.get("/p2p/nodes").status_code == 401
    session = operator_session(client)
    assert client.get("/p2p/nodes", headers=session).json() == {
        "nodes": [], "live_execution": False}
    assert client.get(
        "/p2p/status", headers=session).json()["live_execution"] is False
