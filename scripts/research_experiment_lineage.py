"""Deterministic, offline research experiment lineage and duplicate detection.

Phase 1: in-memory fingerprints. Phase 2 (#400): append-only hash-chained
persistent registry, local verified source commits, HMAC dataset
provenance attestations, point-in-time joins and training/serving schema
parity. No execution, backtesting, independent validation or model
approval is performed here; hash chains/HMACs are tamper evidence and
shared-secret provenance, not independent signatures.
"""
from __future__ import annotations

import hashlib
import json


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def valid_parameters(parameters: dict) -> bool:
    """Require bounded JSON values without coercing non-string object keys."""
    pending = [(parameters, 0)]
    visited = 0
    while pending:
        value, depth = pending.pop()
        visited += 1
        if depth > 20 or visited > 10000:
            return False
        if isinstance(value, dict):
            if len(value) + visited + len(pending) > 10000:
                return False
            if any(not isinstance(key, str) for key in value):
                return False
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            if len(value) + visited + len(pending) > 10000:
                return False
            pending.extend((item, depth + 1) for item in value)
        elif type(value) not in (str, int, float, bool, type(None)):
            return False
    return True


def register_experiments(experiments: object, *, repo_path=None,
                         require_verified_commits=False,
                         provenance_key=None,
                         provenance_attestations=None) -> dict:
    if not isinstance(experiments, list) or not 1 <= len(experiments) <= 500:
        return {"status": "rejected", "reason": "invalid_experiment_count"}
    seen_ids, seen_fingerprints, records = set(), set(), []
    required = {"experiment_id", "commit_sha", "dataset_sha256", "parameters",
                "window_start_ms", "window_end_ms"}
    for experiment in experiments:
        if not isinstance(experiment, dict) or set(experiment) != required:
            return {"status": "rejected", "reason": "invalid_experiment_shape"}
        eid, commit, dataset = (experiment[k] for k in
                                ("experiment_id", "commit_sha", "dataset_sha256"))
        if (not isinstance(eid, str) or not 1 <= len(eid) <= 128 or eid in seen_ids
                or any(not isinstance(s, str) or len(s) != 64 if k == "dataset" else
                       not isinstance(s, str) or len(s) != 40
                       for k, s in (("commit", commit), ("dataset", dataset)))
                or any(c not in "0123456789abcdef" for c in commit + dataset)):
            return {"status": "rejected", "reason": "invalid_experiment_identity"}
        start, end = experiment["window_start_ms"], experiment["window_end_ms"]
        if type(start) is not int or type(end) is not int or start < 0 or end <= start:
            return {"status": "rejected", "reason": "invalid_experiment_window"}
        parameters = experiment["parameters"]
        if (not isinstance(parameters, dict) or len(parameters) > 100
                or not valid_parameters(parameters)):
            return {"status": "rejected", "reason": "invalid_parameters"}
        try:
            encoded = canonical(parameters)
        except (TypeError, ValueError, OverflowError):
            return {"status": "rejected", "reason": "invalid_parameters"}
        if len(encoded) > 65536:
            return {"status": "rejected", "reason": "parameters_too_large"}
        fingerprint = hashlib.sha256(canonical({
            "commit_sha": commit, "dataset_sha256": dataset,
            "parameters": parameters, "window_start_ms": start,
            "window_end_ms": end})).hexdigest()
        if fingerprint in seen_fingerprints:
            return {"status": "rejected", "reason": "duplicate_experiment_fingerprint"}
        seen_ids.add(eid)
        seen_fingerprints.add(fingerprint)
        records.append({"experiment_id": eid, "fingerprint_sha256": fingerprint})
    # Optional phase-2 gates. Both default off and are reported honestly:
    # unverified commits / unattested datasets are labelled as such, never
    # silently upgraded. When requested, failure rejects the whole batch.
    commits_verified = False
    if require_verified_commits:
        if repo_path is None or not all(
                verify_commit_in_repo(e["commit_sha"], repo_path)
                for e in experiments):
            return {"status": "rejected", "reason": "source_commit_unverified"}
        commits_verified = True
    provenance_verified = False
    if provenance_key is not None:
        if not isinstance(provenance_attestations, dict) or not all(
                verify_provenance_attestation(
                    provenance_attestations.get(e["experiment_id"]),
                    e["dataset_sha256"], provenance_key)
                for e in experiments):
            return {"status": "rejected",
                    "reason": "dataset_provenance_unverified"}
        provenance_verified = True
    return {"status": "registered_in_memory", "records": sorted(records, key=lambda r: r["experiment_id"]),
            "source_commits_verified": commits_verified,
            "dataset_provenance_hmac_verified": provenance_verified,
            "dataset_independently_verified": False, "experiment_executed": False,
            "model_approved": False, "live_trading_authorized": False}


