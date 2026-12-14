"""
Subscription & Price API routes.

Endpoints:
  * GET  /subscriptions            — list all subscriptions
  * GET  /subscriptions/:symbol    — get tier for a symbol
  * PUT  /subscriptions/:symbol    — set tier for a symbol
  * DELETE /subscriptions/:symbol  — remove subscription
  * GET  /subscriptions/prices     — snapshot of current prices
  * WS   /stream/prices            — real-time price push
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.data_engine.data_manager.models import DataEventType
from app.data_engine.data_manager.price_cache import normalize_price_key
from app.data_engine.data_manager.subscriptions import SubscriptionTier
from app.data_engine.data_manager.upstream_availability import UpstreamMarket

logger = logging.getLogger("candlescope.subscription_api")

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


# ── Request / Response models ────────────────────────────────

class SetTierRequest(BaseModel):
    tier: str  # "full" | "price" | "none"
    intervals: list[str] | None = None
    consumer_id: str | None = None
    # The snake_case series a Full subscription follows (ADR-DATA-002);
    # absent for the exchange's own.
    identity: dict[str, Any] | None = None


class SyncWatchlistRequest(BaseModel):
    """Symbols currently in the user's watchlist."""
    symbols: list[str]


# ── Helpers ──────────────────────────────────────────────────

def _get_sub_manager(request: Request):
    dm = getattr(request.app.state, "data_manager", None)
    get_service = getattr(dm, "get_subscription_service", None) if dm is not None else None
    mgr = get_service() if callable(get_service) else None
    if mgr is None:
        raise HTTPException(503, "SubscriptionService not initialized")
    return mgr


def _get_data_manager(request: Request):
    dm = getattr(request.app.state, "data_manager", None)
    if dm is None:
        raise HTTPException(503, "DataManager not initialized")
    return dm


# ── REST endpoints ───────────────────────────────────────────


@router.get("/")
async def list_subscriptions(request: Request):
    """List all symbol subscriptions."""
    mgr = _get_sub_manager(request)
    return {"subscriptions": mgr.get_all()}


@router.get("/prices")
async def get_prices(request: Request):
    """Snapshot of current prices for all watched symbols."""
    dm = _get_data_manager(request)
    return {"prices": dm.get_prices_snapshot()}


@router.post("/sync")
async def sync_watchlist(request: Request, body: SyncWatchlistRequest):
    """Sync watchlist symbols to the subscription system.

    Any symbol in the watchlist that has no subscription yet will be
    auto-registered as PRICE_ONLY so prices start flowing immediately.
    Symbols that were previously subscribed but are no longer in any
    watchlist are downgraded to NONE.
    """
    mgr = _get_sub_manager(request)
    watchlist_set = {
        mgr.normalize_symbol(s)
        for s in body.symbols
        if s.strip()
    }
    sync_intents = getattr(mgr, "sync_watchlist_storage_intents", None)
    if callable(sync_intents):
        sync_intents(watchlist_set)

    # Auto-register new symbols as PRICE_ONLY. The tier is checked again when
    # the symbol's turn comes, so a Full choice made meanwhile is kept.
    results = []
    for sym in watchlist_set:
        current = mgr.get_tier(sym)
        if current == SubscriptionTier.NONE:
            r = await mgr.set_tier(sym, SubscriptionTier.PRICE_ONLY, only_if_tier=SubscriptionTier.NONE)
            if r.get("changed"):
                results.append(r)

    # Downgrade removed symbols (symbols in backend but not in watchlist)
    for sub in mgr.get_all():
        if sub["symbol"] not in watchlist_set and sub["tier"] != "none":
            await mgr.set_tier(sub["symbol"], SubscriptionTier.NONE, storage_intent=False)

    return {"synced": len(watchlist_set), "auto_registered": len(results)}


@router.get("/{symbol:path}")
async def get_subscription(request: Request, symbol: str):
    """Get subscription info for a symbol (supports composite keys like 'spot:BTCUSDT')."""
    mgr = _get_sub_manager(request)
    sub = mgr.get(symbol)
    if sub is None:
        return {"symbol": mgr.normalize_symbol(symbol), "tier": "none", "intervals": []}
    return sub.to_dict()


