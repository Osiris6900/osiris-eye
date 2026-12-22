"""Test-only P2P client fixture: the peer side of enrollment.

Production Python no longer holds node private keys (Rust p2p-node is
the identity/E2EE authority; see osiris_api.p2p_identity). Tests that
exercise the registry/HTTP enrollment surface still need a client
that can generate a keypair and sign a challenge, exactly as a real
Rust node would. This fixture is that client; it is never imported
by production code.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PROTOCOL_VERSION = "osiris-eye:p2p:enroll:v1"


def _enc(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _dec(value: str) -> bytes:
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_")


def generate_node_identity() -> dict[str, str]:
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
        serialization.NoEncryption())
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"node_id": hashlib.sha256(public).hexdigest(),
            "public_key": _enc(public), "private_key": _enc(private),
            "key_type": "ed25519"}


def sign_enrollment_challenge(private_key_b64: str, challenge_id: str,
                              nonce: str, node_id: str) -> str:
    message = f"{PROTOCOL_VERSION}:{challenge_id}:{nonce}:{node_id}".encode()
    return _enc(Ed25519PrivateKey.from_private_bytes(
        _dec(private_key_b64)).sign(message))
