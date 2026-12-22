"""#364: no-import default enforced; both import options safe and gated."""
import hashlib
import os
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api import admin_centre, durable_paper_ledger as legacy
from osiris_api import legacy_paper_import as importer
from osiris_api import paper_execution as execution

DECISION = "decision-364-test"
NOW = "2026-12-22T00:00:00+00:00"


@pytest.fixture
def ledgers(tmp_path, monkeypatch):
    legacy_path = tmp_path / "legacy.sqlite3"
    canonical_path = tmp_path / "canonical.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(legacy_path))
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB", raising=False)
    monkeypatch.delenv(importer.DECISION_ENV, raising=False)
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    legacy.initialize_account("10000")
    legacy.synthetic_fill("buy-1", "BTC", "BUY", "2", "100", "1")
    legacy.synthetic_fill("sell-1", "BTC", "SELL", "1", "120", "1")
    legacy.synthetic_fill("buy-2", "ETH", "BUY", "3", "10", "0")
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(canonical_path))
    return legacy_path, canonical_path


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def apply(path, option="full_history", **overrides):
    args = {
        "option": option, "decision_id": DECISION,
        "expected_source_sha256": sha(path),
        "confirm": importer.CONFIRM_LITERAL, "imported_at": NOW,
    }
    args.update(overrides)
    return importer.apply_legacy_import(str(path), **args)


# --- no-import default / freeze / aliasing ---------------------------------

def test_legacy_writes_frozen_once_canonical_configured(ledgers):
    with pytest.raises(ValueError, match="legacy_ledger_frozen"):
        legacy.synthetic_fill("late", "BTC", "BUY", "1", "1")
    with pytest.raises(ValueError, match="legacy_ledger_frozen"):
        legacy.initialize_account("5")


def test_same_file_aliasing_refused_everywhere(ledgers, monkeypatch):
    legacy_path, _ = ledgers
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(legacy_path))
    with pytest.raises(ValueError, match="alias_same_file"):
        execution.initialize_paper_account("1000")
    with pytest.raises(ValueError, match="alias_same_file"):
        execution.execution_status(read_only=True)
    with pytest.raises(ValueError, match="alias_same_file"):
        legacy.snapshot()
    admin = admin_centre.paper_status()
    assert admin["source_ledger"] == "canonical_execution"
    assert admin["cash"] is None
    assert admin["reconciliation"]["passed"] is False


def test_symlink_aliasing_refused(ledgers, tmp_path, monkeypatch):
    legacy_path, _ = ledgers
    link = tmp_path / "link.sqlite3"
    link.symlink_to(legacy_path)
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(link))
    with pytest.raises(ValueError, match="alias_same_file"):
        execution.initialize_paper_account("1000")


def test_canonical_init_refuses_legacy_file_not_configured_as_legacy(
        ledgers, tmp_path, monkeypatch):
    legacy_path, _ = ledgers
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(tmp_path / "other.sqlite3"))
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(legacy_path))
    before = legacy_path.read_bytes()
    with pytest.raises(ValueError, match="legacy_ledger_file_refused"):
        execution.initialize_paper_account("1000")
    assert legacy_path.read_bytes() == before


def test_legacy_snapshot_read_only_and_creates_nothing(tmp_path, monkeypatch):
    missing = tmp_path / "absent" / "legacy.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(missing))
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB", raising=False)
    snap = legacy.snapshot()
    assert snap["initialized"] is False
    assert snap["reconciliation"]["passed"] is False
    assert not missing.exists() and not missing.parent.exists()
    admin = admin_centre.paper_status()
    assert admin["source_ledger"] == "legacy_synthetic"
    assert admin["cash"] is None and not missing.exists()


