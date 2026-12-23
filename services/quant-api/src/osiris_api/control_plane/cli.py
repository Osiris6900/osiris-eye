"""Explicit operator commands. No service or external operation starts on import."""

from __future__ import annotations

import argparse
import base64
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from .agents import JobWorker
from .clock import probe
from .coordination import Coordinator
from .custody import S3Custody
from .database import Database
from .deployment import KubernetesTarget, RolloutController
from .observability import Observability
from .peer_telemetry import collect
from .replication import Replicator
from .secrets import KeyConfigurationError, resolve_reference, run_keys_action
from .vendors import HttpJson


class RemoteQueue:
    def __init__(self, origin: str, session_token: str, transport):
        self.origin, self.transport = origin.rstrip("/"), transport
        self.headers = {"Authorization": "Session " + session_token}

    def claim(self, worker, kinds, *, ttl=60):
        return self.transport.request(
            "POST",
            self.origin + "/control-plane/workers/claim",
            headers=self.headers,
            body={"kinds": kinds},
        )["job"]

    def finish(self, job_id, worker, token, result, *, failed=False):
        from .database import identifier

        return self.transport.request(
            "POST",
            self.origin + "/control-plane/workers/" + identifier(job_id) + "/finish",
            headers=self.headers,
            body={"claim_token": token, "result": result, "failed": failed},
        )


