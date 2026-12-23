"""Operator one-command deployment provisioning + preflight.

Covers scripts/operator_deployment_preflight.py: provision generates
0600 Ed25519 actor/audit keys, pins all 11 Rust bridge digests and
both public keys (derived only via the digest-pinned key-custody
binary -- faked here with a deterministic stand-in; real Ed25519 is
covered by the Rust custody tests), writes the env + manifest, and
verify fails closed on every tamper. Paper-only throughout.
"""
import hashlib
import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load("operator_deployment_preflight")
pin = tool.pin
REGISTRY = pin.load_registry()

FAKE_CUSTODY = '''#!/usr/bin/env python3
import hashlib, json, os, stat, sys
lines = sys.stdin.read().strip().split("\\n")
head = lines[0].split("\\t")
def emit(extra=""):
    print('{"schema":"osiris.key-custody.v1","verified":true,'
          '"reasons":[]' + extra + ',"live_trading_authorized":false}')
def seed_pub(path):
    info = os.stat(path)
    assert stat.S_IMODE(info.st_mode) == 0o600, "seed not 0600"
    with open(path, "rb") as fh:
        return hashlib.sha256(b"pub:" + fh.read()).hexdigest()
if head[1] in ("ed25519-sign", "audit-checkpoint-sign"):
    env = ("OSIRIS_ACTOR_KEY_FILE" if head[1] == "ed25519-sign"
           else "OSIRIS_AUDIT_CHECKPOINT_KEY_FILE")
    pub = seed_pub(os.environ[env])
    sig = hashlib.sha512((pub + lines[0]).encode()).hexdigest()
    emit(f',"public_key_hex":"{pub}","signature_hex":"{sig}"')
elif head[1] == "ed25519-verify":
    actor = lines[1].split("\\t")
    att = lines[2].split("\\t")
    assert head[3] != att[2], "verifier must differ from signer"
    payload = "\\t".join(["osiris.key-custody.v1", "ed25519-sign",
        att[1], att[2], att[3], att[4], att[5], att[6], att[7]])
    expect = hashlib.sha512((actor[2] + payload).encode()).hexdigest()
    assert att[8] == expect and actor[3] == "0"
    emit()
else:
    sys.exit(3)
'''