@pytest.mark.parametrize("corruption", [
    "UPDATE paper_account SET cash='1'",
    "UPDATE paper_account SET cash='999999'",  # origin-recorded: tamper detected
    "UPDATE paper_account SET realized_pnl='88888'",
    "UPDATE paper_positions SET quantity='-5'",
    "UPDATE paper_positions SET average_cost='NaN'",
    "INSERT INTO paper_fills VALUES('bad','BTC','HOLD','1','1','0','0','2026-01-01 00:00:00')",
    "DELETE FROM paper_fills WHERE key='sell-1'",
])
def test_corrupt_legacy_withheld_not_displayed(ledgers, corruption):
    legacy_path, _ = ledgers
    with sqlite3.connect(legacy_path) as db:
        db.execute(corruption)
    with pytest.raises(ValueError, match="legacy_ledger_corrupt"):
        legacy.snapshot()
    admin = admin_centre.paper_status()
    # Canonical is configured but uninitialized: still no legacy fallback.
    assert admin["source_ledger"] == "canonical_execution"
    assert admin["cash"] is None


def test_corrupt_legacy_admin_and_risk_fail_closed(ledgers, monkeypatch):
    legacy_path, _ = ledgers
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB")
    with sqlite3.connect(legacy_path) as db:
        db.execute("UPDATE paper_account SET cash='999999'")
    admin = admin_centre.paper_status()
    assert admin["source_ledger"] == "legacy_synthetic"
    assert admin["cash"] is None and admin["positions"] is None
    assert admin["pnl"] is None and admin["fill_count"] is None
    assert admin["reconciliation"]["passed"] is False
    risk = admin_centre.risk_status(paper=admin)
    assert any(f["kind"] == "paper_reconciliation_failed" and f["key"] == "legacy"
               for f in risk["flags"])
    view = admin_centre._paper_operational_view(admin, allowed=True)
    assert view["status"] == "reconciliation_unavailable"
    assert view["cash"] is None


def test_healthy_legacy_reports_reconciliation(ledgers, monkeypatch):
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB")
    admin = admin_centre.paper_status()
    assert admin["reconciliation"] == {"passed": True, "breaks": [], "warnings": []}
    assert admin["cash"] == "9888"  # 10000-201+119-30
    assert admin["pnl"]["realized"] == "18.5"


def test_legacy_initialize_http_requires_synthetic_enablement(
        tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(tmp_path / "legacy.sqlite3"))
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB", raising=False)
    monkeypatch.delenv("OSIRIS_ENABLE_SYNTHETIC_FILLS", raising=False)
    app = FastAPI()
    app.include_router(legacy.router)
    client = TestClient(app)
    assert client.post("/paper/ledger/initialize",
                       json={"initial_cash": "1000"}).status_code == 403
    assert not (tmp_path / "legacy.sqlite3").exists()


# --- dry-run plan -----------------------------------------------------------

def test_plan_is_read_only_and_exact(ledgers):
    legacy_path, canonical_path = ledgers
    before = legacy_path.read_bytes()
    plan = importer.plan_legacy_import(str(legacy_path), option="full_history")
    assert plan["source_sha256"] == sha(legacy_path)
    assert plan["projected_initial_cash"] == "10000"
    assert plan["projected_cash"] == "9888"
    assert plan["projected_realized_pnl"] == "18.5"
    assert plan["applicable"] is True and plan["already_imported"] is False
    assert plan["live_trading_authorized"] is False
    assert legacy_path.read_bytes() == before
    assert not canonical_path.exists()


def test_plan_opening_balances_labels_discontinuity(ledgers):
    legacy_path, _ = ledgers
    plan = importer.plan_legacy_import(str(legacy_path), option="opening_balances")
    assert plan["projected_cash"] == "9888"
    assert plan["projected_realized_pnl"] == "0"
    assert plan["realized_pnl_discontinuous"] is True
    # initial = cash + cost basis (1 BTC @100.5 + 3 ETH @10)
    assert plan["projected_initial_cash"] == "10018.5"


# --- apply gates --------------------------------------------------------------

def test_apply_refused_without_decision_env(ledgers):
    legacy_path, canonical_path = ledgers
    with pytest.raises(ValueError, match="legacy_import_not_authorized"):
        apply(legacy_path)
    assert not canonical_path.exists()


@pytest.mark.parametrize("overrides,match", [
    ({"decision_id": "other-decision"}, "not_authorized"),
    ({"confirm": "yes"}, "confirmation_required"),
    ({"expected_source_sha256": "0" * 64}, "source_hash_mismatch"),
    ({"imported_at": "not-a-time"}, "timestamp_invalid"),
])
def test_apply_gates_fail_closed(ledgers, monkeypatch, overrides, match):
    legacy_path, canonical_path = ledgers
    monkeypatch.setenv(importer.DECISION_ENV, DECISION)
    with pytest.raises(ValueError, match=match):
        apply(legacy_path, **overrides)
    assert not canonical_path.exists()


