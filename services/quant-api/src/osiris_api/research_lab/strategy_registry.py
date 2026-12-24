"""#381 Strategy/model registry: immutable versions, gated promotion,
shadow deployment, approved rollback and a hash-chained audit log.

Bare instances are in-process; the production router persists
append-only snapshots via durable_store.DurableStrategyRegistry when
OSIRIS_RESEARCH_LAB_DB_PATH is configured. Neither form claims human
approval has occurred.
Evidence is bound by SHA-256 digest (caller-supplied; the digest proves
which artifact was referenced, not that its contents are genuine —
verifying evidence content and commissioning a human risk owner remain
external). ``live_trading_authorized`` is always False; ``paper`` is
the terminal promotion state and ``live`` is unreachable.

Rules, all fail-closed:
* A (strategy_id, version) pair is immutable: re-registering it with a
  different artifact/config digest conflicts; identical re-registration
  is idempotent. Versions must be pinned (see ``lifecycle``).
* Promotion to shadow/paper requires backtest (and for paper, shadow)
  evidence digests, not caller booleans; paper additionally requires a
  named approver distinct from the actor requesting promotion. The two
  evidence digests must differ from each other and from the artifact/
  config digests: one digest cannot be its own backtest, shadow run
  and artifact at once.
* At most one version of a strategy may be in ``paper`` at a time.
* Rollback switches the paper deployment to a version that previously
  reached paper (never a retired or never-approved version), requires
  a named actor, a distinct approver and a reason, and moves the
  displaced version back to ``shadow``.
* Every register/transition/rollback attempt — allowed or denied — is
  appended to a hash-chained audit log with a caller-supplied,
  timezone-aware, non-decreasing timestamp. ``verify_audit`` recomputes
  the chain and enforces the exact entry schema (keys, action, bounded
  identifiers/reason, per-action detail shapes): the hash is unkeyed,
  so a hand-assembled entry with a recomputed hash but e.g. an
  ``action`` this registry never emits, a floating version, a
  control-character actor or a non-dict detail must not verify as a
  genuine audit log. Tampering, reordering or truncation of a copy is
  detectable against the head hash.
"""
import copy
import hashlib
import json
import re
import threading
from datetime import datetime
from typing import Dict, List, Optional

from . import lifecycle

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GENESIS = "0" * 64
_MAX_REASON = 512


def _is_digest(value) -> bool:
    # The all-zero digest is the genesis/null sentinel, never evidence
    # of a real artifact, backtest or shadow run.
    return (isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None
            and value != _GENESIS)


def _clean_reason(reason):
    """Audit-bound free text: bounded and control-character free, so a
    crafted reason cannot inject lines into exported audit logs."""
    if (isinstance(reason, str) and len(reason) <= _MAX_REASON
            and not any(ord(c) < 32 or ord(c) == 127 for c in reason)):
        return reason
    return None


def _parse_at(at) -> datetime:
    if not isinstance(at, str):
        raise ValueError("timestamp_required")
    try:
        stamp = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("timestamp_invalid") from None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("timestamp_must_be_aware")
    return stamp


