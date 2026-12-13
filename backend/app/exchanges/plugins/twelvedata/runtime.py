from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit, urlunsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import StreamDescriptor, StreamType
from app.exchanges.rate_limits import RateLimitDeferred

from .adapter import twelve_data_api_key


logger = logging.getLogger("ingestion.twelvedata.runtime")
wire_logger = logging.getLogger("ingestion.twelvedata.websocket")
# The provider requires apikey in the WebSocket URI.  Prevent verbose
# websockets handshake logging from serialising that URI into application logs.
wire_logger.setLevel(logging.INFO)

PROVIDER_ID = "twelvedata"
# Settings → Network Connection → Multi-route leases count symbols per
# (exchange, market). One socket carries every market's symbols, so its lease
# names them all under one market.
_LEASE_MARKET = "stock"
# How often a reconnect pause looks for changed network settings.
_SETTINGS_POLL_SECONDS = 1.0
# The pause after Twelve Data throttles the upgrade without saying for how
# long: its credits are counted per minute.
_THROTTLE_SECONDS = 60.0
# The longest Retry-After honoured: a larger value is more likely a broken
# header than a real wait, and the charts stay on REST meanwhile.
_RETRY_AFTER_MAX_SECONDS = 3600.0
# Why a symbol's charts use REST while its place on the socket waits.
_PARKED_REASON = "waiting for a place on the proxy route; prices come from REST meanwhile"
# When Twelve Data allows the next WebSocket upgrade (time.monotonic()), per
# runtime key: its Retry-After belongs to the API key and outlives the runtime
# (closing the last chart and opening another must not retry sooner).
_UPSTREAM_NOT_BEFORE: dict[tuple[str, ...], float] = {}


class _NoRoom(RuntimeError):
    """The proxy routes have no room for another symbol on the socket."""


def _retry_after(exc: InvalidStatus) -> float | None:
    """Seconds a 429 asks to wait (Retry-After in seconds or as an HTTP date); None when it does not say."""
    from email.utils import parsedate_to_datetime

    try:
        values = exc.response.headers.get_all("Retry-After")
        value = values[0].strip() if len(values) == 1 else ""
        try:
            seconds = float(value)
        except ValueError:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
    except Exception:
        # A missing, repeated or unreadable header: this runs in the
        # reconnect loop's error handler and must not end it.
        return None
    if seconds != seconds:
        return None
    return min(_RETRY_AFTER_MAX_SECONDS, max(1.0, seconds))


@dataclass(frozen=True, slots=True)
class TwelveDataWsEvent:
    payload: dict[str, Any]
    received_at_ms: int
    generation: int


@dataclass(frozen=True, slots=True)
class TwelveDataLifecycleEvent:
    state: str
    reason: str
    generation: int
    consecutive_failures: int = 0


RawCallback = Callable[[TwelveDataWsEvent], None]
LifecycleCallback = Callable[[TwelveDataLifecycleEvent], None]


def provider_ws_symbol(symbol: str, market_type: str) -> str:
    # Keep the same qualified listing as REST in the subscription, route
    # lease and reference count. Intervals of one listing still share it.
    return str(symbol or "").strip().upper()


def _safe_error(exc: BaseException, api_key: str) -> str:
    value = str(exc).replace(api_key, "***")
    value = re.sub(r"(?i)(apikey=)[^&\s]+", r"\1***", value)
    # A proxy URL in a dial error (websockets.InvalidProxy quotes it whole)
    # may carry its user name and password.
    value = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1***@", value)
    return f"{type(exc).__name__}: {value}"[:256]


def _runtime_key(config: IngestionConfig) -> tuple[str, ...]:
    # Not the proxy settings: the runtime reconnects when they change, so a
    # chart opened after a change shares the socket instead of opening another.
    secret_id = hashlib.sha256(twelve_data_api_key(config).encode("utf-8")).hexdigest()[:16]
    return (
        "twelvedata",
        str(config.twelve_data_ws_base_url).strip(),
        secret_id,
    )


def _network_settings(config: IngestionConfig) -> str:
    routes = json.dumps(getattr(config, "proxy_routes", None) or [], sort_keys=True, default=str)
    return hashlib.sha256(
        f"{config.proxy_mode}\0{config.http_proxy or ''}\0{routes}".encode("utf-8"),
    ).hexdigest()


