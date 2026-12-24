"""#415 Strategy-marketplace provenance/disclosure/review primitive.

Deliberately WITHOUT payments: a listing carrying price/payment fields is
rejected, entitlements are deny-by-default explicit grants for paper use
only, and ``live_use`` is always denied.  A listing must bind provenance
(author, strategy version, lineage head hash, backtest fingerprint) to a
complete risk disclosure; performance claims need methodology, period and
an explicit hypothetical flag, and guaranteed-return language is refused.
Review is a state machine where the reviewer may not be the author and
approval requires the full checklist.
"""
from datetime import datetime, timezone
from typing import Dict, Optional

from .lineage import feature_hash

PAYMENT_FIELDS = frozenset({"price", "price_usd", "payment", "checkout",
                            "subscription", "billing", "payout"})
DISCLOSURE_FIELDS = ("risks", "limitations", "data_sources")
REVIEW_CHECKLIST = ("provenance_verified", "disclosure_complete",
                    "backtest_fingerprint_checked", "no_live_claims")
_BANNED_PHRASES = ("guaranteed return", "guaranteed profit", "risk-free",
                   "risk free", "no risk", "cannot lose")
# (state, action) -> next state
_REVIEW_TRANSITIONS = {
    ("draft", "submit"): "submitted",
    ("changes_requested", "submit"): "submitted",
    ("submitted", "begin_review"): "in_review",
    ("in_review", "approve"): "approved_for_listing",
    ("in_review", "reject"): "rejected",
    ("in_review", "request_changes"): "changes_requested",
}


def _fail(reason, **extra):
    return {"pass": False, "reason": reason, "payments_enabled": False,
            "live_execution": False, "live_trading_authorized": False,
            **extra}


def _is_hash(value):
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def validate_listing(listing) -> Dict:
    """Validate provenance + disclosure; return deterministic listing id."""
    if not isinstance(listing, dict):
        return _fail("listing_required")
    # Iterative + depth/node bounded: a deeply nested listing must fail
    # closed, not RecursionError; payment keys match case-insensitively
    # ("Price"/"PAYMENT" cannot launder a payment field past the gate).
    def _nested_payment_keys(node):
        found = set()
        stack = [(node, 0)]
        seen = 0
        while stack:
            current, depth = stack.pop()
            seen += 1
            if depth > 32 or seen > 10_000:
                return {"__listing_too_deep_or_large__"}
            if isinstance(current, dict):
                for key, value in current.items():
                    if isinstance(key, str) \
                            and key.strip().casefold() in PAYMENT_FIELDS:
                        found.add(key.strip().casefold())
                    stack.append((value, depth + 1))
            elif isinstance(current, (list, tuple)):
                stack.extend((value, depth + 1) for value in current)
        return found

    present_payments = sorted(_nested_payment_keys(listing))
    if "__listing_too_deep_or_large__" in present_payments:
        return _fail("listing_too_deep_or_large")
    if present_payments:
        return _fail("payments_out_of_scope", fields=present_payments)
    provenance = listing.get("provenance")
    if not isinstance(provenance, dict):
        return _fail("provenance_required")
    for field in ("author_id", "strategy_id", "version"):
        if not _text(provenance.get(field)):
            return _fail(f"provenance_{field}_required")
    if not _is_hash(provenance.get("lineage_head_hash")):
        return _fail("provenance_lineage_head_hash_invalid")
    if not _is_hash(provenance.get("backtest_fingerprint")):
        return _fail("provenance_backtest_fingerprint_invalid")
    disclosure = listing.get("disclosure")
    if not isinstance(disclosure, dict):
        return _fail("disclosure_required")
    for field in DISCLOSURE_FIELDS:
        if not _text(disclosure.get(field)):
            return _fail(f"disclosure_{field}_required")
    if disclosure.get("paper_only") is not True:
        return _fail("disclosure_paper_only_must_be_true")
    claims = listing.get("performance_claims")
    if claims is not None:
        if not isinstance(claims, dict) \
                or not _text(claims.get("methodology")) \
                or not _text(claims.get("period")) \
                or claims.get("hypothetical") is not True:
            return _fail("performance_claim_needs_methodology_period_"
                         "hypothetical_flag")
    def _all_text(node):
        parts, stack, seen = [], [(node, 0)], 0
        while stack:
            current, depth = stack.pop()
            seen += 1
            if depth > 32 or seen > 10_000:
                break  # oversized listings already denied above
            if isinstance(current, str):
                parts.append(current[:10_000])
            elif isinstance(current, dict):
                stack.extend((v, depth + 1) for v in current.values())
            elif isinstance(current, (list, tuple)):
                stack.extend((v, depth + 1) for v in current)
        return " ".join(parts)

    haystack = _all_text(listing)
    lowered = " ".join(haystack.lower().replace("-", " ").split())
    for phrase in _BANNED_PHRASES:
        if phrase in lowered:
            return _fail("guaranteed_return_language_refused",
                         phrase=phrase)
    listing_id = feature_hash(
        f"marketplace-listing-{provenance['strategy_id']}",
        {"provenance": provenance, "disclosure": disclosure,
         "title": listing.get("title"), "summary": listing.get("summary"),
         "performance_claims": claims},
        "marketplace-listing-v1")
    return {"pass": True, "reason": "ok", "listing_id": listing_id,
            "state": "draft", "payments_enabled": False,
            "live_execution": False, "live_trading_authorized": False}


