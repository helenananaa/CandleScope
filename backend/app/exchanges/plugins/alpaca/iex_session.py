"""Live forming bars of one Alpaca chart from IEX minute bars (ADR-DATA-002 §7.6, D7b).

IEX carries a small share of US volume, so its bars only update the chart's
live tail: every bar is sent as forming and never closes. The host neither
stores nor finalizes a bar without a close. Once SIP can serve a bucket the
session sent (16 minutes after it ends), it reads that bucket's SIP bar and
sends it as a provider correction, which closes the bucket with SIP values
on the chart and in storage.

When the stream (re)connects, the session reads the minutes SIP cannot serve
yet over REST with ``feed=iex`` (real time on the free plan), so the chart
has no hole between history and the live bar. Until that read is done the
session holds the stream's bars, then sends every bucket oldest first. A
bucket older than one already sent is never sent again: the host's
aggregator has moved past it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.metrics import LayerMetrics
from app.data_engine.ingestion.models import (
    DataSource,
    FeedMode,
    RawMessage,
    SessionHealth,
    StreamDescriptor,
    StreamType,
    TransportRequest,
)
from app.data_engine.ingestion.session_types import HealthCallback, MessageCallback
from app.exchanges.catalog_http import fetch_catalog_json
from app.exchanges.rate_limits import RateLimitDeferred

from .adapter import BARS_PATH, MAX_PAGE_SIZE, alpaca_auth_headers, data_base_urls
from .built_bars import combine_rows
from .identity import MARKET_TYPE, PROVIDER_ID, identity_is_supported
from .protocol import AlpacaExchangeProtocol
from .iex_stream import (
    AlpacaIexRuntime,
    AlpacaIexRuntimePool,
    IexBarEvent,
    IexLifecycleEvent,
    get_shared_alpaca_iex_pool,
)
from .timeline import LIVE_INTERVALS, bar_open_ms, bucket_open_ms, calendar, last_readable_open_ms, rfc3339


logger = logging.getLogger("ingestion.alpaca.session")
QUEUE_SIZE = 1024
SEED_ATTEMPTS = 5
CONFIRM_RETRY_SECONDS = 30.0
CONFIRM_RETRY_MAX_SECONDS = 300.0


def seed_window(interval: str, now_ms: int, *, after_ms: int | None = None) -> tuple[int, int] | None:
    """The minutes to read over IEX REST: from the first bucket SIP cannot serve yet to now.

    ``after_ms``: the newest bucket already sent; older buckets are not read again.
    """
    last = last_readable_open_ms(interval, now_ms)
    if last is None:
        return None
    start = calendar().next_expected_open(last, interval)
    if start is None:
        return None
    if after_ms is not None:
        start = max(start, after_ms)
    return (start, now_ms) if start <= now_ms else None


async def fetch_iex_minutes(config: IngestionConfig, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
    """IEX minute bars in [start_ms, end_ms], oldest first, extended hours included."""
    payload = await fetch_catalog_json(
        exchange=PROVIDER_ID,
        market_type=MARKET_TYPE,
        base_urls=data_base_urls(config),
        path=BARS_PATH,
        params={
            "symbols": symbol,
            "timeframe": "1Min",
            "start": rfc3339(start_ms),
            "end": rfc3339(end_ms),
            "limit": MAX_PAGE_SIZE,
            "feed": "iex",
            "adjustment": "raw",
            "sort": "asc",
        },
        headers=alpaca_auth_headers(config),
        timeout_seconds=float(config.http_timeout),
        proxy=config.http_proxy,
        config=config,
    )
    bars = payload.get("bars") if isinstance(payload, dict) else None
    rows = bars.get(symbol) if isinstance(bars, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


async def fetch_sip_bars(
    config: IngestionConfig, descriptor: StreamDescriptor, start_ms: int, end_ms: int,
) -> tuple[list[dict], bool]:
    """SIP bars of ``descriptor`` opening in [start_ms, end_ms], as history reads them.

    Returns the regular-session rows, newest first, and whether Alpaca cut
    the page short (older rows of the range are then missing).
    """
    protocol = AlpacaExchangeProtocol()
    spec = protocol.rest_request(TransportRequest(
        descriptor=descriptor, limit=MAX_PAGE_SIZE, start_ms=start_ms, end_ms=end_ms, history=True,
    ), config)
    if spec is None:
        return [], False
    payload = await fetch_catalog_json(
        exchange=PROVIDER_ID,
        market_type=MARKET_TYPE,
        base_urls=spec.base_urls,
        path=spec.path,
        params=spec.params,
        headers=spec.headers,
        timeout_seconds=float(config.http_timeout),
        proxy=config.http_proxy,
        config=config,
    )
    rows = protocol.extract_http_rows(payload, descriptor)
    return rows, isinstance(payload, dict) and payload.get("next_page_token") is not None


class AlpacaLiveSession:
    """Forming bars of one interval for one symbol over the shared IEX socket."""

    def __init__(
        self,
        *,
        config: IngestionConfig,
        descriptor: StreamDescriptor,
        pool: AlpacaIexRuntimePool | None = None,
        fetch_minutes: Any = None,
        fetch_sip: Any = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._cfg = config
        self._descriptor = descriptor
        self._interval = str(descriptor.interval or "")
        self._symbol = str(descriptor.symbol or "").strip().upper()
        self._pool = pool or get_shared_alpaca_iex_pool()
        self._fetch_minutes = fetch_minutes or fetch_iex_minutes
        self._fetch_sip = fetch_sip or fetch_sip_bars
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._runtime: AlpacaIexRuntime | None = None
        self._token: str | None = None
        self._health = SessionHealth.DISCONNECTED
        self._metrics = LayerMetrics("L2_AlpacaIexProvider")
        self._on_message: MessageCallback | None = None
        self._on_health_change: HealthCallback | None = None
        self._queue: asyncio.Queue[RawMessage] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._running = False
        self._delivery_task: asyncio.Task[None] | None = None
        self._lifecycle_tasks: set[asyncio.Task[None]] = set()
        self._seed_task: asyncio.Task[None] | None = None
        self._seeded_generation = 0
        # Regular-session minute bars by open, while their bucket can still be sent.
        self._minutes: dict[int, dict[str, Any]] = {}
        self._ready = False
        self._sent_bucket: int | None = None
        # The newest sent bucket's open, high, low and volume (see _send_bucket).
        self._sent_shape: tuple[float, float, float, float] | None = None
        # Buckets sent from IEX that SIP has not closed yet, and the newest
        # bucket it has: no IEX bar is sent for that one or older.
        self._unconfirmed: set[int] = set()
        self._confirmed_through: int | None = None
        self._confirm_wakeup = asyncio.Event()
        self._confirm_task: asyncio.Task[None] | None = None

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
        # Polling SIP REST would show bars 16 minutes old and spend the
        # shared 200-a-minute budget; the stream reconnects by itself.
        return frozenset()

    def on_message(self, callback: MessageCallback) -> None:
        self._on_message = callback

    def on_health_change(self, callback: HealthCallback) -> None:
        self._on_health_change = callback

    async def start(self) -> None:
        if self._running:
            return
        descriptor = self._descriptor
        if descriptor.stream_type != StreamType.KLINE or self._interval not in LIVE_INTERVALS:
            raise ValueError(f"Alpaca live bars cover {', '.join(LIVE_INTERVALS)} K-lines only")
        identity = getattr(descriptor, "series_identity", None)
        if identity is None or not identity_is_supported(identity, market_type=str(descriptor.market_type or "")):
            raise ValueError("Alpaca live bars need the stock series identity from the catalog")
        self._running = True
        await self._set_health(SessionHealth.CONNECTING, "Alpaca IEX stream starting")
        self._delivery_task = asyncio.create_task(
            self._delivery_loop(), name=f"alpaca_delivery_{descriptor.key}",
        )
        self._confirm_task = asyncio.create_task(
            self._confirm_loop(), name=f"alpaca_confirm_{descriptor.key}",
        )
        try:
            self._runtime = await self._pool.acquire(self._cfg)
            self._token = await self._runtime.subscribe(
                symbol=self._symbol,
                bar_callback=self._observe_bar,
                lifecycle_callback=self._observe_lifecycle,
            )
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        self._running = False
        tasks = [*self._lifecycle_tasks]
        for task in (self._seed_task, self._delivery_task, self._confirm_task):
            if task is not None:
                tasks.append(task)
        for task in tasks:
            if not task.done():
                task.cancel()
        self._seed_task = None
        self._delivery_task = None
        self._confirm_task = None
        runtime, token = self._runtime, self._token
        self._runtime = self._token = None
        if runtime is not None and token is not None:
            await runtime.unsubscribe(token)
        if runtime is not None:
            await self._pool.release(runtime)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._lifecycle_tasks.clear()
        await self._set_health(SessionHealth.DISCONNECTED, "stopped")

    def snapshot(self) -> dict[str, Any]:
        return {
            "layer": "L2_AlpacaIexProvider",
            "stream_key": self._descriptor.key,
            "provider": "alpaca",
            "feed": "iex",
            "health": self._health.value,
            "ready": self._ready,
            "unconfirmed_buckets": len(self._unconfirmed),
            "queue_size": self._queue.qsize(),
            "runtime": self._runtime.snapshot() if self._runtime else None,
            "metrics": self._metrics.snapshot(),
        }

    # ── Bars ─────────────────────────────────────────────────

    def _observe_bar(self, event: IexBarEvent) -> None:
        if not self._running:
            return
        open_ms = self._regular_open(event.payload)
        if open_ms is None:
            return
        self._minutes[open_ms] = event.payload
        if self._ready:
            self._send_bucket(bucket_open_ms(self._interval, open_ms), event.received_at_ms)

    def _regular_open(self, row: dict[str, Any]) -> int | None:
        try:
            return bar_open_ms("1m", row.get("t"))
        except (TypeError, ValueError):
            self._metrics.inc("malformed_bars")
            return None

    def _send_bucket(self, bucket: int, received_at_ms: int) -> None:
        if self._sent_bucket is not None and bucket < self._sent_bucket:
            # The aggregator has moved past it; SIP will replace it.
            self._metrics.inc("late_bars_dropped")
            return
        if self._confirmed_through is not None and bucket <= self._confirmed_through:
            # SIP has closed it.
            return
        rows = [self._minutes[key] for key in sorted(self._minutes)
                if bucket_open_ms(self._interval, key) == bucket]
        if not rows:
            return
        bar = combine_rows(bucket, rows)
        if "error" in bar:
            self._metrics.inc("malformed_bars")
            return
        if bucket == self._sent_bucket and self._sent_shape is not None:
            # The aggregator takes a forming bar's update only if its open
            # holds and its range and volume do not shrink. A late-trade
            # update ("u") can break that; keep the bar as sent rather than
            # have every later update of the bucket ignored. SIP replaces it.
            sent_open, sent_high, sent_low, sent_volume = self._sent_shape
            bar.update(
                o=sent_open,
                h=max(bar["h"], sent_high),
                l=min(bar["l"], sent_low),
                v=max(bar["v"], sent_volume),
            )
        self._sent_bucket = bucket
        self._sent_shape = (bar["o"], bar["h"], bar["l"], bar["v"])
        # Earlier buckets can no longer be sent.
        for key in [key for key in self._minutes if key < bucket]:
            del self._minutes[key]
        self._enqueue(RawMessage(
            payload={**bar, "feed": "iex"},
            source=DataSource.WEBSOCKET,
            stream_type=StreamType.KLINE,
            received_at_ms=received_at_ms,
            endpoint="alpaca+wss://v2/iex/bars",
        ))
        if bucket not in self._unconfirmed:
            self._unconfirmed.add(bucket)
            self._confirm_wakeup.set()

    def _send_all(self, received_at_ms: int) -> None:
        buckets = sorted({bucket_open_ms(self._interval, key) for key in self._minutes})
        for bucket in buckets:
            self._send_bucket(bucket, received_at_ms)

    # ── Lifecycle and the REST read ──────────────────────────

    def _observe_lifecycle(self, event: IexLifecycleEvent) -> None:
        if not self._running:
            return
        task = asyncio.create_task(self._apply_lifecycle(event), name=f"alpaca_health_{self._descriptor.key}")
        self._lifecycle_tasks.add(task)
        task.add_done_callback(self._lifecycle_tasks.discard)

    async def _apply_lifecycle(self, event: IexLifecycleEvent) -> None:
        health = {
            "connecting": SessionHealth.CONNECTING,
            "connected": SessionHealth.CONNECTED,
            "reconnecting": SessionHealth.RECONNECTING,
            "unhealthy": SessionHealth.UNHEALTHY,
            "disconnected": SessionHealth.DISCONNECTED,
        }.get(event.state, SessionHealth.RECONNECTING)
        await self._set_health(health, event.reason)
        if event.state == "connected" and event.generation > self._seeded_generation:
            # Minutes may have been missed while disconnected: hold the
            # stream's bars until the REST read has filled them in.
            self._seeded_generation = event.generation
            self._ready = False
            if self._seed_task is not None and not self._seed_task.done():
                self._seed_task.cancel()
            self._seed_task = asyncio.create_task(
                self._seed(event.generation), name=f"alpaca_seed_{self._descriptor.key}",
            )

    async def _seed(self, generation: int) -> None:
        now_ms = self._now_ms()
        window = seed_window(self._interval, now_ms, after_ms=self._sent_bucket)
        rows: list[dict] = []
        if window is not None:
            for attempt in range(SEED_ATTEMPTS):
                try:
                    rows = await self._fetch_minutes(self._cfg, self._symbol, *window)
                    self._metrics.inc("seed_reads")
                    break
                except asyncio.CancelledError:
                    raise
                except RateLimitDeferred as exc:
                    self._metrics.inc("seed_deferrals")
                    await asyncio.sleep(min(60.0, max(0.05, float(exc.retry_after_seconds))))
                except Exception as exc:
                    # The live bars still come; the hole stays until SIP fills it.
                    self._metrics.inc("seed_failures")
                    logger.warning("Alpaca IEX read for %s failed: %s", self._descriptor.key, str(exc)[:256])
                    break
        if not self._running or generation != self._seeded_generation:
            return
        for row in rows:
            open_ms = self._regular_open(row)
            if open_ms is not None and open_ms not in self._minutes:
                # A bar from the stream is newer than the REST read.
                self._minutes[open_ms] = row
        self._ready = True
        self._send_all(self._now_ms())

    # ── SIP replaces the IEX bars ────────────────────────────

    async def _confirm_loop(self) -> None:
        retry = CONFIRM_RETRY_SECONDS
        while self._running:
            if not self._unconfirmed:
                self._confirm_wakeup.clear()
                await self._confirm_wakeup.wait()
                continue
            sessions = calendar()
            now_ms = self._now_ms()
            due = {bucket: sessions.available_at_ms(bucket, self._interval) for bucket in self._unconfirmed}
            readable = sorted(bucket for bucket, at_ms in due.items() if at_ms <= now_ms)
            if not readable:
                # Woken early by a new bucket; at most a minute, so a clock
                # that jumped (a computer waking from sleep) is noticed.
                await self._wait_for_wakeup(min(60.0, max(0.05, (min(due.values()) - now_ms) / 1000)))
                continue
            try:
                rows, cut_short = await self._fetch_sip(self._cfg, self._descriptor, readable[0], readable[-1])
            except asyncio.CancelledError:
                raise
            except RateLimitDeferred as exc:
                self._metrics.inc("confirm_deferrals")
                await asyncio.sleep(min(60.0, max(0.05, float(exc.retry_after_seconds))))
                continue
            except Exception as exc:
                # The IEX bars stay until a later read; a history read
                # replaces them too.
                self._metrics.inc("confirm_failures")
                logger.warning("Alpaca SIP read for %s failed: %s", self._descriptor.key, str(exc)[:256])
                await asyncio.sleep(retry)
                retry = min(retry * 2, CONFIRM_RETRY_MAX_SECONDS)
                continue
            retry = CONFIRM_RETRY_SECONDS
            self._metrics.inc("confirm_reads")
            self._confirm(readable, rows, cut_short=cut_short)

    async def _wait_for_wakeup(self, seconds: float) -> None:
        self._confirm_wakeup.clear()
        try:
            await asyncio.wait_for(self._confirm_wakeup.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _confirm(self, readable: list[int], rows: list[dict], *, cut_short: bool) -> None:
        opens: list[tuple[int, dict]] = []
        for row in rows:
            try:
                open_ms = bar_open_ms(self._interval, row.get("t"))
            except (TypeError, ValueError):
                open_ms = None
            if open_ms is not None:
                opens.append((open_ms, row))
        opens.sort(key=lambda item: item[0])
        if cut_short:
            # Alpaca returned the newest rows only; older buckets are read again.
            oldest = opens[0][0] if opens else None
            settled = [bucket for bucket in readable if oldest is not None and bucket >= oldest]
        else:
            # A bucket SIP has no bar for had no trades on the full feed either.
            settled = readable
        if not settled:
            return
        self._unconfirmed.difference_update(settled)
        newest = settled[-1]
        if self._confirmed_through is None or newest > self._confirmed_through:
            self._confirmed_through = newest
        received_at_ms = self._now_ms()
        for open_ms, row in opens:
            if open_ms < settled[0]:
                continue
            # A provider correction: it revisits a bucket the stream has
            # moved past without moving the stream's continuity cursor.
            self._enqueue(RawMessage(
                payload=row,
                source=DataSource.PLUGIN,
                stream_type=StreamType.KLINE,
                received_at_ms=received_at_ms,
                endpoint="alpaca+https://v2/stocks/bars",
            ))

    # ── Delivery ─────────────────────────────────────────────

    def _enqueue(self, message: RawMessage) -> None:
        if not self._running:
            return
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            self._metrics.inc("raw_queue_overflows")
            self._observe_lifecycle(IexLifecycleEvent(
                state="unhealthy", reason="Alpaca IEX raw queue overflow",
                generation=self._seeded_generation, consecutive_failures=1,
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
                self._metrics.inc("events_forwarded")
            finally:
                self._queue.task_done()

    async def _set_health(self, health: SessionHealth, reason: str) -> None:
        if health == self._health:
            return
        self._health = health
        self._metrics.set("health", health.value)
        if self._on_health_change is not None:
            await self._on_health_change(health, reason[:256])


__all__ = ["AlpacaLiveSession", "fetch_iex_minutes", "fetch_sip_bars", "seed_window"]
