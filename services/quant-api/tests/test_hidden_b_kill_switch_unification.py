"""Explicit OSIRIS_PAPER_KILL_SWITCH engage must halt actual paper fills.

Regression: the env switch gated only the paper-signal / integration-gate
approval endpoints; paper-execution orders, working fills, the pipeline
context and durable-ledger synthetic fills never consulted it.
"""
import pytest

from osiris_api.durable_paper_ledger import initialize_account, synthetic_fill
from osiris_api.paper_execution import (
    apply_paper_fill,
    execution_context,
    initialize_paper_account,
    snapshot,
    submit_paper_order,
)
from osiris_api.paper_kill_switch import (
    paper_kill_switch_engaged,
    paper_kill_switch_explicitly_engaged,
)

NOW = "2026-11-11T16:00:00+00:00"


@pytest.mark.parametrize("value,approval,execution", [
    (None, True, False),          # unset: approvals blocked, legacy execution
    ("", True, False),
    ("disengaged", False, False),
    ("off", False, False),
    ("false", False, False),
    ("0", False, False),
    ("engaged", True, True),
    ("on", True, True),
    ("true", True, True),
    ("1", True, True),
    ("banana", True, True),       # garbage fails closed on both readings
    (" ENGAGED ", True, True),
])
def test_kill_switch_readings(monkeypatch, value, approval, execution):
    if value is None:
        monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    else:
        monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", value)
    assert paper_kill_switch_engaged() is approval
    assert paper_kill_switch_explicitly_engaged() is execution


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "exec.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    initialize_paper_account("1000")
    return tmp_path


def _order(key, **extra):
    return submit_paper_order(
        client_order_id=key, symbol="BTC", side="BUY", quantity="1",
        price="100", observed_at=NOW, now=NOW, **extra)


def test_explicit_engage_rejects_new_orders_and_context(db, monkeypatch):
    assert _order("before")["status"] == "filled"
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "engaged")
    rejected = _order("during")
    assert rejected["status"] == "risk_rejected"
    assert rejected["reason"] == "kill_switch_active"
    assert execution_context(symbol="BTC", price="100", now=NOW)[
        "kill_switch_active"] is True
    assert snapshot()["fill_count"] == 1
    # Disengaging server-side restores the account-switch-only default.
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    assert _order("after")["status"] == "filled"


def test_explicit_engage_blocks_working_fill(db, monkeypatch):
    assert _order("working", working=True)["status"] == "accepted"
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "on")
    with pytest.raises(ValueError, match="kill_switch_active"):
        apply_paper_fill(client_order_id="working", client_fill_id="f1",
                         quantity="1", observed_at=NOW, now=NOW)
    assert snapshot()["fill_count"] == 0


def test_explicit_engage_blocks_synthetic_fill(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(tmp_path / "ledger.sqlite3"))
    # Earlier suites may leak the canonical execution DB env; the legacy
    # ledger is frozen while it is configured, so isolate this test.
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB", raising=False)
    initialize_account("1000")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "engaged")
    with pytest.raises(ValueError, match="kill_switch_active"):
        synthetic_fill("k1", "BTC", "BUY", "1", "100")
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH")
    assert synthetic_fill("k1", "BTC", "BUY", "1", "100")["status"] == "synthetic_fill"
