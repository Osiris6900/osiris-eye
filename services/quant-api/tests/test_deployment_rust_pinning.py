"""Deployment pinning: build/pin/REQUIRED=1 enforcement, fail closed.

Covers scripts/pin_rust_verifiers.py + config/rust_verifier_bridges.json:
registry drift vs the real bridge modules, pin->check roundtrip, and
every preflight refusal (missing binary, digest mismatch, REQUIRED!=1,
missing extra env, placeholder example, live-trading registry).
Paper-only: live_trading_authorized is always False.
"""
import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "pin_rust_verifiers", ROOT / "scripts" / "pin_rust_verifiers.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load_tool()
REGISTRY = tool.load_registry()


def fake_bin_dir(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for bridge in REGISTRY["bridges"]:
        path = bin_dir / bridge["binary"]
        path.write_bytes(f"fake-{bridge['binary']}".encode())
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def pinned_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_BROKER_CREDENTIAL_FILE",
                       "/opt/osiris/paper-credential")
    monkeypatch.setenv("OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR",
                       "/opt/osiris/gateway-state")
    return tool.pin_env(REGISTRY, fake_bin_dir(tmp_path))


def test_registry_covers_every_bridge_module_env():
    # Drift guard: every *_REQUIRED env in the bridge modules is pinned.
    import re
    found = set()
    for module in (ROOT / "services/quant-api/src/osiris_api").glob("*.py"):
        found.update(re.findall(
            r'"(OSIRIS_[A-Z0-9_]+_REQUIRED)"',
            module.read_text(encoding="utf-8")))
    registered = {b["required_env"] for b in REGISTRY["bridges"]}
    assert found == registered, (found ^ registered)
    assert REGISTRY["live_trading_authorized"] is False
    assert len(REGISTRY["bridges"]) == 11


def test_pin_then_check_roundtrip(tmp_path, monkeypatch):
    env = pinned_env(tmp_path, monkeypatch)
    for bridge in REGISTRY["bridges"]:
        assert env[bridge["required_env"]] == "1"
        assert len(env[bridge["sha256_env"]]) == 64
    report = tool.check_env(REGISTRY, env)
    assert report["ready"] is True, report["failures"]
    assert report["live_trading_authorized"] is False


def test_env_file_roundtrip_and_permissions(tmp_path, monkeypatch):
    env = pinned_env(tmp_path, monkeypatch)
    out = tmp_path / "rust_verifiers.env"
    tool.write_env_file(out, env)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert tool.parse_env_file(out) == env
    with pytest.raises(tool.PinError):
        tool.write_env_file(out, env)  # no silent overwrite
    tool.write_env_file(out, env, force=True)


def test_check_fails_closed_on_every_gap(tmp_path, monkeypatch):
    env = pinned_env(tmp_path, monkeypatch)
    bridge = REGISTRY["bridges"][0]

    def failures(mutated):
        report = tool.check_env(REGISTRY, mutated)
        assert report["ready"] is False
        assert report["live_trading_authorized"] is False
        return report["failures"]

    assert any("required_not_1" in f for f in failures(
        {**env, bridge["required_env"]: "0"}))
    assert any("required_not_1" in f for f in failures(
        {k: v for k, v in env.items() if k != bridge["required_env"]}))
    assert any("sha256_env_invalid" in f for f in failures(
        {**env, bridge["sha256_env"]: "REPLACE_WITH_PINNED_SHA256"}))
    assert any("binary_digest_mismatch" in f for f in failures(
        {**env, bridge["sha256_env"]: "b" * 64}))
    assert any("binary_missing" in f for f in failures(
        {**env, bridge["bin_env"]: str(tmp_path / "gone")}))
    assert any("extra_env_missing" in f for f in failures(
        {k: v for k, v in env.items()
         if k != "OSIRIS_PAPER_BROKER_CREDENTIAL_FILE"}))


def test_pin_refuses_missing_or_symlinked_binary(tmp_path):
    bin_dir = fake_bin_dir(tmp_path)
    (bin_dir / REGISTRY["bridges"][0]["binary"]).unlink()
    with pytest.raises(tool.PinError):
        tool.pin_env(REGISTRY, bin_dir)
    target = bin_dir / REGISTRY["bridges"][1]["binary"]
    link = bin_dir / REGISTRY["bridges"][0]["binary"]
    link.symlink_to(target)
    with pytest.raises(tool.PinError):
        tool.pin_env(REGISTRY, bin_dir)


def test_example_env_fails_preflight():
    env = tool.parse_env_file(ROOT / "config" / "rust_verifiers.env.example")
    report = tool.check_env(REGISTRY, env)
    assert report["ready"] is False
    assert all(b["ok"] is False for b in report["bridges"].values())


def test_registry_rejects_live_trading_and_drift(tmp_path):
    bad = json.loads(json.dumps(REGISTRY))
    bad["live_trading_authorized"] = True
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(tool.PinError):
        tool.load_registry(path)
    bad = json.loads(json.dumps(REGISTRY))
    bad["bridges"][0]["required_env"] = "OSIRIS_NOPE_REQUIRED"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(tool.PinError):
        tool.load_registry(path)


def test_cli_check_exit_codes(tmp_path, monkeypatch):
    env = pinned_env(tmp_path, monkeypatch)
    out = tmp_path / "rust_verifiers.env"
    tool.write_env_file(out, env)
    assert tool.main(["check", "--env-file", str(out)]) == 0
    out.write_text(out.read_text(encoding="utf-8").replace(
        "_REQUIRED=1", "_REQUIRED=0", 1), encoding="utf-8")
    assert tool.main(["check", "--env-file", str(out)]) == 1
    assert os.environ.get("OSIRIS_LIVE_TRADING_ENABLED") in (None, "0", "false")
