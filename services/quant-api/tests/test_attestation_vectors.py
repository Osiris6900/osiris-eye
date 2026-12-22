"""Shared golden vectors: Python gate vs Rust risk-kernel attestation.

The same CSV is consumed by the Rust test in
crates/risk-kernel/src/attestation.rs (include_str!), so the canonical
signed form, expiry/lifetime bounds, artifact-hash recompute and
single-use semantics cannot drift between implementations silently.
Expected reason codes are the Python gate's exact strings, in order.
"""
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from osiris_api import integration_gate as gate

VECTORS = (Path(__file__).resolve().parents[3]
           / "tests" / "integration_gate_attestation_vectors.csv")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _dt(epoch_us):
    return EPOCH + timedelta(microseconds=int(epoch_us))


def _rows():
    lines = [line for line in VECTORS.read_text(encoding="utf-8").splitlines()
             if line and not line.startswith("#")]
    rows = [line.split(",") for line in lines]
    assert all(len(row) == 16 for row in rows)
    assert len(rows) >= 30, "attestation fixture unexpectedly incomplete"
    return rows


def test_shared_attestation_vectors():
    gate._seen_signatures.clear()
    try:
        for f in _rows():
            kind, name, expected = f[0], f[1], f[15]
            if kind == "attestation":
                try:
                    att = gate.Attestation(
                        role=f[4], actor=f[5], subject=f[7],
                        artifact_sha256=f[9], issued_at=_dt(f[11]),
                        expires_at=_dt(f[12]), signature=f[14])
                except ValidationError:
                    # Parse-layer rejection; Rust reports *_evidence_malformed.
                    assert expected == f"{f[3]}_evidence_malformed", name
                    continue
                # Mirror the gate-level secret rule: <16 chars means
                # trust_not_configured and the signature is not checked.
                reasons = []
                secret = f[2]
                if len(secret) < 16:
                    reasons.append("trust_not_configured")
                    secret = ""
                reasons += gate._check_attestation(
                    att, f[3], f[6], set(f[8].split(";")), secret, _dt(f[13]),
                    None if f[10] == "-" else f[10])
                want = [] if expected == "ok" else expected.split(";")
                assert reasons == want, name
            elif kind == "observation_artifact":
                if expected == "rejected":
                    # Separator/control input must fail closed
                    # (ValueError here, None in the Rust mirror).
                    with pytest.raises(ValueError):
                        gate.observation_artifact_hash(
                            f[5], f[6], _dt(f[11]), _dt(f[12]),
                            float(f[14]))
                else:
                    assert gate.observation_artifact_hash(
                        f[5], f[6], _dt(f[11]), _dt(f[12]),
                        float(f[14])) == expected, name
            elif kind == "intent_artifact":
                if expected == "rejected":
                    with pytest.raises(ValueError):
                        gate.intent_artifact_hash(
                            f[7], f[6], float(f[9]), float(f[10]))
                else:
                    assert gate.intent_artifact_hash(
                        f[7], f[6], float(f[9]), float(f[10])) == expected, name
            elif kind == "claim":
                claimed = gate._claim_signature(
                    f[14], int(f[12]) / 1e6, int(f[13]) / 1e6)
                assert ("claimed" if claimed else "rejected") == expected, name
            else:  # pragma: no cover - fixture guard
                pytest.fail(f"bad vector kind {kind}: {name}")
    finally:
        gate._seen_signatures.clear()


def test_claim_registry_full_fails_closed():
    gate._seen_signatures.clear()
    try:
        for i in range(gate._MAX_SEEN_SIGNATURES):
            assert gate._claim_signature(f"sig-{i}", 2.0, 1.0)
        assert not gate._claim_signature("one-too-many", 2.0, 1.0)
        assert gate._claim_signature("one-too-many", 4.0, 3.0)
    finally:
        gate._seen_signatures.clear()