def test_full_history_import_reconciles_and_labels(ledgers, monkeypatch):
    legacy_path, _ = ledgers
    monkeypatch.setenv(importer.DECISION_ENV, DECISION)
    before = legacy_path.read_bytes()
    result = apply(legacy_path)
    assert result["status"] == "imported" and result["rows_written"] == 3
    assert legacy_path.read_bytes() == before
    assert execution.reconcile()["passed"] is True
    snap = execution.snapshot()
    assert snap["cash"] == "9888" and snap["realized_pnl"] == "18.5"
    assert snap["fill_count"] == 3
    assert {p["symbol"] for p in snap["positions"]} == {"BTC", "ETH"}
    import json as _json
    decided = [_json.loads(r["payload"]) for r in snap["audit"]
               if r["event"] == "order_decided"]
    assert decided and all(p["reason"] == "legacy_import" for p in decided)
    assert all(p["limits_evaluated"] is False for p in decided)
    assert all(o["client_order_id"].startswith("legacy-import-")
               for o in snap["orders"])
    events = [row["event"] for row in snap["audit"]]
    assert "legacy_import_completed" in events
    admin = admin_centre.paper_status()
    assert admin["source_ledger"] == "canonical_execution"
    assert admin["cash"] == "9888"
    assert admin["reconciliation"]["passed"] is True
    assert admin["live_trading_authorized"] is False


def test_reapply_is_idempotent_noop(ledgers, monkeypatch):
    legacy_path, canonical_path = ledgers
    monkeypatch.setenv(importer.DECISION_ENV, DECISION)
    apply(legacy_path)
    before = canonical_path.read_bytes()
    again = apply(legacy_path)
    assert again["status"] == "already_imported"
    assert again["rows_written"] == 0
    assert canonical_path.read_bytes() == before
    assert execution.snapshot()["fill_count"] == 3


def test_import_never_merges_into_initialized_canonical(ledgers, monkeypatch):
    legacy_path, _ = ledgers
    execution.initialize_paper_account("500")
    monkeypatch.setenv(importer.DECISION_ENV, DECISION)
    plan = importer.plan_legacy_import(str(legacy_path), option="full_history")
    assert plan["applicable"] is False
    with pytest.raises(ValueError, match="already_initialized"):
        apply(legacy_path)
    assert execution.snapshot()["cash"] == "500"


def test_opening_balances_import_reconciles(ledgers, monkeypatch):
    legacy_path, _ = ledgers
    monkeypatch.setenv(importer.DECISION_ENV, DECISION)
    result = apply(legacy_path, option="opening_balances")
    assert result["status"] == "imported" and result["rows_written"] == 2
    assert execution.reconcile()["passed"] is True
    snap = execution.snapshot()
    assert snap["cash"] == "9888" and snap["realized_pnl"] == "0"
    assert snap["initial_cash"] == "10018.5"
    assert {p["symbol"]: p["quantity"] for p in snap["positions"]} == {
        "BTC": "1", "ETH": "3"}


def test_corrupt_source_quarantined(ledgers, monkeypatch):
    legacy_path, canonical_path = ledgers
    with sqlite3.connect(legacy_path) as db:
        db.execute("UPDATE paper_account SET cash='1'")
    monkeypatch.setenv(importer.DECISION_ENV, DECISION)
    with pytest.raises(ValueError, match="legacy_ledger_corrupt"):
        importer.plan_legacy_import(str(legacy_path), option="full_history")
    with pytest.raises(ValueError, match="legacy_ledger_corrupt"):
        apply(legacy_path)
    assert not canonical_path.exists()


def test_no_http_route_for_import():
    from osiris_api.main import app
    paths = {getattr(route, "path", "") for route in app.routes}
    assert not any("legacy" in path and "import" in path for path in paths)
    assert os.getenv(importer.DECISION_ENV) is None
