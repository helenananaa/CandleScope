"""Live forming bars of one Alpaca chart from IEX minute bars (ADR-DATA-002 §7.6, D7b).

IEX carries a small share of US volume, so its bars only update the chart's
live tail: every bar is sent as forming and never closes. The host neither
stores nor finalizes a bar without a close. As each bucket becomes readable
on SIP (16 minutes after it ends), the session reads its SIP bar and sends it
as a provider correction, which closes the bucket with SIP values on the
chart and in storage. It reads every bucket from the first one history could
not serve when the chart opened, whether IEX had a trade in it or not.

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
from app.data_engine.ingestion.transport import resolve_configured_proxy
from app.exchanges.catalog_http import fetch_catalog_json
from app.exchanges.rate_limits import RateLimitDeferred

from .adapter import BARS_PATH, MAX_PAGE_SIZE, alpaca_auth_headers, data_base_urls
from .built_bars import combine_rows
from .identity import MARKET_TYPE, PROVIDER_ID, identity_is_supported
from .normalizer import AlpacaNormalizer
from .protocol import AlpacaExchangeProtocol
from .iex_stream import (
    AlpacaIexRuntime,
    AlpacaIexRuntimePool,
    IexBarEvent,
    IexLifecycleEvent,
    get_shared_alpaca_iex_pool,
)
from .timeline import (
    BUILT_FROM, LIVE_INTERVALS, bar_open_ms, bucket_open_ms, calendar, last_readable_open_ms, rfc3339,
)


logger = logging.getLogger("ingestion.alpaca.session")
QUEUE_SIZE = 1024
SEED_ATTEMPTS = 5
# First pause after a failed IEX read on connect; it doubles (1+2+4+8 s).
SEED_RETRY_SECONDS = 1.0
# Live bars wait for the read at most this long, queueing for a REST slot
# included, well inside the chart's 150 s freshness window.
SEED_DEADLINE_SECONDS = 30.0
CONFIRM_RETRY_SECONDS = 30.0
CONFIRM_RETRY_MAX_SECONDS = 300.0
# Reads of one bucket whose SIP row the normalizer rejects before the session
# moves past it (keeping its IEX bar), so later buckets are still replaced.
CONFIRM_REJECT_LIMIT = 3
# Rejected rows whose reads are counted (the oldest is forgotten first).
CONFIRM_REJECTS_REMEMBERED = 64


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


def _rest_proxy(config: IngestionConfig) -> str | None:
    """The proxy history requests use: in pool mode each request picks its route.

    System mode resolves the app's own environment and the OS settings, which
    Settings leaves out of ``http_proxy``.
    """
    if getattr(config, "proxy_mode", "system") == "pool":
        return None
    return resolve_configured_proxy(config)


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
        proxy=_rest_proxy(config),
        config=config,
    )
    # As for SIP: a reply without ``bars`` (a proxy's status page) is a failed
    # read, retried, not an empty range.
    if not isinstance(payload, dict) or "bars" not in payload:
        raise ValueError("Alpaca response must be an object with bars")
    bars = payload["bars"]
    if not isinstance(bars, (dict, type(None))):
        raise ValueError("Alpaca bars must be an object keyed by symbol")
    rows = (bars or {}).get(symbol)
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


# More pages read for a built bar (1h–4h) when Alpaca cuts a page short
# before it holds a whole bucket.
SIP_FOLLOW_PAGES = 4


def _within_one_bucket(interval: str, rows: list) -> bool:
    """True when ``rows`` (a built bar's base rows) place in one bucket at most: none of it is whole yet."""
    base = BUILT_FROM[interval]
    opens: set[int] = set()
    for row in rows:
        try:
            base_open = bar_open_ms(base, row.get("t"))
        except (AttributeError, TypeError, ValueError):
            # Placed nowhere: once skipped, the buckets around it still need a
            # newer one to be whole.
            continue
        if base_open is not None:
            opens.add(bucket_open_ms(interval, base_open))
            if len(opens) > 1:
                return False
    return True


async def fetch_sip_bars(
    config: IngestionConfig, descriptor: StreamDescriptor, start_ms: int, end_ms: int,
) -> tuple[list[dict], bool]:
    """SIP bars of ``descriptor`` opening in [start_ms, end_ms], as history requests them.

    Returns the symbol's rows as Alpaca sent them, oldest first (extended
    hours included; ``_confirm`` checks each row), and whether Alpaca cut
    the page short (the newer rows of the range are then missing). For a
    built bar (1h–4h) a page that holds no whole bucket is followed by the
    next ones, up to ``SIP_FOLLOW_PAGES`` more.
    """
    protocol = AlpacaExchangeProtocol()
    spec = protocol.rest_request(TransportRequest(
        descriptor=descriptor, limit=MAX_PAGE_SIZE, start_ms=start_ms, end_ms=end_ms, history=True,
    ), config)
    if spec is None:
        return [], False
    interval = str(descriptor.interval or "")
    follow = SIP_FOLLOW_PAGES if interval in BUILT_FROM else 0
    rows: list = []
    token: Any = None
    for _ in range(1 + follow):
        # Oldest first: a page cut short then holds a whole prefix of the range.
        params = {**spec.params, "sort": "asc"}
        if token is not None:
            params["page_token"] = token
        payload = await fetch_catalog_json(
            exchange=PROVIDER_ID,
            market_type=MARKET_TYPE,
            base_urls=spec.base_urls,
            path=spec.path,
            params=params,
            headers=spec.headers,
            timeout_seconds=float(config.http_timeout),
            proxy=_rest_proxy(config),
            config=config,
        )
        # The shape history requires: a reply without ``bars`` (a proxy's status
        # page, say) is a failed read, not an empty range.
        if not isinstance(payload, dict) or "bars" not in payload:
            raise ValueError("Alpaca response must be an object with bars")
        if not isinstance(payload["bars"], (dict, type(None))):
            raise ValueError("Alpaca bars must be an object keyed by symbol")
        page = (payload["bars"] or {}).get(descriptor.symbol)
        if page is None:
            page = []
        elif not isinstance(page, list):
            # Even an empty object: read as no rows, a continuation would
            # complete the bucket before it.
            raise ValueError("Alpaca bars of one symbol must be an array")
        rows.extend(page)
        token = payload.get("next_page_token")
        if not isinstance(token, str) or not token or not follow or not _within_one_bucket(interval, rows):
            break
    return rows, token is not None


def _consume_result(task: asyncio.Future) -> None:
    """Retrieve an abandoned read's outcome so asyncio does not log it as lost."""
    if not task.cancelled():
        task.exception()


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
        # SIP corrections wait for room in at most half the queue: a long
        # catch-up must leave room for live bars, which cannot wait.
        self._correction_room = asyncio.Semaphore(max(1, QUEUE_SIZE // 2))
        self._running = False
        self._delivery_task: asyncio.Task[None] | None = None
        self._lifecycle_tasks: set[asyncio.Task[None]] = set()
        self._seed_task: asyncio.Task[None] | None = None
        self._seeded_generation = 0
        # Regular-session minute bars by open, while their bucket can still be
        # sent, and the connection each came in on.
        self._minutes: dict[int, dict[str, Any]] = {}
        self._minute_generation: dict[int, int] = {}
        self._ready = False
        # When a live bar was first held for a REST read (loop time): the seed
        # deadline runs from here, across reconnects, until the bars go out.
        self._held_since: float | None = None
        self._sent_bucket: int | None = None
        # The newest sent bucket's open, high, low and volume (see _send_bucket).
        self._sent_shape: tuple[float, float, float, float] | None = None
        # The oldest bucket SIP has not replaced yet, and the newest it has:
        # no IEX bar is sent for that one or older.
        self._sip_cursor: int | None = None
        self._confirmed_through: int | None = None
        # Reads that rejected each row, by (kind, row key): one row's count
        # never resets another's.
        self._rejected: dict[tuple[str, Any], int] = {}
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
        # History serves the chart up to the last readable bucket; SIP
        # replaces the live bars from the next one on.
        last = last_readable_open_ms(self._interval, self._now_ms())
        if last is not None:
            self._sip_cursor = calendar().next_expected_open(last, self._interval)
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
            "sip_cursor_ms": self._sip_cursor,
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
        self._minute_generation[open_ms] = event.generation
        # A bar of a connection whose REST read has not started is held.
        if self._ready and event.generation <= self._seeded_generation:
            self._send_bucket(bucket_open_ms(self._interval, open_ms), event.received_at_ms)
        elif self._held_since is None:
            self._held_since = asyncio.get_running_loop().time()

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
            self._minute_generation.pop(key, None)
        self._enqueue(RawMessage(
            payload={**bar, "feed": "iex"},
            source=DataSource.WEBSOCKET,
            stream_type=StreamType.KLINE,
            received_at_ms=received_at_ms,
            endpoint="alpaca+wss://v2/iex/bars",
        ))
        if self._sip_cursor is None:
            self._sip_cursor = bucket
            self._confirm_wakeup.set()

    def _send_all(self, received_at_ms: int) -> None:
        buckets = sorted({bucket_open_ms(self._interval, key) for key in self._minutes})
        for bucket in buckets:
            self._send_bucket(bucket, received_at_ms)

    # ── Lifecycle and the REST read ──────────────────────────

    def _observe_lifecycle(self, event: IexLifecycleEvent) -> None:
        if not self._running:
            return
        if event.state == "connected" and event.generation > self._seeded_generation:
            # Minutes may have been missed while disconnected: hold the
            # stream's bars until the REST read has filled them in. Done
            # here, before the socket can deliver this connection's bars.
            self._seeded_generation = event.generation
            self._ready = False
            if self._seed_task is not None and not self._seed_task.done():
                self._seed_task.cancel()
            self._seed_task = asyncio.create_task(
                self._seed(event.generation), name=f"alpaca_seed_{self._descriptor.key}",
            )
        task = asyncio.create_task(self._apply_health(event), name=f"alpaca_health_{self._descriptor.key}")
        self._lifecycle_tasks.add(task)
        task.add_done_callback(self._lifecycle_tasks.discard)

    async def _apply_health(self, event: IexLifecycleEvent) -> None:
        health = {
            "connecting": SessionHealth.CONNECTING,
            "connected": SessionHealth.CONNECTED,
            "reconnecting": SessionHealth.RECONNECTING,
            "unhealthy": SessionHealth.UNHEALTHY,
            "disconnected": SessionHealth.DISCONNECTED,
        }.get(event.state, SessionHealth.RECONNECTING)
        await self._set_health(health, event.reason)

    async def _seed(self, generation: int) -> None:
        now_ms = self._now_ms()
        window = seed_window(self._interval, now_ms, after_ms=self._sent_bucket)
        rows: list[dict] = []
        if window is not None:
            loop = asyncio.get_running_loop()
            started = loop.time()
            held = self._held_since
            # Bars held since before this read keep their deadline; any held
            # during it are within the read's own.
            deadline = min(started, held if held is not None else started) + SEED_DEADLINE_SECONDS
            pause = SEED_RETRY_SECONDS
            for attempt in range(SEED_ATTEMPTS):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                # The deadline stops the wait, not the request: a request cut off
                # mid-response would not record a 429's cooldown for the shared
                # REST budget. It finishes on its own and its rows are dropped.
                read = asyncio.ensure_future(self._fetch_minutes(self._cfg, self._symbol, *window))
                read.add_done_callback(_consume_result)
                try:
                    rows = await asyncio.wait_for(asyncio.shield(read), timeout=remaining)
                    self._metrics.inc("seed_reads")
                    break
                except asyncio.CancelledError:
                    raise
                except RateLimitDeferred as exc:
                    self._metrics.inc("seed_deferrals")
                    wait = max(0.05, float(exc.retry_after_seconds))
                    if attempt + 1 >= SEED_ATTEMPTS or loop.time() + wait >= deadline:
                        break  # no read can run in time: let the bars go out
                    await asyncio.sleep(wait)
                except Exception as exc:
                    # Live bars wait meanwhile. After the last attempt or the
                    # deadline they go out anyway; the hole stays until SIP fills it.
                    self._metrics.inc("seed_failures")
                    logger.warning("Alpaca IEX read for %s failed: %s", self._descriptor.key,
                                   str(exc)[:256] or type(exc).__name__)
                    if attempt + 1 >= SEED_ATTEMPTS or loop.time() + pause >= deadline:
                        break
                    await asyncio.sleep(pause)
                    pause *= 2
        if not self._running or generation != self._seeded_generation:
            return
        for row in rows:
            open_ms = self._regular_open(row)
            # A bar from this connection's stream is newer than the REST
            # read; one kept from an earlier connection may have missed its
            # late-trade update while disconnected.
            if open_ms is not None and self._minute_generation.get(open_ms, 0) < generation:
                self._minutes[open_ms] = row
                self._minute_generation[open_ms] = generation
        self._ready = True
        self._held_since = None
        self._send_all(self._now_ms())

    # ── SIP replaces the IEX bars ────────────────────────────

    async def _confirm_loop(self) -> None:
        retry = CONFIRM_RETRY_SECONDS
        while self._running:
            cursor = self._sip_cursor
            if cursor is None:
                self._confirm_wakeup.clear()
                await self._confirm_wakeup.wait()
                continue
            sessions = calendar()
            now_ms = self._now_ms()
            readable_at = sessions.available_at_ms(cursor, self._interval)
            if readable_at > now_ms:
                # At most a minute, so a clock that jumped (a computer waking
                # from sleep) is noticed.
                await self._wait_for_wakeup(min(60.0, max(0.05, (readable_at - now_ms) / 1000)))
                continue
            through = last_readable_open_ms(self._interval, now_ms)
            if through is None or through < cursor:
                await self._wait_for_wakeup(1.0)
                continue
            try:
                rows, cut_short = await self._fetch_sip(self._cfg, self._descriptor, cursor, through)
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
            self._metrics.inc("confirm_reads")
            if await self._confirm(cursor, through, rows, cut_short=cut_short) is None:
                # Nothing usable in the range yet: read it again later.
                self._metrics.inc("confirm_retries")
                await asyncio.sleep(retry)
                retry = min(retry * 2, CONFIRM_RETRY_MAX_SECONDS)
                continue
            retry = CONFIRM_RETRY_SECONDS

    def _rejected_again(self, key: Any, kind: str = "row") -> bool:
        """Count a rejected row; True once it has been rejected often enough to move past."""
        reads = self._rejected.pop((kind, key), 0) + 1
        self._rejected[(kind, key)] = reads
        while len(self._rejected) > CONFIRM_REJECTS_REMEMBERED:
            del self._rejected[next(iter(self._rejected))]
        if reads < CONFIRM_REJECT_LIMIT:
            return False
        logger.warning("Alpaca SIP row %s of %s skipped: rejected %d times", key, self._descriptor.key, reads)
        return True

    async def _wait_for_wakeup(self, seconds: float) -> None:
        self._confirm_wakeup.clear()
        try:
            await asyncio.wait_for(self._confirm_wakeup.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _confirm(self, cursor: int, through: int, rows: list[dict], *, cut_short: bool) -> int | None:
        """Send the SIP bars of [cursor, through]; return the newest bucket settled, or None.

        A bucket is settled once SIP's bar for it is sent, or once a whole
        read shows SIP has none (no trades on any venue). A row the
        normalizer would reject stops the read there; it and the buckets
        after it are read again.
        """
        sessions = calendar()
        normalizer = AlpacaNormalizer(self._cfg, self._descriptor)
        received_at_ms = self._now_ms()
        built = self._interval in BUILT_FROM
        decided: int | None = None
        if built:
            rows, decided = self._built_rows(rows, cursor=cursor, cut_short=cut_short)
        accepted: list[tuple[int, RawMessage]] = []
        settled: int | None = through
        for row in rows:
            try:
                if built:
                    open_ms = row.get("open_ms")
                    if type(open_ms) is not int:
                        raise ValueError("SIP row without a usable time")
                else:
                    open_ms = bar_open_ms(self._interval, row.get("t"))
            except (AttributeError, TypeError, ValueError):
                # A row without a usable open: settle what came before it.
                # (``_built_rows`` has counted a built interval's marker.)
                if not built:
                    self._metrics.inc("confirm_rejected_rows")
                    if self._rejected_again(("unplaced", accepted[-1][0] if accepted else cursor)):
                        continue
                settled = accepted[-1][0] if accepted else None
                break
            if open_ms is None or open_ms < cursor or open_ms > through:
                continue
            # A provider correction: it revisits a bucket the stream may have
            # moved past without moving the stream's continuity cursor.
            message = RawMessage(
                payload=row,
                source=DataSource.PLUGIN,
                stream_type=StreamType.KLINE,
                received_at_ms=received_at_ms,
                endpoint="alpaca+https://v2/stocks/bars",
            )
            if normalizer.parse(message) is None:
                self._metrics.inc("confirm_rejected_rows")
                if self._rejected_again(open_ms):
                    continue
                previous = sessions.previous_expected_open(open_ms, self._interval)
                settled = previous if previous is not None and previous >= cursor else None
                break
            accepted.append((open_ms, message))
        else:
            if cut_short:
                # Oldest first: the page holds the range up to its newest row.
                settled = accepted[-1][0] if accepted else None
                if decided is not None and cursor <= decided <= through and (settled is None or decided > settled):
                    # A built bucket left out (it may lack a skipped row) is settled too.
                    settled = decided
        if settled is None:
            return None
        for open_ms, message in accepted:
            if open_ms <= settled:
                # Waits for room: a catch-up after a long outage can hold
                # more bars than the queue, and none may be dropped.
                await self._correction_room.acquire()
                try:
                    await self._queue.put(message)
                except BaseException:
                    self._correction_room.release()
                    raise
        self._sip_cursor = sessions.next_expected_open(settled, self._interval)
        if self._confirmed_through is None or settled > self._confirmed_through:
            self._confirmed_through = settled
        return settled

    def _built_rows(self, rows: list[dict], *, cursor: int, cut_short: bool) -> tuple[list[dict], int | None]:
        """The session's built bars (1h–4h) from SIP's base rows, oldest first, as history builds them.

        Only whole buckets: a cut-short page leaves out its newest bucket,
        which may lack base bars. A row without a usable time ends the list
        with a marker (``_confirm`` settles what came before it), after the
        buckets before the one it may belong to. Once the same row has been
        rejected often enough it is skipped, as a native interval skips one:
        the buckets it may belong to (those of the rows on either side) are
        left out, never sent without it, and the others are built as usual.
        Also returns the newest bucket built or left out (None if none).
        """
        base = BUILT_FROM[self._interval]
        buckets: dict[int, list[tuple[int, dict]]] = {}
        withheld: set[int] = set()
        withhold_next = False
        previous_open: int | None = None  # the newest base row placed
        unplaced: dict | None = None
        for row in rows:
            try:
                base_open = bar_open_ms(base, row.get("t"))
            except (AttributeError, TypeError, ValueError):
                self._metrics.inc("confirm_rejected_rows")
                # Keyed by the row before it, so two bad rows of one bucket count apart.
                if self._rejected_again(("unplaced", cursor if previous_open is None else previous_open), "unplaced"):
                    if previous_open is not None:
                        withheld.add(bucket_open_ms(self._interval, previous_open))
                    withhold_next = True
                    continue
                unplaced = {"t": row.get("t") if isinstance(row, dict) else None}
                break
            if base_open is not None:
                bucket = bucket_open_ms(self._interval, base_open)
                if withhold_next:
                    withheld.add(bucket)
                    withhold_next = False
                buckets.setdefault(bucket, []).append((base_open, row))
                previous_open = base_open
        opens = sorted(buckets)
        if opens and (cut_short or unplaced is not None):
            opens.pop()
        built = [combine_rows(open_ms, [row for _, row in sorted(buckets[open_ms], key=lambda item: item[0])])
                 for open_ms in opens if open_ms not in withheld]
        return built + ([unplaced] if unplaced is not None else []), (opens[-1] if opens else None)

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
            except Exception as exc:
                # The only worker: one refused event must not stop the rest.
                self._metrics.inc("delivery_failures")
                logger.warning("Alpaca bar for %s not delivered: %s", self._descriptor.key, str(exc)[:256])
            finally:
                if message.source == DataSource.PLUGIN:
                    self._correction_room.release()
                self._queue.task_done()

    async def _set_health(self, health: SessionHealth, reason: str) -> None:
        if health == self._health:
            return
        self._health = health
        self._metrics.set("health", health.value)
        if self._on_health_change is not None:
            await self._on_health_change(health, reason[:256])


__all__ = ["AlpacaLiveSession", "fetch_iex_minutes", "fetch_sip_bars", "seed_window"]
