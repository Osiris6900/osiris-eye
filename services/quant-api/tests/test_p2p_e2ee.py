"""Python envelope screening + replay guards; no private-key custody.

Encryption/decryption/transport-identity generation moved to Rust
p2p-node (services/p2p-node/src/e2ee.rs), whose tests cover the
round-trip, wrong-recipient, low-order, tamper, expiry, and HKDF
known-answer cases this file previously exercised in Python. What
remains in Python is untrusted-envelope admission: strict shape,
canonical encoding, pinned-sender signature verification, timestamp
window, and replay protection. The signed-envelope builder below is
a test-only client fixture (like p2p_client_fixture); production
code never signs or decrypts.
"""
import copy
import secrets
import time

import pytest

from osiris_api.p2p_e2ee import (
    ENVELOPE_VERSION,
    MAX_CIPHERTEXT_ENCODED_LENGTH,
    PythonPrivateKeyCustodyRemoved,
    ReplayGuard,
    SQLiteReplayGuard,
    _b64d,
    _b64e,
    _canonical,
    decrypt_from_peer,
    encrypt_for_peer,
    generate_transport_identity,
    screen_envelope,
)
from p2p_client_fixture import generate_node_identity


def make_envelope(sender=None, recipient=None, *, message_id=None):
    sender = sender or generate_node_identity()
    recipient = recipient or generate_node_identity()
    envelope = {
        "version": ENVELOPE_VERSION,
        "sender_node_id": sender["node_id"],
        "recipient_node_id": recipient["node_id"],
        "sender_signing_public_key": sender["public_key"],
        "ephemeral_public_key": _b64e(secrets.token_bytes(32)),
        "salt": _b64e(secrets.token_bytes(32)),
        "nonce": _b64e(secrets.token_bytes(12)),
        "message_id": message_id or _b64e(secrets.token_bytes(16)),
        "issued_at": int(time.time()),
        "cipher": "ChaCha20-Poly1305",
        "kdf": "HKDF-SHA256",
        # Screening never decrypts; ciphertext is opaque bounded bytes.
        "ciphertext": _b64e(secrets.token_bytes(64)),
    }
    envelope["signature"] = _sign(envelope, sender["private_key"])
    args = dict(
        recipient_node_id=recipient["node_id"],
        expected_sender_node_id=sender["node_id"],
        trusted_sender_signing_public_key=sender["public_key"],
        replay_guard=ReplayGuard(),
    )
    return sender, recipient, envelope, args


def _sign(envelope, private_key_b64):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    signed = {key: value for key, value in envelope.items() if key != "signature"}
    key = Ed25519PrivateKey.from_private_bytes(_b64d(private_key_b64, max_length=128))
    return _b64e(key.sign(_canonical(signed)))


def _resign(envelope, private_key_b64):
    resigned = dict(envelope)
    resigned["signature"] = _sign(resigned, private_key_b64)
    return resigned


def test_python_private_key_helpers_fail_closed():
    with pytest.raises(PythonPrivateKeyCustodyRemoved,
                       match="python_private_key_custody_removed"):
        generate_transport_identity()
    with pytest.raises(PythonPrivateKeyCustodyRemoved):
        encrypt_for_peer(b"payload")
    with pytest.raises(PythonPrivateKeyCustodyRemoved):
        decrypt_from_peer({})


def test_screen_accepts_valid_signed_envelope_without_decrypting():
    _, _, envelope, args = make_envelope()
    result = screen_envelope(envelope, **args)
    assert result["status"] == "screened"
    assert result["signature_verified"] is True
    assert result["decrypted"] is False
    assert result["live_trading_authorized"] is False


def test_rejects_wrong_sender_identity():
    _, _, envelope, args = make_envelope()
    args["expected_sender_node_id"] = "0" * 64
    with pytest.raises(ValueError, match="peer_identity_mismatch"):
        screen_envelope(envelope, **args)


def test_rejects_tampered_ciphertext_signature():
    _, _, envelope, args = make_envelope()
    tampered = copy.deepcopy(envelope)
    first = "A" if tampered["ciphertext"][0] != "A" else "B"
    tampered["ciphertext"] = first + tampered["ciphertext"][1:]
    with pytest.raises(ValueError, match="sender_signature_invalid"):
        screen_envelope(tampered, **args)


def test_impersonated_signing_key_and_unbound_node_id_fail_closed():
    sender, _, envelope, args = make_envelope()
    attacker = generate_node_identity()
    impersonated = copy.deepcopy(envelope)
    impersonated["sender_node_id"] = attacker["node_id"]
    impersonated["sender_signing_public_key"] = attacker["public_key"]
    impersonated = _resign(impersonated, attacker["private_key"])
    with pytest.raises(ValueError, match="peer_identity_mismatch"):
        screen_envelope(impersonated, **args)

    unbound = copy.deepcopy(envelope)
    fake_node_id = "ab" * 32
    unbound["sender_node_id"] = fake_node_id
    unbound["sender_signing_public_key"] = attacker["public_key"]
    unbound = _resign(unbound, attacker["private_key"])
    unbound_args = dict(args)
    unbound_args["expected_sender_node_id"] = fake_node_id
    unbound_args["trusted_sender_signing_public_key"] = attacker["public_key"]
    with pytest.raises(ValueError, match="sender_node_identity_mismatch"):
        screen_envelope(unbound, **unbound_args)
    assert screen_envelope(envelope, **args)["status"] == "screened"
    assert sender["node_id"] == args["expected_sender_node_id"]


