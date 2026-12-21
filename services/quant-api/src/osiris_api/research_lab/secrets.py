"""#374 Secrets + key management — presence only, NEVER returns a value.

A key counts as present only when its value is a non-blank string that is
not a known placeholder. Blank/placeholder values are reported as
``invalid`` (fail-closed) instead of silently counting as configured.
"""
import re
from typing import Dict

_PLACEHOLDERS = frozenset({
    "secret", "password", "changeme", "change-me", "placeholder",
    "sample", "example", "todo", "test", "none", "null", "dummy",
    "replace_me", "replace-me", "your-key", "not-a-real", "xxx",
})
_PLACEHOLDER_PREFIXES = ("changeme", "placeholder", "replace", "your-",
                         "example-", "sample-", "dummy-", "test-secret",
                         "test-key", "insert-")
# key=value / key: value / Bearer <token> shapes that must never reach logs.
_INLINE_SECRET = re.compile(
    r"(?i)[\"']?\b(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|"
    r"secret|private[_-]?key|client[_-]?secret)\b[\"']?(\s*[:=]\s*)"
    r"[\"']?([^\s\"',}\]]+)")
_BEARER = re.compile(r"(?i)\bBearer\s+\S+")


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return lowered in _PLACEHOLDERS or lowered.startswith(
        _PLACEHOLDER_PREFIXES)


def audit(env, required) -> Dict:
    if not isinstance(env, dict) or isinstance(required, (str, bytes)) \
            or not isinstance(required, (list, tuple, set, frozenset)):
        return {"present": [], "missing": [], "invalid": [],
                "fail_closed": True, "values_redacted": True,
                "reason": "invalid_input", "live_execution": False}
    if not required:
        # No required list means nothing was audited; never report clear.
        return {"present": [], "missing": [], "invalid": [],
                "fail_closed": True, "values_redacted": True,
                "reason": "no_required_secrets", "live_execution": False}
    present, missing, invalid = [], [], []
    for key in required:
        if not isinstance(key, str) or not key.strip():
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
    return {"present": present, "missing": missing, "invalid": invalid,
            "fail_closed": bool(missing or invalid),
            "values_redacted": True, "live_execution": False}


def redact(text: str, secret_values=()) -> str:
    """Strip known secret values and common inline-secret shapes from text.

    Intended for log lines. Unknown secrets cannot be detected, so this is
    a second line of defence, not a licence to log credentials.
    """
    if not isinstance(text, str):
        return "[redacted:non-text]"
    out = text
    if isinstance(secret_values, (str, bytes)):
        # A bare string is one secret, not an iterable of characters.
        secret_values = (secret_values,)
    for value in secret_values or ():
        if isinstance(value, str) and len(value) >= 4:
            out = out.replace(value, "[redacted]")
    out = _INLINE_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]",
                             out)
    return _BEARER.sub("Bearer [redacted]", out)
