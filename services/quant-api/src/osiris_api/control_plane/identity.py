"""RFC 6238 TOTP enrollment, replay rejection, rate limiting and opaque sessions.

Enrollment stores the roles an actor is allowed to hold. ``login`` treats
``role`` as a request and refuses unknown, missing, or ungranted roles
without minting a session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import secrets
import struct
import time
from contextlib import contextmanager

from ..key_custody_rust_bridge import (
    rust_key_custody_status,
    rust_totp_configured,
    rust_totp_verify,
)
from .database import canonical, identifier
from .secrets import EncryptedSecrets


def totp(seed: str, counter: int, *, digits: int = 6) -> str:
    key = base64.b32decode(seed + "=" * (-len(seed) % 8), casefold=True)
    raw = hmac.digest(key, struct.pack(">Q", counter), "sha1")
    offset = raw[-1] & 15
    value = struct.unpack(">I", raw[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**digits).zfill(digits)


# Control-plane roles. Login cannot invent a role that is not in this set,
# and enrollment cannot store one. ``viewer`` is the only default.
KNOWN_ROLES = frozenset({"viewer", "analyst", "risk_officer", "operator", "security_admin"})
LEAST_PRIVILEGED_ROLE = "viewer"
ROLE_GRANTS = "role-grants"
IDENTITY_AUDIT = "identity-audit"
UNKNOWN_ROLE = "unknown_role"
ROLE_NOT_GRANTED = "role_not_granted"
ROLE_GRANT_MISSING = "role_grant_missing"
ROLE_DENIALS = frozenset({UNKNOWN_ROLE, ROLE_NOT_GRANTED, ROLE_GRANT_MISSING})


def _enrollment_roles(roles: object) -> list[str]:
    """Roles recorded for a new enrollment. Omitted roles grant viewer only."""
    if roles is None:
        if LEAST_PRIVILEGED_ROLE not in KNOWN_ROLES:
            raise ValueError(ROLE_GRANT_MISSING)
        return [LEAST_PRIVILEGED_ROLE]
    if isinstance(roles, (str, bytes)) or not isinstance(roles, (list, tuple, set, frozenset)):
        raise ValueError("invalid_role_grant")
    chosen = list(roles)
    if not chosen:
        raise ValueError("role_grant_required")
    granted: list[str] = []
    for role in chosen:
        if not isinstance(role, str) or role not in KNOWN_ROLES:
            raise ValueError(UNKNOWN_ROLE)
        if role not in granted:
            granted.append(role)
    return sorted(granted)


def _parse_granted_roles(raw: object) -> list[str] | None:
    try:
        body = json.loads(raw) if isinstance(raw, str) else None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    roles = body.get("roles") if isinstance(body, dict) else None
    if (
        not isinstance(roles, list)
        or not roles
        or any(not isinstance(role, str) or role not in KNOWN_ROLES for role in roles)
    ):
        return None
    return list(roles)


def _read_granted_roles(conn, actor: str) -> list[str] | None:
    row = conn.execute(
        "SELECT body FROM cp_documents WHERE collection=? AND id=?",
        (ROLE_GRANTS, actor),
    ).fetchone()
    if row is None:
        return None
    return _parse_granted_roles(row["body"])


def _role_denial(role: object, granted: list[str] | None) -> str | None:
    if not isinstance(role, str) or role not in KNOWN_ROLES:
        return UNKNOWN_ROLE
    if not granted:
        return ROLE_GRANT_MISSING
    if role not in granted:
        return ROLE_NOT_GRANTED
    return None


def _write_role_denial(
    conn, actor: str, role: object, granted: list[str] | None, reason: str, observed_at: float
) -> None:
    requested = role if isinstance(role, str) and 0 < len(role) <= 64 else None
    entry = {
        "schema": "osiris.identity_audit.v1",
        "action": "login",
        "decision": "deny",
        "actor": actor,
        "requested_role": requested,
        "granted_roles": list(granted) if granted else [],
        "reason": reason,
        "observed_at": observed_at,
    }
    conn.execute(
        "INSERT INTO cp_documents VALUES (?,?,1,?)",
        (IDENTITY_AUDIT, secrets.token_hex(16), canonical(entry).decode()),
    )


class IdentityService:
    def __init__(self, secrets_store: EncryptedSecrets, *, clock=time.time):
        self.secrets, self.db, self.clock = secrets_store, secrets_store.db, clock

    def _now(self, conn) -> float:
        # Sample under the write lock, and retain the high-water mark across
        # restarts so a wall-clock rollback cannot revive expired credentials.
        now = self.clock()
        if (type(now) not in (int, float) or not 0 <= now <= 253402300799
                or not math.isfinite(now)):
            raise ValueError("invalid_identity_clock")
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection='authority-clock' AND id='identity'"
        ).fetchone()
        if row and now < json.loads(row[0])["observed_at"]:
            raise ValueError("identity_clock_rollback")
        conn.execute(
            "INSERT INTO cp_documents VALUES ('authority-clock','identity',1,?) "
            "ON CONFLICT(collection,id) DO UPDATE SET version=version+1,body=excluded.body",
            (canonical({"observed_at": now}).decode(),),
        )
        return now

    @contextmanager
    def _timed_transaction(self):
        # A refused enrollment or MFA check still observes time. Keep its
        # high-water mark while rolling back any partial identity operation,
        # just as the depth service fences time on refused reads.
        failure = None
        with self.db.transaction() as conn:
            now = self._now(conn)
            conn.execute("SAVEPOINT identity_operation")
            try:
                yield conn, now
            except BaseException as exc:
                conn.execute("ROLLBACK TO identity_operation")
                failure = exc
            finally:
                conn.execute("RELEASE identity_operation")
        if failure is not None:
            raise failure

    def enroll(self, actor: str, roles: object = None) -> str:
        actor = identifier(actor)
        # Validate before sealing so a rejected grant writes nothing.
        granted = _enrollment_roles(roles)
        seed = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
        sealed = self.secrets.seal("totp:" + actor, seed)
        with self._timed_transaction() as (conn, now):
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection='mfa' AND id=?", (actor,)
            ).fetchone()
            if row and json.loads(row[0]).get("confirmed"):
                raise ValueError("mfa_already_enrolled")
            state = {
                "confirmed": False,
                "enroll_until": now + 600,
                "counter": -1,
                "failures": 0,
                "lockouts": 0,
                "locked_until": 0,
            }
            for collection, key, value in (
                ("secrets", "totp:" + actor, sealed),
                ("mfa", actor, state),
                (ROLE_GRANTS, actor, {"roles": granted}),
            ):
                conn.execute(
                    "INSERT INTO cp_documents VALUES (?,?,1,?) ON CONFLICT(collection,id) "
                    "DO UPDATE SET version=version+1,body=excluded.body",
                    (collection, key, canonical(value).decode()),
                )
        return seed

    def verify(self, actor: str, code: str) -> float:
        actor = identifier(actor)
        if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
            code = "invalid"
        rejected = False
        with self._timed_transaction() as (conn, now):
            row = conn.execute(
                "SELECT version,body FROM cp_documents WHERE collection='mfa' AND id=?", (actor,)
            ).fetchone()
            if not row:
                raise ValueError("mfa_not_enrolled")
            state = json.loads(row["body"])
            if state["locked_until"] > now or (
                not state["confirmed"] and state["enroll_until"] < now
            ):
                raise ValueError("mfa_unavailable")
            if rust_totp_configured() or rust_key_custody_status()["required"]:
                # Rust custody path: the seed lives in a 0600 file read
                # only by the digest-pinned Rust binary; Python never
                # opens the sealed seed. Unavailable/disagreeing Rust
                # verdicts fail closed as a rejected code (lockout
                # accounting below still applies).
                ok, _reason, matched_counter = rust_totp_verify(
                    actor, code, now, state["counter"])
                matched = matched_counter if ok else None
            else:
                # Legacy Python path (reported as python_only by
                # rust_key_custody_status; never claimed Rust-verified).
                # Enrollment replaces the seed and state atomically.
                # Read both under this lock so a superseded seed cannot
                # confirm new state.
                secret = conn.execute(
                    "SELECT body FROM cp_documents WHERE collection='secrets' AND id=?",
                    ("totp:" + actor,),
                ).fetchone()
                if secret is None:
                    raise ValueError("secret_not_configured")
                seed = self.secrets.open(
                    "totp:" + actor, json.loads(secret["body"]))
                current = int(now // 30)
                matched = next(
                    (
                        counter
                        for counter in (current - 1, current, current + 1)
                        if counter >= 0
                        and counter > state["counter"]
                        and hmac.compare_digest(totp(seed, counter), code)
                    ),
                    None,
                )
            if matched is None:
                state["failures"] += 1
                if state["failures"] >= 5:
                    # Escalating lockout: repeated lockouts without an
                    # intervening success double the wait (300s -> 3600s
                    # cap), so a guessing loop cannot settle into a steady
                    # 5-tries-per-5-minutes cadence forever. Legacy states
                    # without the counter start at the first tier.
                    lockouts = state.get("lockouts", 0)
                    if type(lockouts) is not int or lockouts < 0:
                        lockouts = 0
                    wait = min(300 * 2 ** min(lockouts, 4), 3600)
                    state.update(locked_until=now + wait, failures=0,
                                 lockouts=lockouts + 1)
                rejected = True
            else:
                state.update(counter=matched, confirmed=True, failures=0,
                             lockouts=0, locked_until=0)
            conn.execute(
                "UPDATE cp_documents SET version=version+1,body=? WHERE collection='mfa' AND id=?",
                (canonical(state).decode(), actor),
            )
        if rejected:
            raise ValueError("invalid_or_replayed_totp")
        return now

    def login(self, actor: str, role: str, code: str, config_digest: str) -> str:
        actor = identifier(actor)
        if (not isinstance(config_digest, str)
                or not config_digest.strip()
                or len(config_digest) > 128
                or any(ord(c) < 33 or ord(c) == 127 for c in config_digest)):
            # An empty/blank digest binds the session to no config at
            # all: any later config would compare equal to it.
            raise ValueError("invalid_config_digest")
        authenticated_at = self.verify(actor, code)
        denial: str | None = None
        token: str | None = None
        with self._timed_transaction() as (conn, _observed):
            granted = _read_granted_roles(conn, actor)
            reason = _role_denial(role, granted)
            if reason is not None:
                # The caller-supplied role is not authority. Record the refusal
                # and leave the session store untouched.
                _write_role_denial(conn, actor, role, granted, reason, authenticated_at)
                denial = reason
            else:
                token = secrets.token_urlsafe(32)
                conn.execute(
                    "INSERT INTO cp_documents VALUES (?,?,1,?)",
                    (
                        "sessions",
                        hashlib.sha256(token.encode()).hexdigest(),
                        canonical(
                            {
                                "actor": actor,
                                "role": role,
                                "expires": authenticated_at + 900,
                                "config_digest": config_digest,
                                "revoked": False,
                            }
                        ).decode(),
                    ),
                )
        if denial is not None:
            raise ValueError(denial)
        if token is None:
            raise ValueError(ROLE_GRANT_MISSING)
        return token

    def session(self, token: str, config_digest: str) -> dict:
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            raise ValueError("invalid_session")
        with self._timed_transaction() as (conn, now):
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection='sessions' AND id=?",
                (hashlib.sha256(token.encode()).hexdigest(),),
            ).fetchone()
            try:
                item = json.loads(row[0]) if row else None
            except (TypeError, ValueError):
                item = None
            granted = None
            if isinstance(item, dict) and isinstance(item.get("actor"), str):
                # A session must honour the actor's *current* grant: a
                # downgrade/revocation after login ends the session's role
                # immediately instead of at expiry.
                granted = _read_granted_roles(conn, item["actor"])
        # Commit the observed clock even for an expired/revoked session.
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("actor"), str)
            or item.get("role") not in KNOWN_ROLES
            or not granted
            or item["role"] not in granted
            or type(item.get("expires")) not in (int, float)
            or not math.isfinite(item["expires"])
            or item["expires"] <= now
            or item.get("revoked") is not False
            or not isinstance(item.get("config_digest"), str)
            or not isinstance(config_digest, str)
            or not hmac.compare_digest(item["config_digest"], config_digest)
        ):
            raise ValueError("invalid_session")
        return item

    def revoke_all(self, token: str, config_digest: str) -> int:
        """Revoke every session for the caller's actor (compromise response)."""
        actor = self.session(token, config_digest)["actor"]
        revoked = 0
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT id,version,body FROM cp_documents WHERE collection='sessions'"
            ).fetchall()
            for row in rows:
                try:
                    value = json.loads(row["body"])
                except (TypeError, ValueError):
                    continue
                if (isinstance(value, dict) and value.get("actor") == actor
                        and value.get("revoked") is False):
                    conn.execute(
                        "UPDATE cp_documents SET version=version+1,body=? "
                        "WHERE collection='sessions' AND id=? AND version=?",
                        (canonical({**value, "revoked": True}).decode(),
                         row["id"], row["version"]),
                    )
                    revoked += 1
        return revoked

    def logout(self, token: str, config_digest: str) -> None:
        self.session(token, config_digest)
        key = hashlib.sha256(token.encode()).hexdigest()
        item = self.db.get("sessions", key)
        self.db.put(
            "sessions", key, {**item["value"], "revoked": True}, expected_version=item["version"]
        )