def _keys(parser, args) -> None:
    if not args.action:
        parser.error("--action is required")
    try:
        result = run_keys_action(
            args.action,
            database=args.database or os.getenv("OSIRIS_CONTROL_DB"),
            purpose=args.purpose,
            key_id=args.key_id,
            output=args.output,
            from_ring=args.from_ring,
        )
    except (KeyConfigurationError, ValueError) as exc:
        parser.exit(2, str(exc).splitlines()[0] + "\n")
    print(json.dumps(result), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "worker",
            "clock",
            "collect-peers",
            "export-telemetry",
            "replicate",
            "retain-evidence",
            "rollout",
            "keys",
        ],
    )
    parser.add_argument("--database", default=None)
    parser.add_argument("--input")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--action", choices=("validate", "init", "rotate", "reencrypt"))
    parser.add_argument("--purpose")
    parser.add_argument("--key-id")
    parser.add_argument("--output")
    parser.add_argument("--from-ring")
    args = parser.parse_args(argv)
    if args.command == "keys":
        _keys(parser, args)
        return
    if not args.database:
        args.database = os.getenv("OSIRIS_CONTROL_DB")
    if not args.database:
        parser.error("--database or OSIRIS_CONTROL_DB is required")
    db, transport = Database(args.database), HttpJson()
    if args.command == "worker":
        origin = os.getenv("OSIRIS_PLATFORM_API_URL", "")
        queue = (
            RemoteQueue(
                origin, resolve_reference(os.getenv("OSIRIS_WORKER_SESSION_REF", "")), transport
            )
            if origin
            else Coordinator(db)
        )
        worker = JobWorker(queue, db, os.getenv("OSIRIS_WORKER_ID", "research-worker"))
        while True:
            result = worker.once()
            if result:
                print(json.dumps(result), flush=True)
            if args.once:
                return
            time.sleep(1)
    elif args.command == "clock":
        hosts = [
            host.strip()
            for host in os.getenv("OSIRIS_NTP_HOSTS", "").split(",")
            if host.strip()
        ]
        if hosts:
            # Multi-source consensus: one server cannot decide the offset,
            # and disagreement fails closed with measurement=None.
            from .clock_consensus import probe_consensus

            print(json.dumps(probe_consensus(hosts)))
        else:
            print(json.dumps(probe(os.environ["OSIRIS_NTP_HOST"])))
    elif args.command == "collect-peers":
        print(
            json.dumps(
                collect(
                    db, os.getenv("OSIRIS_P2P_METRICS_URL", "http://127.0.0.1:9090/peer-metrics")
                )
            )
        )
    elif args.command == "export-telemetry":
        print(
            json.dumps(
                Observability(db).flush(
                    transport,
                    trace_endpoint=os.getenv("OSIRIS_OTLP_TRACES_URL"),
                    alert_endpoint=os.getenv("OSIRIS_ALERT_WEBHOOK_URL"),
                )
            )
        )
    elif args.command == "replicate":
        keys = json.loads(os.environ["OSIRIS_REPLICATION_PUBLIC_KEYS"])
        replica = Replicator(
            db, {name: base64.b64decode(key, validate=True) for name, key in keys.items()}
        )
        print(json.dumps(replica.apply(json.loads(Path(args.input).read_text()))))
    elif args.command == "retain-evidence":
        if os.getenv("OSIRIS_S3_CUSTODY_ENABLED") != "1":
            raise ValueError("s3_custody_not_enabled")
        import boto3  # Optional infrastructure extra; never loaded by normal API startup.

        client = boto3.client("s3")
        bundle = json.loads(Path(args.input).read_text())
        public = base64.b64decode(os.environ["OSIRIS_EVIDENCE_PUBLIC_KEY"], validate=True)
        custody = S3Custody(
            client, os.environ["OSIRIS_EVIDENCE_BUCKET"], os.environ["OSIRIS_EVIDENCE_KMS_KEY_ID"]
        )
        print(json.dumps(custody.retain(bundle["sha256"], bundle, public)))
    else:
        if os.getenv("OSIRIS_RESEARCH_ROLLOUT_ENABLED") != "1":
            raise ValueError("research_rollout_not_enabled")
        # Environment separation (#384): distinct namespaces, distinct
        # credentials and distinct health endpoints for canary vs
        # production; one shared token/namespace would let a canary
        # operator deploy production directly.
        prod_namespace = os.environ["OSIRIS_RESEARCH_NAMESPACE"]
        canary_namespace = os.environ["OSIRIS_RESEARCH_CANARY_NAMESPACE"]
        if prod_namespace == canary_namespace:
            raise ValueError("distinct_canary_and_production_namespaces_required")
        prod_token = resolve_reference(os.environ["OSIRIS_KUBE_TOKEN_REF"])
        canary_token = resolve_reference(os.environ["OSIRIS_KUBE_CANARY_TOKEN_REF"])
        if not prod_token or prod_token == canary_token:
            raise ValueError("distinct_canary_and_production_credentials_required")
        production = KubernetesTarget(
            transport, os.environ["OSIRIS_KUBE_API"], prod_namespace,
            os.environ["OSIRIS_RESEARCH_DEPLOYMENT"], "research", prod_token,
        )
        canary = KubernetesTarget(
            transport, os.environ["OSIRIS_KUBE_API"], canary_namespace,
            os.environ["OSIRIS_RESEARCH_CANARY_DEPLOYMENT"], "research", canary_token,
        )
        health_urls = {
            "canary": os.environ["OSIRIS_RESEARCH_CANARY_HEALTH_URL"],
            "production": os.environ["OSIRIS_RESEARCH_PRODUCTION_HEALTH_URL"],
        }
        if health_urls["canary"] == health_urls["production"]:
            raise ValueError("distinct_canary_and_production_health_urls_required")
        for url in health_urls.values():
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("https_health_url_required")

        def _healthy(url):
            def check():
                try:
                    return transport.request("GET", url).get("status") in {"ok", "healthy"}
                except Exception:  # noqa: BLE001 - unreachable health endpoint is unhealthy
                    return False
            return check

        kill_switch_file = os.environ["OSIRIS_RESEARCH_KILL_SWITCH_FILE"]

        def kill_switch_armed():
            # Re-read on every check: writing anything but "armed" (or
            # removing the file) trips the switch mid-rollout.
            try:
                return Path(kill_switch_file).read_text(encoding="utf-8").strip() == "armed"
            except OSError:
                return False

        rollout = RolloutController(
            db,
            base64.b64decode(os.environ["OSIRIS_RELEASE_PUBLIC_KEY"], validate=True),
            production,
            canary,
            _healthy(health_urls["canary"]),
            sleep=time.sleep,
            kill_switch_armed=kill_switch_armed,
            production_health_check=_healthy(health_urls["production"]),
        )
        print(json.dumps(rollout.deploy(json.loads(Path(args.input).read_text()))))


if __name__ == "__main__":
    main()
