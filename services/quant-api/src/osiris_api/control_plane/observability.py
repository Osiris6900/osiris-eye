"""Persistent low-cardinality metrics, OTLP/HTTP trace outbox and alert webhooks."""

from __future__ import annotations

import json
import math
import secrets
import time
from urllib.parse import urlsplit

from .database import Database, canonical, digest, identifier


class Observability:
    def __init__(self, db: Database, *, clock=time.time):
        self.db, self.clock = db, clock

    def observe(self, component: str, status: int, duration_ms: float):
        component = identifier(component)
        if (
            component not in {"platform", "vendor", "worker", "depth", "shadow"}
            or type(status) is not int
            or not 100 <= status <= 599
            or type(duration_ms) not in (int, float)
            or not math.isfinite(duration_ms)
            or not 0 <= duration_ms <= 3_600_000
        ):
            raise ValueError("invalid_metric")
        key = f"{component}:{status // 100}xx"
        with self.db.transaction() as conn:
            old = conn.execute(
                "SELECT body FROM cp_documents WHERE collection='metrics' AND id=?", (key,)
            ).fetchone()
            metric = json.loads(old[0]) if old else {"count": 0, "duration_ms": 0}
            metric["count"] += 1
            metric["duration_ms"] += duration_ms
            conn.execute(
                "INSERT INTO cp_documents VALUES ('metrics',?,1,?) ON CONFLICT(collection,id) "
                "DO UPDATE SET version=version+1,body=excluded.body",
                (key, canonical(metric).decode()),
            )
        trace_id, span_id, ended = (
            secrets.token_hex(16),
            secrets.token_hex(8),
            int(self.clock() * 1e9),
        )
        span = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": component,
            "startTimeUnixNano": str(ended - int(duration_ms * 1e6)),
            "endTimeUnixNano": str(ended),
            "attributes": [
                {"key": "http.response.status_code", "value": {"intValue": str(status)}}
            ],
            "status": {"code": 2 if status >= 500 else 1},
        }
        self.db.put(
            "telemetry-outbox", trace_id, {"kind": "trace", "payload": span, "delivered": False}
        )
        return trace_id

    def record_local_peer_observation(self, observation: dict) -> str:
        """Store one trace for a validated local peer-metrics sum. No peer ids."""
        required = (
            "peer_count",
            "connections",
            "disconnects",
            "published_messages",
            "cryptographically_verified_receipts",
            "unconfirmed_timeouts",
        )
        if (
            not isinstance(observation, dict)
            or observation.get("schema") != "osiris.peer-metrics-observation.v1"
            or observation.get("scope") != "local-node-process"
            or observation.get("latency_kind") != "verified_receipt_admission_ack"
            or observation.get("evidence_class") != "single_process_loopback_probe"
            or observation.get("independent_host_provenance_verified") is not False
            or observation.get("live_trading_authorized") is not False
            or any(type(observation.get(key)) is not int or not 0 <= observation[key] <= 2**64 - 1 for key in required)
        ):
            raise ValueError("invalid_peer_observation")
        if (
            observation["cryptographically_verified_receipts"] + observation["unconfirmed_timeouts"]
            > observation["published_messages"]
            or (observation["peer_count"] == 0 and any(observation[key] for key in required[1:]))
        ):
            raise ValueError("invalid_peer_observation")
        trace_id, span_id, ended = (
            secrets.token_hex(16),
            secrets.token_hex(8),
            int(self.clock() * 1e9),
        )
        attributes = [
            {"key": key, "value": {"intValue": str(observation[key])}} for key in required
        ]
        attributes.append({
            "key": "independent_host_provenance_verified",
            "value": {"boolValue": False},
        })
        attributes.append({
            "key": "evidence_class",
            "value": {"stringValue": "single_process_loopback_probe"},
        })
        span = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": "p2p.local_peer_metrics",
            "startTimeUnixNano": str(ended),
            "endTimeUnixNano": str(ended),
            "attributes": attributes,
            "status": {"code": 1},
        }
        self.db.put(
            "telemetry-outbox", trace_id, {"kind": "trace", "payload": span, "delivered": False}
        )
        return trace_id

    def alert(self, component: str, code: str, *, severity: str = "warning"):
        component, code = identifier(component), identifier(code)
        if severity not in {"warning", "critical"}:
            raise ValueError("invalid_alert_severity")
        bucket = int(self.clock() // 300)
        payload = {"component": component, "code": code, "severity": severity, "window": bucket}
        key = digest(payload)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO cp_documents VALUES ('telemetry-outbox',?,1,?) "
                "ON CONFLICT(collection,id) DO NOTHING",
                (key, canonical({"kind": "alert", "payload": payload, "delivered": False}).decode()),
            )
        return key

    def prometheus(self) -> str:
        lines = [
            "# TYPE osiris_requests_total counter",
            "# TYPE osiris_request_duration_ms_sum counter",
        ]
        for row in self.db.list("metrics"):
            component, status = row["id"].split(":")
            labels = f'component="{component}",status_class="{status}"'
            lines.extend(
                [
                    f"osiris_requests_total{{{labels}}} {row['value']['count']}",
                    f"osiris_request_duration_ms_sum{{{labels}}} {row['value']['duration_ms']}",
                ]
            )
        lines.extend(self._local_peer_lines())
        return "\n".join(lines) + "\n"

    def _local_peer_lines(self) -> list[str]:
        """Gauges from a stored local snapshot. Omitted when that snapshot is absent."""
        stored = self.db.get("peer-telemetry", "latest")
        report = stored["value"].get("report") if stored and isinstance(stored.get("value"), dict) else None
        try:
            from .peer_telemetry import observation_from_report

            observation = observation_from_report(report)
        except (ValueError, TypeError, AttributeError, KeyError):
            return []
        names = (
            ("osiris_p2p_peer_count", "peer_count"),
            ("osiris_p2p_connections", "connections"),
            ("osiris_p2p_disconnects", "disconnects"),
            ("osiris_p2p_published_messages", "published_messages"),
            ("osiris_p2p_verified_receipts", "cryptographically_verified_receipts"),
            ("osiris_p2p_unconfirmed_timeouts", "unconfirmed_timeouts"),
        )
        lines = [
            "# TYPE osiris_p2p_peer_count gauge",
            "# local-node-process snapshot; independent_host_provenance_verified=false",
        ]
        lines.extend(f"{name} {observation[key]}" for name, key in names)
        return lines

    def flush(
        self,
        transport,
        *,
        trace_endpoint: str | None = None,
        alert_endpoint: str | None = None,
        headers: dict | None = None,
        limit: int = 100,
    ) -> dict:
        for endpoint in (trace_endpoint, alert_endpoint):
            if endpoint:
                parsed = urlsplit(endpoint)
                if (
                    parsed.scheme != "https"
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                    or parsed.fragment
                ):
                    raise ValueError("https_telemetry_endpoint_required")
        delivered = 0
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("invalid_export_limit")
        kinds = (["trace"] if trace_endpoint else []) + (["alert"] if alert_endpoint else [])
        if not kinds:
            return {"delivered": 0, "delivery_semantics": "at_least_once_with_idempotency_key"}
        with self.db.transaction() as conn:
            pending = conn.execute(
                "SELECT id,version,body FROM cp_documents WHERE collection='telemetry-outbox' "
                "AND json_extract(body,'$.delivered')=0 "
                f"AND json_extract(body,'$.kind') IN ({','.join('?' for _ in kinds)}) "
                "ORDER BY rowid LIMIT ?",
                (*kinds, limit),
            ).fetchall()
        for record in pending:
            row = {
                "id": record["id"],
                "version": record["version"],
                "value": json.loads(record["body"]),
            }
            item = row["value"]
            endpoint = trace_endpoint if item["kind"] == "trace" else alert_endpoint
            if item["delivered"] or not endpoint:
                continue
            payload = (
                {
                    "resourceSpans": [
                        {
                            "resource": {
                                "attributes": [
                                    {
                                        "key": "service.name",
                                        "value": {"stringValue": "osiris-control-plane"},
                                    }
                                ]
                            },
                            "scopeSpans": [
                                {"scope": {"name": "osiris"}, "spans": [item["payload"]]}
                            ],
                        }
                    ]
                }
                if item["kind"] == "trace"
                else item["payload"]
            )
            response = transport.request(
                "POST",
                endpoint,
                body=payload,
                headers={**(headers or {}), "Idempotency-Key": row["id"]},
            )
            # OTLP can return HTTP 200 while rejecting spans. Keep the durable
            # item pending so that a partial success is never recorded as delivery.
            if item["kind"] == "trace":
                partial = response.get("partialSuccess", {}) if isinstance(response, dict) else None
                if not isinstance(partial, dict) or (
                    type(partial.get("rejectedSpans", 0)) not in (str, int)
                    or str(partial.get("rejectedSpans", 0)) != "0"
                ):
                    raise ValueError("trace_export_not_accepted")
            self.db.put(
                "telemetry-outbox",
                row["id"],
                {**item, "delivered": True},
                expected_version=row["version"],
            )
            delivered += 1
        return {"delivered": delivered, "delivery_semantics": "at_least_once_with_idempotency_key"}