def _entry_hash(entry: dict) -> str:
    sealed = {k: v for k, v in entry.items() if k != "entry_hash"}
    return hashlib.sha256(
        json.dumps(sealed, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


_AUDIT_KEYS = frozenset({
    "seq", "at", "action", "strategy_id", "version", "actor", "allowed",
    "reason", "detail", "prev_hash", "entry_hash",
    "live_trading_authorized"})
_AUDIT_ACTIONS = frozenset({"register", "transition", "rollback"})
_REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DETAIL_KEYS = {
    "register": (frozenset(), frozenset({"artifact_sha256"}),
                 frozenset({"artifact_sha256", "config_sha256"})),
    "transition": (frozenset({"from_state", "to_state"}),
                   frozenset({"from_state", "to_state",
                              "backtest_evidence_sha256",
                              "shadow_evidence_sha256", "approved_by",
                              "reason_text"})),
    "rollback": (frozenset({"from_version", "to_version", "approved_by",
                            "reason_text"}),),
}
_DIGEST_DETAIL = frozenset({"artifact_sha256", "config_sha256",
                            "backtest_evidence_sha256",
                            "shadow_evidence_sha256"})


def _detail_schema_ok(action, detail) -> bool:
    if not isinstance(detail, dict) \
            or frozenset(detail) not in _DETAIL_KEYS[action]:
        return False
    for key, value in detail.items():
        if key in _DIGEST_DETAIL:
            if value is not None and not _is_digest(value):
                return False
        elif key == "from_state":
            if value is not None and value not in lifecycle.STATES:
                return False
        elif key == "to_state":
            if value is not None and value not in lifecycle.STATES | {"live"}:
                return False
        elif key in ("from_version", "to_version"):
            if value is not None \
                    and not lifecycle.is_pinned_version(value):
                return False
        elif key == "approved_by":
            if value is not None \
                    and not lifecycle.is_valid_identifier(value):
                return False
        elif key == "reason_text":
            if value is not None and _clean_reason(value) != value:
                return False
    return True


def _entry_schema_ok(entry) -> bool:
    if not isinstance(entry, dict) or set(entry) != _AUDIT_KEYS:
        return False
    if entry["action"] not in _AUDIT_ACTIONS:
        return False
    if not isinstance(entry["at"], str) or len(entry["at"]) > 64:
        return False
    if entry["strategy_id"] is not None and not \
            lifecycle.is_valid_identifier(entry["strategy_id"]):
        return False
    if entry["version"] is not None and not \
            lifecycle.is_pinned_version(entry["version"]):
        return False
    if entry["actor"] is not None and not \
            lifecycle.is_valid_identifier(entry["actor"]):
        return False
    if not isinstance(entry["reason"], str) \
            or _REASON_RE.fullmatch(entry["reason"]) is None:
        return False
    if not isinstance(entry["prev_hash"], str) \
            or _SHA256_RE.fullmatch(entry["prev_hash"]) is None \
            or not isinstance(entry["entry_hash"], str) \
            or _SHA256_RE.fullmatch(entry["entry_hash"]) is None:
        return False
    return _detail_schema_ok(entry["action"], entry["detail"])


class StrategyRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: Dict[tuple, dict] = {}
        self._audit: List[dict] = []
        self._last_at: Optional[datetime] = None

    # -- audit ---------------------------------------------------------
    def _check_stamp(self, stamp: datetime) -> None:
        """Reject a regressed timestamp BEFORE any state mutation.

        Previously the check lived only in ``_append_audit``, which runs
        after register/transition/rollback had already mutated records:
        a regressed clock raised yet left the change in place with no
        audit entry. Callers must check first, under the lock.
        """
        if self._last_at is not None and stamp < self._last_at:
            raise ValueError("timestamp_regression")

    def _append_audit(self, at: str, stamp: datetime, action: str,
                      strategy_id, version, actor, allowed: bool,
                      reason: str, detail: dict) -> dict:
        if self._last_at is not None and stamp < self._last_at:
            raise ValueError("timestamp_regression")
        entry = {
            "seq": len(self._audit),
            "at": at,
            "action": action,
            "strategy_id": strategy_id if lifecycle.is_valid_identifier(strategy_id) else None,
            "version": version if lifecycle.is_pinned_version(version) else None,
            "actor": actor if lifecycle.is_valid_identifier(actor) else None,
            "allowed": allowed,
            "reason": reason,
            "detail": detail,
            "prev_hash": self._audit[-1]["entry_hash"] if self._audit else _GENESIS,
            "live_trading_authorized": False,
        }
        entry["entry_hash"] = _entry_hash(entry)
        self._audit.append(entry)
        self._last_at = stamp
        return copy.deepcopy(entry)

    def audit_log(self) -> List[dict]:
        with self._lock:
            return copy.deepcopy(self._audit)

    @staticmethod
    def verify_audit(entries, expected_head_hash=None) -> dict:
        """Recompute a copied audit chain; detects tamper/reorder/gaps.

        A truncated prefix is internally consistent, so pass
        ``expected_head_hash`` (the head recorded when the log was
        exported) to detect truncation as well.
        """
        if not isinstance(entries, list):
            return {"valid": False, "reason": "not_a_list",
                    "live_trading_authorized": False}
        if not entries:
            # An empty log is no evidence at all, and a log truncated
            # to nothing must not verify as a clean chain (the genesis
            # head hash is public knowledge, not proof of emptiness).
            return {"valid": False, "reason": "empty_audit_log",
                    "entries": 0, "live_trading_authorized": False}
        prev = _GENESIS
        last_at = None
        for index, entry in enumerate(entries):
            try:
                if not _entry_schema_ok(entry):
                    return {"valid": False, "reason": "malformed_entry",
                            "at_seq": index,
                            "live_trading_authorized": False}
                stamp = _parse_at(entry["at"])
                if (type(entry["seq"]) is not int
                    or entry["seq"] != index
                    or not isinstance(entry["allowed"], bool)
                    or entry["prev_hash"] != prev
                        or entry["entry_hash"] != _entry_hash(entry)
                        or entry["live_trading_authorized"] is not False
                        or (last_at is not None and stamp < last_at)):
                    return {"valid": False, "reason": "chain_broken",
                            "at_seq": index,
                            "live_trading_authorized": False}
            except (KeyError, TypeError, ValueError, AttributeError):
                return {"valid": False, "reason": "malformed_entry",
                        "at_seq": index, "live_trading_authorized": False}
            prev, last_at = entry["entry_hash"], stamp
        if expected_head_hash is not None and expected_head_hash != prev:
            return {"valid": False, "reason": "head_hash_mismatch",
                    "entries": len(entries), "head_hash": prev,
                    "live_trading_authorized": False}
        return {"valid": True, "entries": len(entries), "head_hash": prev,
                "live_trading_authorized": False}

    # -- registry ------------------------------------------------------
    def register(self, strategy_id, version, *, artifact_sha256,
                 config_sha256=None, registered_by, at) -> dict:
        stamp = _parse_at(at)
        with self._lock:
            self._check_stamp(stamp)
            def deny(reason):
                self._append_audit(at, stamp, "register", strategy_id,
                                   version, registered_by, False, reason, {})
                raise ValueError(reason)

            if not lifecycle.is_valid_identifier(strategy_id):
                deny("strategy_id_invalid")
            if not lifecycle.is_pinned_version(version):
                deny("version_not_pinned")
            if not _is_digest(artifact_sha256):
                deny("artifact_digest_invalid")
            if config_sha256 is not None and not _is_digest(config_sha256):
                deny("config_digest_invalid")
            if not lifecycle.is_valid_identifier(registered_by):
                deny("registered_by_required")
            key = (strategy_id, version)
            existing = self._records.get(key)
            if existing is not None:
                if (existing["artifact_sha256"] != artifact_sha256
                        or existing["config_sha256"] != config_sha256):
                    deny("version_immutable_conflict")
                entry = self._append_audit(
                    at, stamp, "register", strategy_id, version,
                    registered_by, True, "already_registered",
                    {"artifact_sha256": artifact_sha256})
                return {"strategy_id": strategy_id, "version": version,
                        "state": existing["state"], "already_registered": True,
                        "audit_entry": entry, "live_trading_authorized": False}
            self._records[key] = {
                "strategy_id": strategy_id, "version": version,
                "artifact_sha256": artifact_sha256,
                "config_sha256": config_sha256,
                "registered_by": registered_by, "registered_at": at,
                "state": "draft", "ever_paper": False,
                "backtest_evidence_sha256": None,
                "shadow_evidence_sha256": None,
                "approved_by": None,
            }
            entry = self._append_audit(
                at, stamp, "register", strategy_id, version, registered_by,
                True, "ok", {"artifact_sha256": artifact_sha256,
                             "config_sha256": config_sha256})
            return {"strategy_id": strategy_id, "version": version,
                    "state": "draft", "already_registered": False,
                    "audit_entry": entry, "live_trading_authorized": False}

    def get(self, strategy_id, version) -> Optional[dict]:
        if not lifecycle.is_valid_identifier(strategy_id) \
                or not lifecycle.is_pinned_version(version):
            return None
        with self._lock:
            record = self._records.get((strategy_id, version))
            return copy.deepcopy(record) if record is not None else None

    def _paper_version(self, strategy_id) -> Optional[str]:
        for (sid, version), record in self._records.items():
            if sid == strategy_id and record["state"] == "paper":
                return version
        return None

    def transition(self, strategy_id, version, target, *, actor, at,
                   reason=None, backtest_evidence_sha256=None,
                   shadow_evidence_sha256=None, risk_approved=False,
                   approved_by=None) -> dict:
        stamp = _parse_at(at)
        with self._lock:
            self._check_stamp(stamp)
            # Unhashable ids crashed the dict lookup with no audit
            # entry; invalid identifiers simply have no record.
            record = self._records.get((strategy_id, version)) \
                if lifecycle.is_valid_identifier(strategy_id) \
                and lifecycle.is_pinned_version(version) else None

            def finish(allowed, why, detail=None):
                entry = self._append_audit(
                    at, stamp, "transition", strategy_id, version, actor,
                    allowed, why,
                    {"from_state": record["state"] if record else None,
                     # Never echo a raw caller target into the audit
                     # log: only known states (and the denied "live")
                     # are recorded, anything else is None.
                     "to_state": target if isinstance(target, str)
                     and target in lifecycle.STATES | {"live"} else None,
                     **(detail or {})})
                return {"allowed": allowed, "reason": why,
                        "strategy_id": strategy_id if lifecycle.is_valid_identifier(strategy_id) else None,
                        "version": version if lifecycle.is_pinned_version(version) else None,
                        "state": record["state"] if record else None,
                        "audit_entry": entry,
                        "live_trading_authorized": False}

            if record is None:
                return finish(False, "not_registered")
            if not lifecycle.is_valid_identifier(actor):
                return finish(False, "actor_required")
            if target == "paper" and self._paper_version(strategy_id) not in (None, version):
                return finish(False, "another_version_in_paper")
            # Evidence digests, not caller booleans, open the gates.
            if backtest_evidence_sha256 is not None and not _is_digest(backtest_evidence_sha256):
                return finish(False, "backtest_evidence_invalid")
            if shadow_evidence_sha256 is not None and not _is_digest(shadow_evidence_sha256):
                return finish(False, "shadow_evidence_invalid")
            supplied = [d for d in (backtest_evidence_sha256,
                                    shadow_evidence_sha256) if d is not None]
            # Also against evidence stored by an earlier transition: a
            # shadow digest equal to the recorded backtest digest is the
            # same artifact wearing two hats, whenever it was supplied.
            cross = (
                (shadow_evidence_sha256 is not None
                 and shadow_evidence_sha256
                 == record["backtest_evidence_sha256"])
                or (backtest_evidence_sha256 is not None
                    and backtest_evidence_sha256
                    == record["shadow_evidence_sha256"]))
            if cross or len(set(supplied)) != len(supplied) or any(
                    d in (record["artifact_sha256"],
                          record["config_sha256"]) for d in supplied):
                return finish(False, "evidence_digest_reused")
            verdict = lifecycle.transition(
                record["state"], target,
                backtest_passed=backtest_evidence_sha256 is not None,
                shadow_passed=shadow_evidence_sha256 is not None,
                risk_approved=risk_approved is True,
                approved_by=approved_by, version=version,
                requested_by=actor)
            if not verdict["allowed"]:
                return finish(False, verdict["reason"])
            record["state"] = target
            if backtest_evidence_sha256 is not None:
                record["backtest_evidence_sha256"] = backtest_evidence_sha256
            if shadow_evidence_sha256 is not None:
                record["shadow_evidence_sha256"] = shadow_evidence_sha256
            if target == "paper":
                record["ever_paper"] = True
                record["approved_by"] = approved_by
            return finish(True, "ok", {
                "backtest_evidence_sha256": backtest_evidence_sha256,
                "shadow_evidence_sha256": shadow_evidence_sha256,
                "approved_by": approved_by if lifecycle.is_valid_identifier(approved_by) else None,
                "reason_text": _clean_reason(reason),
            })

    def rollback(self, strategy_id, to_version, *, actor, approved_by,
                 reason, at) -> dict:
        """Switch paper deployment back to a previously-paper version."""
        stamp = _parse_at(at)
        with self._lock:
            self._check_stamp(stamp)
            current = self._paper_version(strategy_id) \
                if lifecycle.is_valid_identifier(strategy_id) else None
            target = self._records.get((strategy_id, to_version)) \
                if lifecycle.is_valid_identifier(strategy_id) \
                and lifecycle.is_pinned_version(to_version) else None

            def finish(allowed, why):
                entry = self._append_audit(
                    at, stamp, "rollback", strategy_id, to_version, actor,
                    allowed, why,
                    {"from_version": current, "to_version": to_version
                     if lifecycle.is_pinned_version(to_version) else None,
                     "approved_by": approved_by
                     if lifecycle.is_valid_identifier(approved_by) else None,
                     "reason_text": _clean_reason(reason)
                     if isinstance(reason, str) and reason.strip() else None})
                return {"allowed": allowed, "reason": why,
                        "strategy_id": strategy_id if lifecycle.is_valid_identifier(strategy_id) else None,
                        "paper_version": self._paper_version(strategy_id),
                        "audit_entry": entry,
                        "live_trading_authorized": False}

            if current is None:
                return finish(False, "no_paper_deployment")
            if target is None:
                return finish(False, "not_registered")
            if to_version == current:
                return finish(False, "already_paper_version")
            if target["state"] == "retired" or not target["ever_paper"]:
                return finish(False, "rollback_target_not_previously_approved")
            if not lifecycle.is_valid_identifier(actor):
                return finish(False, "actor_required")
            if not lifecycle.is_valid_identifier(approved_by):
                return finish(False, "approval_required")
            if actor.casefold() == approved_by.casefold():
                return finish(False, "separation_of_duties")
            if _clean_reason(reason) is None or not reason.strip():
                return finish(False, "reason_required")
            self._records[(strategy_id, current)]["state"] = "shadow"
            target["state"] = "paper"
            target["approved_by"] = approved_by
            return finish(True, "ok")
