"""P2P broadcaster (spec path): wiring to the Rust node / durable outbox.

Thin wrapper over the existing bridges:

- market cycle -> :func:`osiris_api.market_watch_bridge.broadcast_cycle`
- unified cycle -> :func:`osiris_api.unified_observation_bridge.broadcast_unified_cycle`
- retry queue -> :class:`osiris_api.observation_outbox.ObservationOutbox`

``write_line`` is supplied by the caller and is normally the stdin writer
of the Rust ``osiris-p2p-node`` process (see
``scripts/p2p_market_watch_bridge.py``). This module does not launch a
node, does not gossip itself, and a successful ``write_line`` only means
the local node process received the line -- never remote receipt. All
existing kill switches (``OSIRIS_MARKET_WATCH_BROADCAST``,
``OSIRIS_UNIFIED_MESH_BROADCAST``, ingestion switch) remain mandatory and
fail closed. Paper-only: ``live_trading_authorized`` is always ``False``.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from ..data_store import ResearchStore
from ..global_market_watch import Transport
from ..market_watch_bridge import BridgeRefused, broadcast_cycle, run_bridge
from ..observation_outbox import ObservationOutbox
from ..unified_observation_bridge import (
    UnifiedBridgeRefused,
    broadcast_unified_cycle,
)

WriteLine = Callable[[str], None]


class P2PBroadcasterRefused(ValueError):
    """Raised when broadcast wiring is missing or refused (fail closed)."""


class P2PBroadcaster:
    """Broadcast gated observations to the local Rust node / outbox."""

    def __init__(
        self,
        write_line: WriteLine,
        *,
        store: ResearchStore | None = None,
        outbox: ObservationOutbox | None = None,
    ) -> None:
        if not callable(write_line):
            raise P2PBroadcasterRefused("node_writer_required")
        self.write_line = write_line
        self.store = store
        self.outbox = outbox
        if outbox is not None and store is not None:
            try:
                outbox.require_shared_database(store.database_path)
            except ValueError as exc:
                raise P2PBroadcasterRefused(str(exc)) from exc

    def _require_store(self) -> ResearchStore:
        if self.store is None:
            raise P2PBroadcasterRefused("validated_store_required")
        return self.store

    def broadcast_market_cycle(
        self,
        *,
        watchlist: dict[str, tuple[str, ...]] | None = None,
        transport: Transport | None = None,
        timeout_seconds: float = 8.0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """One market-watch cycle to the node, via the existing bridge."""
        kwargs: dict[str, Any] = {
            "store": self._require_store(),
            "watchlist": watchlist,
            "timeout_seconds": timeout_seconds,
            "now": now,
        }
        if transport is not None:
            kwargs["transport"] = transport
        try:
            result = broadcast_cycle(self.write_line, **kwargs)
        except BridgeRefused as exc:
            raise P2PBroadcasterRefused(str(exc)) from exc
        return self._stamp(result)

    def run_market_bridge(
        self,
        *,
        interval_seconds: float = 60.0,
        max_cycles: int = 1,
        watchlist: dict[str, tuple[str, ...]] | None = None,
        transport: Transport | None = None,
        timeout_seconds: float = 8.0,
        sleep: Callable[[float], None] | None = None,
    ) -> dict[str, Any]:
        """Bounded bridge loop (existing bounds/kill switch unchanged)."""
        kwargs: dict[str, Any] = {
            "store": self._require_store(),
            "interval_seconds": interval_seconds,
            "max_cycles": max_cycles,
            "watchlist": watchlist,
            "timeout_seconds": timeout_seconds,
        }
        if transport is not None:
            kwargs["transport"] = transport
        if sleep is not None:
            kwargs["sleep"] = sleep
        try:
            result = run_bridge(self.write_line, **kwargs)
        except BridgeRefused as exc:
            raise P2PBroadcasterRefused(str(exc)) from exc
        return self._stamp(result)

    def broadcast_unified_cycle(
        self,
        *,
        collectors: dict[str, tuple[Callable[..., dict[str, Any]], frozenset[str]]] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Unified market/world/celestial cycle via the existing bridge."""
        try:
            result = broadcast_unified_cycle(
                self.write_line,
                store=self._require_store(),
                collectors=collectors,
                now=now,
                outbox=self.outbox,
            )
        except UnifiedBridgeRefused as exc:
            raise P2PBroadcasterRefused(str(exc)) from exc
        return self._stamp(result)

    def enqueue(self, observation: dict[str, Any]) -> bool:
        """Queue a contract-valid observation in the durable outbox.

        The outbox re-validates the observation contract; invalid records
        raise instead of being queued. Returns ``False`` for duplicates.
        """
        if self.outbox is None:
            raise P2PBroadcasterRefused("outbox_required")
        return self.outbox.enqueue(observation)

    def drain_outbox(
        self,
        *,
        allowed_providers: Iterable[str],
        now: datetime | None = None,
        limit: int = 100,
    ) -> int:
        """Drain pending observations to the node writer (existing gates)."""
        if self.outbox is None:
            raise P2PBroadcasterRefused("outbox_required")
        return self.outbox.drain(
            self.write_line, allowed_providers=allowed_providers,
            now=now, limit=limit)

    @staticmethod
    def _stamp(result: dict[str, Any]) -> dict[str, Any]:
        return {
            **result,
            "spec_path": "osiris_api.network.p2p_broadcaster",
            "remote_receipt_claimed": False,
            "paper_only": True,
            "live_trading_authorized": False,
        }


__all__ = ["P2PBroadcaster", "P2PBroadcasterRefused", "WriteLine"]
