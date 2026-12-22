"""#392 deterministic feature lineage via content hash."""
import hashlib
import json
import math


def _canonical(value, _depth=0):
    """Strict JSON canonical form: string keys only, finite numbers.

    Plain json.dumps coerces int keys to strings ({1:..} == {"1":..}) and
    emits NaN/Infinity, so distinct configs collided and invalid JSON was
    persisted. Reject anything that is not exact JSON data.
    """
    if _depth > 32:
        raise ValueError("config/metrics nesting too deep")
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("config/metrics keys must be strings")
        return {k: _canonical(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v, _depth + 1) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("config/metrics numbers must be finite")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("config/metrics must be JSON data")


def feature_hash(name: str, inputs: dict, transform: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name required")
    if not isinstance(transform, str) or not transform.strip():
        raise ValueError("transform required")
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be a dict")
    inputs = _canonical(inputs)
    blob = json.dumps({"name": name, "inputs": inputs, "transform": transform},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


# --- #415 Data lineage: hash-linked signal-to-fill trace -------------------
# Every paper fill must trace back through risk decision, model version,
# transformation and timestamped source.  Each stage hash covers the
# previous stage's hash, so editing any earlier record (or dropping a
# stage) breaks verification.  Timestamps must be non-decreasing along
# the chain: a fill cannot precede the signal that caused it.
from datetime import datetime, timezone

LINEAGE_STAGES = ("source", "transformation", "model", "risk_decision",
                  "paper_fill")


def _parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def _stage_hash(previous_hash, stage, record):
    # Strict canonical form, like feature_hash: default=str hashing let
    # NaN/Infinity, int-vs-string keys and tuples-vs-lists collide or
    # verify as lineage, so distinct (or invalid) records shared a chain.
    blob = json.dumps({"prev": previous_hash, "stage": stage,
                       "record": _canonical(record)}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def build_chain(records: dict) -> dict:
    """Build a hash-linked lineage chain from per-stage records.

    ``records`` maps each of LINEAGE_STAGES to a dict that must carry a
    timezone-aware ``timestamp`` and a ``version``/``id`` identifier.
    Raises ValueError on any missing/malformed stage (fail-closed: a
    partial lineage is not a lineage).
    """
    if not isinstance(records, dict):
        raise ValueError("records must be a dict keyed by stage")
    unknown = set(records) - set(LINEAGE_STAGES)
    if unknown:
        raise ValueError(f"unknown lineage stages: {sorted(unknown)}")
    chain, previous_hash, previous_time = [], "", None
    for stage in LINEAGE_STAGES:
        record = records.get(stage)
        if not isinstance(record, dict):
            raise ValueError(f"missing lineage stage: {stage}")
        when = _parse_time(record.get("timestamp"))
        if when is None:
            raise ValueError(f"stage {stage} needs timezone-aware timestamp")
        if not (isinstance(record.get("version"), str)
                and record["version"].strip()) and not (
                isinstance(record.get("id"), str)
                and record["id"].strip()):
            raise ValueError(f"stage {stage} needs a version or id")
        if previous_time is not None and when < previous_time:
            raise ValueError(f"stage {stage} precedes the previous stage")
        record = _canonical(record)
        digest = _stage_hash(previous_hash, stage, record)
        chain.append({"stage": stage, "record": record,
                      "prev_hash": previous_hash, "hash": digest})
        previous_hash, previous_time = digest, when
    return {"chain": chain, "head_hash": previous_hash,
            "live_execution": False, "live_trading_authorized": False}


def verify_chain(chain, expected_head_hash=None) -> dict:
    """Verify stage order, hash linkage, timestamps; name the first break.

    Pass ``expected_head_hash`` to also detect a truncated/replaced
    chain whose prefix is internally consistent.
    """
    def fail(reason, stage=None):
        return {"pass": False, "reason": reason, "stage": stage,
                "live_execution": False, "live_trading_authorized": False}

    if not isinstance(chain, (list, tuple)) \
            or len(chain) != len(LINEAGE_STAGES):
        return fail("chain must contain exactly the five lineage stages")
    previous_hash, previous_time = "", None
    for expected, link in zip(LINEAGE_STAGES, chain):
        if not isinstance(link, dict) \
                or set(link) != {"stage", "record", "prev_hash", "hash"} \
                or link.get("stage") != expected \
                or not isinstance(link.get("record"), dict):
            return fail("stage_order", expected)
        if link.get("prev_hash") != previous_hash:
            return fail("broken_link", expected)
        try:
            expected_hash = _stage_hash(previous_hash, expected,
                                        link["record"])
        except ValueError:
            return fail("non_canonical_record", expected)
        if link.get("hash") != expected_hash:
            return fail("hash_mismatch", expected)
        when = _parse_time(link["record"].get("timestamp"))
        if when is None:
            return fail("invalid_timestamp", expected)
        # build_chain requires a version/id per stage; verification must
        # too, or a hand-assembled chain with anonymous stages (no model
        # version, no source id) verifies as provenance it never had.
        record = link["record"]
        if not (isinstance(record.get("version"), str)
                and record["version"].strip()) and not (
                isinstance(record.get("id"), str) and record["id"].strip()):
            return fail("missing_version_or_id", expected)
        if previous_time is not None and when < previous_time:
            return fail("time_travel", expected)
        previous_hash, previous_time = link["hash"], when
    if expected_head_hash is not None \
            and expected_head_hash != previous_hash:
        return fail("head_hash_mismatch")
    return {"pass": True, "reason": "ok", "head_hash": previous_hash,
            "stages": list(LINEAGE_STAGES), "live_execution": False,
            "live_trading_authorized": False}
