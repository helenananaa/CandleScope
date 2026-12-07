from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from typing import Any

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.metrics import LayerMetrics
from app.data_engine.ingestion.models import (
    DataSource,
    FeedMode,
    RawMessage,
    SessionHealth,
    StreamDescriptor,
    StreamType,
)
from app.data_engine.ingestion.session_types import HealthCallback, MessageCallback
from app.exchanges.catalog_http import CatalogHttpError
from app.exchanges.rate_limits import RateLimitDeferred

from .normalizer import NEW_SESSION_FIELD
from .runtime import (
    TwelveDataLifecycleEvent,
    TwelveDataRuntime,
    TwelveDataRuntimePool,
    TwelveDataWsEvent,
    get_shared_twelve_data_runtime_pool,
)
from .snapshot import fetch_twelve_data_quote


logger = logging.getLogger("ingestion.twelvedata.session")
# Reads of a connection's quote snapshot when the request never got an answer
# from Twelve Data (a broken proxy route, say); the pause doubles from here.
QUOTE_ATTEMPTS = 3
QUOTE_RETRY_SECONDS = 1.0
# A quote of the session before the streamed price's (read before the open,
# answered after the first trade) is read again until the provider's daily
# bar has rolled over.
QUOTE_SESSION_REREADS = 3
QUOTE_SESSION_REREAD_SECONDS = 20.0
# Recent streamed prices kept to rebuild a new session's range when the quote
# describes the session before (a quote takes a second or two; prices arrive
# a few times a second at most).
_RECENT_TICKS = 512


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _seconds(value: Any) -> float | None:
    """A provider Unix time in seconds (milliseconds are converted)."""
    number = _finite(value)
    if number is None:
        return None
    return number / 1000 if number >= 1_000_000_000_000 else number


def _provider_time(payload: dict[str, Any]) -> float | None:
    return _seconds(payload.get("timestamp"))


# A /quote describes one daily bar (its interval defaults to 1day); its
# ``timestamp`` is the bar's opening time.
_QUOTE_BAR_SECONDS = 86_400
# The quote's statistics of its own bar's session.
_QUOTE_SESSION_FIELDS = ("open", "high", "low", "volume", "day_volume", "change", "percent_change", "previous_close")


def _unanswered(exc: BaseException) -> bool:
    """A failed request Twelve Data never answered: another try may take a working route."""
    return isinstance(exc, CatalogHttpError) and (exc.status_code is None or exc.status_code >= 500)