def fake_bin_dir(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for bridge in REGISTRY["bridges"]:
        path = bin_dir / bridge["binary"]
        if bridge["binary"] == "key-custody":
            path.write_text(FAKE_CUSTODY, encoding="utf-8")
        else:
            path.write_bytes(f"fake-{bridge['binary']}".encode())
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def broker_paths(tmp_path):
    credential = tmp_path / "paper-credential"
    credential.write_text("paper-only-placeholder\n", encoding="utf-8")
    credential.chmod(0o600)
    state = tmp_path / "gateway-state"
    state.mkdir(exist_ok=True)
    return str(credential), str(state)


def provision(tmp_path, **overrides):
    credential, state = broker_paths(tmp_path)
    kwargs = {
        "state_dir": tmp_path / "state", "bin_dir": fake_bin_dir(tmp_path),
        "build": False, "actor": "osiris-operator",
        "roles": ["observation"],
        "audit_signer_id": "osiris-audit-checkpoint",
        "paper_broker_credential_file": credential,
        "paper_broker_state_dir": state, "registry": REGISTRY}
    kwargs.update(overrides)
    return tool.provision(**kwargs)


def test_provision_then_verify_roundtrip(tmp_path):
    report = provision(tmp_path)
    assert report["ready"] is True
    assert report["live_trading_authorized"] is False
    assert report["rust_bridges_pinned"] == 11
    assert len(report["keys_generated"]) == 2
    state = tmp_path / "state"
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE((state / "keys").stat().st_mode) == 0o700
    env_file = state / "operator_deployment.env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    env = pin.parse_env_file(env_file)
    for bridge in REGISTRY["bridges"]:
        assert env[bridge["required_env"]] == "1"
        assert len(env[bridge["sha256_env"]]) == 64
    actor_key = Path(env["OSIRIS_ACTOR_KEY_FILE"])
    audit_key = Path(env["OSIRIS_AUDIT_CHECKPOINT_KEY_FILE"])
    for key in (actor_key, audit_key):
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        assert key.stat().st_size == 32
    assert actor_key.read_bytes() != audit_key.read_bytes()
    # Public pins agree everywhere; seeds appear nowhere else.
    manifest = json.loads((state / "deployment-manifest.json")
                          .read_text(encoding="utf-8"))
    assert manifest["live_trading_authorized"] is False
    assert manifest["actor"]["public_key_hex"] == \
        env["OSIRIS_ACTOR_PUBLIC_KEY_HEX"]
    assert manifest["audit_checkpoint"]["public_key_hex"] == \
        env["OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX"]
    assert manifest["actor"]["public_key_hex"] != \
        manifest["audit_checkpoint"]["public_key_hex"]
    for public in (manifest["actor"], manifest["audit_checkpoint"]):
        assert public["public_key_sha256"] == hashlib.sha256(
            bytes.fromhex(public["public_key_hex"])).hexdigest()
    blob = env_file.read_text(encoding="utf-8") + json.dumps(manifest)
    for key in (actor_key, audit_key):
        assert key.read_bytes().hex() not in blob
    assert tool.verify(env_file=env_file, registry=REGISTRY)["ready"]


def test_provision_refuses_overwrite_and_reuse_repins(tmp_path):
    provision(tmp_path)
    with pytest.raises(tool.DeployError, match="refusing_overwrite"):
        provision(tmp_path)
    # Rebuild/re-pin path: same keys, forced outputs, same public pins.
    before = pin.parse_env_file(
        tmp_path / "state" / "operator_deployment.env")
    report = provision(tmp_path, reuse_existing_keys=True, force=True)
    assert report["keys_generated"] == []
    assert len(report["keys_reused"]) == 2
    after = pin.parse_env_file(
        tmp_path / "state" / "operator_deployment.env")
    assert after["OSIRIS_ACTOR_PUBLIC_KEY_HEX"] == \
        before["OSIRIS_ACTOR_PUBLIC_KEY_HEX"]


def test_provision_missing_extra_env_creates_no_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("OSIRIS_PAPER_BROKER_CREDENTIAL_FILE",
                       raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR",
                       raising=False)
    with pytest.raises(tool.DeployError, match="extra_env_missing"):
        provision(tmp_path, paper_broker_credential_file="",
                  paper_broker_state_dir="")
    assert not (tmp_path / "state").exists()


def test_provision_rejects_bad_actor_and_roles(tmp_path):
    with pytest.raises(tool.DeployError):
        provision(tmp_path, actor="../evil")
    with pytest.raises(tool.DeployError):
        provision(tmp_path, roles=["live_trading"])
    with pytest.raises(tool.DeployError):
        provision(tmp_path, roles=[])


def _tampered_env(tmp_path, mutate):
    provision(tmp_path)
    env_file = tmp_path / "state" / "operator_deployment.env"
    env = pin.parse_env_file(env_file)
    mutate(env, tmp_path)
    lines = [f"{k}={v}" for k, v in sorted(env.items())]
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env_file.chmod(0o600)
    report = tool.verify(env_file=env_file, registry=REGISTRY)
    assert report["ready"] is False
    assert report["live_trading_authorized"] is False
    return report["failures"]


def test_verify_fails_closed_on_every_tamper(tmp_path):
    cases = [
        (lambda e, t: e.update(
            OSIRIS_ACTOR_PUBLIC_KEY_HEX="a" * 64),
         "actor_public_key_pin_mismatch"),
        (lambda e, t: e.update(
            OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX="b" * 64),
         "audit_public_key_pin_mismatch"),
        (lambda e, t: e.update(
            OSIRIS_RUST_KEY_CUSTODY_SHA256="c" * 64),
         "bridge:key_custody:binary_digest_mismatch"),
        (lambda e, t: e.update(OSIRIS_RUST_VERIFIER_REQUIRED="0"),
         "required_not_1"),
        (lambda e, t: e.update(
            OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID="someone-else"),
         "audit_signer_id_mismatch"),
        (lambda e, t: e.pop("OSIRIS_OPERATOR_DEPLOYMENT_MANIFEST"),
         "manifest_env_missing"),
    ]
    for i, (mutate, expected) in enumerate(cases):
        sub = tmp_path / f"case{i}"
        sub.mkdir()
        failures = _tampered_env(sub, mutate)
        assert any(expected in f for f in failures), (expected, failures)


def test_verify_refuses_loose_or_symlinked_keys_and_env(tmp_path):
    provision(tmp_path)
    state = tmp_path / "state"
    env_file = state / "operator_deployment.env"
    env = pin.parse_env_file(env_file)
    actor_key = Path(env["OSIRIS_ACTOR_KEY_FILE"])
    actor_key.chmod(0o644)
    failures = tool.verify(env_file=env_file, registry=REGISTRY)["failures"]
    assert any("actor:key_file_mode_not_0600" in f for f in failures)
    actor_key.chmod(0o600)
    env_file.chmod(0o644)
    failures = tool.verify(env_file=env_file, registry=REGISTRY)["failures"]
    assert "env_file_mode_not_0600" in failures
    env_file.chmod(0o600)
    link = tmp_path / "env-link"
    link.symlink_to(env_file)
    assert tool.verify(env_file=link, registry=REGISTRY)["ready"] is False
    # Swapping in a different (valid 0600) seed breaks the public pin.
    actor_key.write_bytes(os.urandom(32))
    actor_key.chmod(0o600)
    failures = tool.verify(env_file=env_file, registry=REGISTRY)["failures"]
    assert any("actor_probe_public_key_mismatch" in f for f in failures)


def test_template_matches_committed_example_and_fails_verify(tmp_path):
    committed = (ROOT / "config" / "operator_deployment.env.example") \
        .read_text(encoding="utf-8")
    assert tool.render_template(REGISTRY) == committed
    template = tmp_path / "template.env"
    template.write_text(committed, encoding="utf-8")
    template.chmod(0o600)
    report = tool.verify(env_file=template, registry=REGISTRY)
    assert report["ready"] is False
    assert "env_placeholder_present" in report["failures"]


def test_cli_provision_verify_exit_codes(tmp_path, monkeypatch):
    credential, state = broker_paths(tmp_path)
    bin_dir = fake_bin_dir(tmp_path)
    assert tool.main([
        "provision", "--state-dir", str(tmp_path / "state"),
        "--bin-dir", str(bin_dir),
        "--paper-broker-credential-file", credential,
        "--paper-broker-state-dir", state]) == 0
    env_file = tmp_path / "state" / "operator_deployment.env"
    assert tool.main(["verify", "--env-file", str(env_file)]) == 0
    assert tool.main(["provision", "--state-dir",
                      str(tmp_path / "state"),
                      "--bin-dir", str(bin_dir)]) == 1  # no overwrite
    assert tool.main(["template"]) == 0
