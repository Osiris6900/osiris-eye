"""Fail-closed clock-drift gate and monotonic per-origin event ordering.

Samples are the dict from ``control_plane.clock.measure_reply`` plus
``sampled_at``, or an injected peer offset with the same fields. This module
does not change the operating-system clock, does not authenticate NTS, and
does not replace signed replication. A missing, stale, future, or excessive
sample fails closed: the event is not admitted.

Digests detect a corrupted stored record. They are not a claim that the
database administrator is untrusted, and they are not independent-host proof.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time

from .database import MAX_SQLITE_INTEGER, Database, canonical, digest, identifier

DEFAULT_MAX_ABS_OFFSET_MS = 250
DEFAULT_MAX_EVENT_SKEW_MS = 1_000
DEFAULT_MAX_SAMPLE_AGE_S = 60
DEFAULT_MAX_ROUND_TRIP_MS = 5_000
MAX_OFFSET_MS = 86_400_000
MAX_EVENT_MS = 253_402_300_799_000
SAMPLE_EVIDENCE = "process_local_injected_or_loopback_sample"
EVENT_EVIDENCE = "single_process_monotonic_admission"

DECISIONS = "clock-drift-decisions"
LATEST = "clock-drift-latest"
COUNTERS = "clock-drift-counters"
EVENTS = "clock-ordered-events"
CURSORS = "clock-order-cursors"
REFUSALS = "clock-order-refusals"
LATCH = "clock-drift-latch"
QUARANTINE = "clock-drift-quarantine"

_DECISION_REASONS = (
    "excessive_clock_drift",
    "excessive_round_trip",
    "clock_sample_from_future",
    "stale_clock_sample",
)
_DECISION_KEYS = {
    "action",
    "admitted",
    "reasons",
    "offset_ms",
    "round_trip_ms",
    "stratum",
    "sampled_at",
    "evaluated_at",
    "max_abs_offset_ms",
    "peer_id",
    "record_id",
    "time_source_authenticated",
    "os_clock_changed",
    "independent_host_verified",
    "evidence_level",
    "live_trading_authorized",
    "decision_sha256",
}
_EVENT_KEYS = {
    "origin",
    "seq",
    "event_id",
    "event_ms",
    "content_sha256",
    "admitted_at",
    "decision_sha256",
    "peer_id",
    "independent_host_verified",
    "live_trading_authorized",
    "evidence_level",
    "event_sha256",
}
_REFUSAL_REASONS = frozenset({
    "clock_drift_not_measured",
    "clock_decision_ahead_of_authority",
    *_DECISION_REASONS,
    "event_timestamp_skew",
    "clock_event_time_regression",
    "clock_sequence_gap",
    "clock_sequence_regression",
    "clock_event_id_conflict",
    "operational_kill_switch_active",
    "peer_quarantined",
})
_LATCH_KEYS = {
    "active",
    "incident_id",
    "reason",
    "updated_at",
    "live_trading_authorized",
    "paper_kill_switch_released",
    "latch_sha256",
}
_QUARANTINE_KEYS = {
    "peer_id",
    "active",
    "incident_id",
    "reason",
    "updated_at",
    "live_trading_authorized",
    "paper_kill_switch_released",
    "quarantine_sha256",
}
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_UNBLOCK = (
    "At least two computers that are not the same machine and not loopback",
    "Operator-captured chrony or ntpd offset from each host against the agreed source",
    "Hostnames, UTC capture time, offset, stratum, and round trip in the sample file",
    "A named reviewer who accepts that capture; this process cannot sign that acceptance",
)


def _bound_int(value: object, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(name)
    return value


def _real(value: object, name: str, low: float, high: float) -> int | float:
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(name)
    return value


def _content_digest(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("invalid_content_digest")
    return value


def _seal(payload: dict, field: str) -> dict:
    sealed = dict(payload)
    sealed[field] = digest(payload)
    return sealed


def _clock_value(clock) -> int | float:
    now = clock() if callable(clock) else clock
    return _real(now, "invalid_authority_clock", 0, 253_402_300_799)


def sample_from_measurement(measurement: object, sampled_at: object) -> dict:
    """Attach a caller-supplied sample time to a ``measure_reply`` result."""
    required = {
        "offset_ms",
        "round_trip_ms",
        "stratum",
        "time_source_authenticated",
        "os_clock_changed",
    }
    if not isinstance(measurement, dict) or set(measurement) != required:
        raise ValueError("invalid_clock_sample")
    return {**measurement, "sampled_at": sampled_at}


def evaluate_sample(
    sample: object,
    *,
    now: object,
    peer_id: str = "local",
    max_abs_offset_ms: int = DEFAULT_MAX_ABS_OFFSET_MS,
    max_sample_age_s: int = DEFAULT_MAX_SAMPLE_AGE_S,
    max_round_trip_ms: int = DEFAULT_MAX_ROUND_TRIP_MS,
) -> dict:
    """Return a sealed decision. Excessive drift is fail-closed, not an exception."""
    peer_id = identifier(peer_id)
    max_abs_offset_ms = _bound_int(max_abs_offset_ms, "invalid_clock_policy", 1, 60_000)
    max_sample_age_s = _bound_int(max_sample_age_s, "invalid_clock_policy", 1, 86_400)
    max_round_trip_ms = _bound_int(max_round_trip_ms, "invalid_clock_policy", 1, 5_000)
    now = _real(now, "invalid_authority_clock", 0, 253_402_300_799)
    required = {
        "offset_ms",
        "round_trip_ms",
        "stratum",
        "time_source_authenticated",
        "os_clock_changed",
        "sampled_at",
    }
    if not isinstance(sample, dict) or set(sample) != required:
        raise ValueError("invalid_clock_sample")
    if sample["time_source_authenticated"] is not False:
        raise ValueError("unverified_time_authentication_claim")
    if sample["os_clock_changed"] is not False:
        raise ValueError("os_clock_change_refused")
    if type(sample["stratum"]) is not int or not 1 <= sample["stratum"] <= 15:
        raise ValueError("invalid_clock_sample")
    offset_ms = _real(sample["offset_ms"], "invalid_clock_sample", -MAX_OFFSET_MS, MAX_OFFSET_MS)
    round_trip_ms = _real(sample["round_trip_ms"], "invalid_clock_sample", 0, MAX_OFFSET_MS)
    sampled_at = _real(sample["sampled_at"], "invalid_clock_sample", 0, 253_402_300_799)
    reasons = []
    if abs(offset_ms) > max_abs_offset_ms:
        reasons.append("excessive_clock_drift")
    if round_trip_ms > max_round_trip_ms:
        reasons.append("excessive_round_trip")
    if sampled_at > now:
        reasons.append("clock_sample_from_future")
    elif now - sampled_at > max_sample_age_s:
        reasons.append("stale_clock_sample")
    admitted = not reasons
    payload = {
        "action": "admit" if admitted else "fail_closed",
        "admitted": admitted,
        "reasons": reasons,
        "offset_ms": offset_ms,
        "round_trip_ms": round_trip_ms,
        "stratum": sample["stratum"],
        "sampled_at": sampled_at,
        "evaluated_at": now,
        "max_abs_offset_ms": max_abs_offset_ms,
        "peer_id": peer_id,
        "record_id": "",
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "independent_host_verified": False,
        "evidence_level": SAMPLE_EVIDENCE,
        "live_trading_authorized": False,
    }
    return _seal(payload, "decision_sha256")


def _assign_record_id(decision: dict, record_id: str) -> dict:
    payload = {key: value for key, value in decision.items() if key != "decision_sha256"}
    payload["record_id"] = record_id
    return _seal(payload, "decision_sha256")


def _check_decision(value: object, peer_id: str) -> dict:
    if not isinstance(value, dict) or set(value) != _DECISION_KEYS:
        raise ValueError("clock_decision_corrupt")
    payload = {key: value[key] for key in value if key != "decision_sha256"}
    if value["decision_sha256"] != digest(payload):
        raise ValueError("clock_decision_digest_mismatch")
    reasons = value["reasons"]
    if (
        value["peer_id"] != peer_id
        or value["time_source_authenticated"] is not False
        or value["os_clock_changed"] is not False
        or value["independent_host_verified"] is not False
        or value["live_trading_authorized"] is not False
        or value["evidence_level"] != SAMPLE_EVIDENCE
        or value["admitted"] is not (value["action"] == "admit")
        or not isinstance(value["record_id"], str)
        or len(value["record_id"]) != 27
        or not value["record_id"].startswith("sample-")
        or not value["record_id"][7:].isdigit()
        or not isinstance(reasons, list)
        or reasons != [reason for reason in _DECISION_REASONS if reason in reasons]
        or (value["admitted"] is True) != (reasons == [])
        or type(value["stratum"]) is not int
        or not 1 <= value["stratum"] <= 15
        or type(value["max_abs_offset_ms"]) is not int
        or not 1 <= value["max_abs_offset_ms"] <= 60_000
        or ("excessive_clock_drift" in reasons)
        != (type(value["offset_ms"]) in (int, float)
            and abs(value["offset_ms"]) > value["max_abs_offset_ms"])
        or ("clock_sample_from_future" in reasons)
        != (type(value["sampled_at"]) in (int, float)
            and type(value["evaluated_at"]) in (int, float)
            and value["sampled_at"] > value["evaluated_at"])
    ):
        raise ValueError("clock_decision_corrupt")
    _real(value["offset_ms"], "clock_decision_corrupt", -MAX_OFFSET_MS, MAX_OFFSET_MS)
    _real(value["round_trip_ms"], "clock_decision_corrupt", 0, MAX_OFFSET_MS)
    _real(value["sampled_at"], "clock_decision_corrupt", 0, 253_402_300_799)
    _real(value["evaluated_at"], "clock_decision_corrupt", 0, 253_402_300_799)
    return value


def _control_text(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 240:
        raise ValueError("invalid_control_record")
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,;:_()/-")
    if any(character not in allowed for character in value):
        raise ValueError("invalid_control_record")
    return value


def _sealed_control(value: object, keys: set[str], field: str, error: str) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(error)
    payload = {key: value[key] for key in value if key != field}
    if value[field] != digest(payload):
        raise ValueError(error)
    if value["active"] is not True and value["active"] is not False:
        raise ValueError(error)
    if (
        value["live_trading_authorized"] is not False
        or value["paper_kill_switch_released"] is not False
    ):
        raise ValueError(error)
    _control_text(value["reason"])
    _real(value["updated_at"], error, 0, 253_402_300_799)
    if value["incident_id"] != "":
        identifier(value["incident_id"])
    return value


def read_latch_reason(conn) -> str | None:
    """Return a refusal reason when the operational latch is closed or corrupt."""
    row = conn.execute(
        "SELECT body FROM cp_documents WHERE collection=? AND id='kill-switch'",
        (LATCH,),
    ).fetchone()
    if row is None:
        return None
    value = _sealed_control(
        json.loads(row["body"]), _LATCH_KEYS, "latch_sha256", "clock_latch_corrupt"
    )
    if value["paper_kill_switch_released"] is not False:
        raise ValueError("clock_latch_corrupt")
    return "operational_kill_switch_active" if value["active"] is True else None


def read_quarantine_reason(conn, peer_id: str) -> str | None:
    row = conn.execute(
        "SELECT body FROM cp_documents WHERE collection=? AND id=?",
        (QUARANTINE, peer_id),
    ).fetchone()
    if row is None:
        return None
    value = _sealed_control(
        json.loads(row["body"]), _QUARANTINE_KEYS, "quarantine_sha256", "clock_quarantine_corrupt"
    )
    if value["peer_id"] != peer_id:
        raise ValueError("clock_quarantine_corrupt")
    if value["active"] is True and value["incident_id"] == "":
        raise ValueError("clock_quarantine_corrupt")
    return "peer_quarantined" if value["active"] is True else None


def store_latch(conn, *, active: bool, incident_id: str, reason: str, updated_at: object) -> dict:
    if active is not True and active is not False:
        raise ValueError("invalid_control_record")
    payload = {
        "active": active,
        "incident_id": "" if incident_id == "" else identifier(incident_id),
        "reason": _control_text(reason),
        "updated_at": _real(updated_at, "invalid_authority_clock", 0, 253_402_300_799),
        "live_trading_authorized": False,
        "paper_kill_switch_released": False,
    }
    stored = _seal(payload, "latch_sha256")
    conn.execute(
        "INSERT INTO cp_documents VALUES (?,?,1,?) ON CONFLICT(collection,id) DO UPDATE SET "
        "version=version+1, body=excluded.body",
        (LATCH, "kill-switch", canonical(stored).decode()),
    )
    return stored


def store_quarantine(
    conn, *, peer_id: str, active: bool, incident_id: str, reason: str, updated_at: object
) -> dict:
    if active is not True and active is not False:
        raise ValueError("invalid_control_record")
    peer_id = identifier(peer_id)
    if active is True and incident_id == "":
        raise ValueError("invalid_control_record")
    payload = {
        "peer_id": peer_id,
        "active": active,
        "incident_id": "" if incident_id == "" else identifier(incident_id),
        "reason": _control_text(reason),
        "updated_at": _real(updated_at, "invalid_authority_clock", 0, 253_402_300_799),
        "live_trading_authorized": False,
        "paper_kill_switch_released": False,
    }
    stored = _seal(payload, "quarantine_sha256")
    conn.execute(
        "INSERT INTO cp_documents VALUES (?,?,1,?) ON CONFLICT(collection,id) DO UPDATE SET "
        "version=version+1, body=excluded.body",
        (QUARANTINE, peer_id, canonical(stored).decode()),
    )
    return stored


class ClockOrderGate:
    """One process-local gate. ``peer_id`` names the clock this gate measured."""

    def __init__(
        self,
        db: Database,
        *,
        clock=time.time,
        peer_id: str = "local",
        max_abs_offset_ms: int = DEFAULT_MAX_ABS_OFFSET_MS,
        max_event_skew_ms: int = DEFAULT_MAX_EVENT_SKEW_MS,
        max_sample_age_s: int = DEFAULT_MAX_SAMPLE_AGE_S,
        max_round_trip_ms: int = DEFAULT_MAX_ROUND_TRIP_MS,
    ):
        if not isinstance(db, Database) or not callable(clock):
            raise ValueError("invalid_clock_gate")
        self.db = db
        self.clock = clock
        self.peer_id = identifier(peer_id)
        self.max_abs_offset_ms = _bound_int(max_abs_offset_ms, "invalid_clock_policy", 1, 60_000)
        self.max_event_skew_ms = _bound_int(max_event_skew_ms, "invalid_clock_policy", 0, 300_000)
        self.max_sample_age_s = _bound_int(max_sample_age_s, "invalid_clock_policy", 1, 86_400)
        self.max_round_trip_ms = _bound_int(max_round_trip_ms, "invalid_clock_policy", 1, 5_000)

    def record_sample(self, sample: object) -> dict:
        with self.db.transaction() as conn:
            now = _clock_value(self.clock)
            previous = self._latest(conn)
            if previous is not None and now < previous["evaluated_at"]:
                raise ValueError("authority_clock_rollback")
            stamped = evaluate_sample(
                sample,
                now=now,
                peer_id=self.peer_id,
                max_abs_offset_ms=self.max_abs_offset_ms,
                max_sample_age_s=self.max_sample_age_s,
                max_round_trip_ms=self.max_round_trip_ms,
            )
            if previous is not None and stamped["sampled_at"] < previous["sampled_at"]:
                raise ValueError("clock_sample_regression")
            record_id = f"sample-{self._take_counter(conn, 'decisions'):020d}"
            stored = _assign_record_id(stamped, record_id)
            _check_decision(stored, self.peer_id)
            self._insert(conn, DECISIONS, record_id, stored)
            self._upsert(conn, LATEST, self.peer_id, stored)
        return stored

    def latest(self) -> dict | None:
        with self.db.transaction() as conn:
            return self._latest(conn)

    def require_within_drift(self) -> dict:
        with self.db.transaction() as conn:
            now = _clock_value(self.clock)
            reason = self._drift_reason(conn, now)
            decision = self._latest(conn)
        if reason:
            raise ValueError(reason)
        return decision

    def refusal_reason(
        self, origin: str, seq: int, event_id: str, event_ms: int, content_sha256: str
    ) -> str | None:
        origin, event_id = identifier(origin), identifier(event_id)
        self._event_shape(seq, event_ms, content_sha256)
        with self.db.transaction() as conn:
            now = _clock_value(self.clock)
            return self._refusal_reason(conn, origin, seq, event_id, event_ms, now)

    def admit(
        self, origin: str, seq: int, event_id: str, event_ms: int, content_sha256: str
    ) -> dict:
        origin, event_id = identifier(origin), identifier(event_id)
        self._event_shape(seq, event_ms, content_sha256)
        content_sha256 = _content_digest(content_sha256)
        refused = None
        admitted = None
        with self.db.transaction() as conn:
            now = _clock_value(self.clock)
            reason = self._refusal_reason(conn, origin, seq, event_id, event_ms, now)
            if reason:
                self._append_refusal(
                    conn, origin, seq, event_id, event_ms, content_sha256, reason, now
                )
                refused = reason
            else:
                admitted = self._append_event(
                    conn, origin, seq, event_id, event_ms, content_sha256, now
                )
        if refused:
            raise ValueError(refused)
        return admitted

    def record_refusal(
        self,
        origin: str,
        seq: int,
        event_id: str,
        event_ms: int,
        content_sha256: str,
        reason: str,
    ) -> dict:
        origin, event_id = identifier(origin), identifier(event_id)
        self._event_shape(seq, event_ms, content_sha256)
        if reason not in _REFUSAL_REASONS:
            raise ValueError("invalid_refusal_reason")
        with self.db.transaction() as conn:
            now = _clock_value(self.clock)
            actual = self._refusal_reason(conn, origin, seq, event_id, event_ms, now)
            if actual != reason:
                raise ValueError("refusal_reason_mismatch")
            return self._append_refusal(
                conn, origin, seq, event_id, event_ms, content_sha256, reason, now
            )

    def events(self, origin: str) -> list[dict]:
        origin = identifier(origin)
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT body FROM cp_documents WHERE collection=? AND "
                "json_extract(body,'$.origin')=? ORDER BY json_extract(body,'$.seq')",
                (EVENTS, origin),
            ).fetchall()
        events = [_check_event(json.loads(row["body"]), origin) for row in rows]
        if [item["seq"] for item in events] != list(range(1, len(events) + 1)):
            raise ValueError("clock_event_log_corrupt")
        if len({item["event_id"] for item in events}) != len(events):
            raise ValueError("clock_event_log_corrupt")
        if any(b["event_ms"] < a["event_ms"] for a, b in zip(events, events[1:])):
            raise ValueError("clock_event_log_corrupt")
        return events

    def _latest(self, conn) -> dict | None:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (LATEST, self.peer_id),
        ).fetchone()
        if row is None:
            return None
        return _check_decision(json.loads(row["body"]), self.peer_id)

    def _drift_reason(self, conn, now: float) -> str | None:
        decision = self._latest(conn)
        if decision is None:
            return "clock_drift_not_measured"
        if now < decision["evaluated_at"]:
            return "clock_decision_ahead_of_authority"
        if decision["action"] != "admit":
            return decision["reasons"][0]
        if abs(decision["offset_ms"]) > self.max_abs_offset_ms:
            return "excessive_clock_drift"
        if decision["round_trip_ms"] > self.max_round_trip_ms:
            return "excessive_round_trip"
        if now - decision["sampled_at"] > self.max_sample_age_s:
            return "stale_clock_sample"
        return None

    def _refusal_reason(self, conn, origin, seq, event_id, event_ms, now) -> str | None:
        latched = read_latch_reason(conn)
        if latched:
            return latched
        quarantined = read_quarantine_reason(conn, self.peer_id)
        if quarantined:
            return quarantined
        reason = self._drift_reason(conn, now)
        if reason:
            return reason
        if abs(event_ms - (now * 1000)) > self.max_event_skew_ms:
            return "event_timestamp_skew"
        cursor = self._cursor(conn, origin)
        if cursor is not None and event_ms < cursor["last_event_ms"]:
            return "clock_event_time_regression"
        duplicate_seq = conn.execute(
            "SELECT 1 FROM cp_documents WHERE collection=? AND "
            "json_extract(body,'$.origin')=? AND json_extract(body,'$.seq')=?",
            (EVENTS, origin, seq),
        ).fetchone()
        if duplicate_seq is not None:
            return "clock_sequence_regression"
        last_seq = 0 if cursor is None else cursor["last_seq"]
        if seq <= last_seq:
            return "clock_sequence_regression"
        if last_seq == MAX_SQLITE_INTEGER or seq != last_seq + 1:
            return "clock_sequence_gap"
        existing = conn.execute(
            "SELECT 1 FROM cp_documents WHERE collection=? AND id=?",
            (EVENTS, event_id),
        ).fetchone()
        if existing is not None:
            return "clock_event_id_conflict"
        return None

    def _cursor(self, conn, origin: str) -> dict | None:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (CURSORS, origin),
        ).fetchone()
        if row is None:
            return None
        value = json.loads(row["body"])
        if (
            not isinstance(value, dict)
            or set(value) != {"origin", "last_seq", "last_event_id", "last_event_ms"}
            or value["origin"] != origin
            or type(value["last_seq"]) is not int
            or not 1 <= value["last_seq"] <= MAX_SQLITE_INTEGER
            or type(value["last_event_ms"]) is not int
            or not 0 <= value["last_event_ms"] <= MAX_EVENT_MS
        ):
            raise ValueError("clock_cursor_corrupt")
        identifier(value["last_event_id"])
        event_row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (EVENTS, value["last_event_id"]),
        ).fetchone()
        if event_row is None:
            raise ValueError("clock_cursor_corrupt")
        event = _check_event(json.loads(event_row["body"]), origin)
        if (
            event["seq"] != value["last_seq"]
            or event["event_ms"] != value["last_event_ms"]
            or event["event_id"] != value["last_event_id"]
        ):
            raise ValueError("clock_cursor_corrupt")
        return value

    def _append_event(self, conn, origin, seq, event_id, event_ms, content_sha256, now) -> dict:
        decision = self._latest(conn)
        payload = {
            "origin": origin,
            "seq": seq,
            "event_id": event_id,
            "event_ms": event_ms,
            "content_sha256": content_sha256,
            "admitted_at": now,
            "decision_sha256": decision["decision_sha256"],
            "peer_id": self.peer_id,
            "independent_host_verified": False,
            "live_trading_authorized": False,
            "evidence_level": EVENT_EVIDENCE,
        }
        stored = _seal(payload, "event_sha256")
        self._insert(conn, EVENTS, event_id, stored)
        self._upsert(
            conn,
            CURSORS,
            origin,
            {
                "origin": origin,
                "last_seq": seq,
                "last_event_id": event_id,
                "last_event_ms": event_ms,
            },
        )
        return stored

    def _append_refusal(
        self, conn, origin, seq, event_id, event_ms, content_sha256, reason, now
    ) -> dict:
        record_id = f"refuse-{self._take_counter(conn, 'refusals'):020d}"
        stored = {
            "record_id": record_id,
            "origin": origin,
            "seq": seq,
            "event_id": event_id,
            "event_ms": event_ms,
            "content_sha256": content_sha256,
            "reason": reason,
            "refused_at": now,
            "peer_id": self.peer_id,
            "independent_host_verified": False,
            "live_trading_authorized": False,
        }
        self._insert(conn, REFUSALS, record_id, stored)
        return stored

    def _take_counter(self, conn, name: str) -> int:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (COUNTERS, name),
        ).fetchone()
        if row is None:
            current = 1
        else:
            body = json.loads(row["body"])
            current = body.get("next") if isinstance(body, dict) else None
            if type(current) is not int or not 1 <= current <= MAX_SQLITE_INTEGER:
                raise ValueError("clock_decision_log_corrupt")
        self._upsert(conn, COUNTERS, name, {"next": current + 1})
        return current

    @staticmethod
    def _insert(conn, collection: str, key: str, value: dict) -> None:
        try:
            conn.execute(
                "INSERT INTO cp_documents VALUES (?,?,1,?)",
                (collection, key, canonical(value).decode()),
            )
        except sqlite3.IntegrityError:
            raise ValueError("clock_decision_log_corrupt") from None

    @staticmethod
    def _upsert(conn, collection: str, key: str, value: dict) -> None:
        conn.execute(
            "INSERT INTO cp_documents VALUES (?,?,1,?) ON CONFLICT(collection,id) DO UPDATE SET "
            "version=version+1, body=excluded.body",
            (collection, key, canonical(value).decode()),
        )

    @staticmethod
    def _event_shape(seq: object, event_ms: object, content_sha256: object) -> None:
        if type(seq) is not int or not 1 <= seq <= MAX_SQLITE_INTEGER:
            raise ValueError("invalid_sequence")
        if type(event_ms) is not int or not 0 <= event_ms <= MAX_EVENT_MS:
            raise ValueError("invalid_event_timestamp")
        _content_digest(content_sha256)


def _check_event(value: object, origin: str) -> dict:
    if not isinstance(value, dict) or set(value) != _EVENT_KEYS:
        raise ValueError("clock_event_corrupt")
    payload = {key: value[key] for key in value if key != "event_sha256"}
    if value["event_sha256"] != digest(payload) or value["origin"] != origin:
        raise ValueError("clock_event_corrupt")
    if (
        value["independent_host_verified"] is not False
        or value["live_trading_authorized"] is not False
        or value["evidence_level"] != EVENT_EVIDENCE
        or type(value["seq"]) is not int
        or not 1 <= value["seq"] <= MAX_SQLITE_INTEGER
        or type(value["event_ms"]) is not int
        or not 0 <= value["event_ms"] <= MAX_EVENT_MS
    ):
        raise ValueError("clock_event_corrupt")
    identifier(value["event_id"])
    identifier(value["peer_id"])
    _content_digest(value["content_sha256"])
    _content_digest(value["decision_sha256"])
    _real(value["admitted_at"], "clock_event_corrupt", 0, 253_402_300_799)
    return value


def admit_mesh(
    gates: object,
    origin: str,
    seq: int,
    event_id: str,
    event_ms: int,
    content_sha256: str,
) -> list[dict]:
    """Admit one event on every gate; preflight refusals admit it on none.

    This is a single-process stand-in. Each gate must own a different database.
    It is not a distributed transaction and not independent-host acceptance.
    """
    if (
        not isinstance(gates, list)
        or not 1 <= len(gates) <= 32
        or any(not isinstance(gate, ClockOrderGate) for gate in gates)
    ):
        raise ValueError("invalid_clock_mesh")
    if len({gate.db.path for gate in gates}) != len(gates):
        raise ValueError("clock_mesh_database_not_isolated")
    if len({gate.peer_id for gate in gates}) != len(gates):
        raise ValueError("clock_mesh_peer_not_distinct")
    reasons = [
        gate.refusal_reason(origin, seq, event_id, event_ms, content_sha256) for gate in gates
    ]
    if any(reason is not None for reason in reasons):
        first = next(reason for reason in reasons if reason is not None)
        for gate, reason in zip(gates, reasons):
            if reason is not None:
                gate.record_refusal(origin, seq, event_id, event_ms, content_sha256, reason)
        raise ValueError(first)
    admitted = []
    for index, gate in enumerate(gates):
        try:
            admitted.append(gate.admit(origin, seq, event_id, event_ms, content_sha256))
        except ValueError as exc:
            # Preflight cannot make separate databases atomic: a clock can move
            # between check and admit. Never pretend none admitted when some did;
            # record refusals on the rest and name the partial admission.
            for remaining in gates[index + 1:]:
                try:
                    reason = remaining.refusal_reason(
                        origin, seq, event_id, event_ms, content_sha256
                    )
                    if reason is not None:
                        remaining.record_refusal(
                            origin, seq, event_id, event_ms, content_sha256, reason
                        )
                except ValueError:
                    pass
            if admitted:
                raise ValueError(f"clock_mesh_partial_admission:{exc}") from None
            raise
    return admitted


def assess_operator_samples(document: object) -> dict:
    """Score an operator file. The result stays BLOCKED and unverified."""
    if not isinstance(document, dict) or not document:
        raise ValueError("invalid_operator_clock_bundle")
    if (
        document.get("independent_host_verified") is True
        or document.get("release_gate_accepted") is True
        or document.get("live_trading_authorized") is True
    ):
        raise ValueError("fabricated_independent_host_claim")
    allowed = {
        "evidence_level",
        "hosts",
        "now",
        "independent_host_verified",
        "release_gate_accepted",
        "live_trading_authorized",
    }
    if (
        set(document) - allowed
        or not {"evidence_level", "hosts", "now"} <= set(document)
        or document["evidence_level"] != "operator_supplied_samples"
    ):
        raise ValueError("invalid_operator_clock_bundle")
    hosts = document["hosts"]
    if not isinstance(hosts, list) or not 1 <= len(hosts) <= 32:
        raise ValueError("invalid_operator_clock_bundle")
    seen = set()
    duplicate = False
    loopback = False
    scored = []
    for host in hosts:
        if not isinstance(host, dict) or set(host) != {
            "host_id",
            "offset_ms",
            "round_trip_ms",
            "stratum",
            "time_source_authenticated",
            "os_clock_changed",
            "sampled_at",
        }:
            raise ValueError("invalid_operator_clock_bundle")
        host_id = identifier(host["host_id"])
        duplicate = duplicate or host_id in seen
        seen.add(host_id)
        lowered = host_id.lower().rstrip(".")
        loopback = (
            loopback
            or lowered in _LOCAL_HOSTS
            or lowered.endswith(".localhost")
            or lowered.startswith("127.")
            or lowered.startswith("0.")
        )
        sample = {key: host[key] for key in host if key != "host_id"}
        decision = evaluate_sample(sample, now=document["now"], peer_id=host_id)
        scored.append({
            "host_id": host_id,
            "admitted": decision["admitted"],
            "reasons": decision["reasons"],
        })
    mesh_admitted = (
        len(scored) >= 2
        and all(item["admitted"] for item in scored)
        and not duplicate
        and not loopback
    )
    return {
        "status": "BLOCKED",
        "blocked_reason": (
            "Operator samples are not independent-host evidence. "
            + " ".join(_UNBLOCK)
        ),
        "drift_check": "within_bound" if mesh_admitted else "fail_closed",
        "mesh_admitted": mesh_admitted,
        "hosts": scored,
        "duplicate_host_ids": duplicate,
        "loopback_or_local_hosts": loopback,
        "independent_host_verified": False,
        "release_gate_accepted": False,
        "live_trading_authorized": False,
        "evidence_level": "operator_supplied_samples",
        "unblock": list(_UNBLOCK),
    }
