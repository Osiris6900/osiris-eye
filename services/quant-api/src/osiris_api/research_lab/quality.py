"""#377 Data quality engine — completeness, freshness, outliers, and
duplicate/conflicting observations with deterministic reject policy.

Fail-closed policy (any single defect fails the batch; there is no
percentage tolerance that lets stale/missing observations through):

- values must be finite non-boolean positive numbers: these are market
  observations, so a zero/negative price is invalid, never a pass (huge
  ints are invalid, never an OverflowError);
- a repeated observation from the same source for the same symbol at the
  same instant is a duplicate even under a different id (the same value
  from a *different* source is corroboration);
- when records carry integer ``seq``, each (source, symbol) stream must be
  contiguous and time-monotonic: a sequence gap is a missing observation
  and fails the batch, counted arithmetically so a huge gap cannot force
  unbounded work;
- event times must parse with a timezone, be no older than
  ``max_age_seconds`` and no further in the future than the skew allowance;
- identities are normalized: ``id``/``seq`` are scoped to their source,
  and symbol+instant identities compare the parsed instant, so the same
  moment written ``Z`` vs ``+00:00`` is still a duplicate/conflict;
- the same symbol at the same instant with a different value is a
  conflict even across sources (same value across sources is
  corroboration, not a duplicate);
- outliers use a per-(symbol, source) median/MAD modified z-score, so a
  single extreme value cannot mask itself by inflating a global
  mean/std (with plain z-scores an outlier is mathematically
  undetectable in batches of <=17), and legitimately different price
  scales of different symbols are never pooled;
- provenance, when required, means a non-blank string source *and*
  symbol/instrument; whitespace or non-string sources never count;
- every rejected record is reported deterministically by index with its
  reasons in ``rejections``.

This is an offline quality gate over supplied records. Passing does not
establish feed entitlement, provider authenticity, or acceptance against
a real licensed feed, and never authorizes live trading.
"""
import math
from datetime import datetime, timezone
from statistics import median
from typing import Dict, Optional

MAX_RECORDS = 100_000
_ZERO_MAD_RELATIVE_FLOOR = 0.10


def _parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _clean_str(value) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _identity_token(value) -> Optional[str]:
    """Canonical identity token, or None when the value cannot identify.

    Numeric ids compare by value, so 1, 1.0 and "1" are one identity and a
    duplicate cannot hide behind a JSON number spelling. Containers and
    bools never identify a record (their str() would collide spuriously).
    """
    if value is None or isinstance(value, bool) \
            or isinstance(value, (list, tuple, dict, set)):
        return None
    if isinstance(value, (int, float)):
        if not _finite_number(value):
            return None
        number = float(value)
        return str(int(number)) if number.is_integer() else repr(number)
    if isinstance(value, str):
        token = value.strip()
        if not token:
            return None
        try:
            number = float(token)
        except ValueError:
            return token
        if math.isfinite(number) and number.is_integer() \
                and token.lstrip("+-").replace(".", "", 1).isdigit():
            return str(int(number))
        return token
    return None


def _identity(record: dict, source: Optional[str],
              parsed: Optional[datetime]):
    token = _identity_token(record.get("id"))
    if token is not None:
        return ("id", source or "", token)
    token = _identity_token(record.get("seq"))
    if token is not None:
        return ("seq", source or "", token)
    symbol = _clean_str(record.get("symbol")) \
        or _clean_str(record.get("instrument"))
    if symbol and source and parsed is not None:
        return ("obs", symbol, source, parsed.isoformat())
    return None


def _outlier_indexes(groups: Dict, z: float) -> set:
    flagged = set()
    for entries in groups.values():
        if len(entries) < 3:
            continue
        values = [value for _, value in entries]
        centre = median(values)
        mad = median([abs(v - centre) for v in values])
        for index, value in entries:
            deviation = abs(value - centre)
            if mad > 0:
                if 0.6745 * deviation / mad > z:
                    flagged.add(index)
            elif deviation > _ZERO_MAD_RELATIVE_FLOOR * max(abs(centre), 1e-12):
                flagged.add(index)
    return flagged


