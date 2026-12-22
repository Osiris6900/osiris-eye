"""Central secret redaction for logs, errors, responses, and artifacts.

Policy (docs/KEY_CUSTODY.md): Python secrets come from the environment only.
Anything that leaves the process -- a log line, an error detail, a response
body, a written artifact -- must not carry a configured secret value or a
credential-shaped string. This module is the single implementation; callers
must not invent their own masking.

Redaction is defence in depth, not a licence to log credentials: unknown
secrets that match no configured value and no known shape cannot be caught.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import quote, quote_plus

REDACTED = "[redacted]"
_MIN_SECRET_LENGTH = 8

# Environment names whose values are secret material. Suffixes that name a
# location or an identifier rather than the secret itself are excluded, as
# are public keys (publishing those is the point).
_SECRET_NAME = re.compile(
    r"(?i)(secret|token|password|passwd|credential|api[_-]?key|private[_-]?key"
    r"|master[_-]?key|signing[_-]?key|encryption[_-]?key|decryption[_-]?key"
    r"|auth[_-]?key|totp|otp|mfa|key[_-]?ring|hmac|webhook[_-]?url|session)"
)
_NON_SECRET_SUFFIX = re.compile(
    r"(?i)(_file|_path|_id|_version|_epoch|public)"
)

_PEM_PRIVATE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
# A truncated PEM (log rotation / size caps cut the END marker) is still key
# material: redact from the header to the end of the text. A bare header
# with no body is a mention, not material, and is left alone.
_PEM_PRIVATE_TRUNCATED = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\sA-Za-z0-9+/=]{8,}.*",
    re.DOTALL,
)
_BEARER = re.compile(r"(?i)\b(Bearer|Basic|Session)\s+\S+")
_INLINE_SECRET = re.compile(
    # (?<![A-Za-z0-9]) rather than \b: a keyword after an underscore
    # prefix segment (aws_secret_..., db_password_...) has no word
    # boundary before it, yet is exactly the name that carries a secret.
    r"(?i)[\"']?(?<![A-Za-z0-9])((?:api[_-]?key|x-api-key|access[_-]?token|auth[_-]?token"
    r"|refresh[_-]?token|token|password|passwd|secret(?:[_-]?key)?"
    r"|private[_-]?key|client[_-]?secret|authorization|credential"
    r"|(?:master|signing|encryption|decryption|access|session|auth|hmac)"
    r"[_-]?key|totp(?:[_-]?seed)?|mfa(?:[_-]?(?:code|seed|secret))?|otp"
    r"|auth|bearer|session(?:[_-]?id|[_-]?token)?|cookie)"
    # A secret name need not be the final segment: aws_secret_access_key,
    # app_token_value, db_password_hash and private_key_pem all carry the
    # credential after a trailing secret-ish segment, and the bare \b
    # after the keyword missed every one of them. Benign suffixes such
    # as token_count / secret_question stay untouched.
    r"(?:[_-](?:access|value|hash|pem|material|seed|code|key|secret|token))*)"
    r"\b[\"']?(\s*[:=]\s*)"
    # JSON literals are not secret values: "token":null (e.g. the RFC3161
    # stub in audit anchors) must not trip contains_secret artifact gates.
    # A value merely starting with those letters (token=nullabc) still
    # redacts, as does a quoted "null".
    # An already-redacted value is not a secret either: without this,
    # "token=[redacted]" re-redacts to "token=[redacted]]" and
    # contains_secret flags its own output.
    r"(?!(?:null|true|false)(?![\w-])|\"\[redacted\]\"|'\[redacted\]'|\[redacted\])"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,}\]]+)"
)
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
# Well-known token prefixes; the value after the prefix is the secret.
# Keep in step with scripts/scan_committed_secrets.py: a prefix the
# committed-secret scanner would flag must not survive a log line either.
_KNOWN_TOKEN = re.compile(
    r"\b(gh[pousr]_|github_pat_|AKIA|xox[baprs]-|xapp-|sk_live_|sk-proj-"
    r"|sk-ant-|glpat-|hf_|npm_|pypi-|tskey-(?:api|auth|client)-"
    r"|AGE-SECRET-KEY-|dop_v1_|AIza)[A-Za-z0-9_\-]{8,}"
    r"|\bSG\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"
)

_SECRET_KEY_MARKERS = (
    "token", "secret", "password", "passwd", "private_key", "authorization",
    "credential", "api_key", "apikey", "session_token", "master_key",
    "signing_key", "encryption_key", "decryption_key", "auth_key",
    "hmac_key", "access_key", "totp", "cookie",
)
# Short names that are secret material only as a whole key or a key segment:
# substring matching would redact "author"/"authenticated" (not secrets).
_SECRET_KEY_SEGMENTS = frozenset({"auth", "otp", "seed", "bearer"})


def _is_secret_key(key: object) -> bool:
    normalized = str(key).lower().replace("-", "_")
    if any(marker in normalized for marker in _SECRET_KEY_MARKERS):
        return True
    return bool(_SECRET_KEY_SEGMENTS.intersection(normalized.split("_")))


def env_secret_values(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Configured secret values from the environment, longest first.

    Composite values (JSON token maps, comma lists) also contribute their
    parts, so an individual token is caught even when the whole map is not
    what leaked.
    """
    env = os.environ if environ is None else environ
    values: set[str] = set()
    for name, value in env.items():
        if not isinstance(value, str) or len(value) < _MIN_SECRET_LENGTH:
            continue
        if not _SECRET_NAME.search(name) or _NON_SECRET_SUFFIX.search(name):
            continue
        values.add(value)
        # Composite values: JSON maps contribute their values (not keys,
        # so role names survive); comma/semicolon lists contribute items.
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            stack = [parsed]
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    stack.extend(item.values())
                elif isinstance(item, list):
                    stack.extend(item)
                elif isinstance(item, str) and len(item) >= _MIN_SECRET_LENGTH:
                    values.add(item)
        else:
            for part in re.split(r"[,;]", value):
                part = part.strip()
                if len(part) >= _MIN_SECRET_LENGTH:
                    values.add(part)
    return tuple(sorted(values, key=len, reverse=True))


