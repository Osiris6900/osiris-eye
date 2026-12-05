"""Latched incident records, kill switch and peer quarantine.

Excessive clock drift opens a critical incident, latches the operational kill
switch and quarantines that peer. ``ClockOrderGate.admit`` then fails closed
until an operator resolves the incident, including after a later sample is
inside the drift bound. Resolution never releases the paper-ledger kill
switch and never authorizes live trading.

This is process-local control state. It is not independent operator acceptance.
"""

from __future__ import annotations

import json
import time

from .clock_ordering import (
    LATEST,
    QUARANTINE,
    ClockOrderGate,
    _check_decision,
    _clock_value,
    read_latch_reason,
    read_quarantine_reason,
    store_latch,
    store_quarantine,
)
from .database import MAX_SQLITE_INTEGER, Database, canonical, digest, identifier

ENTRIES = "incident-entries"
HEADS = "incident-heads"
OPEN_PEER = "incident-open-peer"
COUNTERS = "incident-counters"
CLOCK = "incident-clock"
EVIDENCE = "process_local_incident_control"
_ENTRY_KEYS = {
    "record_id",
    "incident_id",
    "seq",
    "kind",
    "severity",
    "source",
    "actor",
    "peer_id",
    "summary",
    "reason",
    "recorded_at",
    "previous_sha256",
    "kill_latched",
    "peer_quarantined",
    "live_trading_authorized",
    "independent_operator_accepted",
    "paper_kill_switch_released",
    "evidence_level",
    "entry_sha256",
}


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 240:
        raise ValueError(name)
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,;:_()/-")
    if any(character not in allowed for character in value):
        raise ValueError(name)
    return value


def _seal(payload: dict, field: str) -> dict:
    sealed = dict(payload)
    sealed[field] = digest(payload)
    return sealed