class TwelveDataProviderSession:
    """Logical ticker session over the single pooled Twelve Data socket."""

    def __init__(
        self,
        *,
        config: IngestionConfig,
        descriptor: StreamDescriptor,
        pool: TwelveDataRuntimePool | None = None,
    ) -> None:
        self._cfg = config
        self._descriptor = descriptor
        self._pool = pool or get_shared_twelve_data_runtime_pool()
        self._runtime: TwelveDataRuntime | None = None
        self._token: str | None = None
        self._health = SessionHealth.DISCONNECTED
        self._metrics = LayerMetrics("L2_TwelveDataProvider")
        self._on_message: MessageCallback | None = None
        self._on_health_change: HealthCallback | None = None
        self._queue: asyncio.Queue[RawMessage] = asyncio.Queue(
            maxsize=max(1, int(config.twelve_data_ws_queue_size)),
        )
        self._running = False
        self._overflowed = False
        self._delivery_task: asyncio.Task[None] | None = None
        self._snapshot_tasks: dict[int, asyncio.Task[None]] = {}
        self._lifecycle_tasks: set[asyncio.Task[None]] = set()
        self._last_snapshot_generation = 0
        self._last_message_time = 0.0
        # The newest streamed price: (connection generation, provider time in seconds, price).
        self._latest_tick: tuple[int, float, float] | None = None
        # Recent streamed prices: (generation, provider time in seconds, price, day volume).
        self._recent_ticks: deque[tuple[int, float, float, float | None]] = deque(maxlen=_RECENT_TICKS)

    @property
    def health(self) -> SessionHealth:
        return self._health

    @property
    def feed_mode(self) -> FeedMode:
        return FeedMode.PLUGIN_STREAM

    @property
    def manages_recovery_while_http(self) -> bool:
        return True

    @property
    def http_fallback_health_states(self) -> frozenset[SessionHealth]:
        return frozenset({SessionHealth.UNHEALTHY})

    def on_message(self, callback: MessageCallback) -> None:
        self._on_message = callback

    def on_health_change(self, callback: HealthCallback) -> None:
        self._on_health_change = callback

    async def start(self) -> None:
        if self._running:
            return
        if self._descriptor.stream_type != StreamType.TICKER:
            raise ValueError("Twelve Data provider stream supports ticker only")
        self._running = True
        await self._set_health(SessionHealth.CONNECTING, "Twelve Data runtime starting")
        self._delivery_task = asyncio.create_task(
            self._delivery_loop(),
            name=f"twelvedata_delivery_{self._descriptor.key}",
        )
        try:
            runtime = await self._pool.acquire(self._cfg)
            # Store the acquired runtime before subscribing so a failed
            # subscribe can still release the pool reference in stop().
            self._runtime = runtime
            token = await runtime.subscribe(
                symbol=self._descriptor.symbol,
                market_type=self._descriptor.market_type,
                raw_callback=self._observe_raw,
                lifecycle_callback=self._observe_lifecycle,
            )
        except BaseException:
            await self.stop()
            raise
        self._token = token

    async def stop(self) -> None:
        self._running = False
        for task in tuple(self._snapshot_tasks.values()):
            if not task.done():
                task.cancel()
        for task in tuple(self._lifecycle_tasks):
            if not task.done():
                task.cancel()
        delivery = self._delivery_task
        self._delivery_task = None
        if delivery is not None and not delivery.done():
            delivery.cancel()
        runtime = self._runtime
        token = self._token
        self._runtime = None
        self._token = None
        try:
            if runtime is not None and token is not None:
                await runtime.unsubscribe(token)
        finally:
            # The pool reference goes back even if unsubscribing fails:
            # otherwise the shared socket and its route lease stay open.
            if runtime is not None:
                await self._pool.release(runtime)
        tasks = [
            *self._snapshot_tasks.values(),
            *self._lifecycle_tasks,
            *([delivery] if delivery is not None else []),
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._snapshot_tasks.clear()
        self._lifecycle_tasks.clear()
        await self._set_health(SessionHealth.DISCONNECTED, "stopped")

    def snapshot(self) -> dict[str, Any]:
        return {
            "layer": "L2_TwelveDataProvider",
            "stream_key": self._descriptor.key,
            "provider": "twelvedata",
            "health": self._health.value,
            "queue_size": self._queue.qsize(),
            "queue_capacity": self._queue.maxsize,
            "overflowed": self._overflowed,
            "last_message_time": self._last_message_time,
            "last_snapshot_generation": self._last_snapshot_generation,
            "runtime": self._runtime.snapshot() if self._runtime else None,
            "metrics": self._metrics.snapshot(),
        }

    def _observe_raw(self, event: TwelveDataWsEvent) -> None:
        timestamp = _provider_time(event.payload)
        price = _finite(event.payload.get("price"))
        latest = self._latest_tick
        # Only a price the normalizer would take can stand in for a quote's.
        if timestamp is not None and price is not None and price > 0:
            if latest is None or latest[0] != event.generation or timestamp >= latest[1]:
                self._latest_tick = (event.generation, timestamp, price)
            self._recent_ticks.append(
                (event.generation, timestamp, price, _finite(event.payload.get("day_volume"))),
            )
        message = RawMessage(
            payload=event.payload,
            source=DataSource.WEBSOCKET,
            stream_type=StreamType.TICKER,
            received_at_ms=event.received_at_ms,
            endpoint="twelvedata+ws://quotes/price",
        )
        self._enqueue(message)

    def _observe_lifecycle(self, event: TwelveDataLifecycleEvent) -> None:
        if not self._running:
            return
        task = asyncio.create_task(
            self._apply_lifecycle(event),
            name=f"twelvedata_health_{self._descriptor.key}",
        )
        self._lifecycle_tasks.add(task)
        task.add_done_callback(self._lifecycle_tasks.discard)

    async def _apply_lifecycle(self, event: TwelveDataLifecycleEvent) -> None:
        health = {
            "connecting": SessionHealth.CONNECTING,
            "connected": SessionHealth.CONNECTED,
            "reconnecting": SessionHealth.RECONNECTING,
            "unhealthy": SessionHealth.UNHEALTHY,
            "disconnected": SessionHealth.DISCONNECTED,
        }.get(event.state, SessionHealth.RECONNECTING)
        await self._set_health(health, event.reason)
        if (
            event.state == "connected"
            and event.generation > self._last_snapshot_generation
            and event.generation not in self._snapshot_tasks
        ):
            self._last_snapshot_generation = event.generation
            task = asyncio.create_task(
                self._refresh_quote_snapshot(event.generation),
                name=f"twelvedata_quote_{self._descriptor.key}_{event.generation}",
            )
            self._snapshot_tasks[event.generation] = task
            task.add_done_callback(
                lambda _done, generation=event.generation: self._snapshot_tasks.pop(
                    generation,
                    None,
                )
            )

    async def _refresh_quote_snapshot(self, generation: int) -> None:
        rereads = 0
        while True:
            payload = await self._read_quote(generation)
            if payload is None:
                return
            if not self._running or generation != self._last_snapshot_generation:
                # A newer connection started while this read was out: its own
                # snapshot is the current one.
                self._metrics.inc("quote_snapshots_superseded")
                return
            merged, earlier_session = self._with_latest_price(payload, generation)
            if rereads:
                # The previous session's statistics went on the first read;
                # the range the stream has tracked since then stays.
                merged.pop(NEW_SESSION_FIELD, None)
            self._metrics.inc("quote_snapshots")
            self._enqueue(RawMessage(
                payload={**merged, "_twelve_data_snapshot_generation": generation},
                source=DataSource.HTTP,
                stream_type=StreamType.TICKER,
                received_at_ms=int(time.time() * 1000),
                endpoint="twelvedata+https://quote",
            ))
            if not earlier_session or rereads >= QUOTE_SESSION_REREADS:
                return
            rereads += 1
            self._metrics.inc("quote_snapshot_session_rereads")
            await asyncio.sleep(QUOTE_SESSION_REREAD_SECONDS)

    async def _read_quote(self, generation: int) -> dict[str, Any] | None:
        """The /quote reply, or None once it failed for good or the connection changed."""
        failures = 0
        while self._running and generation == self._last_snapshot_generation:
            try:
                return await fetch_twelve_data_quote(
                    self._cfg,
                    symbol=self._descriptor.symbol,
                    market_type=self._descriptor.market_type,
                )
            except asyncio.CancelledError:
                raise
            except RateLimitDeferred as exc:
                # Eight logical trial subscriptions may reconnect together,
                # while REST shares the Basic API-credit bucket.  Preserve
                # every generation snapshot by pacing it instead of dropping
                # all but the first cold-start request.
                self._metrics.inc("quote_snapshot_deferrals")
                await asyncio.sleep(
                    min(60.0, max(0.05, float(exc.retry_after_seconds)))
                )
            except Exception as exc:
                self._metrics.inc("quote_snapshot_failures")
                failures += 1
                if _unanswered(exc) and failures < QUOTE_ATTEMPTS:
                    # The failed route cools down; the next read takes another.
                    await asyncio.sleep(QUOTE_RETRY_SECONDS * 2 ** (failures - 1))
                    continue
                logger.warning(
                    "Twelve Data quote snapshot failed (%s, generation=%d): %s",
                    self._descriptor.key,
                    generation,
                    str(exc)[:256],
                )
                return None
        return None

    def _with_latest_price(self, quote: dict[str, Any], generation: int) -> tuple[dict[str, Any], bool]:
        """``quote``, with the price of a newer tick this connection already streamed.

        An older quote price must not replace a newer live one. The quote's
        session statistics (open, high, low, volume, previous close) still
        seed the ticker when the tick is of the same session; a tick of a
        later session (a quote read before the open, answered after the first
        trade) takes only the quote's close, as its previous close. The flag
        says the quote was of an earlier session than the tick.
        """
        tick = self._latest_tick
        if tick is None or tick[0] != generation:
            return quote, False
        tick_time = tick[1]
        bar_open = _provider_time(quote)
        # The quote's own price is as of its last minute candle.
        quote_time = _seconds(quote.get("last_quote_at"))
        if quote_time is None:
            quote_time = bar_open
        if quote_time is not None and quote_time > tick_time:
            return quote, False
        self._metrics.inc("quote_snapshot_prices_kept")
        price = tick[2]
        merged = {**quote, "price": price, "close": price, "timestamp": tick[1]}
        # The quote's change was measured from its own, older price.
        merged.pop("change", None)
        earlier_session = bar_open is not None and tick_time >= bar_open + _QUOTE_BAR_SECONDS
        if earlier_session:
            for field in _QUOTE_SESSION_FIELDS:
                merged.pop(field, None)
            merged[NEW_SESSION_FIELD] = True
            # The normalizer drops the old session's range: rebuild the new
            # session's from the prices streamed since it began.
            self._merge_streamed_range(merged, bar_open + _QUOTE_BAR_SECONDS, None)
            previous_close = _finite(quote.get("close", quote.get("price")))
            if previous_close is not None and previous_close > 0:
                merged["previous_close"] = previous_close
        else:
            if bar_open is not None:
                # The quote lags the stream: it must not lower the range or
                # volume the stream already reached in its session.
                self._merge_streamed_range(merged, bar_open, bar_open + _QUOTE_BAR_SECONDS)
            previous_close = _finite(quote.get("previous_close"))
        if previous_close is not None and previous_close > 0:
            merged["percent_change"] = (price - previous_close) / previous_close * 100
        else:
            merged.pop("percent_change", None)
        return merged, earlier_session

    def _merge_streamed_range(self, merged: dict[str, Any], start: float, end: float | None) -> None:
        """Widen ``merged``'s high, low and volume to the prices streamed in ``[start, end)``."""
        streamed = [
            entry for entry in self._recent_ticks
            if entry[1] >= start and (end is None or entry[1] < end)
        ]
        if not streamed:
            return
        high = max(entry[2] for entry in streamed)
        low = min(entry[2] for entry in streamed)
        quote_high = _finite(merged.get("high"))
        quote_low = _finite(merged.get("low"))
        merged["high"] = high if quote_high is None else max(high, quote_high)
        merged["low"] = low if quote_low is None or quote_low <= 0 else min(low, quote_low)
        volumes = [entry[3] for entry in streamed if entry[3] is not None]
        if volumes:
            # Both count the session so far: the larger is the later.
            quote_volume = _finite(merged.get("day_volume", merged.get("volume")))
            merged.pop("day_volume", None)
            merged["volume"] = max(volumes) if quote_volume is None else max(max(volumes), quote_volume)

    def _enqueue(self, message: RawMessage) -> None:
        if not self._running:
            return
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            self._overflowed = True
            self._metrics.inc("raw_queue_overflows")
            self._observe_lifecycle(TwelveDataLifecycleEvent(
                state="unhealthy",
                reason="Twelve Data raw queue overflow",
                generation=self._last_snapshot_generation,
                consecutive_failures=1,
            ))

    async def _delivery_loop(self) -> None:
        while self._running:
            try:
                message = await self._queue.get()
            except asyncio.CancelledError:
                break
            try:
                if self._on_message is not None:
                    await self._on_message(message)
                self._last_message_time = time.monotonic()
                self._metrics.inc("events_forwarded")
            except Exception as exc:
                # The only worker: one refused event must not stop the rest.
                self._metrics.inc("delivery_failures")
                logger.warning(
                    "Twelve Data event for %s not delivered: %s",
                    self._descriptor.key,
                    str(exc)[:256] or type(exc).__name__,
                )
            finally:
                self._queue.task_done()

    async def _set_health(self, health: SessionHealth, reason: str) -> None:
        if health == self._health:
            return
        self._health = health
        self._metrics.set("health", health.value)
        self._metrics.mark("health_changed_at")
        if self._on_health_change is not None:
            await self._on_health_change(health, reason[:256])


__all__ = ["TwelveDataProviderSession"]