def _extra_texts(extra: Iterable[str | bytes] | str | bytes | None) -> tuple[str, ...]:
    if extra is None:
        return ()
    if isinstance(extra, (str, bytes)):
        extra = (extra,)
    texts: set[str] = set()
    for item in extra:
        if isinstance(item, bytes):
            if len(item) >= _MIN_SECRET_LENGTH:
                texts.add(base64.b64encode(item).decode())
            try:
                item = item.decode("utf-8")
            except UnicodeDecodeError:
                continue
        # Explicitly listed secrets are redacted at any non-empty length;
        # a length floor would leak short tokens verbatim. (Environment
        # discovery keeps its own minimum in env_secret_values.)
        if isinstance(item, str) and item:
            texts.add(item)
    return tuple(sorted(texts, key=len, reverse=True))


def _encoded_variants(secret: str) -> tuple[str, ...]:
    """Encoded renderings of a known secret that leak just as surely.

    A configured secret URL-quoted into a query string, base64'd into a
    header dump, hex-encoded, or JSON-escaped is the same credential; the
    exact-match pass alone would leave it in the log. Only for secrets at
    least ``_MIN_SECRET_LENGTH`` long, so short values cannot false-positive
    on coincidental encodings.
    """
    if len(secret) < _MIN_SECRET_LENGTH:
        return ()
    raw = secret.encode("utf-8", errors="ignore")
    if not raw:
        return ()
    encoded = base64.b64encode(raw).decode()
    variants = {
        quote(secret, safe=""),
        quote_plus(secret, safe=""),
        encoded,
        encoded.rstrip("="),
        base64.urlsafe_b64encode(raw).decode(),
        raw.hex(),
        raw.hex().upper(),
        json.dumps(secret)[1:-1],
    }
    variants.discard(secret)
    return tuple(sorted(
        (v for v in variants if len(v) >= _MIN_SECRET_LENGTH),
        key=len, reverse=True,
    ))


