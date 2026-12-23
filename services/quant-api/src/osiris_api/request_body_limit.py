"""Fail-closed request-body size cap for the quant API (paper-only).

No route in this service needs an unbounded body: the largest declared
inputs are bounded lists (100k floats, 10k audit records), yet many
routes accept ``dict = Body(...)`` and, before this middleware, nothing
capped the bytes a client could stream into JSON parsing and the
research store.  An authenticated (or development-mode) client could
therefore force unbounded memory/disk use with a single request.

The cap is enforced at the ASGI layer so it covers every HTTP route,
including chunked transfer encoding with no ``Content-Length`` header:
body bytes are counted as they arrive and the request is refused with
413 as soon as the cap is exceeded, without buffering the whole body
first.  WebSocket scopes are untouched (the tick stream has its own
authenticated handshake and bounded queue).

``OSIRIS_MAX_REQUEST_BODY_BYTES`` may lower or raise the cap for a
deployment; a malformed or non-positive value is a misconfiguration
and fails closed with 503 rather than silently disabling the cap.
Nothing here authorizes live trading.
"""
from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

ENV_VAR = "OSIRIS_MAX_REQUEST_BODY_BYTES"
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB
# A deployment may raise the cap for bulk research uploads, but never
# to an effectively unbounded value.
HARD_MAX_BODY_BYTES = 64 * 1024 * 1024  # 64 MiB

Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def resolve_max_body_bytes(env: Mapping[str, str] | None = None) -> int | None:
    """Return the configured cap, or ``None`` on misconfiguration."""
    raw = (os.environ if env is None else env).get(ENV_VAR)
    if raw is None or not str(raw).strip():
        return DEFAULT_MAX_BODY_BYTES
    try:
        value = int(str(raw).strip(), 10)
    except ValueError:
        return None
    if value <= 0 or value > HARD_MAX_BODY_BYTES:
        return None
    return value


async def _send_json(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class RequestBodyLimitMiddleware:
    """ASGI middleware refusing HTTP bodies larger than the cap."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        cap = resolve_max_body_bytes()
        if cap is None:
            await _send_json(
                send, 503,
                "API unavailable: OSIRIS_MAX_REQUEST_BODY_BYTES is invalid")
            return
        # Fast path: a truthful Content-Length over the cap is refused
        # before a single body byte is read.  A lying or absent header
        # is still caught by the counting receive wrapper below.
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    declared = int(value.decode("latin-1").strip(), 10)
                except ValueError:
                    await _send_json(send, 400, "invalid_content_length")
                    return
                if declared < 0:
                    await _send_json(send, 400, "invalid_content_length")
                    return
                if declared > cap:
                    await _send_json(send, 413, "request_body_too_large")
                    return
                break

        seen = 0
        refused = False
        response_started = False

        async def counting_receive() -> Message:
            nonlocal seen, refused
            message = await receive()
            if message.get("type") == "http.request":
                seen += len(message.get("body", b"") or b"")
                if seen > cap:
                    refused = True
                    # Signal disconnect so downstream body readers stop
                    # instead of consuming an unbounded stream.
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                if response_started:
                    await send(message)
                    return
                response_started = True
            if refused and message.get("type") == "http.response.start":
                # Replace whatever the downstream app made of the
                # truncated body with the explicit 413.
                await _send_json(send, 413, "request_body_too_large")
                raise _BodyTooLarge
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except _BodyTooLarge:
            return
        except Exception:
            if not refused:
                raise
            # Downstream choked on the truncated body; the refusal
            # below is the honest answer, not a 500.
        if refused and not response_started:
            # Downstream finished without starting a response (e.g. it
            # treated the disconnect as an empty body and returned).
            await _send_json(send, 413, "request_body_too_large")


class _BodyTooLarge(Exception):
    """Internal control flow: the 413 response has already been sent."""