# --- Phase 2 (#400): persistence, verified commits, provenance, PIT, parity --
# Everything below stays offline and fail-closed. Hash chains and HMAC
# attestations are tamper evidence / shared-secret provenance, NOT
# independent signatures, licensed-data proof or model approval.

import hashlib as _hashlib
import hmac as _hmac
import json as _json
import os as _os
import subprocess as _subprocess
from pathlib import Path as _Path

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None

_HEX = set("0123456789abcdef")
_GENESIS_HASH = "0" * 64


def _is_hex(value, length):
    return (isinstance(value, str) and len(value) == length
            and all(c in _HEX for c in value))


def verify_commit_in_repo(commit_sha, repo_path) -> bool:
    """True only if ``commit_sha`` is a real commit object in a local repo.

    Strict 40-hex validation first; git is invoked without a shell and any
    error (missing git, missing repo, unknown object, timeout) is False,
    so an unverifiable commit is never reported as verified. This proves
    the commit exists locally, not that it was reviewed or deployed.
    """
    if not _is_hex(commit_sha, 40):
        return False
    if not isinstance(repo_path, (str, _os.PathLike)):
        return False
    repo = _Path(repo_path)
    if not repo.is_dir():
        return False
    try:
        result = _subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{commit_sha}^{{commit}}"],
            capture_output=True, timeout=10, check=False)
    except (OSError, _subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _provenance_body(dataset_sha256, source, captured_at_ms):
    return {"dataset_sha256": dataset_sha256, "source": source,
            "captured_at_ms": captured_at_ms}


def make_provenance_attestation(dataset_sha256, source, captured_at_ms, key):
    """HMAC-SHA256 attestation binding a dataset hash to source + capture time.

    Shared-secret provenance: whoever holds the key can mint attestations,
    so this is not an independent signature or a licence/entitlement proof.
    """
    if not _is_hex(dataset_sha256, 64):
        raise ValueError("invalid_dataset_sha256")
    if not isinstance(source, str) or not source.strip() or len(source) > 256:
        raise ValueError("invalid_provenance_source")
    if type(captured_at_ms) is not int or captured_at_ms < 0:
        raise ValueError("invalid_captured_at_ms")
    if not isinstance(key, (bytes, bytearray)) or len(key) < 32:
        raise ValueError("provenance_key_too_short")
    body = _provenance_body(dataset_sha256, source, captured_at_ms)
    mac = _hmac.new(bytes(key), canonical(body), _hashlib.sha256).hexdigest()
    return {**body, "hmac_sha256": mac}


def verify_provenance_attestation(attestation, dataset_sha256, key) -> bool:
    if not isinstance(attestation, dict) or set(attestation) != {
            "dataset_sha256", "source", "captured_at_ms", "hmac_sha256"}:
        return False
    if attestation["dataset_sha256"] != dataset_sha256:
        return False
    try:
        expected = make_provenance_attestation(
            attestation["dataset_sha256"], attestation["source"],
            attestation["captured_at_ms"], key)
    except ValueError:
        return False
    return _hmac.compare_digest(expected["hmac_sha256"],
                                str(attestation["hmac_sha256"]))


class PersistentExperimentRegistry:
    """Append-only JSONL experiment registry with a hash chain.

    Each line binds seq, previous record hash, the full experiment and its
    fingerprint. Loading recomputes every fingerprint and chain link;
    any corrupt, reordered, edited or truncated line fails closed.
    Registration re-reads under a file lock and appends the whole batch in
    one write + fsync, so concurrent writers cannot interleave or lose
    records, and duplicate IDs/fingerprints are rejected across restarts.
    """

    def __init__(self, path):
        self.path = _Path(path)
        self._records = self._load()

    def _load(self):
        if not self.path.exists():
            return []
        records, previous = [], _GENESIS_HASH
        seen_ids, seen_fingerprints = set(), set()
        try:
            lines = self.path.read_text().splitlines()
        except OSError as exc:
            raise ValueError("experiment_registry_unreadable") from exc
        for seq, line in enumerate(lines):
            try:
                entry = _json.loads(line)
            except _json.JSONDecodeError:
                raise ValueError("experiment_registry_corrupt") from None
            if not isinstance(entry, dict) or set(entry) != {
                    "seq", "prev_hash", "experiment",
                    "fingerprint_sha256", "record_hash"}:
                raise ValueError("experiment_registry_corrupt")
            checked = register_experiments([entry["experiment"]])
            if checked["status"] != "registered_in_memory":
                raise ValueError("experiment_registry_corrupt")
            fingerprint = checked["records"][0]["fingerprint_sha256"]
            body = {"seq": seq, "prev_hash": previous,
                    "experiment": entry["experiment"],
                    "fingerprint_sha256": fingerprint}
            if (entry["seq"] != seq or entry["prev_hash"] != previous
                    or entry["fingerprint_sha256"] != fingerprint
                    or entry["record_hash"]
                    != _hashlib.sha256(canonical(body)).hexdigest()
                    or entry["experiment"]["experiment_id"] in seen_ids
                    or fingerprint in seen_fingerprints):
                raise ValueError("experiment_registry_tampered")
            seen_ids.add(entry["experiment"]["experiment_id"])
            seen_fingerprints.add(fingerprint)
            records.append(entry)
            previous = entry["record_hash"]
        return records

    @property
    def head_hash(self):
        return self._records[-1]["record_hash"] if self._records else _GENESIS_HASH

    def list(self):
        return [{"experiment_id": r["experiment"]["experiment_id"],
                 "fingerprint_sha256": r["fingerprint_sha256"],
                 "seq": r["seq"]} for r in self._records]

    def register(self, experiments, *, repo_path=None,
                 require_verified_commits=False,
                 provenance_key=None, provenance_attestations=None):
        checked = register_experiments(
            experiments, repo_path=repo_path,
            require_verified_commits=require_verified_commits,
            provenance_key=provenance_key,
            provenance_attestations=provenance_attestations)
        if checked["status"] != "registered_in_memory":
            return checked
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = _os.open(self.path, _os.O_CREAT | _os.O_RDWR | _os.O_APPEND, 0o600)
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            # Re-read under the lock: another writer may have appended
            # since construction; duplicates are judged against disk.
            self._records = self._load()
            seen_ids = {r["experiment"]["experiment_id"] for r in self._records}
            seen_fps = {r["fingerprint_sha256"] for r in self._records}
            fingerprints = {r["experiment_id"]: r["fingerprint_sha256"]
                            for r in checked["records"]}
            for experiment in experiments:
                if experiment["experiment_id"] in seen_ids:
                    return {"status": "rejected",
                            "reason": "duplicate_experiment_id"}
                if fingerprints[experiment["experiment_id"]] in seen_fps:
                    return {"status": "rejected",
                            "reason": "duplicate_experiment_fingerprint"}
            previous, lines = self.head_hash, []
            for offset, experiment in enumerate(experiments):
                body = {"seq": len(self._records) + offset,
                        "prev_hash": previous, "experiment": experiment,
                        "fingerprint_sha256":
                            fingerprints[experiment["experiment_id"]]}
                entry = {**body, "record_hash":
                         _hashlib.sha256(canonical(body)).hexdigest()}
                lines.append(_json.dumps(entry, sort_keys=True))
                previous = entry["record_hash"]
            _os.write(fd, ("\n".join(lines) + "\n").encode())
            _os.fsync(fd)
            self._records = self._load()
        finally:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            _os.close(fd)
        return {"status": "registered_persistent",
                "records": checked["records"],
                "registry_head_hash": self.head_hash,
                "registry_size": len(self._records),
                "source_commits_verified": checked["source_commits_verified"],
                "dataset_provenance_hmac_verified":
                    checked["dataset_provenance_hmac_verified"],
                "dataset_independently_verified": False,
                "experiment_executed": False, "model_approved": False,
                "live_trading_authorized": False}


def point_in_time_join(decisions, features, max_age_ms=None):
    """Join the latest actually-available feature values to decisions.

    A feature value may only be used when both its event time and its
    availability time are <= the decision time (no lookahead / no
    revised-data leakage). Missing features, ambiguous ties with
    different values and values older than ``max_age_ms`` reject the
    whole join instead of silently filling nulls. This validates the
    supplied timestamps; it cannot prove the timestamps themselves true.
    """
    def reject(reason):
        return {"status": "rejected", "reason": reason,
                "point_in_time_verified": False,
                "live_trading_authorized": False}

    if max_age_ms is not None and (type(max_age_ms) is not int or max_age_ms < 0):
        return reject("invalid_max_age_ms")
    if not isinstance(decisions, list) or not 1 <= len(decisions) <= 10000:
        return reject("invalid_decisions")
    if not isinstance(features, list) or not 1 <= len(features) <= 100000:
        return reject("invalid_features")
    by_entity = {}
    for row in features:
        if not isinstance(row, dict) or set(row) != {
                "entity_id", "feature", "event_time_ms",
                "available_at_ms", "value"}:
            return reject("invalid_feature_shape")
        if (not isinstance(row["entity_id"], str) or not row["entity_id"]
                or not isinstance(row["feature"], str) or not row["feature"]
                or type(row["event_time_ms"]) is not int
                or type(row["available_at_ms"]) is not int
                or row["event_time_ms"] < 0
                or row["available_at_ms"] < row["event_time_ms"]
                or not valid_parameters({"value": row["value"]})):
            return reject("invalid_feature_row")
        by_entity.setdefault(row["entity_id"], {}).setdefault(
            row["feature"], []).append(row)
    joined = []
    for decision in decisions:
        if not isinstance(decision, dict) or set(decision) != {
                "entity_id", "decision_time_ms"}:
            return reject("invalid_decision_shape")
        entity, when = decision["entity_id"], decision["decision_time_ms"]
        if (not isinstance(entity, str) or not entity
                or type(when) is not int or when < 0):
            return reject("invalid_decision_row")
        entity_features = by_entity.get(entity)
        if not entity_features:
            return reject("missing_point_in_time_feature")
        values = {}
        for name in sorted(entity_features):
            candidates = [r for r in entity_features[name]
                          if r["available_at_ms"] <= when
                          and r["event_time_ms"] <= when]
            if not candidates:
                return reject("missing_point_in_time_feature")
            latest = max((r["available_at_ms"], r["event_time_ms"])
                         for r in candidates)
            winners = [r for r in candidates
                       if (r["available_at_ms"], r["event_time_ms"]) == latest]
            distinct = {canonical({"value": r["value"]}) for r in winners}
            if len(distinct) > 1:
                return reject("ambiguous_point_in_time_feature")
            winner = winners[0]
            if max_age_ms is not None and when - winner["event_time_ms"] > max_age_ms:
                return reject("stale_point_in_time_feature")
            values[name] = {"value": winner["value"],
                            "event_time_ms": winner["event_time_ms"],
                            "available_at_ms": winner["available_at_ms"]}
        joined.append({"entity_id": entity, "decision_time_ms": when,
                       "features": values})
    return {"status": "joined", "rows": joined,
            "point_in_time_verified": True,
            "timestamps_independently_verified": False,
            "live_trading_authorized": False}


_SCHEMA_DTYPES = {"float64", "float32", "int64", "bool", "string"}


def _valid_schema(schema):
    if not isinstance(schema, list) or not 1 <= len(schema) <= 1000:
        return False
    names = set()
    for field in schema:
        if not isinstance(field, dict) or set(field) != {
                "name", "dtype", "transform_version"}:
            return False
        if (not isinstance(field["name"], str) or not field["name"].strip()
                or field["name"] in names
                or field["dtype"] not in _SCHEMA_DTYPES
                or not isinstance(field["transform_version"], str)
                or not field["transform_version"].strip()):
            return False
        names.add(field["name"])
    return True


def check_training_serving_parity(training_schema, serving_schema):
    """Exact feature-schema parity between training and serving.

    Name, order, dtype and transform version must all match; a reordered,
    retyped, renamed or re-transformed serving schema is rejected rather
    than silently feeding the model different features than it trained on.
    """
    def reject(reason):
        return {"status": "rejected", "reason": reason, "parity": False,
                "live_trading_authorized": False}

    if not _valid_schema(training_schema):
        return reject("invalid_training_schema")
    if not _valid_schema(serving_schema):
        return reject("invalid_serving_schema")
    train_fp = _hashlib.sha256(canonical(training_schema)).hexdigest()
    serve_fp = _hashlib.sha256(canonical(serving_schema)).hexdigest()
    if training_schema != serving_schema:
        return {**reject("training_serving_schema_mismatch"),
                "training_schema_sha256": train_fp,
                "serving_schema_sha256": serve_fp}
    return {"status": "parity_verified", "parity": True,
            "schema_sha256": train_fp,
            "feature_count": len(training_schema),
            "live_trading_authorized": False}