def redact_text(
    text: Any,
    extra: Iterable[str | bytes] | str | bytes | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Replace configured secrets and credential-shaped strings in ``text``."""
    if not isinstance(text, str):
        return REDACTED if text is not None else ""
    out = _PEM_PRIVATE.sub(REDACTED, text)
    out = _PEM_PRIVATE_TRUNCATED.sub(REDACTED, out)
    for secret in (*_extra_texts(extra), *env_secret_values(environ)):
        if secret:
            out = out.replace(secret, REDACTED)
            for variant in _encoded_variants(secret):
                out = out.replace(variant, REDACTED)
    out = _JWT.sub(REDACTED, out)
    out = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _INLINE_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = _URL_USERINFO.sub(lambda m: f"{m.group(1)}{REDACTED}@", out)
    out = _KNOWN_TOKEN.sub(lambda m: f"{m.group(1) or ''}{REDACTED}", out)
    return out


def contains_secret(
    text: str,
    extra: Iterable[str | bytes] | str | bytes | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """True when ``text`` would change under redaction (artifact gate)."""
    return isinstance(text, str) and redact_text(text, extra, environ=environ) != text


def redact_obj(
    value: Any,
    extra: Iterable[str | bytes] | str | bytes | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Deep-copy ``value`` with secret-keyed fields and strings redacted."""
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if _is_secret_key(key):
                result[key] = REDACTED
            else:
                result[key] = redact_obj(item, extra, environ=environ)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_obj(item, extra, environ=environ) for item in value]
    if isinstance(value, str):
        return redact_text(value, extra, environ=environ)
    if isinstance(value, bytes):
        return REDACTED.encode()
    return value


class SecretRedactionFilter(logging.Filter):
    """Logging filter scrubbing configured and supplied secrets.

    Environment values are read at filter time, so a secret configured after
    the filter was installed is still covered. Exception text attached to a
    record is scrubbed too.
    """

    def __init__(self, values: Iterable[str | bytes] = ()):
        super().__init__()
        self._values = tuple(values)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg, self._values)
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                key: self._redact_arg(val) for key, val in record.args.items()
            }
        if getattr(record, "stack_info", None):
            record.stack_info = redact_text(record.stack_info, self._values)
        if getattr(record, "exc_info", None) and record.exc_info[0] is not None:
            # Handlers format tracebacks after filters run, so pre-format
            # and scrub here; clearing exc_info stops re-formatting.
            import traceback

            record.exc_text = redact_text(
                "".join(traceback.format_exception(*record.exc_info)),
                self._values,
            )
            record.exc_info = None
        elif getattr(record, "exc_text", None):
            record.exc_text = redact_text(record.exc_text, self._values)
        return True

    def _redact_arg(self, arg: Any) -> Any:
        if isinstance(arg, str):
            return redact_text(arg, self._values)
        if isinstance(arg, bytes):
            try:
                text = arg.decode("utf-8")
            except UnicodeDecodeError:
                return arg
            redacted = redact_text(text, self._values)
            return redacted.encode() if redacted != text else arg
        # Exceptions/objects logged via %s format through str(); if that
        # rendering carries a secret, replace the whole argument.
        try:
            rendered = str(arg)
        except Exception:
            return REDACTED
        return REDACTED if redact_text(rendered, self._values) != rendered else arg

    def __repr__(self) -> str:
        return "SecretRedactionFilter(secrets='[redacted]')"

    __str__ = __repr__


def install_log_redaction(
    values: Iterable[str | bytes] = (),
    logger_names: Iterable[str | None] = (
        None, "uvicorn", "uvicorn.error", "uvicorn.access", "fastapi",
        "osiris_api", "osiris_api.control_plane.secrets",
    ),
) -> None:
    """Attach (or refresh) the redaction filter on the root/app loggers.

    Filters on a logger run for records emitted through that logger; child
    loggers propagate to root handlers, so the root filter is also mirrored
    onto root handlers, which is where propagated records are formatted.
    """
    redaction_filter = SecretRedactionFilter(values)
    for name in logger_names:
        logger = logging.getLogger(name)
        for existing in list(logger.filters):
            if isinstance(existing, SecretRedactionFilter):
                logger.removeFilter(existing)
        logger.addFilter(redaction_filter)
        if name is None:
            for handler in logger.handlers:
                for existing in list(handler.filters):
                    if isinstance(existing, SecretRedactionFilter):
                        handler.removeFilter(existing)
                handler.addFilter(redaction_filter)