def test_rejects_replayed_message_and_failed_screen_keeps_slot():
    _, _, envelope, args = make_envelope()
    tampered = copy.deepcopy(envelope)
    tampered["ciphertext"] = _b64e(secrets.token_bytes(64))
    with pytest.raises(ValueError, match="sender_signature_invalid"):
        screen_envelope(tampered, **args)
    # Failed screening must not consume the replay slot.
    assert screen_envelope(envelope, **args)["status"] == "screened"
    with pytest.raises(ValueError, match="replayed_message"):
        screen_envelope(envelope, **args)


def test_rejects_expired_message():
    _, _, envelope, args = make_envelope()
    with pytest.raises(ValueError, match="message_expired_or_clock_skew"):
        screen_envelope(envelope, **args, now=envelope["issued_at"] + 301)


@pytest.mark.parametrize("now", [float("nan"), float("inf"), True, -1])
def test_rejects_invalid_clock_instead_of_bypassing_expiry(now):
    _, _, envelope, args = make_envelope()
    with pytest.raises(ValueError, match="invalid_current_timestamp"):
        screen_envelope(envelope, **args, now=now)


def test_oversized_ciphertext_rejected_before_signature_verification():
    _, _, envelope, args = make_envelope()
    envelope["ciphertext"] = "A" * (MAX_CIPHERTEXT_ENCODED_LENGTH + 1)
    with pytest.raises(ValueError, match="invalid_envelope_field_size"):
        screen_envelope(envelope, **args)


def test_legacy_durable_replay_entries_remain_rejected(tmp_path):
    _, _, envelope, args = make_envelope()
    args["replay_guard"] = SQLiteReplayGuard(tmp_path / "legacy.sqlite3")
    assert args["replay_guard"].check_and_record(envelope["message_id"])
    with pytest.raises(ValueError, match="replayed_message"):
        screen_envelope(envelope, **args)


def test_sender_cannot_reserve_another_senders_message_id():
    shared_id = _b64e(bytes(16))
    _, _, first_envelope, first_args = make_envelope(message_id=shared_id)
    _, _, second_envelope, second_args = make_envelope(message_id=shared_id)
    shared_guard = ReplayGuard()
    first_args["replay_guard"] = second_args["replay_guard"] = shared_guard
    assert screen_envelope(first_envelope, **first_args)["status"] == "screened"
    assert screen_envelope(second_envelope, **second_args)["status"] == "screened"


def test_noncanonical_base64url_fields_fail_closed_even_when_signed():
    sender, _, envelope, args = make_envelope()
    # Padded spellings decode to the same bytes; they must not alias
    # the canonical wire text (replay keys, digests).
    for field, variant in (
        ("message_id", envelope["message_id"] + "="),
        ("salt", envelope["salt"] + "="),
        ("nonce", envelope["nonce"] + "=="),
    ):
        forged = copy.deepcopy(envelope)
        forged[field] = variant
        forged = _resign(forged, sender["private_key"])
        with pytest.raises(ValueError):
            screen_envelope(forged, **args)
    with pytest.raises(ValueError, match="invalid_encoded_field"):
        _b64d("AAAAAAAAAAAAAAAAAAAAAB")  # nonzero pad bits, decodes to zeros
    with pytest.raises(ValueError, match="invalid_encoded_field"):
        _b64d("AAAAAAAAAAAAAAAAAAAAAA==")  # padded spelling
    assert screen_envelope(envelope, **args)["status"] == "screened"


def test_replay_guard_is_bounded():
    guard = ReplayGuard(capacity=2)
    assert guard.check_and_record("a")
    assert guard.check_and_record("b")
    assert not guard.check_and_record("a")
    with pytest.raises(RuntimeError, match="replay_store_capacity_exceeded"):
        guard.check_and_record("c")
    assert not guard.check_and_record("a")


@pytest.mark.parametrize("capacity", [True, 1.5, float("nan"), float("inf")])
def test_replay_capacity_requires_integer(tmp_path, capacity):
    with pytest.raises(ValueError, match="capacity_must_be_positive_integer"):
        ReplayGuard(capacity)
    with pytest.raises(ValueError, match="capacity_must_be_positive_integer"):
        SQLiteReplayGuard(tmp_path / "bad.sqlite3", capacity)


def test_memory_replay_guard_admission_is_atomic_across_threads():
    from concurrent.futures import ThreadPoolExecutor

    guard = ReplayGuard(capacity=1)
    with ThreadPoolExecutor(max_workers=8) as workers:
        accepted = list(workers.map(guard.check_and_record, ["same-message"] * 64))
    assert sum(accepted) == 1


def test_sqlite_replay_guard_survives_restart(tmp_path):
    database = tmp_path / "replay.sqlite3"
    first_process = SQLiteReplayGuard(database)
    assert first_process.check_and_record("message-1")
    assert not first_process.check_and_record("message-1")

    restarted_process = SQLiteReplayGuard(database)
    assert not restarted_process.check_and_record("message-1")
    assert restarted_process.check_and_record("message-2")


def test_sqlite_replay_guard_fails_closed_at_capacity(tmp_path):
    guard = SQLiteReplayGuard(tmp_path / "bounded.sqlite3", capacity=1)
    assert guard.check_and_record("message-1")
    with pytest.raises(RuntimeError, match="replay_store_capacity_exceeded"):
        guard.check_and_record("message-2")

    restarted = SQLiteReplayGuard(tmp_path / "bounded.sqlite3", capacity=1)
    assert not restarted.check_and_record("message-1")
    with pytest.raises(RuntimeError, match="replay_store_capacity_exceeded"):
        restarted.check_and_record("message-2")


def test_sqlite_replay_guard_is_atomic_across_instances(tmp_path):
    database = tmp_path / "concurrent.sqlite3"
    first = SQLiteReplayGuard(database)
    second = SQLiteReplayGuard(database)
    assert first.check_and_record("one-shot")
    assert not second.check_and_record("one-shot")