def review_transition(state, action, *, author_id, reviewer_id=None,
                      checklist=None) -> Dict:
    """Review workflow; reviewer != author, approval needs full checklist."""
    target = _REVIEW_TRANSITIONS.get((state, action))
    if target is None:
        return _fail("illegal_review_transition", state=state)
    if action == "submit" and not _text(author_id):
        return _fail("author_required", state=state)
    if action != "submit":
        if not _text(author_id):
            return _fail("author_required", state=state)
        if not _text(reviewer_id):
            return _fail("reviewer_required", state=state)
        if _text(author_id) and reviewer_id.strip().casefold() \
                == author_id.strip().casefold():
            return _fail("author_cannot_review_own_listing", state=state)
    if action == "approve":
        if not isinstance(checklist, dict) or any(
                checklist.get(item) is not True
                for item in REVIEW_CHECKLIST):
            return _fail("review_checklist_incomplete", state=state,
                         required=list(REVIEW_CHECKLIST))
    return {"pass": True, "reason": "ok", "state": target,
            "payments_enabled": False, "live_execution": False,
            "live_trading_authorized": False}


def _parse_time(value) -> Optional[datetime]:
    if not _text(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def check_entitlement(*, listing_id, listing_state, grants, user_id,
                      action, now) -> Dict:
    """Deny-by-default entitlement.  Only an explicit, unexpired grant on an
    approved listing entitles ``view``/``paper_use``; ``live_use`` and every
    other action are always denied.  No payment can create a grant here."""
    def deny(reason):
        return {"pass": False, "entitled": False, "reason": reason,
                "payments_enabled": False, "live_execution": False,
                "live_trading_authorized": False}

    if action not in ("view", "paper_use"):
        return deny("action_always_denied")
    if listing_state != "approved_for_listing":
        return deny("listing_not_approved")
    if not _text(user_id) or not _is_hash(listing_id):
        return deny("invalid_entitlement_request")
    moment = _parse_time(now)
    if moment is None:
        return deny("invalid_clock")
    if not isinstance(grants, (list, tuple)):
        return deny("no_grants")
    for grant in grants:
        if not isinstance(grant, dict) \
                or grant.get("user_id") != user_id \
                or grant.get("listing_id") != listing_id \
                or grant.get("scope") != action:
            continue
        if grant.get("revoked") or grant.get("suspended") \
                or str(grant.get("status", "")).lower() in (
                    "revoked", "suspended", "expired", "disabled"):
            continue  # revoked/suspended grant never entitles
        expires = _parse_time(grant.get("expires_at"))
        if expires is None or expires <= moment:
            continue  # expired/malformed grant never entitles
        return {"pass": True, "entitled": True, "reason": "ok",
                "scope": action, "payments_enabled": False,
                "live_execution": False, "live_trading_authorized": False}
    return deny("no_explicit_grant")
