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
    r"(?i)[\"']?\b(api[_-]?key|x-api-key|access[_-]?token|auth[_-]?token|"
    r"token|password|passwd|secret(?:[_-]?key)?|private[_-]?key|"
    r"client[_-]?secret|session(?:[_-]?id)?|cookie|authorization)\b"
    r"[\"']?(\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,}\]]+)")
_BEARER = re.compile(r"(?i)\b(Bearer|Basic)\s+\S+")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@:]+:[^\s/@]+@")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")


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
    if not required:
        # No required list means nothing was audited; never report clear.
        return {"present": [], "missing": [], "invalid": [], "weak": [],
                "fail_closed": True, "values_redacted": True,
                "reason": "no_required_secrets", "live_execution": False}
    present, missing, invalid, weak = [], [], [], []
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
            if len(value.strip()) < 16:
                # Present but brute-forceable: reported separately and
                # fail-closed, without removing it from ``present``.
                weak.append(key)
    return {"present": present, "missing": missing, "invalid": invalid,
            "weak": weak,
            "fail_closed": bool(missing or invalid or weak),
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
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError:
                continue
        # An explicitly listed secret is redacted at any non-empty length;
        # the old >=4 floor leaked short tokens verbatim.
        if isinstance(value, str) and value:
            out = out.replace(value, "[redacted]")
    out = _URL_USERINFO.sub(r"\1[redacted]@", out)
    out = _JWT.sub("[redacted]", out)
    # Scheme first: otherwise the inline rule eats "Bearer"/"Basic" as the
    # value and leaves the actual credential standing.
    out = _BEARER.sub(lambda m: f"{m.group(1)} [redacted]", out)
    return _INLINE_SECRET.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[redacted]", out)