def _symbol_limit(config: IngestionConfig) -> int:
    # This adapter intentionally describes the Basic/free entitlement.  A
    # larger paid-plan runtime should be a separately declared capability.
    return min(8, max(1, int(config.twelve_data_ws_max_symbols)))


class TwelveDataRuntime:
    """One pooled Twelve Data socket shared by up to the configured symbols."""

    def __init__(self, config: IngestionConfig) -> None:
        self._cfg = config
        self._api_key = twelve_data_api_key(config)
        # The key every dial of this runtime uses, for its Retry-After: the
        # settings may drop or replace the key while the runtime runs.
        self._upstream_key = _runtime_key(config)
        self._subscriptions: dict[
            str,
            tuple[str, RawCallback, LifecycleCallback],
        ] = {}
        self._symbol_references: dict[str, int] = {}
        # A late bare frame can belong to a listing just unsubscribed on
        # this socket. Keep requiring a venue until the next connection.
        self._ambiguous_tickers: set[str] = set()
        # Referenced symbols the proxy routes have no room for yet: not on the
        # socket, their charts on REST until a place frees.
        self._parked: set[str] = set()
        self._lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._connection: ClientConnection | None = None
        # Multi-route mode: the route lease of the current connection.
        self._route_lease: Any = None
        # The network settings the current connection was opened with, and
        # whether it is being closed to dial again with changed ones.
        self._connected_settings: str | None = None
        # The proxy mode and custom proxy the current connection was opened with.
        self._dialed: tuple[str, str] | None = None
        self._redial = False
        # The last state told to every symbol on the socket: a subscriber
        # joining later starts from it (a wait is not announced again).
        self._last_broadcast: TwelveDataLifecycleEvent | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._running = False
        self._generation = 0
        self._consecutive_failures = 0
        self._messages = 0
        self._price_events = 0
        self._malformed_messages = 0
        self._heartbeats_sent = 0
        self._heartbeat_failures = 0
        self._reconnects = 0
        self._last_message_time = 0.0
        self._last_price_time = 0.0
        self._max_receive_gap_ms = 0

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._run_task = asyncio.create_task(
            self._run(),
            name="twelvedata_ws_runtime",
        )

    async def close(self) -> None:
        self._running = False
        task = self._run_task
        self._run_task = None
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            # The run loop closes its socket before it releases the route, so
            # the route place is held until the socket is gone.
            await asyncio.gather(task, return_exceptions=True)
        await self._close_connection()  # a loop that never ran
        async with self._lock:
            self._subscriptions.clear()
            self._symbol_references.clear()
            self._ambiguous_tickers.clear()
            self._parked.clear()
            self._last_broadcast = None

    async def subscribe(
        self,
        *,
        symbol: str,
        market_type: str,
        raw_callback: RawCallback,
        lifecycle_callback: LifecycleCallback,
    ) -> str:
        provider_symbol = provider_ws_symbol(symbol, market_type)
        if not provider_symbol:
            raise ValueError("Twelve Data WebSocket symbol must be non-empty")
        token = uuid.uuid4().hex
        should_send = False
        async with self._lock:
            current = self._symbol_references.get(provider_symbol, 0)
            if current == 0:
                limit = _symbol_limit(self._cfg)
                if len(self._symbol_references) >= limit:
                    raise RuntimeError(
                        f"Twelve Data WebSocket symbol limit reached ({limit})"
                    )
                # In multi-route mode the route must have room for the new
                # symbol before it is sent. Without room it waits off the
                # socket (parked) and the others keep their places; callers
                # such as a watchlist going Full get a subscription either way.
                try:
                    self._reserve_route_capacity({*self._active_symbols(), provider_symbol})
                except _NoRoom:
                    self._parked.add(provider_symbol)
                else:
                    # A socket closing for new proxy settings takes no new
                    # frames: the replacement connection subscribes every symbol.
                    should_send = self._connection is not None and not self._redial
            parked = provider_symbol in self._parked
            self._subscriptions[token] = (
                provider_symbol,
                raw_callback,
                lifecycle_callback,
            )
            self._symbol_references[provider_symbol] = current + 1
        if parked:
            # The session falls back to REST until the symbol gets a place.
            lifecycle_callback(TwelveDataLifecycleEvent(
                state="unhealthy",
                reason=_PARKED_REASON,
                generation=self._generation,
                consecutive_failures=max(1, self._consecutive_failures),
            ))
            return token
        if should_send:
            try:
                await self._send_symbols("subscribe", (provider_symbol,))
            except asyncio.CancelledError:
                # The caller has not yet received the token, so only the
                # runtime can roll it back.
                await self.unsubscribe(token)
                raise
            except Exception:
                # The socket broke or is closing: the reconnect subscribes
                # every symbol, this one included.
                return token
            lifecycle_callback(TwelveDataLifecycleEvent(
                state="connected",
                reason="Twelve Data subscription active",
                generation=self._generation,
                consecutive_failures=self._consecutive_failures,
            ))
        elif self._last_broadcast is not None:
            # Joining a symbol already on the socket, or a socket that is not
            # connected yet (it may be waiting, with the others on REST).
            lifecycle_callback(self._last_broadcast)
        return token

    async def unsubscribe(self, token: str) -> None:
        provider_symbol: str | None = None
        should_send = False
        promote = False
        async with self._lock:
            subscription = self._subscriptions.pop(token, None)
            if subscription is None:
                return
            provider_symbol = subscription[0]
            remaining = self._symbol_references.get(provider_symbol, 0) - 1
            if remaining <= 0:
                self._symbol_references.pop(provider_symbol, None)
                ticker = provider_symbol.partition(":")[0]
                if not any(s.partition(":")[0] == ticker for s in self._symbol_references):
                    self._ambiguous_tickers.discard(ticker)
                elif provider_symbol not in self._parked:
                    self._ambiguous_tickers.add(ticker)
                if provider_symbol in self._parked:
                    # Never on the socket and holds no place.
                    self._parked.discard(provider_symbol)
                else:
                    should_send = self._connection is not None
                    self._shrink_route_lease()
                    promote = bool(self._parked)
            else:
                self._symbol_references[provider_symbol] = remaining
        if should_send and provider_symbol is not None:
            try:
                await self._send_symbols("unsubscribe", (provider_symbol,))
            except Exception:
                # The desired set is already updated. Reconnect will subscribe
                # only the remaining symbols even if graceful unsubscribe fails.
                pass
        if promote:
            # The freed place goes to a waiting symbol (a watchlist replacing
            # one symbol with another starts the new one first).
            await self._promote_parked()

    def _active_symbols(self) -> set[str]:
        """The symbols on the socket, or on the next one: referenced and not parked."""
        return set(self._symbol_references) - self._parked

    async def _promote_parked(self) -> None:
        """Give parked symbols a place on the socket once the proxy routes have room."""
        async with self._lock:
            promoted: list[str] = []
            for symbol in sorted(self._parked):
                try:
                    self._reserve_route_capacity({*self._active_symbols(), symbol})
                except _NoRoom:
                    break  # each symbol takes one place: none of the rest fits either
                self._parked.discard(symbol)
                promoted.append(symbol)
            if not promoted or self._connection is None or self._redial:
                # Between connections: the next one subscribes them.
                return
            # The frame goes out even if this caller is cancelled: the symbols
            # already count as on the socket.
            connection = self._connection
            symbols = set(promoted)
            sending = asyncio.ensure_future(self._send_symbols("subscribe", tuple(promoted)))

            def sent(task: asyncio.Future[None]) -> None:
                # Connected (the charts leave REST) only once the frame is out.
                # A failed send means a broken socket: the reconnect subscribes
                # them, and its lifecycle events reach them.
                if task.cancelled() or task.exception() is not None:
                    return
                if self._connection is connection and not self._redial:
                    self._notify_symbols(symbols, "connected", "Twelve Data subscription active")

            sending.add_done_callback(sent)
            try:
                await asyncio.shield(sending)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # handled by sent()

    def snapshot(self) -> dict[str, Any]:
        return {
            "provider": "twelvedata",
            "running": self._running,
            "connected": self._connection is not None,
            "physical_websockets": 1 if self._connection is not None else 0,
            "logical_subscribers": len(self._subscriptions),
            "subscribed_symbols": len(self._symbol_references),
            "parked_symbols": len(self._parked),
            "max_symbols": _symbol_limit(self._cfg),
            "generation": self._generation,
            "consecutive_failures": self._consecutive_failures,
            "messages": self._messages,
            "price_events": self._price_events,
            "malformed_messages": self._malformed_messages,
            "heartbeats_sent": self._heartbeats_sent,
            "heartbeat_failures": self._heartbeat_failures,
            "reconnects": self._reconnects,
            "last_message_time": self._last_message_time,
            "max_receive_gap_ms": self._max_receive_gap_ms,
        }

    async def _run(self) -> None:
        delay = max(0.1, float(self._cfg.ws_reconnect_delay_initial))
        # Waiting for a place on a full proxy route: the charts are already
        # on REST, and each retry (every quarter second) tells them nothing new.
        waiting_for_place = False
        while self._running:
            try:
                await self._wait_for_upstream()
            except asyncio.CancelledError:
                break
            if not waiting_for_place:
                state = "connecting" if self._generation == 0 else "reconnecting"
                self._notify_lifecycle(state, "Twelve Data WebSocket opening")
            wait: float | None = None
            self._redial = False
            # Before anything can fail: the pause after a failure compares with it.
            self._connected_settings = _network_settings(self._cfg)
            self._dialed = (self._proxy_mode(), str(self._cfg.http_proxy or ""))
            try:
                uri = self._connection_uri()
                # Without a usable route in multi-route mode this fails
                # rather than connecting directly.
                self._route_lease = self._acquire_route_lease(self._admit_for_dial())
                proxy = (
                    self._route_lease.route.url
                    if self._route_lease is not None
                    else self._proxy_setting(uri)
                )
                connection = await connect(
                    uri,
                    open_timeout=float(self._cfg.ws_open_timeout),
                    close_timeout=2,
                    ping_interval=float(self._cfg.ws_ping_interval),
                    ping_timeout=float(self._cfg.ws_ping_timeout),
                    proxy=proxy,
                    max_queue=64,
                    logger=wire_logger,
                )
                waiting_for_place = False
                self._connection = connection
                if self._connection_outdated():
                    # Settings changed while dialing, when there was no socket
                    # to close: dial again with them.
                    self._redial = True
                    continue
                self._route_pool_call("mark_ws_connected", self._route_lease)
                self._generation += 1
                self._ambiguous_tickers.clear()
                self._consecutive_failures = 0
                delay = max(0.1, float(self._cfg.ws_reconnect_delay_initial))
                # Symbols opened during the dial are on the lease too.
                symbols = tuple(sorted(self._active_symbols()))
                if symbols:
                    await self._send_symbols("subscribe", symbols)
                self._notify_lifecycle("connected", "Twelve Data WebSocket connected")
                await self._read_loop(connection)
                if self._running and not self._redial:
                    raise RuntimeError("Twelve Data WebSocket ended unexpectedly")
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._redial:
                    pass  # closed on purpose: the route did nothing wrong
                elif isinstance(exc, RateLimitDeferred):
                    # Every allowed route is at capacity or cooling down: a
                    # wait for a place, not a failed connection. The stream is
                    # unavailable until then: the charts use REST meanwhile.
                    wait = float(exc.retry_after_seconds)
                    if not waiting_for_place:
                        self._notify_lifecycle("unhealthy", _safe_error(exc, self._api_key))
                    waiting_for_place = True
                else:
                    waiting_for_place = False
                    # Twelve Data itself answered the upgrade (a 429, a
                    # rejected key): the route got through. A 5xx counts
                    # against the route, so failover can move on.
                    upstream = isinstance(exc, InvalidStatus) and exc.response.status_code < 500
                    if self._route_lease is not None and not upstream:
                        self._route_pool_call(
                            "record", self._route_lease.route, PROVIDER_ID, error=exc, kind="ws",
                        )
                    throttled = isinstance(exc, InvalidStatus) and exc.response.status_code == 429
                    if throttled:
                        asked = _retry_after(exc)
                        not_before = time.monotonic() + (_THROTTLE_SECONDS if asked is None else asked)
                        key = self._upstream_key
                        _UPSTREAM_NOT_BEFORE[key] = max(_UPSTREAM_NOT_BEFORE.get(key, 0.0), not_before)
                    # Throttled, the stream is unavailable for a while: the
                    # charts use REST meanwhile.
                    self._fail(exc, unhealthy=throttled)
            finally:
                lease, self._route_lease = self._route_lease, None
                # Stopping or dialing again on purpose is no disconnect.
                dropped = self._running and not self._redial
                try:
                    await self._close_connection()
                finally:
                    if lease is not None:
                        if dropped:
                            self._route_pool_call("mark_ws_disconnected", lease)
                        self._route_pool_call("release_ws", lease)
            if self._redial and self._running:
                self._notify_lifecycle("reconnecting", "Twelve Data proxy settings changed")
                continue
            if self._running and wait is not None:
                # Waiting for a route place: the pool says when to look again;
                # no connection failed, so the backoff does not grow.
                await self._pause(wait)
            elif self._running:
                # A 429's wait that outlasts this pause is waited out before
                # the next dial (_wait_for_upstream).
                pause = min(delay, float(self._cfg.ws_reconnect_delay_max))
                await self._pause(pause)
                delay = min(delay * 2, float(self._cfg.ws_reconnect_delay_max))
        self._notify_lifecycle("disconnected", "Twelve Data WebSocket stopped")

    async def _pause(self, seconds: float) -> None:
        """Wait before dialing again; cut short when the network settings change.

        A failed route's cooldown can last a minute: a proxy the user fixes
        meanwhile is tried at once.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while self._running and _network_settings(self._cfg) == self._connected_settings:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, _SETTINGS_POLL_SECONDS))

    async def _wait_for_upstream(self) -> None:
        """Wait out a 429 Twelve Data gave this API key (its Retry-After, else a minute).

        The wait is the key's, not the proxy's: new network settings do not
        cut it short. The charts use REST meanwhile.
        """
        key = self._upstream_key
        remaining = _UPSTREAM_NOT_BEFORE.get(key, 0.0) - time.monotonic()
        if remaining <= 0:
            _UPSTREAM_NOT_BEFORE.pop(key, None)
            return
        self._notify_lifecycle("unhealthy", f"Twelve Data asked to wait {remaining:.0f} s before reconnecting")
        await asyncio.sleep(remaining)

    def _fail(self, exc: BaseException, *, unhealthy: bool = False) -> None:
        self._consecutive_failures += 1
        self._reconnects += 1
        threshold = max(1, int(self._cfg.ws_consecutive_failure_threshold))
        health = "unhealthy" if unhealthy or self._consecutive_failures >= threshold else "reconnecting"
        reason = _safe_error(exc, self._api_key)
        self._notify_lifecycle(health, reason)
        logger.warning("Twelve Data WebSocket reconnecting: %s", reason)

    async def _read_loop(self, connection: ClientConnection) -> None:
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(connection),
            name=f"twelvedata_heartbeat_{self._generation}",
        )
        try:
            while self._running and self._connection is connection:
                raw = await asyncio.wait_for(
                    connection.recv(),
                    timeout=float(self._cfg.ws_stale_timeout),
                )
                self._messages += 1
                self._last_message_time = time.monotonic()
                lease = self._route_lease
                if lease is not None:
                    # The route's measured traffic feeds balanced route selection.
                    self._route_pool_call("record_ws_receive", lease, raw)
                try:
                    payload = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                except (json.JSONDecodeError, TypeError):
                    self._malformed_messages += 1
                    continue
                if not isinstance(payload, dict):
                    self._malformed_messages += 1
                    continue
                event = str(payload.get("event") or "").strip().lower()
                if lease is not None and event in ("price", "heartbeat"):
                    # Prices, or a heartbeat answered after a while, show a
                    # working stream: it ends the route's failure streak. A
                    # subscription acknowledgement alone does not.
                    self._route_pool_call("record", lease.route, PROVIDER_ID, kind="ws")
                if event == "price":
                    self._dispatch_price(payload)
                elif event == "subscribe-status":
                    self._handle_subscribe_status(payload)
        finally:
            if not heartbeat.done():
                heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _heartbeat_loop(self, connection: ClientConnection) -> None:
        interval = max(
            1.0,
            float(self._cfg.twelve_data_ws_heartbeat_interval),
        )
        while self._running and self._connection is connection:
            await asyncio.sleep(interval)
            if not self._running or self._connection is not connection:
                return
            if self._connection_outdated():
                # Settings → Network Connection changed the config in place
                # (its route disabled, another proxy): dial again with it.
                self._redial = True
                await connection.close()
                return
            try:
                await self._send_control({"action": "heartbeat"})
                self._heartbeats_sent += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                self._heartbeat_failures += 1
                # Break recv() so the owning connection loop can reconnect.
                try:
                    await connection.close()
                finally:
                    return
            if self._parked:
                # Another session may have freed a place on the route, or
                # Settings raised its capacity.
                await self._promote_parked()

    def _matching_symbols(self, payload: dict[str, Any]) -> set[str]:
        symbol = str(payload.get("symbol") or "").strip().upper()
        ticker, _, suffix = symbol.partition(":")
        exchange = str(payload.get("exchange") or "").strip().upper()
        if not ticker or (suffix and exchange and suffix != exchange):
            return set()
        venue = suffix or exchange
        candidates = {s for s in self._active_symbols() if s.partition(":")[0] == ticker}
        if not venue:
            return set() if ticker in self._ambiguous_tickers else candidates
        qualified = f"{ticker}:{venue}"
        if qualified in candidates:
            return {qualified}
        # Unqualified instruments include currency pairs and commodities.
        return {ticker} if candidates == {ticker} else set()

    def _dispatch_price(self, payload: dict[str, Any]) -> None:
        matches = self._matching_symbols(payload)
        if len(matches) != 1:
            self._malformed_messages += 1
            return
        now = time.monotonic()
        if self._last_price_time > 0:
            gap_ms = int((now - self._last_price_time) * 1000)
            self._max_receive_gap_ms = max(self._max_receive_gap_ms, gap_ms)
        self._last_price_time = now
        self._price_events += 1
        event = TwelveDataWsEvent(
            payload={
                **payload,
                "_twelve_data_ws_generation": self._generation,
            },
            received_at_ms=int(time.time() * 1000),
            generation=self._generation,
        )
        for expected_symbol, callback, _ in tuple(self._subscriptions.values()):
            if expected_symbol in matches:
                callback(event)

    def _handle_subscribe_status(self, payload: dict[str, Any]) -> None:
        status = str(payload.get("status") or "").strip().lower()
        rejected = payload.get("fails") or payload.get("failed") or ()
        rejected_symbols = {
            symbol
            for item in rejected
            if isinstance(item, dict)
            for symbol in self._matching_symbols(item)
        } if isinstance(rejected, list) else set()
        if not rejected_symbols and (status in {"ok", "success"} or rejected):
            # A rejection for a listing already removed is not a socket failure.
            return
        reason = str(
            payload.get("message")
            or payload.get("status")
            or "subscription rejected"
        )
        event = TwelveDataLifecycleEvent(
            state="unhealthy",
            reason=reason[:256],
            generation=self._generation,
            consecutive_failures=max(1, self._consecutive_failures),
        )
        for symbol, _, callback in tuple(self._subscriptions.values()):
            if not rejected_symbols or symbol in rejected_symbols:
                callback(event)

    def _notify_lifecycle(self, state: str, reason: str) -> None:
        """Tell the socket's symbols; parked ones stay on REST, unaffected by it."""
        self._last_broadcast = self._notify_symbols(self._active_symbols(), state, reason)

    def _notify_symbols(self, symbols: set[str], state: str, reason: str) -> TwelveDataLifecycleEvent:
        unhealthy = state == "unhealthy"
        event = TwelveDataLifecycleEvent(
            state=state,
            reason=reason[:256],
            generation=self._generation,
            consecutive_failures=max(1, self._consecutive_failures) if unhealthy else self._consecutive_failures,
        )
        for symbol, _, callback in tuple(self._subscriptions.values()):
            if symbol in symbols:
                callback(event)
        return event

    async def _send_symbols(self, action: str, symbols: tuple[str, ...]) -> None:
        if not symbols:
            return
        await self._send_control({
            "action": action,
            "params": {"symbols": ",".join(symbols)},
        })

    async def _send_control(self, payload: dict[str, Any]) -> None:
        connection = self._connection
        if connection is None:
            return
        async with self._send_lock:
            await connection.send(json.dumps(payload, separators=(",", ":")))

    async def _close_connection(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is None:
            return
        # No timeout of our own: websockets aborts the transport itself when
        # the peer does not finish the close within close_timeout. Cutting the
        # close short, by a timeout or by cancelling the caller (stopping the
        # runtime during a reconnect), would leave the socket open after its
        # route place is released, and nothing would close it any more.
        closing = asyncio.ensure_future(connection.close())
        cancelled = False
        while not closing.done():
            try:
                await asyncio.wait({closing})
            except asyncio.CancelledError:
                cancelled = True
        if not closing.cancelled():
            closing.exception()  # a failed close still ends the socket
        if cancelled:
            raise asyncio.CancelledError

    def _connection_uri(self) -> str:
        base = str(self._cfg.twelve_data_ws_base_url or "").strip()
        parsed = urlsplit(base)
        if parsed.scheme != "wss" or not parsed.netloc:
            raise ValueError("Twelve Data WebSocket base URL must be a wss URL")
        if parsed.query or parsed.fragment:
            raise ValueError("Twelve Data WebSocket base URL must not contain query or fragment")
        clean = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        return f"{clean}?{urlencode({'apikey': self._api_key})}"

    def _proxy_setting(self, uri: str) -> str | bool | None:
        from app.data_engine.ingestion.transport import resolve_websocket_proxy

        return resolve_websocket_proxy(self._cfg, uri)

    @staticmethod
    def _lease_descriptors(symbols: set[str]) -> list[StreamDescriptor]:
        return [
            StreamDescriptor(
                symbol, StreamType.TICKER, exchange=PROVIDER_ID, market_type=_LEASE_MARKET,
            )
            for symbol in (sorted(symbols) if symbols else ["*"])
        ]

    def _proxy_mode(self) -> str:
        return str(self._cfg.proxy_mode or "system").strip().lower()

    def _connection_outdated(self) -> bool:
        """Whether the settings no longer allow the current connection's proxy.

        In multi-route mode only its own route counts: a change to another
        route (a subscription refresh of another node, say) keeps the socket.
        """
        if self._dialed is None:
            return False
        mode, proxy = self._dialed
        if self._proxy_mode() != mode:
            return True
        if mode != "pool":
            return str(self._cfg.http_proxy or "") != proxy
        lease = self._route_lease
        if lease is None:
            return False
        from app.core.proxy_pool import get_proxy_pool

        try:
            routes = get_proxy_pool().routes(self._cfg, PROVIDER_ID)
        except ValueError:
            return True
        return not any(route.id == lease.route.id and route.url == lease.route.url for route in routes)

    def _admit_for_dial(self) -> set[str]:
        """The symbols the next connection carries; parks those the routes cannot take.

        Multi-route mode only. The socket's symbols come first, then parked
        ones; each joins while the set fits the smallest allowed route
        (Settings may have lowered it under open charts) and some route has
        room for the set beside the other sessions (a backup route may be
        partly taken). A symbol that does not fit waits on REST instead of
        keeping the others offline. The first symbol always joins: the
        connection waits for a place.
        """
        symbols = set(self._symbol_references)
        if self._proxy_mode() != "pool":
            self._parked.clear()
            return symbols
        from app.core.proxy_pool import get_proxy_pool

        pool = get_proxy_pool()
        # No allowed route raises: the dial fails rather than going direct.
        smallest = min(route.max_ws_subscriptions for route in pool.routes(self._cfg, PROVIDER_ID))
        admitted: set[str] = set()
        for symbol in [*sorted(symbols - self._parked), *sorted(symbols & self._parked)]:
            candidate = {*admitted, symbol}
            if not admitted or (
                len(candidate) <= smallest
                and pool.ws_route_has_room(self._cfg, self._lease_descriptors(candidate))
            ):
                admitted = candidate
        newly_parked = symbols - admitted - self._parked
        self._parked = symbols - admitted
        if newly_parked:
            self._notify_symbols(newly_parked, "unhealthy", _PARKED_REASON)
        return admitted

    def _acquire_route_lease(self, symbols: set[str]) -> Any:
        if self._proxy_mode() != "pool":
            return None
        from app.core.proxy_pool import get_proxy_pool

        return get_proxy_pool().acquire_ws(self._cfg, self._lease_descriptors(symbols))

    def _reserve_route_capacity(self, symbols: set[str]) -> None:
        """Resize the current route lease to ``symbols``; raises when the routes have no room."""
        if str(self._cfg.proxy_mode or "").strip().lower() != "pool":
            return
        from app.core.proxy_pool import get_proxy_pool

        pool = get_proxy_pool()
        try:
            routes = pool.routes(self._cfg, PROVIDER_ID)
        except ValueError:
            return  # no route at all: the connection fails closed until one is added
        no_room = _NoRoom("the proxy routes for Twelve Data have no room for another live symbol")
        # One socket carries every symbol and moves whole to a backup route:
        # the set must fit the smallest allowed route (docs/proxy-pool.md).
        if len(symbols) > min(route.max_ws_subscriptions for route in routes):
            raise no_room
        descriptors = self._lease_descriptors(symbols)
        lease = self._route_lease
        if lease is not None:
            # Settings may have changed the route's capacity since the lease
            # was taken; the socket stays (same route and address).
            current = next(
                (route for route in routes if route.id == lease.route.id and route.url == lease.route.url),
                None,
            )
            if current is None:
                # Its route is no longer allowed: the next connect takes another.
                lease = None
            else:
                lease.route = current
        if lease is None:
            # Disconnected (or between retries): the next connect asks one
            # route for every symbol, beside the other sessions on it. A
            # symbol that fits only without them would keep the symbols
            # already open offline. A first symbol keeps no one offline: the
            # connection waits for a place.
            if self._active_symbols() and not pool.ws_route_has_room(self._cfg, descriptors):
                raise no_room
            return
        try:
            pool.update_ws(lease, descriptors)
        except RateLimitDeferred as exc:
            raise no_room from exc

    def _shrink_route_lease(self) -> None:
        """Drop unsubscribed symbols from the current route lease.

        Removing keys always fits. The last symbol's key stays while the
        socket is open: the socket itself still takes a place on the route.
        """
        lease = self._route_lease
        active = self._active_symbols()
        if lease is None or not active:
            return
        from app.core.proxy_pool import get_proxy_pool

        # Only keys the lease holds: symbols opened while its route was no
        # longer allowed are reserved by the next connect, not here.
        held = {key[2] for key in lease.keys}
        keep = [
            descriptor for descriptor in self._lease_descriptors(active)
            if descriptor.key in held
        ]
        if keep:
            get_proxy_pool().update_ws(lease, keep)

    @staticmethod
    def _route_pool_call(method: str, *args: Any, **kwargs: Any) -> None:
        from app.core.proxy_pool import get_proxy_pool

        getattr(get_proxy_pool(), method)(*args, **kwargs)

    async def reconfigure(self, config: IngestionConfig) -> None:
        """Use ``config``'s network settings, reconnecting if they no longer allow its proxy.

        Compared with the settings the connection was opened with: Settings
        updates the config object in place.
        """
        self._cfg = config
        connection = self._connection
        if connection is not None and self._connection_outdated():
            # Close it in place: the run loop keeps the connection, and its
            # route, until the close is done, then dials with the new settings.
            # One socket at a time.
            self._redial = True
            await connection.close()


@dataclass(slots=True)
class _PoolEntry:
    runtime: TwelveDataRuntime
    references: int = 0


class TwelveDataRuntimePool:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, ...], _PoolEntry] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, config: IngestionConfig) -> TwelveDataRuntime:
        key = _runtime_key(config)
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _PoolEntry(TwelveDataRuntime(config))
                self._entries[key] = entry
            entry.references += 1
            runtime = entry.runtime
        try:
            await runtime.reconfigure(config)
            await runtime.start()
        except BaseException:
            # The caller never gets the runtime and cannot release it.
            await asyncio.shield(self.release(runtime))
            raise
        return runtime

    async def release(self, runtime: TwelveDataRuntime) -> None:
        close_runtime = False
        async with self._lock:
            for key, entry in tuple(self._entries.items()):
                if entry.runtime is not runtime:
                    continue
                entry.references -= 1
                if entry.references <= 0:
                    self._entries.pop(key, None)
                    close_runtime = True
                break
        if close_runtime:
            await runtime.close()

    async def close_all(self) -> None:
        async with self._lock:
            runtimes = [entry.runtime for entry in self._entries.values()]
            self._entries.clear()
        await asyncio.gather(*(runtime.close() for runtime in runtimes))

    def snapshot(self) -> dict[str, Any]:
        return {
            "runtime_count": len(self._entries),
            "runtimes": {
                f"runtime-{index}": entry.runtime.snapshot()
                for index, entry in enumerate(self._entries.values(), start=1)
            },
        }


_SHARED_POOL = TwelveDataRuntimePool()


def get_shared_twelve_data_runtime_pool() -> TwelveDataRuntimePool:
    return _SHARED_POOL


__all__ = [
    "TwelveDataLifecycleEvent",
    "TwelveDataRuntime",
    "TwelveDataRuntimePool",
    "TwelveDataWsEvent",
    "get_shared_twelve_data_runtime_pool",
    "provider_ws_symbol",
]
