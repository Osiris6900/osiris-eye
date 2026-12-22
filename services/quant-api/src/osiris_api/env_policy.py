"""#373 environment classification — deny by default.

Only an explicitly development-like ``OSIRIS_ENV`` may run without an API
token or over loopback HTTP.  Any other value (``staging``, ``qa``, a typo
such as ``prodcution``, or ``" production "`` after normalisation) is
production-like and fails closed.  Unset/empty is also production-like:
tokenless operation requires an explicit development environment, never
an implicit default.  Local runs and tests set ``OSIRIS_ENV=development``
(or ``test``) explicitly.
"""
import os

DEVELOPMENT_ENVS = frozenset({"development", "dev", "local", "test", "testing"})

_WEAK_TOKENS = frozenset({
    "password", "changeme", "change-me", "placeholder", "secret",
    "letmein", "admin", "default", "example", "sample", "token",
    "12345678", "123456789", "qwerty123", "password123",
})
_WEAK_PREFIXES = ("changeme", "placeholder", "replace", "your-", "your_")


def normalized_env(env=None) -> str:
    raw = (os.environ if env is None else env).get("OSIRIS_ENV", "")
    value = raw.strip().lower() if isinstance(raw, str) else ""
    return value


def is_development_env(env=None) -> bool:
    return normalized_env(env) in DEVELOPMENT_ENVS


MIN_TOKEN_LENGTH = 16


def is_weak_token(token) -> bool:
    """Placeholder/guessable credential material is never accepted.

    Floor is 16 characters (aligned with the admin/paper-signal
    secrets): a shorter bearer token with no rate limiting is
    brute-forceable. Repeated short patterns (``changemechangeme``,
    ``abcdabcdabcdabcd``) are guessable at any length.
    """
    if not isinstance(token, str) or len(token) < MIN_TOKEN_LENGTH:
        return True
    for period in range(1, 5):
        if len(token) % period == 0 and token == token[:period] * (len(token) // period):
            return True
    if token != token.strip() or any(ord(c) < 33 or ord(c) == 127 for c in token):
        return True
    lowered = token.lower()
    if lowered in _WEAK_TOKENS or lowered.startswith(_WEAK_PREFIXES):
        return True
    if len(set(token)) == 1 or token.isdigit():
        return True
    return False