@router.put("/{symbol:path}")
async def set_subscription_tier(request: Request, symbol: str, body: SetTierRequest):
    """Set the subscription tier for a symbol (supports composite keys)."""
    tier_str = body.tier.strip().lower()
    try:
        tier = SubscriptionTier(tier_str)
    except ValueError:
        raise HTTPException(400, f"Invalid tier: '{tier_str}'. Must be 'full', 'price', or 'none'.")

    mgr = _get_sub_manager(request)
    try:
        result = await mgr.set_tier(
            symbol,
            tier,
            intervals=body.intervals,
            consumer_id=body.consumer_id,
            series_identity=body.identity,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(503, "Subscription could not be saved. Retry later.") from exc
    return result


@router.delete("/{symbol:path}")
async def remove_subscription(request: Request, symbol: str):
    """Remove a symbol subscription entirely."""
    mgr = _get_sub_manager(request)
    await mgr.remove(symbol)
    return {"symbol": mgr.normalize_symbol(symbol), "removed": True}


# ── Exchange availability for watched prices ────────────────


def _price_market(price: dict) -> tuple[str, str, str]:
    return normalize_price_key(
        str(price.get("symbol") or ""),
        exchange=str(price.get("exchange") or "binance"),
        market_type=str(price.get("market_type") or "spot"),
    )


def _price_is_stale(dm, price: dict) -> bool:
    is_offline = getattr(getattr(dm, "upstream_availability", None), "is_offline", None)
    return bool(callable(is_offline) and is_offline("price", *_price_market(price)))


def _prices_with_availability(dm, prices: list[dict]) -> list[dict]:
    """Mark snapshot prices whose ticker feed cannot reach the exchange."""
    return [{**price, "stale": True} if _price_is_stale(dm, price) else price for price in prices]


# ── WebSocket: real-time price stream ────────────────────────

# This is registered on the /stream router in stream.py or can be
# mounted independently.  We define a standalone WS router here.

price_ws_router = APIRouter(prefix="/stream", tags=["stream"])


@price_ws_router.websocket("/prices")
async def price_stream(websocket: WebSocket):
    """Push real-time price ticks to the frontend.

    The client connects, and we send batches of price updates as they
    arrive on the DataManager event bus.
    """
    dm = getattr(websocket.app.state, "data_manager", None)
    if dm is None:
        await websocket.accept()
        await websocket.send_json({"type": "error", "detail": "DataManager not available"})
        await websocket.close(code=1011)
        return

    await websocket.accept()
    await websocket.send_json({"type": "connected"})
    await websocket.send_json({"type": "prices", "data": _prices_with_availability(dm, dm.get_prices_snapshot())})

    # A live tick replaces the whole entry in the browser, so it clears the
    # stale mark by itself; availability changes re-send the held price.
    availability_changes: asyncio.Queue = asyncio.Queue()

    def _queue_price_change(change) -> None:
        if change.market.kind == "price":
            availability_changes.put_nowait(change)

    subscribe_availability = getattr(getattr(dm, "upstream_availability", None), "subscribe", None)
    unsubscribe_availability = (
        subscribe_availability(_queue_price_change) if callable(subscribe_availability) else None
    )

    try:
        # Task to forward price updates
        async def _forwarder():
            async for event in dm.subscribe_iter(
                event_types={DataEventType.PRICE_UPDATED},
            ):
                price = event.detail.get("price")
                if price is None:
                    continue
                await websocket.send_json({"type": "prices", "data": [price]})

        async def _availability_forwarder():
            while True:
                change = await availability_changes.get()
                held = [
                    {**price, "stale": change.offline}
                    for price in dm.get_prices_snapshot()
                    if UpstreamMarket.create("price", *_price_market(price)) == change.market
                ]
                if held:
                    await websocket.send_json({"type": "prices", "data": held})

        # Task to read client messages (keepalive pings)
        async def _reader():
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await websocket.send_text("pong")

        forward_task = asyncio.create_task(_forwarder())
        reader_task = asyncio.create_task(_reader())
        availability_task = asyncio.create_task(_availability_forwarder())

        done, pending = await asyncio.wait(
            {forward_task, reader_task, availability_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
        for t in done:
            try:
                t.result()
            except (WebSocketDisconnect, Exception):
                pass

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("Price WS error: %s", exc)
    finally:
        if unsubscribe_availability is not None:
            unsubscribe_availability()
        try:
            await websocket.close()
        except Exception:
            pass
