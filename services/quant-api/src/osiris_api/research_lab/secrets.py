"""#374 Secrets + key management — presence only, NEVER returns a value.

A key counts as present only when its value is a non-blank string that is
not a known placeholder. Blank/placeholder values are reported as
``invalid`` (fail-closed) instead of silently counting as configured.
"""
from typing import Dict

_PLACEHOLDERS = frozenset({
    "secret", "password", "changeme", "change-me", "placeholder",
    "sample", "example", "todo", "test", "none", "null", "dummy",
    "replace_me", "replace-me", "your-key", "not-a-real", "xxx",
})
_PLACEHOLDER_PREFIXES = ("changeme", "placeholder", "replace", "your-",
                         "example-", "sample-", "dummy-", "test-secret",
                         "test-key", "insert-", "secret", "password")


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return lowered in _PLACEHOLDERS or lowered.startswith(
        _PLACEHOLDER_PREFIXES)


def audit(env, required) -> Dict:
    if not isinstance(env, dict) or isinstance(required, (str, bytes)) \
            or not isinstance(required, (list, tuple, set, frozenset)):
        return {"present": [], "missing": [], "invalid": [], "weak": [],
                "fail_closed": True, "values_redacted": True,
                "reason": "invalid_input", "live_execution": False}
    if len(required) > 10_000:
        return {"present": [], "missing": [], "invalid": [], "weak": [],
                "fail_closed": True, "values_redacted": True,
                "reason": "too_many_required_secrets",
                "live_execution": False}
    if not required:
        # No required list means nothing was audited; never report clear.
        return {"present": [], "missing": [], "invalid": [], "weak": [],
                "fail_closed": True, "values_redacted": True,
                "reason": "no_required_secrets", "live_execution": False}
    present, missing, invalid, weak = [], [], [], []
    seen_keys = set()
    for key in required:
        if isinstance(key, str) and key in seen_keys:
            # A duplicated requirement double-counted as present and
            # reported a clean audit for a malformed required list.
            invalid.append(key)
            continue
        if isinstance(key, str):
            seen_keys.add(key)
        if not isinstance(key, str) or not key.strip() \
                or key != key.strip() or len(key) > 256 \
                or any(ord(c) < 32 or ord(c) == 127 for c in key):
            invalid.append(repr(key))
            continue
        value = env.get(key)
        if value is None:
            missing.append(key)
        elif not isinstance(value, str) or not value.strip() \
                or _is_placeholder(value):
            invalid.append(key)
        else:
            present.append(key)
            if len(value.strip()) < 8 or len(set(value.strip())) < 4:
                # Trivially brute-forceable (short, or near-zero entropy
                # like "aaaaaaaa"): reported separately and
                # fail-closed, without removing it from ``present``.
                # This generic presence audit covers arbitrary env values,
                # so the floor is 8; the credential inventory in
                # control_plane.secrets applies the stricter 16-char
                # weak_short rule to actual credentials.
                weak.append(key)
    return {"present": present, "missing": missing, "invalid": invalid,
            "weak": weak,
            "fail_closed": bool(missing or invalid or weak),
            "values_redacted": True, "live_execution": False}


def redact(text: str, secret_values=()) -> str:
    """Strip known secret values and common inline-secret shapes from text.

    Delegates to the central implementation (osiris_api.secret_redaction),
    which also covers configured environment secrets. Intended for log
    lines; a second line of defence, not a licence to log credentials.
    """
    from ..secret_redaction import redact_text

    if not isinstance(text, str):
        return "[redacted:non-text]"
    return redact_text(text, secret_values)
