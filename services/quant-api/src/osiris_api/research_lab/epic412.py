"""#412 six-track acceptance evaluator — fail-closed, paper-only.

The epic's six tracks (AI signal, independent risk, paper E2E, licensed
feeds, P2P, operator dashboard) each mix in-repo code with an external
acceptance gate.  This primitive evaluates caller-supplied per-track
evidence descriptors and answers one question honestly: is #412
close-ready?  It is close-ready only when every track is present exactly
once, carries a well-formed artifact digest, is fresh, passes its
track-specific invariant, and — for tracks whose acceptance is external
by definition (independent model/risk review, vendor entitlement,
multi-host P2P, independent dashboard acceptance) — is attested by an
external source.  Synthetic/local evidence can never satisfy an external
gate, unknown dashboard state is never healthy, and any live-trading
claim poisons the whole evaluation.  No evidence is created here; this
only refuses to over-claim from evidence supplied by the caller.
"""
import hashlib
import json
import math
import re
from typing import Dict, List

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



TRACKS = ("ai_signal", "independent_risk", "paper_e2e",
          "licensed_feeds", "p2p_network", "operator_dashboard")
# Tracks whose acceptance cannot be self-attested from inside the repo.
_EXTERNAL_TRACKS = frozenset(TRACKS)  # every #412 track ends in an
# external gate: independent review, vendor licence, second host, or
# independent acceptance.  Local evidence => "implemented", not "evidenced".
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SOURCES = ("synthetic", "local", "external_attestation")


def _is_filler_hex(value) -> bool:
    """Repeated-block hex (``aaaa…``, ``abab…``, ``0123…abcdef`` x4) is
    template filler, never a real artifact SHA-256; it must not carry a
    track to ``evidenced``/``close_ready`` (same rule as the release
    signoff checkers)."""
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1))


def _fingerprintable(value, _depth=0, _budget=None):
    """Bounded JSON-safe copy for the evidence fingerprint.

    Raw ``json.dumps(evidence, default=str)`` crashes on a >4300-digit
    int (int_max_str_digits) instead of returning a blocked verdict, and
    an unbounded evidence tree is a memory/CPU sink. Huge ints, deep or
    oversized structures and non-JSON values become explicit markers;
    the verdict itself is computed from the original evidence."""
    if _budget is None:
        _budget = [100_000]
    _budget[0] -= 1
    if _budget[0] < 0 or _depth > 32:
        return "<truncated>"
    if isinstance(value, dict):
        return {str(k)[:256]: _fingerprintable(v, _depth + 1, _budget)
                for k, v in list(value.items())[:10_000]}
    if isinstance(value, (list, tuple)):
        return [_fingerprintable(v, _depth + 1, _budget)
                for v in value[:10_000]]
    if isinstance(value, bool) or value is None \
            or isinstance(value, float):
        return value if not isinstance(value, float) \
            or math.isfinite(value) else "<non-finite>"
    if isinstance(value, int):
        return value if value.bit_length() <= 1024 else "<huge-int>"
    if isinstance(value, str):
        return value[:4096]
    return f"<{type(value).__name__}>"


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and _finite(v)


