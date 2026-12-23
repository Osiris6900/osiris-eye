"""Failed-authentication throttling for every credential surface (#373).

The shared-token middleware previously accepted unlimited guesses:
TOTP had escalating lockout (``control_plane.identity``) but the
bearer token itself could be probed forever, and every probe cost a
full request. The admin role tokens and control-plane session tokens
had the same hole on the routes exempt from the shared-token
middleware. One shared limiter therefore counts *failed* credential
attempts per client peer across all three surfaces (guessing cannot
be spread across surfaces to stay under the threshold) and, past a
threshold inside a sliding window, refuses further credential
attempts from that peer for a lockout period -- including attempts
presenting a correct credential, so the lockout cannot be used as a
validity oracle. A successful authentication clears the peer's
failure history.

Fail-closed properties (paper-only; nothing here authorizes live
trading):

- The client key is the transport peer only. ``X-Forwarded-For`` and
  friends are never trusted: a spoofable header must not let an
  attacker rotate identities or frame another client.
- Unknown/missing peer information shares one ``"unknown"`` bucket
  instead of bypassing the limiter.
- Memory is bounded: at most ``MAX_TRACKED_PEERS`` peers are tracked;
  expired entries are pruned first and the oldest non-locked entry is
  evicted next. A locked entry is never evicted to make room, so
  flooding the table cannot unlock a locked peer; if every slot is
  locked, new peers are refused (fail closed) rather than admitted
  untracked.
- Malformed timestamps (non-finite, bool, backwards clock) never
  clear a lockout early: a backwards clock reading keeps the peer
  locked for the remaining recorded duration.
"""
from __future__ import annotations

import math
import threading
from typing import Any

MAX_FAILURES = 20
WINDOW_SECONDS = 120.0
LOCKOUT_SECONDS = 120.0
MAX_TRACKED_PEERS = 4096


class FailedAuthThrottle:
    """Per-peer failed-token limiter with lockout (thread-safe)."""

    def __init__(self, *, max_failures: int = MAX_FAILURES,
                 window_seconds: float = WINDOW_SECONDS,
                 lockout_seconds: float = LOCKOUT_SECONDS,
                 max_tracked_peers: int = MAX_TRACKED_PEERS) -> None:
        for value in (max_failures, max_tracked_peers):
            if type(value) is not int or value < 1:
                raise ValueError("invalid_throttle_limit")
        for value in (window_seconds, lockout_seconds):
            if isinstance(value, bool) or not isinstance(
                    value, (int, float)) or not math.isfinite(value) \
                    or value <= 0:
                raise ValueError("invalid_throttle_window")
        self._max_failures = max_failures
        self._window = float(window_seconds)
        self._lockout = float(lockout_seconds)
        self._max_peers = max_tracked_peers
        self._lock = threading.Lock()
        # peer -> {"failures": [timestamps], "locked_until": float}
        self._peers: dict[str, dict[str, Any]] = {}

    @staticmethod
    def peer_key(peer: Any) -> str:
        """Transport peer identity; anything unusable shares one bucket."""
        if isinstance(peer, str) and peer.strip():
            return peer.strip()[:255]
        return "unknown"

    @staticmethod
    def _valid_now(now: Any) -> float | None:
        if isinstance(now, bool) or not isinstance(now, (int, float)):
            return None
        try:
            value = float(now)
        except (OverflowError, ValueError):
            return None
        return value if math.isfinite(value) else None

    def _prune(self, entry: dict[str, Any], now: float) -> None:
        entry["failures"] = [
            t for t in entry["failures"] if now - t < self._window]

    def _make_room(self, now: float) -> bool:
        """Free a slot without ever evicting a locked peer."""
        if len(self._peers) < self._max_peers:
            return True
        for peer in list(self._peers):
            entry = self._peers[peer]
            self._prune(entry, now)
            if not entry["failures"] and entry["locked_until"] <= now:
                del self._peers[peer]
        if len(self._peers) < self._max_peers:
            return True
        candidates = [
            (max(entry["failures"], default=0.0), peer)
            for peer, entry in self._peers.items()
            if entry["locked_until"] <= now]
        if not candidates:
            return False  # every slot locked: refuse, never untracked
        del self._peers[min(candidates)[1]]
        return True

    def retry_after(self, peer: Any, *, now: float) -> float | None:
        """Seconds until ``peer`` may retry, or None if not locked.

        An invalid clock reading fails closed for any peer with a
        recorded lockout (returns the full lockout duration).
        """
        key = self.peer_key(peer)
        moment = self._valid_now(now)
        with self._lock:
            entry = self._peers.get(key)
            if entry is None:
                return None
            if moment is None:
                return self._lockout if entry["locked_until"] > 0 else None
            remaining = entry["locked_until"] - moment
            if remaining > 0:
                # A backwards clock must not extend the lockout past
                # its recorded duration, nor clear it early.
                return min(remaining, self._lockout)
            return None

    def record_failure(self, peer: Any, *, now: float) -> float | None:
        """Record a failed attempt; return lockout seconds if now locked."""
        key = self.peer_key(peer)
        moment = self._valid_now(now)
        if moment is None:
            # No trustworthy clock: count nothing, but report locked
            # state fail-closed via retry_after semantics.
            return self.retry_after(key, now=now)
        with self._lock:
            entry = self._peers.get(key)
            if entry is None:
                if not self._make_room(moment):
                    return self._lockout
                entry = {"failures": [], "locked_until": 0.0}
                self._peers[key] = entry
            if entry["locked_until"] > moment:
                return min(entry["locked_until"] - moment, self._lockout)
            self._prune(entry, moment)
            entry["failures"].append(moment)
            if len(entry["failures"]) >= self._max_failures:
                entry["locked_until"] = moment + self._lockout
                entry["failures"] = []
                return self._lockout
            return None

    def record_success(self, peer: Any) -> None:
        """A valid credential clears the peer's failure history."""
        with self._lock:
            self._peers.pop(self.peer_key(peer), None)

    def reset(self) -> None:
        """Clear all state (tests / operator restart semantics)."""
        with self._lock:
            self._peers.clear()


# The one process-wide limiter shared by the shared-token middleware,
# the admin router, and the control-plane principal check, so failed
# guesses count together no matter which credential surface they hit.
SHARED_AUTH_THROTTLE = FailedAuthThrottle()


def credential_presented(authorization_header: Any) -> bool:
    """True when a credential was actually presented (right or wrong).

    A request with no credential is not a guess: dashboards poll
    RBAC endpoints before login, and counting those would lock the
    peer out before a legitimate credential is ever presented.
    Only presented-but-wrong credentials feed the lockout, and the
    lockout gate applies only to presented credentials.
    """
    if not isinstance(authorization_header, str):
        return False
    value = authorization_header.strip()
    # A scheme with no credential after it ("Bearer ", as dashboards
    # send before login) presents nothing to guess with.
    if value.lower() in {"bearer", "session", "basic"}:
        return False
    scheme, separator, rest = value.partition(" ")
    if separator and scheme.lower() in {"bearer", "session", "basic"}:
        return bool(rest.strip())
    return bool(value)


def request_peer(request: Any) -> str | None:
    """Transport peer host for ``request``; forwarding headers ignored."""
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    return host if isinstance(host, str) and host.strip() else None