def score(records, as_of: str, max_age_seconds: float = 300.0,
          z: float = 4.0, max_future_skew_seconds: float = 60.0,
          require_provenance: bool = False) -> Dict:
    def fail(reason):
        return {"pass": False, "reason": reason, "live_execution": False,
                "live_trading_authorized": False}

    if not isinstance(records, (list, tuple)) or not records:
        return fail("empty")
    if len(records) > MAX_RECORDS:
        return fail("too_many_records")
    ref = _parse_time(as_of)
    if ref is None:
        return fail("invalid_as_of")
    for param in (max_age_seconds, z, max_future_skew_seconds):
        if not _finite_number(param):
            return fail("invalid_parameters")
    if max_age_seconds < 0 or z <= 0 or max_future_skew_seconds < 0:
        return fail("invalid_parameters")

    fresh = stale = future = invalid = 0
    duplicates = conflicts = missing_provenance = missing_identity = 0
    valid_values = 0
    seen = {}
    observed = {}
    observed_by_source = {}
    sequences: Dict = {}
    groups: Dict = {}
    reasons: Dict[int, list] = {}

    def flag(index, reason):
        reasons.setdefault(index, []).append(reason)

    for index, record in enumerate(records):
        if not isinstance(record, dict):
            invalid += 1
            flag(index, "invalid_record")
            continue
        value = record.get("value")
        numeric = _finite_number(value) and value > 0
        if numeric:
            valid_values += 1
        else:
            invalid += 1
            flag(index, "invalid_value")
        # Identity is case-insensitive: "AAPL"/"aapl" (or "Feed"/"feed")
        # are one instrument/source, so a conflict cannot hide behind
        # casing and duplicates cannot split across spellings.
        raw_source = _clean_str(record.get("source"))
        source = raw_source.casefold() if raw_source else None
        raw_symbol = _clean_str(record.get("symbol")) \
            or _clean_str(record.get("instrument"))
        symbol = raw_symbol.upper() if raw_symbol else None
        if source is None:
            missing_provenance += 1
            flag(index, "missing_provenance")
        if symbol is None:
            missing_identity += 1
            flag(index, "missing_identity")
        parsed = _parse_time(record.get("event_time"))
        identity = _identity(record, source, parsed)
        if identity is not None:
            if identity in seen:
                duplicates += 1
                flag(index, "duplicate")
                if seen[identity] != value:
                    conflicts += 1
                    flag(index, "conflict")
            else:
                seen[identity] = value
        if symbol is not None and parsed is not None and numeric:
            key = (symbol, parsed.isoformat())
            if key in observed and observed[key] != float(value):
                if "conflict" not in reasons.get(index, []):
                    conflicts += 1
                    flag(index, "conflict")
            else:
                observed.setdefault(key, float(value))
        if symbol is not None and source is not None and parsed is not None:
            obs_key = (source, symbol, parsed.isoformat())
            if obs_key in observed_by_source:
                if "duplicate" not in reasons.get(index, []):
                    duplicates += 1
                    flag(index, "duplicate")
            else:
                observed_by_source[obs_key] = index
        seq = record.get("seq")
        if type(seq) is int and abs(seq) <= 2**63:
            sequences.setdefault((source or "", symbol or ""), []).append(
                (seq, index, parsed))
        if numeric:
            groups.setdefault((symbol or "", source or ""), []) \
                .append((index, float(value)))
        if parsed is None:
            invalid += 1
            flag(index, "invalid_event_time")
            continue
        age = (ref - parsed).total_seconds()
        if age < -max_future_skew_seconds:
            future += 1
            flag(index, "future")
        elif age <= max_age_seconds:
            fresh += 1
        else:
            stale += 1
            flag(index, "stale")

    outlier_indexes = _outlier_indexes(groups, float(z))
    for index in sorted(outlier_indexes):
        flag(index, "outlier")

    missing_sequences = 0
    duplicate_sequences = 0
    sequence_regressions = 0
    for entries in sequences.values():
        ordered = sorted(entries)
        for (prev_seq, _, prev_time), (seq, index, parsed) in zip(
                ordered, ordered[1:]):
            if seq == prev_seq:
                # One stream position claimed twice: distinct record ids
                # must not launder a reused sequence number into a pass.
                duplicate_sequences += 1
                flag(index, "duplicate_sequence")
            if seq > prev_seq + 1:
                missing_sequences += seq - prev_seq - 1
                flag(index, "sequence_gap")
            if prev_time is not None and parsed is not None \
                    and parsed < prev_time:
                sequence_regressions += 1
                flag(index, "sequence_time_regression")

    total = len(records)
    completeness = valid_values / total
    freshness = fresh / total
    provenance_ok = not require_provenance or (
        missing_provenance == 0 and missing_identity == 0)
    ok = invalid == 0 and stale == 0 and future == 0 \
        and duplicates == 0 and conflicts == 0 \
        and missing_sequences == 0 and duplicate_sequences == 0 \
        and sequence_regressions == 0 \
        and not outlier_indexes and provenance_ok
    rejections = [{"index": index, "reasons": sorted(set(reasons[index]))}
                  for index in sorted(reasons)
                  if require_provenance or set(reasons[index]) - {
                      "missing_provenance", "missing_identity"}]
    return {"pass": ok, "completeness": round(completeness, 3),
            "freshness": round(freshness, 3),
            "outliers": len(outlier_indexes),
            "stale": stale, "future": future, "invalid": invalid,
            "duplicates": duplicates, "conflicts": conflicts,
            "missing_provenance": missing_provenance,
            "missing_identity": missing_identity,
            "missing_sequences": missing_sequences,
            "duplicate_sequences": duplicate_sequences,
            "sequence_regressions": sequence_regressions,
            "rejections": rejections,
            "records": total, "live_execution": False,
            "live_trading_authorized": False}