def _track_blockers(track, ev, max_age):
    """Return list of blocker strings for one track's evidence dict."""
    b = []
    if not isinstance(ev, dict):
        return ["evidence_missing_or_malformed"]
    if ev.get("live_trading_authorized") is not False:
        b.append("live_trading_not_explicitly_disabled")
    digest = ev.get("artifact_sha256")
    if not isinstance(digest, str) or not _HEX64.fullmatch(digest) \
            or _is_filler_hex(digest):
        b.append("artifact_digest_missing_or_malformed")
    age = ev.get("age_seconds")
    if not _num(age) or age < 0 or age > max_age:
        b.append("evidence_stale_or_undated")
    source = ev.get("source")
    if source not in _SOURCES:
        b.append("evidence_source_unrecognised")
    elif track in _EXTERNAL_TRACKS and source != "external_attestation":
        b.append("external_acceptance_not_attested")
    checks = ev.get("checks")
    if not isinstance(checks, dict) or not checks:
        b.append("track_checks_missing")
        checks = {}
    if track == "ai_signal":
        # Point-in-time: features must not postdate the decision, and an
        # OOS/walk-forward result must be present (value itself is the
        # independent reviewer's call, not asserted here).
        ft, dt = checks.get("feature_ts"), checks.get("decision_ts")
        if not (_num(ft) and _num(dt)) or ft > dt:
            b.append("point_in_time_violation_or_undated")
        if checks.get("oos_evaluated") is not True:
            b.append("oos_walk_forward_not_evaluated")
    elif track == "independent_risk":
        for k in ("position_limits_enforced", "stale_feed_rejected",
                  "kill_switch_tested", "idempotency_tested",
                  "audit_trail_present"):
            if checks.get(k) is not True:
                b.append(f"risk_check_not_evidenced:{k}")
    elif track == "paper_e2e":
        fills, ordered = checks.get("filled_qty"), checks.get("ordered_qty")
        if not (_num(fills) and _num(ordered)) or ordered <= 0 \
                or not 0 <= fills <= ordered:
            b.append("fill_quantities_inconsistent")
        ledger, dash = checks.get("ledger_pnl"), checks.get("dashboard_pnl")
        if not (_num(ledger) and _num(dash)) \
                or abs(ledger - dash) > 1e-9:
            b.append("ledger_dashboard_pnl_not_reconciled")
        if checks.get("failure_injection_tested") is not True:
            b.append("failure_injection_not_tested")
    elif track == "licensed_feeds":
        if checks.get("entitlement_verified") is not True:
            b.append("vendor_entitlement_not_verified")
        if checks.get("deny_on_missing_rights_tested") is not True:
            b.append("deny_on_missing_rights_not_tested")
    elif track == "p2p_network":
        hosts = checks.get("independent_hosts")
        if not _num(hosts) or hosts < 2:
            b.append("fewer_than_two_independent_hosts")
        for k in ("nat_relay_tested", "outage_recovery_tested",
                  "authenticated_telemetry"):
            if checks.get(k) is not True:
                b.append(f"p2p_check_not_evidenced:{k}")
    elif track == "operator_dashboard":
        if checks.get("api_backed") is not True:
            b.append("dashboard_not_api_backed")
        # Explicit unknown state required; synthetic values presented as
        # live, or unknown rendered healthy, both fail the track.
        if checks.get("unknown_state_explicit") is not True:
            b.append("unknown_state_not_explicit")
        if checks.get("synthetic_presented_as_live") is not False:
            b.append("synthetic_values_may_be_presented_as_live")
    return b


def evaluate_epic_412(evidence, *, max_age_seconds=86400) -> Dict:
    """Evaluate {track: evidence} for all six #412 tracks.

    Returns per-track verdicts (``evidenced`` only with zero blockers),
    the full blocker list, a digest binding the exact evidence evaluated,
    and ``close_ready`` — true only if every track is evidenced.  A
    digest reused across tracks is rejected: one artifact cannot satisfy
    multiple tracks.
    """
    if not _num(max_age_seconds) or max_age_seconds <= 0:
        raise ValueError("max_age_seconds must be positive and finite")
    if not isinstance(evidence, dict):
        evidence = {}
    verdicts: Dict[str, Dict] = {}
    digests: Dict[str, List[str]] = {}
    for track in TRACKS:
        ev = evidence.get(track)
        blockers = _track_blockers(track, ev, max_age_seconds)
        if isinstance(ev, dict) and isinstance(ev.get("artifact_sha256"), str):
            digests.setdefault(ev["artifact_sha256"], []).append(track)
        verdicts[track] = {"status": "blocked" if blockers else "evidenced",
                           "blockers": blockers}
    for digest, tracks in digests.items():
        if len(tracks) > 1 and _HEX64.fullmatch(digest):
            for track in tracks:
                verdicts[track]["blockers"].append(
                    "artifact_digest_reused_across_tracks")
                verdicts[track]["status"] = "blocked"
    extra = sorted(set(evidence) - set(TRACKS))
    all_blockers = [f"{t}:{b}" for t in TRACKS
                    for b in verdicts[t]["blockers"]]
    if extra:
        all_blockers.append(f"unrecognised_tracks:{','.join(extra)}")
    close_ready = not all_blockers
    fingerprint = hashlib.sha256(json.dumps(
        _fingerprintable(evidence), sort_keys=True).encode()).hexdigest()
    return {"issue": 412, "tracks": verdicts, "blockers": all_blockers,
            "close_ready": close_ready,
            "evidenced_tracks": sum(
                1 for t in TRACKS if verdicts[t]["status"] == "evidenced"),
            "total_tracks": len(TRACKS),
            "evidence_fingerprint_sha256": fingerprint,
            "paper_only": True, "live_execution": False,
            "live_trading_authorized": False}
