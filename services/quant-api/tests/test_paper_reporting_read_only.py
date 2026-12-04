"""Report GETs never create or repair the canonical paper ledger."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.paper_execution import initialize_paper_account


@pytest.mark.parametrize("route", ["counterparties", "surveillance"])
def test_report_does_not_create_uninitialized_book(tmp_path, monkeypatch, route):
    path = tmp_path / "not-created" / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))

    response = TestClient(app).get(
        f"/paper/execution/{route}", params={"as_of": "2026-11-23T15:00:00+00:00"}
    )

    assert response.status_code == 200
    assert response.json()["state"] == "unavailable"
    assert response.json()["reason"] == "account_not_initialized"
    assert response.json()["live_execution"] is False
    assert not path.parent.exists()


@pytest.mark.parametrize("route", ["counterparties", "surveillance"])
@pytest.mark.parametrize("original", [b"", b"not a sqlite database"])
def test_report_leaves_unreadable_or_incomplete_book_untouched(
    tmp_path, monkeypatch, route, original,
):
    path = tmp_path / "paper.sqlite3"
    path.write_bytes(original)
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))

    response = TestClient(app).get(
        f"/paper/execution/{route}", params={"as_of": "2026-11-23T15:00:00+00:00"}
    )

    assert response.status_code == 200
    assert response.json()["state"] == "unavailable"
    assert response.json()["reason"] == "ledger_unavailable"
    assert response.json()["live_execution"] is False
    assert path.read_bytes() == original

@pytest.mark.parametrize(("route", "state"), [
    ("counterparties", "ready"), ("surveillance", "reviewed"),
])
def test_report_does_not_change_initialized_book(tmp_path, monkeypatch, route, state):
    path = tmp_path / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))
    initialize_paper_account("1000")
    original = path.read_bytes()

    response = TestClient(app).get(
        f"/paper/execution/{route}", params={"as_of": "2026-11-23T15:00:00+00:00"}
    )

    assert response.status_code == 200
    assert response.json()["state"] == state
    assert response.json()["live_execution"] is False
    assert path.read_bytes() == original