def _check_entry(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != _ENTRY_KEYS:
        raise ValueError("incident_record_corrupt")
    payload = {key: value[key] for key in value if key != "entry_sha256"}
    if value["entry_sha256"] != digest(payload):
        raise ValueError("incident_record_corrupt")
    if (
        value["kind"] not in {"opened", "resolved"}
        or value["severity"] not in {"warning", "critical"}
        or value["source"] not in {"clock_drift", "operator"}
        or value["evidence_level"] != EVIDENCE
        or value["live_trading_authorized"] is not False
        or value["independent_operator_accepted"] is not False
        or value["paper_kill_switch_released"] is not False
        or value["kill_latched"] not in (True, False)
        or value["peer_quarantined"] not in (True, False)
        or type(value["seq"]) is not int
        or not 1 <= value["seq"] <= MAX_SQLITE_INTEGER
    ):
        raise ValueError("incident_record_corrupt")
    identifier(value["actor"])
    identifier(value["incident_id"])
    if value["peer_id"] != "":
        identifier(value["peer_id"])
    _text(value["summary"], "incident_record_corrupt")
    _text(value["reason"], "incident_record_corrupt")
    if value["previous_sha256"] != "" and (
        len(value["previous_sha256"]) != 64
        or any(character not in "0123456789abcdef" for character in value["previous_sha256"])
    ):
        raise ValueError("incident_record_corrupt")
    if type(value["recorded_at"]) not in (int, float):
        raise ValueError("incident_record_corrupt")
    return value


class IncidentService:
    def __init__(self, db: Database, *, clock=None):
        if not isinstance(db, Database) or (clock is not None and not callable(clock)):
            raise ValueError("invalid_incident_service")
        self.db = db
        self.clock = clock or time.time

    def open_from_drift(self, gate: ClockOrderGate, actor: str = "clock-gate") -> dict:
        self._same_database(gate)
        actor = identifier(actor)
        decision = gate.latest()
        if decision is None:
            raise ValueError("clock_drift_not_measured")
        if "excessive_clock_drift" not in decision["reasons"]:
            raise ValueError("clock_drift_not_excessive")
        with self.db.transaction() as conn:
            now = self._now()
            self._observe(conn, now)
            existing = self._open_peer(conn, gate.peer_id)
            if existing is not None:
                if existing["source"] != "clock_drift":
                    raise ValueError("peer_incident_open")
                return existing
            return self._open(
                conn,
                now=now,
                actor=actor,
                peer_id=gate.peer_id,
                severity="critical",
                source="clock_drift",
                summary="excessive clock drift",
                reason="excessive_clock_drift",
                kill_latched=True,
                peer_quarantined=True,
            )

    def open_operator(
        self, actor: str, summary: str, severity: str, peer_id: str | None = None
    ) -> dict:
        actor = identifier(actor)
        summary = _text(summary, "invalid_incident_summary")
        if severity not in {"warning", "critical"}:
            raise ValueError("invalid_incident_severity")
        peer = "" if peer_id is None else identifier(peer_id)
        with self.db.transaction() as conn:
            now = self._now()
            self._observe(conn, now)
            if peer and self._open_peer(conn, peer) is not None:
                raise ValueError("peer_incident_open")
            return self._open(
                conn,
                now=now,
                actor=actor,
                peer_id=peer,
                severity=severity,
                source="operator",
                summary=summary,
                reason="operator_opened",
                kill_latched=severity == "critical",
                peer_quarantined=peer != "",
            )

    def resolve(self, incident_id: str, actor: str, reason: str, gate: ClockOrderGate) -> dict:
        incident_id = identifier(incident_id)
        actor = identifier(actor)
        reason = _text(reason, "invalid_resolution_reason")
        self._same_database(gate)
        now = self._now()
        self._reject_rollback(now)
        gate.require_within_drift()
        with self.db.transaction() as conn:
            now = self._now()
            self._observe(conn, now)
            chain = self._chain(conn, incident_id)
            current = chain[-1]
            if current["kind"] == "resolved":
                raise ValueError("incident_already_resolved")
            entry = self._append(
                conn,
                current,
                now=now,
                actor=actor,
                summary=current["summary"],
                reason=reason,
                kill_latched=False,
                peer_quarantined=False,
                kind="resolved",
            )
            if current["peer_id"]:
                store_quarantine(
                    conn,
                    peer_id=current["peer_id"],
                    active=False,
                    incident_id=incident_id,
                    reason="incident_resolved",
                    updated_at=now,
                )
                conn.execute(
                    "DELETE FROM cp_documents WHERE collection=? AND id=?",
                    (OPEN_PEER, current["peer_id"]),
                )
            self._refresh_latch(conn, now)
            return entry

    def engage_paper_kill_switch(self) -> dict:
        """Ask the existing paper ledger to latch its kill switch. Never clears it."""
        with self.db.transaction() as conn:
            now = self._now()
            self._observe(conn, now)
            if read_latch_reason(conn) != "operational_kill_switch_active":
                raise ValueError("operational_kill_switch_not_latched")
        from osiris_api.paper_execution import set_kill_switch

        result = set_kill_switch(True)
        if (
            not isinstance(result, dict)
            or result.get("kill_switch_active") is not True
            or result.get("live_execution") is not False
            or result.get("broker_order_submitted") is not False
        ):
            raise ValueError("paper_kill_switch_not_engaged")
        return {
            "paper_kill_switch_active": True,
            "paper_kill_switch_released": False,
            "live_trading_authorized": False,
            "broker_order_submitted": False,
            "independent_operator_accepted": False,
            "evidence_level": EVIDENCE,
        }

    def status(self) -> dict:
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT body FROM cp_documents WHERE collection=? ORDER BY id",
                (HEADS,),
            ).fetchall()
            open_incidents = []
            for row in rows:
                entry = _check_entry(json.loads(row["body"]))
                if entry["kind"] == "resolved":
                    continue
                open_incidents.append({
                    "incident_id": entry["incident_id"],
                    "severity": entry["severity"],
                    "source": entry["source"],
                    "peer_id": entry["peer_id"],
                    "summary": entry["summary"],
                    "kill_latched": entry["kill_latched"],
                })
            quarantined = []
            for row in conn.execute(
                "SELECT id FROM cp_documents WHERE collection=? ORDER BY id",
                (QUARANTINE,),
            ):
                if read_quarantine_reason(conn, row["id"]) == "peer_quarantined":
                    quarantined.append(row["id"])
            latched = read_latch_reason(conn) == "operational_kill_switch_active"
            clock_rows = conn.execute(
                "SELECT id, body FROM cp_documents WHERE collection=? ORDER BY id",
                (LATEST,),
            ).fetchall()
            clock_decisions = []
            for row in clock_rows:
                decision = _check_decision(json.loads(row["body"]), row["id"])
                clock_decisions.append({
                    "peer_id": row["id"],
                    "admitted": decision["admitted"],
                    "reasons": decision["reasons"],
                    "offset_ms": decision["offset_ms"],
                    "evaluated_at": decision["evaluated_at"],
                    "time_source_authenticated": False,
                    "independent_host_verified": False,
                })
        return {
            "open_incidents": open_incidents,
            "kill_switch_latched": latched,
            "quarantined_peers": quarantined,
            "clock_decisions": clock_decisions,
            "live_trading_authorized": False,
            "independent_operator_accepted": False,
            "paper_kill_switch_released": False,
            "evidence_level": EVIDENCE,
        }

    def _open(self, conn, **fields) -> dict:
        count = conn.execute(
            "SELECT COUNT(*) FROM cp_documents WHERE collection=?", (HEADS,)
        ).fetchone()[0]
        if count >= 1000:
            raise ValueError("too_many_incidents")
        number = self._counter(conn)
        incident_id = f"inc-{number:020d}"
        record_id = f"entry-{number:020d}"
        payload = {
            "record_id": record_id,
            "incident_id": incident_id,
            "seq": 1,
            "kind": "opened",
            "severity": fields["severity"],
            "source": fields["source"],
            "actor": fields["actor"],
            "peer_id": fields["peer_id"],
            "summary": fields["summary"],
            "reason": fields["reason"],
            "recorded_at": fields["now"],
            "previous_sha256": "",
            "kill_latched": fields["kill_latched"],
            "peer_quarantined": fields["peer_quarantined"],
            "live_trading_authorized": False,
            "independent_operator_accepted": False,
            "paper_kill_switch_released": False,
            "evidence_level": EVIDENCE,
        }
        stored = _seal(payload, "entry_sha256")
        _check_entry(stored)
        self._insert(conn, ENTRIES, record_id, stored)
        self._upsert(conn, HEADS, incident_id, stored)
        if fields["peer_id"]:
            self._upsert(conn, OPEN_PEER, fields["peer_id"], {
                "peer_id": fields["peer_id"],
                "incident_id": incident_id,
            })
            if fields["peer_quarantined"]:
                store_quarantine(
                    conn,
                    peer_id=fields["peer_id"],
                    active=True,
                    incident_id=incident_id,
                    reason=fields["reason"],
                    updated_at=fields["now"],
                )
        if fields["kill_latched"]:
            store_latch(
                conn,
                active=True,
                incident_id=incident_id,
                reason=fields["reason"],
                updated_at=fields["now"],
            )
        return stored

    def _append(self, conn, current, **fields) -> dict:
        number = self._counter(conn)
        record_id = f"entry-{number:020d}"
        payload = {
            "record_id": record_id,
            "incident_id": current["incident_id"],
            "seq": current["seq"] + 1,
            "kind": fields["kind"],
            "severity": current["severity"],
            "source": current["source"],
            "actor": fields["actor"],
            "peer_id": current["peer_id"],
            "summary": fields["summary"],
            "reason": fields["reason"],
            "recorded_at": fields["now"],
            "previous_sha256": current["entry_sha256"],
            "kill_latched": fields["kill_latched"],
            "peer_quarantined": fields["peer_quarantined"],
            "live_trading_authorized": False,
            "independent_operator_accepted": False,
            "paper_kill_switch_released": False,
            "evidence_level": EVIDENCE,
        }
        stored = _seal(payload, "entry_sha256")
        _check_entry(stored)
        self._insert(conn, ENTRIES, record_id, stored)
        self._upsert(conn, HEADS, current["incident_id"], stored)
        return stored

    def _refresh_latch(self, conn, now) -> None:
        rows = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? ORDER BY id", (HEADS,)
        ).fetchall()
        holder = None
        for row in rows:
            entry = _check_entry(json.loads(row["body"]))
            if entry["kind"] != "resolved" and entry["kill_latched"] is True:
                holder = entry
                break
        if holder is None:
            store_latch(
                conn,
                active=False,
                incident_id="",
                reason="incident_resolved",
                updated_at=now,
            )
        else:
            store_latch(
                conn,
                active=True,
                incident_id=holder["incident_id"],
                reason=holder["reason"],
                updated_at=now,
            )

    def _open_peer(self, conn, peer_id: str) -> dict | None:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (OPEN_PEER, peer_id),
        ).fetchone()
        if row is None:
            return None
        body = json.loads(row["body"])
        if not isinstance(body, dict) or body.get("peer_id") != peer_id:
            raise ValueError("incident_index_corrupt")
        chain = self._chain(conn, identifier(body["incident_id"]))
        current = chain[-1]
        if current["kind"] != "resolved" and current["peer_id"] != peer_id:
            raise ValueError("incident_index_corrupt")
        if current["kind"] == "resolved":
            return None
        return current

    def _chain(self, conn, incident_id: str) -> list[dict]:
        rows = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND "
            "json_extract(body,'$.incident_id')=? ORDER BY json_extract(body,'$.seq')",
            (ENTRIES, incident_id),
        ).fetchall()
        if not rows:
            raise ValueError("incident_not_found")
        entries = [_check_entry(json.loads(row["body"])) for row in rows]
        previous = ""
        for index, entry in enumerate(entries, start=1):
            if entry["incident_id"] != incident_id or entry["seq"] != index:
                raise ValueError("incident_record_corrupt")
            if entry["previous_sha256"] != previous:
                raise ValueError("incident_record_corrupt")
            previous = entry["entry_sha256"]
        head = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (HEADS, incident_id),
        ).fetchone()
        if head is None:
            raise ValueError("incident_record_corrupt")
        head_entry = _check_entry(json.loads(head["body"]))
        if head_entry["entry_sha256"] != entries[-1]["entry_sha256"]:
            raise ValueError("incident_record_corrupt")
        return entries

    def _observe(self, conn, now) -> None:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id='observed'",
            (CLOCK,),
        ).fetchone()
        if row is not None:
            self._checked_clock(json.loads(row["body"]), now)
        stored = _seal({"observed_at": now}, "clock_sha256")
        self._upsert(conn, CLOCK, "observed", stored)

    def _reject_rollback(self, now) -> None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection=? AND id='observed'",
                (CLOCK,),
            ).fetchone()
        if row is None:
            return
        self._checked_clock(json.loads(row["body"]), now)

    @staticmethod
    def _checked_clock(body: object, now) -> None:
        if not isinstance(body, dict):
            raise ValueError("incident_clock_corrupt")
        payload = {key: body[key] for key in body if key != "clock_sha256"}
        observed = payload.get("observed_at")
        if body.get("clock_sha256") != digest(payload) or type(observed) not in (int, float):
            raise ValueError("incident_clock_corrupt")
        if now < observed:
            raise ValueError("authority_clock_rollback")

    def _counter(self, conn) -> int:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id='next'",
            (COUNTERS,),
        ).fetchone()
        current = 1 if row is None else json.loads(row["body"]).get("next")
        if type(current) is not int or not 1 <= current <= MAX_SQLITE_INTEGER:
            raise ValueError("incident_record_corrupt")
        self._upsert(conn, COUNTERS, "next", {"next": current + 1})
        return current

    def _now(self):
        return _clock_value(self.clock)

    def _same_database(self, gate: ClockOrderGate) -> None:
        if not isinstance(gate, ClockOrderGate) or gate.db.path != self.db.path:
            raise ValueError("incident_clock_database_mismatch")

    @staticmethod
    def _insert(conn, collection: str, key: str, value: dict) -> None:
        conn.execute(
            "INSERT INTO cp_documents VALUES (?,?,1,?)",
            (collection, key, canonical(value).decode()),
        )

    @staticmethod
    def _upsert(conn, collection: str, key: str, value: dict) -> None:
        conn.execute(
            "INSERT INTO cp_documents VALUES (?,?,1,?) ON CONFLICT(collection,id) DO UPDATE SET "
            "version=version+1, body=excluded.body",
            (collection, key, canonical(value).decode()),
        )
