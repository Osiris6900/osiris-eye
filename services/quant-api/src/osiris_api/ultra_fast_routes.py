"""Read-only, authenticated market-feed diagnostics and tick stream."""
import asyncio
import hmac
import os

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect

from .adapters.ultra_fast_feed import OSIRISUltraFastAdapter
from .auth_floor import shared_token_misconfiguration
from .env_policy import is_weak_token

router = APIRouter()

def _require_research_read(request: Request) -> dict:
    """Control-plane RBAC principal for ``research-read`` (fail closed).

    Mirrors ``paper_pipeline_status._require_research_read``: imported
    lazily so this router does not couple to the control plane at
    import time. ``principal`` raises 503 when the control plane /
    admin identity is not configured, 401 for a missing or invalid
    credential (including the shared API token, which is not a role),
    and 403 for a role without the scope (a viewer has only ``read``,
    never ``research-read``). Rejections carry ``Cache-Control:
    no-store`` so a denial is never cached by an intermediary.
    ``main.py`` exempts these exact GET paths from the shared-token
    middleware so this per-role check is the single gate; POST routes
    under the same prefixes keep the shared-token contract.
    Paper-only: no route here submits orders or enables live trading.
    """
    from .control_plane.api import database, principal

    try:
        return principal(request, database(), "research-read")
    except HTTPException as exc:
        headers = dict(exc.headers or {})
        headers.setdefault("Cache-Control", "no-store")
        raise HTTPException(exc.status_code, exc.detail,
                            headers=headers) from None



def _feed(app):
    feed = getattr(app.state, "ultra_fast_adapter", None)
    if feed is None:
        raise HTTPException(503, "Market feed unavailable")
    return feed


@router.get("/api/v1/market-data/performance")
async def get_market_data_performance(request: Request, actor=Depends(_require_research_read)):
    adapter = _feed(request.app)
    return {
        "status": "paper_only",
        "engine": "validated_paper_feed_v1",
        "mode": "paper_only",
        "live_trading_authorized": False,
        "metrics": adapter.feed.stats(),
    }


@router.websocket("/ws/market-data/ticks/{symbol}")
async def websocket_ticks(websocket: WebSocket, symbol: str):
    # HTTP middleware does not protect websocket handshakes.
    token = os.getenv("OSIRIS_API_TOKEN", "")
    supplied = websocket.headers.get("authorization", "")
    # Same weak/placeholder refusal as the HTTP middleware (#373): a
    # 16+-char placeholder must not become valid just because this is a
    # websocket handshake instead of an HTTP request.
    # Same shared/admin token-reuse refusal as the HTTP middleware:
    # role separation must not collapse on the websocket surface.
    if (len(token) < 16 or is_weak_token(token)
            or shared_token_misconfiguration(os.environ)
            or not hmac.compare_digest(
            supplied.encode("utf-8"), f"Bearer {token}".encode("utf-8"))):
        await websocket.close(code=1008)
        return
    if not symbol or len(symbol) > 40 or not all(
            c.isalnum() or c in "-_." for c in symbol):
        await websocket.close(code=1008)
        return
    adapter = getattr(websocket.app.state, "ultra_fast_adapter", None)
    if adapter is None:
        await websocket.close(code=1013)
        return
    queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    loop = asyncio.get_running_loop()
    overflow = asyncio.Event()

    def on_tick(tick):
        # Feed is single-loop by contract. No cross-thread websocket operations.
        if loop.is_closed():
            return
        try:
            queue.put_nowait({"symbol": tick.symbol, "price": tick.price,
                              "size": tick.size, "timestamp_ns": tick.timestamp_ns,
                              "exchange_ts_ns": tick.exchange_ts,
                              "sequence": tick.sequence})
        except asyncio.QueueFull:
            # Signal failure rather than silently stream an incomplete sequence.
            overflow.set()

    await websocket.accept()
    adapter.feed.subscribe(symbol, on_tick)
    async def sender():
        while True:
            if overflow.is_set():
                await websocket.close(code=1013)
                return
            tick = await queue.get()
            await websocket.send_json(tick)

    task = asyncio.create_task(sender())
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        adapter.feed.unsubscribe(symbol, on_tick)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def initialize_market_feed(app):
    app.state.ultra_fast_adapter = OSIRISUltraFastAdapter(app)
