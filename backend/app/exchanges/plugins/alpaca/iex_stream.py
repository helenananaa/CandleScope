"""One shared Alpaca WebSocket for live IEX minute bars (ADR-DATA-002 §7.6, D7b).

The free plan allows one stream connection per account and 30 symbols on it,
so every chart shares one socket. A chart subscribes a symbol's minute bars
(``bars``) and their late-trade updates (``updatedBars``); the socket keeps
one subscription per symbol however many charts use it. The key pair is read
at every connect, so a key saved in Settings is used on the next reconnect.

Protocol: the server sends ``[{"T":"success","msg":"connected"}]``, the
client authenticates with an ``auth`` message within ten seconds, then
subscribes. Every server message is a JSON array of objects tagged by ``T``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from websockets.asyncio.client import ClientConnection, connect

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import StreamDescriptor, StreamType
from app.exchanges.rate_limits import RateLimitDeferred

from .adapter import configured_alpaca_credentials


logger = logging.getLogger("ingestion.alpaca.iex")
wire_logger = logging.getLogger("ingestion.alpaca.websocket")
# The auth frame carries the key pair; keep frame-level debug logging off.
wire_logger.setLevel(logging.INFO)

# The Basic plan's limits (ADR-DATA-002 §7.6).
SYMBOL_LIMIT = 30
AUTH_TIMEOUT_SECONDS = 10.0
CHANNELS = ("bars", "updatedBars")


@dataclass(frozen=True, slots=True)
class IexBarEvent:
    """One minute bar (``T`` ``b``) or its late-trade update (``u``)."""

    payload: dict[str, Any]
    received_at_ms: int
    generation: int


@dataclass(frozen=True, slots=True)
class IexLifecycleEvent:
    state: str
    reason: str
    generation: int
    consecutive_failures: int = 0


BarCallback = Callable[[IexBarEvent], None]
LifecycleCallback = Callable[[IexLifecycleEvent], None]


class AlpacaStreamError(RuntimeError):
    """An ``error`` message from the stream, or a broken handshake."""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def _messages(raw: Any) -> list[dict[str, Any]]:
    payload = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        raise ValueError("Alpaca stream message must be an array")
    return [item for item in payload if isinstance(item, dict)]


def _error(item: dict[str, Any]) -> AlpacaStreamError:
    code = item.get("code")
    return AlpacaStreamError(
        f"Alpaca stream error {code}: {item.get('msg') or 'unknown'}",
        code=code if isinstance(code, int) else None,
    )


def _runtime_key(config: IngestionConfig) -> tuple[str, ...]:
    # Neither the key pair nor the proxy settings: the free plan allows one
    # connection. The runtime reads the current pair at every connect and
    # reconnects when a chart opens under other proxy settings.
    return ("alpaca", str(config.alpaca_data_ws_url).strip())


def _network_settings(config: IngestionConfig) -> str:
    routes = json.dumps(getattr(config, "proxy_routes", None) or [], sort_keys=True, default=str)
    return hashlib.sha256(
        f"{config.proxy_mode}\0{config.http_proxy or ''}\0{routes}".encode("utf-8"),
    ).hexdigest()


class AlpacaIexRuntime:
    """One Alpaca stream socket shared by up to ``SYMBOL_LIMIT`` symbols."""

    def __init__(self, config: IngestionConfig) -> None:
        self._cfg = config
        # The pair of the current connection attempt.
        self._key_id = self._secret_key = ""
        self._subscriptions: dict[str, tuple[str, BarCallback, LifecycleCallback]] = {}
        self._symbol_references: dict[str, int] = {}
        self._confirmed: frozenset[str] = frozenset()
        self._lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        # ``_socket``: any open socket, closed on stop. ``_connection``: the
        # authenticated one; subscriptions are sent only on it.
        self._socket: ClientConnection | None = None
        self._connection: ClientConnection | None = None
        # Settings → Network Connection → Multi-route: the route lease of the
        # current connection.
        self._route_lease: Any = None
        # The network settings the current connection was opened with.
        self._connected_settings: str | None = None
        # A (re)subscription Alpaca has not acknowledged yet; the connection
        # counts as established only once it has.
        self._awaiting_ack = False
        self._delay = 0.0
        self._run_task: asyncio.Task[None] | None = None
        self._running = False
        self._generation = 0
        self._consecutive_failures = 0
        self._messages = 0
        self._bar_events = 0
        self._malformed_messages = 0
        self._reconnects = 0
        self._last_error = ""

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._run_task = asyncio.create_task(self._run(), name="alpaca_iex_runtime")

    async def close(self) -> None:
        self._running = False
        task = self._run_task
        self._run_task = None
        if task is not None and not task.done():
            task.cancel()
        await self._close_connection()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        async with self._lock:
            self._subscriptions.clear()
            self._symbol_references.clear()

    async def subscribe(
        self,
        *,
        symbol: str,
        bar_callback: BarCallback,
        lifecycle_callback: LifecycleCallback,
    ) -> str:
        provider_symbol = str(symbol or "").strip().upper()
        if not provider_symbol:
            raise ValueError("Alpaca stream symbol must be non-empty")
        token = uuid.uuid4().hex
        should_send = False
        async with self._lock:
            current = self._symbol_references.get(provider_symbol, 0)
            if current == 0:
                if len(self._symbol_references) >= SYMBOL_LIMIT:
                    raise RuntimeError(
                        f"Alpaca live bars are limited to {SYMBOL_LIMIT} symbols on the free plan"
                    )
                # In multi-route mode the route must have room for the new
                # symbol before it is sent; otherwise refuse it and keep the
                # others.
                self._reserve_route_capacity({*self._symbol_references, provider_symbol})
                should_send = self._connection is not None
            self._subscriptions[token] = (provider_symbol, bar_callback, lifecycle_callback)
            self._symbol_references[provider_symbol] = current + 1
            # Before the acknowledgement the run loop tells every chart.
            connected = self._connection is not None and not self._awaiting_ack
        if should_send:
            try:
                await self._send_symbols("subscribe", (provider_symbol,))
            except asyncio.CancelledError:
                await self.unsubscribe(token)
                raise
            except Exception:
                # The socket broke: the reconnect subscribes every symbol.
                connected = False
        if connected:
            lifecycle_callback(IexLifecycleEvent(
                state="connected",
                reason="Alpaca IEX subscription active",
                generation=self._generation,
                consecutive_failures=self._consecutive_failures,
            ))
        return token

    async def unsubscribe(self, token: str) -> None:
        provider_symbol: str | None = None
        should_send = False
        async with self._lock:
            subscription = self._subscriptions.pop(token, None)
            if subscription is None:
                return
            provider_symbol = subscription[0]
            remaining = self._symbol_references.get(provider_symbol, 0) - 1
            if remaining <= 0:
                self._symbol_references.pop(provider_symbol, None)
                should_send = self._connection is not None
                if self._route_lease is not None:
                    self._reserve_route_capacity(set(self._symbol_references))  # a smaller set fits
            else:
                self._symbol_references[provider_symbol] = remaining
        if should_send and provider_symbol is not None:
            try:
                await self._send_symbols("unsubscribe", (provider_symbol,))
            except Exception:
                # A reconnect subscribes only the remaining symbols.
                pass

    def snapshot(self) -> dict[str, Any]:
        return {
            "provider": "alpaca",
            "feed": "iex",
            "running": self._running,
            "connected": self._connection is not None,
            "logical_subscribers": len(self._subscriptions),
            "subscribed_symbols": len(self._symbol_references),
            "max_symbols": SYMBOL_LIMIT,
            "generation": self._generation,
            "consecutive_failures": self._consecutive_failures,
            "messages": self._messages,
            "bar_events": self._bar_events,
            "malformed_messages": self._malformed_messages,
            "reconnects": self._reconnects,
            "last_error": self._last_error,
        }

    async def _run(self) -> None:
        self._delay = max(0.1, float(self._cfg.ws_reconnect_delay_initial))
        while self._running:
            state = "connecting" if self._generation == 0 else "reconnecting"
            self._notify_lifecycle(state, "Alpaca IEX stream opening")
            wait: float | None = None
            try:
                self._key_id, self._secret_key = configured_alpaca_credentials(self._cfg)
                self._connected_settings = _network_settings(self._cfg)
                uri = self._uri()
                # Without a usable route in multi-route mode this fails
                # rather than connecting directly.
                self._route_lease = self._acquire_route_lease()
                proxy = self._route_lease.route.url if self._route_lease is not None else self._proxy_setting()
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
                self._socket = connection
                if _network_settings(self._cfg) != self._connected_settings:
                    # Settings changed while dialing, when there was no socket
                    # to close: dial again with them (no failure counted).
                    continue
                await self._authenticate(connection)
                self._route_pool_call("mark_ws_connected", self._route_lease)
                async with self._lock:
                    # A chart subscribing from here on sends its own frame;
                    # one subscribing before is in ``symbols``.
                    self._generation += 1
                    self._confirmed = frozenset()
                    self._connection = connection
                    symbols = tuple(sorted(self._symbol_references))
                    self._awaiting_ack = bool(symbols)
                if symbols:
                    await self._send_symbols("subscribe", symbols)
                else:
                    self._established()
                await self._read_loop(connection)
                if self._running:
                    raise RuntimeError("Alpaca IEX stream ended unexpectedly")
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._awaiting_ack = False
                if isinstance(exc, RateLimitDeferred):
                    # Every allowed route is at capacity or cooling down.
                    wait = float(exc.retry_after_seconds)
                elif self._route_lease is not None:
                    self._route_pool_call("record", self._route_lease.route, "alpaca", error=exc, kind="ws")
                self._consecutive_failures += 1
                self._reconnects += 1
                threshold = max(1, int(self._cfg.ws_consecutive_failure_threshold))
                health = "unhealthy" if self._consecutive_failures >= threshold else "reconnecting"
                reason = self._safe_error(exc)
                self._last_error = reason
                self._notify_lifecycle(health, reason)
                logger.warning("Alpaca IEX stream reconnecting: %s", reason)
            finally:
                lease, self._route_lease = self._route_lease, None
                try:
                    await self._close_connection()
                finally:
                    if lease is not None:
                        self._route_pool_call("mark_ws_disconnected", lease)
                        self._route_pool_call("release_ws", lease)
            if self._running:
                pause = min(self._delay, float(self._cfg.ws_reconnect_delay_max))
                await asyncio.sleep(max(pause, wait or 0.0))
                self._delay = min(self._delay * 2, float(self._cfg.ws_reconnect_delay_max))
        self._notify_lifecycle("disconnected", "Alpaca IEX stream stopped")

    def _established(self) -> None:
        """Authenticated and subscribed: reset the failure budget and tell the charts."""
        self._awaiting_ack = False
        self._consecutive_failures = 0
        self._delay = max(0.1, float(self._cfg.ws_reconnect_delay_initial))
        self._notify_lifecycle("connected", "Alpaca IEX stream connected")

    async def _authenticate(self, connection: ClientConnection) -> None:
        if not self._key_id or not self._secret_key:
            raise AlpacaStreamError("Alpaca API key is not configured")
        await self._expect(connection, "connected")
        await connection.send(json.dumps(
            {"action": "auth", "key": self._key_id, "secret": self._secret_key},
            separators=(",", ":"),
        ))
        await self._expect(connection, "authenticated")

    @staticmethod
    async def _expect(connection: ClientConnection, message: str) -> None:
        raw = await asyncio.wait_for(connection.recv(), timeout=AUTH_TIMEOUT_SECONDS)
        for item in _messages(raw):
            kind = item.get("T")
            if kind == "error":
                raise _error(item)
            if kind == "success" and item.get("msg") == message:
                return
        raise AlpacaStreamError(f"Alpaca stream did not answer {message!r}")

    async def _read_loop(self, connection: ClientConnection) -> None:
        # No receive timeout: a symbol without trades sends nothing for
        # minutes, and outside trading hours for hours. Pings detect a dead
        # socket.
        while self._running and self._connection is connection:
            if self._awaiting_ack:
                try:
                    raw = await asyncio.wait_for(connection.recv(), timeout=AUTH_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    raise AlpacaStreamError("Alpaca stream did not confirm the subscription") from None
            else:
                raw = await connection.recv()
            self._messages += 1
            try:
                items = _messages(raw)
            except (ValueError, TypeError):
                self._malformed_messages += 1
                continue
            received_at_ms = int(time.time() * 1000)
            for item in items:
                kind = item.get("T")
                if kind in ("b", "u"):
                    self._dispatch_bar(item, received_at_ms)
                elif kind == "subscription":
                    bars = item.get("bars")
                    self._confirmed = frozenset(
                        str(symbol).upper() for symbol in bars
                    ) if isinstance(bars, list) else frozenset()
                    if self._awaiting_ack:
                        self._established()
                elif kind == "error":
                    self._handle_error(item)

    def _handle_error(self, item: dict[str, Any]) -> None:
        error = _error(item)
        if error.code == 405:
            # Over the plan's symbol limit (another app on the same key):
            # the subscriptions are unchanged, so the unconfirmed symbols
            # stay without live bars.
            event = IexLifecycleEvent(
                state="unhealthy",
                reason=str(error),
                generation=self._generation,
                consecutive_failures=max(1, self._consecutive_failures),
            )
            for symbol, _, callback in tuple(self._subscriptions.values()):
                if symbol not in self._confirmed:
                    callback(event)
            return
        if error.code == 407:
            logger.warning("Alpaca IEX stream reports a slow client")
            return
        raise error

    def _dispatch_bar(self, item: dict[str, Any], received_at_ms: int) -> None:
        symbol = str(item.get("S") or "").strip().upper()
        if not symbol:
            self._malformed_messages += 1
            return
        self._bar_events += 1
        event = IexBarEvent(payload=item, received_at_ms=received_at_ms, generation=self._generation)
        for expected, callback, _ in tuple(self._subscriptions.values()):
            if expected == symbol:
                callback(event)

    def _notify_lifecycle(self, state: str, reason: str) -> None:
        event = IexLifecycleEvent(
            state=state,
            reason=reason[:256],
            generation=self._generation,
            consecutive_failures=self._consecutive_failures,
        )
        for _, _, callback in tuple(self._subscriptions.values()):
            callback(event)

    async def _send_symbols(self, action: str, symbols: tuple[str, ...]) -> None:
        if symbols:
            await self._send({"action": action, **{channel: list(symbols) for channel in CHANNELS}})

    async def _send(self, payload: dict[str, Any]) -> None:
        connection = self._connection
        if connection is None:
            return
        async with self._send_lock:
            await connection.send(json.dumps(payload, separators=(",", ":")))

    async def _close_connection(self) -> None:
        connection = self._socket
        self._socket = self._connection = None
        if connection is None:
            return
        try:
            await asyncio.wait_for(connection.close(), timeout=2)
        except Exception:
            pass

    def _uri(self) -> str:
        uri = str(self._cfg.alpaca_data_ws_url or "").strip()
        if not uri.startswith("wss://"):
            raise ValueError("Alpaca stream URL must be a wss URL")
        return uri

    def _safe_error(self, exc: BaseException) -> str:
        value = str(exc)
        for secret in (self._key_id, self._secret_key):
            if secret:
                value = value.replace(secret, "***")
        return f"{type(exc).__name__}: {value}"[:256]

    @staticmethod
    def _lease_descriptors(symbols: set[str] | None) -> list[StreamDescriptor]:
        return [
            StreamDescriptor(symbol, StreamType.KLINE, interval="1m", exchange="alpaca", market_type="stock")
            for symbol in (sorted(symbols) if symbols else ["*"])
        ]

    def _acquire_route_lease(self) -> Any:
        if str(self._cfg.proxy_mode or "").strip().lower() != "pool":
            return None
        from app.core.proxy_pool import get_proxy_pool

        return get_proxy_pool().acquire_ws(self._cfg, self._lease_descriptors(set(self._symbol_references)))

    def _reserve_route_capacity(self, symbols: set[str]) -> None:
        """Resize the current route lease to ``symbols``; raises when the route has no room."""
        if str(self._cfg.proxy_mode or "").strip().lower() != "pool":
            return
        from app.core.proxy_pool import get_proxy_pool

        lease = self._route_lease
        if lease is None:
            # Disconnected (or between retries): the next connect asks one
            # route for every symbol, so a set no route can hold would keep
            # the symbols already streaming offline too.
            try:
                routes = get_proxy_pool().routes(self._cfg, "alpaca")
            except ValueError:
                return  # no route at all: the connection fails closed until one is added
            if not any(route.max_ws_subscriptions >= len(symbols) for route in routes):
                raise RuntimeError("the proxy route for Alpaca has no room for another live symbol")
            return
        try:
            get_proxy_pool().update_ws(lease, self._lease_descriptors(symbols))
        except RateLimitDeferred as exc:
            raise RuntimeError("the proxy route for Alpaca has no room for another live symbol") from exc

    @staticmethod
    def _route_pool_call(method: str, *args: Any, **kwargs: Any) -> None:
        from app.core.proxy_pool import get_proxy_pool

        getattr(get_proxy_pool(), method)(*args, **kwargs)

    def _proxy_setting(self) -> str | bool | None:
        # The proxy the rest of the app uses (its own .env included, which
        # the process environment does not carry), else the library's own
        # system-proxy detection.
        from app.data_engine.ingestion.transport import resolve_configured_proxy

        mode = str(self._cfg.proxy_mode or "system").strip().lower()
        proxy = resolve_configured_proxy(self._cfg)
        if proxy:
            return proxy
        return None if mode in ("none", "custom") else True

    async def reconfigure(self, config: IngestionConfig) -> None:
        """Use ``config``'s network settings, reconnecting if they changed.

        Compared with the settings the connection was opened with: Settings
        updates the config object in place.
        """
        self._cfg = config
        opened_with = self._connected_settings
        if opened_with is None or _network_settings(config) == opened_with:
            return
        # The run loop reconnects with the new settings.
        await self._close_connection()


@dataclass(slots=True)
class _PoolEntry:
    runtime: AlpacaIexRuntime
    references: int = 0


class AlpacaIexRuntimePool:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, ...], _PoolEntry] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, config: IngestionConfig) -> AlpacaIexRuntime:
        key = _runtime_key(config)
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _PoolEntry(AlpacaIexRuntime(config))
                self._entries[key] = entry
            entry.references += 1
            runtime = entry.runtime
        try:
            await runtime.reconfigure(config)
            await runtime.start()
        except BaseException:
            # The caller never gets the runtime and cannot release it: an
            # unreleased reference would keep the account's one socket open.
            await asyncio.shield(self.release(runtime))
            raise
        return runtime

    async def release(self, runtime: AlpacaIexRuntime) -> None:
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

    def snapshot(self) -> dict[str, Any]:
        return {
            "runtime_count": len(self._entries),
            "runtimes": {
                f"runtime-{index}": entry.runtime.snapshot()
                for index, entry in enumerate(self._entries.values(), start=1)
            },
        }


_SHARED_POOL = AlpacaIexRuntimePool()


def get_shared_alpaca_iex_pool() -> AlpacaIexRuntimePool:
    return _SHARED_POOL


__all__ = [
    "AlpacaIexRuntime",
    "AlpacaIexRuntimePool",
    "AlpacaStreamError",
    "IexBarEvent",
    "IexLifecycleEvent",
    "SYMBOL_LIMIT",
    "get_shared_alpaca_iex_pool",
]
