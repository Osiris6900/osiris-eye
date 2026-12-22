"""Spec-path data package: thin, honest wrappers over the watch layer.

``ghost_sniffer`` is the keyless asyncio/WebSocket feeder and
``global_nexus`` the multi-source aggregator. Both delegate to the
existing, gate-checked implementations (``stream_watch`` /
``global_market_watch``); neither fabricates data nor enables trading.
Paper-only: ``live_trading_authorized`` is always ``False`` here.
"""
from .ghost_sniffer import GhostSniffer, GhostSnifferRefused, verify_provenance
from .global_nexus import GlobalNexus, GlobalNexusRefused

__all__ = [
    "GhostSniffer",
    "GhostSnifferRefused",
    "GlobalNexus",
    "GlobalNexusRefused",
    "verify_provenance",
]
