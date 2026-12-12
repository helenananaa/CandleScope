"""Twelve Data live session: proxy routes, resolved proxies and delivery (ADR-DATA-002, D7b1 parity)."""
from __future__ import annotations

import asyncio
import json
import urllib.request

import pytest

# ProxyPool.record imports the CCXT admission module (and CCXT) on the first
# failure it records; load it here so that import does not eat a test's deadline.
import app.exchanges.ccxt_ext.admission  # noqa: F401
from app.core.proxy_pool import get_proxy_pool
from app.data_engine.ingestion import transport as transport_module
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import DataSource, RawMessage, StreamDescriptor, StreamType
from app.exchanges.catalog_http import CatalogHttpError
from app.exchanges.plugins.twelvedata import runtime as runtime_module
from app.exchanges.plugins.twelvedata import session as session_module
from app.exchanges.plugins.twelvedata import snapshot as snapshot_module
from app.exchanges.plugins.twelvedata.normalizer import NEW_SESSION_FIELD, TwelveDataNormalizer
from app.exchanges.plugins.twelvedata.runtime import (
    TwelveDataLifecycleEvent,
    TwelveDataRuntime,
    TwelveDataRuntimePool,
    TwelveDataWsEvent,
)
from app.exchanges.plugins.twelvedata.session import TwelveDataProviderSession
from app.exchanges.plugins.twelvedata.snapshot import fetch_twelve_data_quote

API_KEY = "td-test-key-0000"
ROUTE_URL = "http://127.0.0.1:7890"
OTHER_URL = "http://127.0.0.1:7891"
ENV_PROXY = "http://127.0.0.1:8888"


@pytest.fixture(autouse=True)
def _no_retry_after_left_over():
    """A Retry-After outlives its runtime (per API key): keep it inside its test."""
    runtime_module._UPSTREAM_NOT_BEFORE.clear()
    yield
    runtime_module._UPSTREAM_NOT_BEFORE.clear()


def _config(**overrides) -> IngestionConfig:
    values = dict(
        twelve_data_api_key=API_KEY,
        ws_reconnect_delay_initial=0.01,
        ws_reconnect_delay_max=0.02,
        ws_consecutive_failure_threshold=2,
        proxy_mode="system",
        http_proxy=None,
    )
    values.update(overrides)
    return IngestionConfig(**values)


def _route(route_id: str, url: str = ROUTE_URL, *, exchanges=("twelvedata",), max_ws: int = 64,
           enabled: bool = True) -> dict:
    return {
        "id": route_id, "name": route_id, "url": url, "enabled": enabled,
        "exchanges": list(exchanges), "egress_group": "exit-a", "max_concurrency": 2,
        "max_ws_subscriptions": max_ws,
    }


def _pool_config(exchanges: list[str], *, max_ws_subscriptions: int = 64) -> IngestionConfig:
    return _config(proxy_mode="pool", proxy_routes=[
        _route("route-a", exchanges=exchanges, max_ws=max_ws_subscriptions),
    ])


def _app_env_proxy(
    monkeypatch, *, process_proxies: dict | None = None, bypass: bool = False, no_proxy: str | None = None,
) -> None:
    """The app's own .env sets HTTPS_PROXY (and ``no_proxy`` as NO_PROXY); Settings leaves http_proxy empty.

    ``process_proxies`` and ``bypass`` stand for the process environment and
    the OS, which this computer's own proxy settings must not decide.
    """
    app_env = {"HTTPS_PROXY": ENV_PROXY, "NO_PROXY": no_proxy}
    monkeypatch.setattr(
        transport_module, "app_getenv",
        lambda name, default=None: app_env.get(name) or default,
    )
    monkeypatch.setattr(urllib.request, "getproxies", lambda: dict(process_proxies or {}))
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: bypass)


async def _until(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


# ── The shared socket ───────────────────────────────────────


class _Socket:
    """A Twelve Data price server for one connection."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.closed = False

    def push(self, payload: dict) -> None:
        self.inbox.put_nowait(json.dumps(payload))

    def drop(self) -> None:
        self.inbox.put_nowait(ConnectionError("connection lost"))

    async def recv(self):
        item = await self.inbox.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def send(self, text: str) -> None:
        message = json.loads(text)
        self.sent.append(message)
        if message["action"] == "subscribe":
            symbols = message["params"]["symbols"].split(",")
            self.push({
                "event": "subscribe-status", "status": "ok",
                "success": [{"symbol": symbol} for symbol in symbols], "fails": [],
            })

    def subscribed(self) -> list[str]:
        return [
            symbol
            for message in self.sent if message["action"] == "subscribe"
            for symbol in message["params"]["symbols"].split(",")
        ]

    async def close(self) -> None:
        self.closed = True
        self.drop()


class _Server:
    """Replaces the WebSocket dial; a factory that is an exception fails that dial."""

    def __init__(self, monkeypatch, *factories) -> None:
        self.sockets: list[_Socket] = []
        self.calls: list[tuple[str, dict]] = []
        # How many earlier sockets were still open at each dial.
        self.open_at_dial: list[int] = []
        self._factories = list(factories)

        async def connect(uri, **kwargs):
            self.calls.append((uri, kwargs))
            self.open_at_dial.append(sum(not socket.closed for socket in self.sockets))
            factory = self._factories.pop(0) if self._factories else _Socket
            if isinstance(factory, BaseException):
                raise factory
            socket = factory()
            self.sockets.append(socket)
            return socket

        monkeypatch.setattr(runtime_module, "connect", connect)


class _Listener:
    def __init__(self) -> None:
        self.prices: list[TwelveDataWsEvent] = []
        self.states: list[TwelveDataLifecycleEvent] = []

    def raw(self, event: TwelveDataWsEvent) -> None:
        self.prices.append(event)

    def state(self, event: TwelveDataLifecycleEvent) -> None:
        self.states.append(event)

    def last(self) -> str | None:
        return self.states[-1].state if self.states else None


async def _subscribe(runtime: TwelveDataRuntime, symbol: str, listener: _Listener) -> str:
    return await runtime.subscribe(
        symbol=symbol, market_type="stock",
        raw_callback=listener.raw, lifecycle_callback=listener.state,
    )


def test_runtime_connects_through_a_multi_route_lease_and_releases_it(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"]))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        assert server.calls[0][1]["proxy"] == ROUTE_URL
        pool = get_proxy_pool()
        [lease] = pool._ws_leases.values()
        assert lease.token in pool._ws_connected
        assert len(lease.keys) == 1 and lease.keys[0][0] == "twelvedata" and "AAPL" in lease.keys[0][2]
        await runtime.close()
        assert pool._ws_leases == {} and pool._ws_connected == set()

    asyncio.run(_run())


def test_runtime_without_an_allowed_route_does_not_connect(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        # The only route serves Binance: Twelve Data must not go direct instead.
        runtime = TwelveDataRuntime(_pool_config(["binance"]))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "unhealthy")
        await runtime.close()
        assert server.calls == []
        assert any("no enabled proxy route" in event.reason for event in listener.states)

    asyncio.run(_run())


class _QuietSocket(_Socket):
    """Accepts subscriptions without answering them."""

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))


def test_runtime_records_a_failed_dial_against_its_route(monkeypatch) -> None:
    async def _run() -> None:
        # The next connection stays quiet: a message on it would end the
        # route's failure streak.
        server = _Server(monkeypatch, OSError("proxy refused the tunnel"), _QuietSocket)
        config = _pool_config(["twelvedata"])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [ROUTE_URL, ROUTE_URL]
        pool = get_proxy_pool()
        [route] = pool.routes(config, "twelvedata")
        assert pool.health(route, "twelvedata", "ws").failures == 1
        # The failed dial's lease went back; only the live connection holds one.
        assert len(pool._ws_leases) == 1
        await runtime.close()
        assert pool._ws_leases == {}

    asyncio.run(_run())


def _parked(listener: _Listener) -> bool:
    """The listener's chart is on REST, waiting for a place on the proxy route."""
    return listener.last() == "unhealthy" and "waiting for a place" in listener.states[-1].reason


def test_a_symbol_without_room_on_the_route_waits_on_rest_for_a_place(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"], max_ws_subscriptions=1))
        first, second = _Listener(), _Listener()
        token = await _subscribe(runtime, "AAPL:NASDAQ", first)
        await runtime.start()
        await _until(lambda: first.last() == "connected")
        # No room for MSFT: it is subscribed, off the socket, its chart on REST.
        await _subscribe(runtime, "MSFT:NASDAQ", second)
        assert _parked(second)
        assert runtime.snapshot()["subscribed_symbols"] == 2 and runtime.snapshot()["parked_symbols"] == 1
        assert server.sockets[0].subscribed() == ["AAPL:NASDAQ"]
        # AAPL still reconnects on the same route; MSFT keeps waiting.
        server.sockets[0].drop()
        await _until(lambda: len(server.sockets) == 2 and first.last() == "connected")
        assert server.sockets[1].subscribed() == ["AAPL:NASDAQ"] and _parked(second)
        # Once AAPL closes, MSFT takes its place on the open socket.
        await runtime.unsubscribe(token)
        assert second.last() == "connected" and runtime.snapshot()["parked_symbols"] == 0
        assert server.sockets[1].subscribed() == ["AAPL:NASDAQ", "MSFT:NASDAQ"]
        [lease] = get_proxy_pool()._ws_leases.values()
        assert len(lease.keys) == 1 and "MSFT" in lease.keys[0][2]
        await runtime.close()

    asyncio.run(_run())


def test_a_symbol_no_route_has_room_for_waits_while_disconnected(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"], max_ws_subscriptions=1))
        await _subscribe(runtime, "AAPL:NASDAQ", _Listener())
        # Not started: the next connect would ask one route for both symbols.
        listener = _Listener()
        await _subscribe(runtime, "MSFT:NASDAQ", listener)
        assert _parked(listener) and runtime.snapshot()["parked_symbols"] == 1
        await runtime.close()

    asyncio.run(_run())


def test_a_chart_without_room_on_the_route_starts_on_rest(monkeypatch) -> None:
    """A watchlist going Full activates the price stream last: it must not fail for lack of room."""
    from app.data_engine.ingestion.models import SessionHealth

    async def quote(*_args, **_kwargs):
        return {"symbol": "AAPL", "timestamp": 1_777_000_000, "close": "100"}

    monkeypatch.setattr(session_module, "fetch_twelve_data_quote", quote)

    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _pool_config(["twelvedata"], max_ws_subscriptions=1)
        pool = TwelveDataRuntimePool()

        def session(symbol: str) -> TwelveDataProviderSession:
            descriptor = StreamDescriptor(symbol, StreamType.TICKER, exchange="twelvedata", market_type="stock")
            return TwelveDataProviderSession(config=config, descriptor=descriptor, pool=pool)

        aapl, msft = session("AAPL:NASDAQ"), session("MSFT:NASDAQ")
        await aapl.start()
        await _until(lambda: aapl.health == SessionHealth.CONNECTED)
        await msft.start()
        await _until(lambda: msft.health == SessionHealth.UNHEALTHY)
        assert msft.health in msft.http_fallback_health_states
        # The watchlist replaces AAPL with MSFT: MSFT moves onto the socket.
        await aapl.stop()
        await _until(lambda: msft.health == SessionHealth.CONNECTED)
        assert server.sockets[0].subscribed() == ["AAPL:NASDAQ", "MSFT:NASDAQ"] and len(server.sockets) == 1
        await msft.stop()
        await pool.close_all()

    asyncio.run(_run())


def test_a_promoted_symbol_is_connected_only_once_its_subscription_is_sent(monkeypatch) -> None:
    class SlowSend(_Socket):
        async def send(self, text: str) -> None:
            await asyncio.sleep(0.05)
            await super().send(text)

    async def _run() -> None:
        server = _Server(monkeypatch, SlowSend)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"], max_ws_subscriptions=1))
        first = _Listener()
        token = await _subscribe(runtime, "AAPL:NASDAQ", first)
        await runtime.start()
        await _until(lambda: first.last() == "connected")
        frames_when_connected: list[list[str]] = []

        def state(event: TwelveDataLifecycleEvent) -> None:
            if event.state == "connected":
                frames_when_connected.append(server.sockets[0].subscribed())

        await runtime.subscribe(
            symbol="MSFT:NASDAQ", market_type="stock", raw_callback=lambda _event: None, lifecycle_callback=state,
        )
        # AAPL's place frees: MSFT leaves REST only once it is subscribed.
        await runtime.unsubscribe(token)
        assert frames_when_connected == [["AAPL:NASDAQ", "MSFT:NASDAQ"]]
        await runtime.close()

    asyncio.run(_run())


def test_a_parked_symbol_takes_a_place_another_session_frees(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(
            proxy_mode="pool", proxy_routes=[_route("route-a", exchanges=(), max_ws=2)],
            twelve_data_ws_heartbeat_interval=1,
        )
        pool = get_proxy_pool()
        runtime = TwelveDataRuntime(config)
        aapl, msft = _Listener(), _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", aapl)
        await runtime.start()
        await _until(lambda: aapl.last() == "connected")
        # A Binance chart takes the route's other place.
        binance = pool.acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        await _subscribe(runtime, "MSFT:NASDAQ", msft)
        assert _parked(msft)
        pool.release_ws(binance)
        # The next heartbeat finds the place.
        await _until(lambda: msft.last() == "connected", timeout=3.0)
        assert server.sockets[0].subscribed() == ["AAPL:NASDAQ", "MSFT:NASDAQ"]
        await runtime.close()

    asyncio.run(_run())


async def _dial_once(config: IngestionConfig) -> None:
    runtime = TwelveDataRuntime(config)
    listener = _Listener()
    await _subscribe(runtime, "AAPL:NASDAQ", listener)
    await runtime.start()
    await _until(lambda: listener.last() == "connected")
    await runtime.close()


def test_runtime_uses_the_apps_own_system_proxy(monkeypatch) -> None:
    async def _run() -> None:
        _app_env_proxy(monkeypatch)
        server = _Server(monkeypatch)
        await _dial_once(_config())
        await _dial_once(_config(proxy_mode="none"))
        # System mode: the app's proxy, not the library's own detection.
        # "No proxy" stays direct whatever the environment says.
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [ENV_PROXY, None]

    asyncio.run(_run())


def test_system_mode_keeps_the_process_proxy_rules(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        # The process environment names a proxy for wss (wss_proxy/SOCKS take
        # precedence there): websockets resolves it itself.
        _app_env_proxy(monkeypatch, process_proxies={"wss": "http://127.0.0.1:9999"})
        await _dial_once(_config())
        # NO_PROXY exempts the Twelve Data host: websockets connects directly.
        _app_env_proxy(monkeypatch, bypass=True)
        await _dial_once(_config())
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [True, True]

    asyncio.run(_run())


def test_runtime_redials_when_settings_disable_its_route(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(
            proxy_mode="pool", twelve_data_ws_heartbeat_interval=0.01,
            proxy_routes=[_route("route-a"), _route("route-b", OTHER_URL)],
        )
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        pool = get_proxy_pool()
        [first] = pool.routes(config, "twelvedata")[:1]
        # Settings → Network Connection disables route A; the config changes in place.
        config.update(proxy_routes=[_route("route-a", enabled=False), _route("route-b", OTHER_URL)])
        await _until(lambda: len(server.sockets) == 2 and listener.last() == "connected", timeout=3.0)
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [ROUTE_URL, OTHER_URL]
        assert server.sockets[0].closed and server.sockets[1].subscribed() == ["AAPL:NASDAQ"]
        # A planned redial is neither a failure of the route nor a disconnect.
        assert pool.health(first, "twelvedata", "ws").failures == 0
        assert pool.ws_traffic(ROUTE_URL)["disconnects_total"] == 0
        assert "unhealthy" not in [event.state for event in listener.states]
        assert runtime.snapshot()["consecutive_failures"] == 0
        await runtime.close()

    asyncio.run(_run())


def test_runtime_keeps_its_socket_when_another_route_changes(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(
            proxy_mode="pool", twelve_data_ws_heartbeat_interval=0.01,
            proxy_routes=[_route("route-a"), _route("route-b", OTHER_URL)],
        )
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        # A subscription refresh moves the backup node; route A is unchanged.
        config.update(proxy_routes=[_route("route-a"), _route("route-b", "http://127.0.0.1:7892")])
        await asyncio.sleep(1.5)  # past a heartbeat
        assert len(server.sockets) == 1 and not server.sockets[0].closed
        await runtime.close()

    asyncio.run(_run())


def test_waiting_for_a_route_place_is_no_failure_and_uses_rest(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[_route("route-a", exchanges=(), max_ws=1)])
        pool = get_proxy_pool()
        # A Binance chart holds the route's only place.
        binance = pool.acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        # The first symbol is kept: the connection waits for the place.
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await asyncio.sleep(0.8)  # several quarter-second waits for the place
        assert server.calls == []
        # The chart polls REST meanwhile, told once, not at every retry.
        assert [event.state for event in listener.states] == ["connecting", "unhealthy"]
        assert runtime.snapshot()["consecutive_failures"] == 0
        pool.release_ws(binance)
        await _until(lambda: listener.last() == "connected")
        assert server.sockets[0].subscribed() == ["AAPL:NASDAQ"]
        await runtime.close()

    asyncio.run(_run())


def test_symbols_over_a_lowered_route_capacity_wait_on_rest(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[_route("route-a", max_ws=2)])
        runtime = TwelveDataRuntime(config)
        aapl, msft = _Listener(), _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", aapl)
        await _subscribe(runtime, "MSFT:NASDAQ", msft)
        await runtime.start()
        await _until(lambda: aapl.last() == "connected" and msft.last() == "connected")
        # Settings lower the route to one place; the open socket keeps going.
        config.update(proxy_routes=[_route("route-a", max_ws=1)])
        server.sockets[0].drop()
        # AAPL reconnects in the one place; MSFT's chart waits on REST.
        await _until(lambda: len(server.sockets) == 2 and aapl.last() == "connected")
        assert server.sockets[1].subscribed() == ["AAPL:NASDAQ"] and _parked(msft)
        await runtime.close()

    asyncio.run(_run())


def test_pool_shares_one_runtime_and_redials_with_new_proxy_settings(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        pool = TwelveDataRuntimePool()
        first = _config(proxy_mode="custom", http_proxy=ROUTE_URL)
        runtime = await pool.acquire(first)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await _until(lambda: listener.last() == "connected")
        # The user switches the proxy, then opens another chart.
        second = _config(proxy_mode="custom", http_proxy=OTHER_URL)
        assert await pool.acquire(second) is runtime
        await _until(lambda: len(server.sockets) == 2 and listener.last() == "connected")
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [ROUTE_URL, OTHER_URL]
        assert server.sockets[0].closed and pool.snapshot()["runtime_count"] == 1
        await pool.release(runtime)
        await pool.release(runtime)
        assert pool.snapshot()["runtime_count"] == 0

    asyncio.run(_run())


def test_a_proxy_change_closes_the_old_socket_before_dialing(monkeypatch) -> None:
    closing = asyncio.Event()

    class SlowClose(_Socket):
        async def close(self) -> None:
            await closing.wait()  # the proxy takes its time with the close handshake
            await super().close()

    async def _run() -> None:
        server = _Server(monkeypatch, SlowClose)
        pool = TwelveDataRuntimePool()
        runtime = await pool.acquire(_config(proxy_mode="custom", http_proxy=ROUTE_URL))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await _until(lambda: listener.last() == "connected")
        # The user saves another proxy and opens a chart; a price is still queued on the old socket.
        opening = asyncio.create_task(pool.acquire(_config(proxy_mode="custom", http_proxy=OTHER_URL)))
        await asyncio.sleep(0.05)
        server.sockets[0].push({"event": "price", "symbol": "AAPL", "timestamp": 1_777_000_000, "price": "1"})
        await asyncio.sleep(0.05)
        assert len(server.calls) == 1  # no second socket while the first is closing
        closing.set()
        assert await opening is runtime
        await _until(lambda: len(server.sockets) == 2 and listener.last() == "connected")
        assert server.open_at_dial == [0, 0]
        await pool.release(runtime)
        await pool.release(runtime)

    asyncio.run(_run())


def test_a_symbol_opened_during_a_proxy_cutover_joins_the_new_socket(monkeypatch) -> None:
    closing = asyncio.Event()

    class SlowClose(_Socket):
        def __init__(self) -> None:
            super().__init__()
            self.closing = False

        async def send(self, text: str) -> None:
            if self.closing:
                raise ConnectionError("socket is closing")
            await super().send(text)

        async def close(self) -> None:
            self.closing = True
            await closing.wait()
            await super().close()

    async def _run() -> None:
        server = _Server(monkeypatch, SlowClose)
        pool = TwelveDataRuntimePool()
        runtime = await pool.acquire(_config(proxy_mode="custom", http_proxy=ROUTE_URL))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await _until(lambda: listener.last() == "connected")
        # The user saves another proxy and opens MSFT while the old socket closes.
        opening = asyncio.create_task(pool.acquire(_config(proxy_mode="custom", http_proxy=OTHER_URL)))
        await _until(lambda: server.sockets[0].closing)
        await _subscribe(runtime, "MSFT:NASDAQ", _Listener())
        closing.set()
        await opening
        await _until(lambda: len(server.sockets) == 2 and listener.last() == "connected")
        assert server.sockets[1].subscribed() == ["AAPL:NASDAQ", "MSFT:NASDAQ"]
        assert runtime.snapshot()["subscribed_symbols"] == 2
        await pool.release(runtime)
        await pool.release(runtime)

    asyncio.run(_run())


def test_waiting_for_a_route_place_does_not_grow_the_backoff(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(
            proxy_mode="pool", proxy_routes=[_route("route-a", exchanges=(), max_ws=1)],
            ws_reconnect_delay_initial=0.2, ws_reconnect_delay_max=30.0,
        )
        pool = get_proxy_pool()
        binance = pool.acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await asyncio.sleep(1.5)  # several waits for the place
        pool.release_ws(binance)
        # The pool's own interval (a quarter second), not a doubled backoff.
        await _until(lambda: listener.last() == "connected", timeout=0.8)
        assert len(server.calls) == 1
        await runtime.close()

    asyncio.run(_run())


def test_closing_holds_the_route_place_until_the_socket_is_closed(monkeypatch) -> None:
    closing = asyncio.Event()

    class SlowClose(_Socket):
        async def close(self) -> None:
            await closing.wait()
            await super().close()

    async def _run() -> None:
        server = _Server(monkeypatch, SlowClose)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"]))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        pool = get_proxy_pool()
        stopping = asyncio.create_task(runtime.close())
        await asyncio.sleep(0.05)
        # The peer is slow to close: the socket still uses its place on the route.
        assert not server.sockets[0].closed and len(pool._ws_leases) == 1
        closing.set()
        await stopping
        assert server.sockets[0].closed and pool._ws_leases == {}

    asyncio.run(_run())


def test_a_symbol_is_checked_against_the_routes_allowed_now(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[
            _route("route-a", max_ws=2), _route("route-b", OTHER_URL, exchanges=(), max_ws=2),
        ])
        pool = get_proxy_pool()
        # Route B, the backup, carries a Binance chart.
        pool.acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        # Settings disable route A; before the socket moves, MSFT opens.
        config.update(proxy_routes=[
            _route("route-a", max_ws=2, enabled=False), _route("route-b", OTHER_URL, exchanges=(), max_ws=2),
        ])
        # On route B, AAPL and MSFT would not fit beside Binance: AAPL could never move.
        msft = _Listener()
        await _subscribe(runtime, "MSFT:NASDAQ", msft)
        assert _parked(msft)
        await runtime.close()

    asyncio.run(_run())


def test_a_throttled_upgrade_is_no_route_failure_and_waits(monkeypatch) -> None:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    async def _run() -> None:
        throttled = InvalidStatus(Response(429, "Too Many Requests", Headers({"Retry-After": "1"})))
        server = _Server(monkeypatch, throttled, _Socket)
        config = _pool_config(["twelvedata"])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await runtime.start()
        # Throttled, the stream is unavailable for a while: REST meanwhile,
        # on the first 429 already.
        await _until(lambda: listener.last() == "unhealthy")
        await _until(lambda: listener.last() == "connected", timeout=3.0)
        # Twelve Data answered through the route: it is not the route's failure.
        pool = get_proxy_pool()
        [route] = pool.routes(config, "twelvedata")
        assert pool.health(route, "twelvedata", "ws").failures == 0
        # Retry-After is honoured.
        assert loop.time() - started >= 0.9 and len(server.calls) == 2
        await runtime.close()

    asyncio.run(_run())


def test_a_slow_close_keeps_the_route_place_past_two_seconds(monkeypatch) -> None:
    class SlowPeer(_Socket):
        async def close(self) -> None:
            await asyncio.sleep(2.3)  # the library's own close_timeout ends it
            await super().close()

    async def _run() -> None:
        server = _Server(monkeypatch, SlowPeer)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"]))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        pool = get_proxy_pool()
        stopping = asyncio.create_task(runtime.close())
        await asyncio.sleep(2.1)
        assert not server.sockets[0].closed and len(pool._ws_leases) == 1
        await stopping
        assert server.sockets[0].closed and pool._ws_leases == {}

    asyncio.run(_run())


def test_closing_a_chart_after_its_route_was_disabled_never_fails(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[
            _route("route-a", max_ws=1), _route("route-b", OTHER_URL, max_ws=4),
        ])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        token = await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        # Settings disable the one-place route A; before the socket moves, two charts open.
        config.update(proxy_routes=[
            _route("route-a", max_ws=1, enabled=False), _route("route-b", OTHER_URL, max_ws=4),
        ])
        await _subscribe(runtime, "MSFT:NASDAQ", _Listener())
        await _subscribe(runtime, "GOOG:NASDAQ", _Listener())
        # Route A's lease cannot take them; closing AAPL must not try to.
        await runtime.unsubscribe(token)
        assert runtime.snapshot()["subscribed_symbols"] == 2
        assert server.sockets[0].sent[-1] == {"action": "unsubscribe", "params": {"symbols": "AAPL:NASDAQ"}}
        await runtime.close()

    asyncio.run(_run())


def test_an_upgrade_5xx_counts_against_the_route(monkeypatch) -> None:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    async def _run() -> None:
        server = _Server(monkeypatch, InvalidStatus(Response(502, "Bad Gateway", Headers())), _Socket)
        config = _pool_config(["twelvedata"])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        pool = get_proxy_pool()
        [route] = pool.routes(config, "twelvedata")
        assert pool.health(route, "twelvedata", "ws").failures == 1 and len(server.calls) == 2
        await runtime.close()

    asyncio.run(_run())


def test_an_unreadable_retry_after_keeps_the_runtime_reconnecting(monkeypatch) -> None:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    async def _run() -> None:
        monkeypatch.setattr(runtime_module, "_THROTTLE_SECONDS", 0.5)
        headers = Headers([("Retry-After", "1"), ("Retry-After", "2")])
        server = _Server(monkeypatch, InvalidStatus(Response(429, "Too Many Requests", headers)), _Socket)
        config = _config(proxy_mode="custom", http_proxy=ROUTE_URL)
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: len(server.calls) == 1 and listener.last() == "unhealthy")
        await asyncio.sleep(0.1)
        assert not runtime._run_task.done()  # the loop survived the header
        # It waits the default throttle (shortened here), then reconnects.
        await _until(lambda: listener.last() == "connected", timeout=3.0)
        await runtime.close()

    asyncio.run(_run())


def test_retry_after_reads_seconds_and_http_dates() -> None:
    from email.utils import formatdate

    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    def wait(*values: str) -> float:
        headers = Headers([("Retry-After", value) for value in values])
        return runtime_module._retry_after(InvalidStatus(Response(429, "Too Many Requests", headers)))

    import time as time_module

    assert wait("5") == 5.0
    assert wait("600") == 600.0  # a ten-minute wait is honoured in full
    assert 8.0 <= wait(formatdate(time_module.time() + 10, usegmt=True)) <= 10.0
    # Not said (or not readably): the runtime falls back to its own minute.
    assert wait() is wait("soon") is wait("1", "2") is None


def test_a_settings_change_does_not_cut_twelve_datas_retry_after_short(monkeypatch) -> None:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    async def _run() -> None:
        throttled = InvalidStatus(Response(429, "Too Many Requests", Headers({"Retry-After": "2"})))
        server = _Server(monkeypatch, throttled, _Socket)
        config = _config(proxy_mode="custom", http_proxy=ROUTE_URL)
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await runtime.start()
        await _until(lambda: len(server.calls) == 1)
        await asyncio.sleep(0.05)
        # The wait belongs to the API key, not the proxy.
        config.update(http_proxy=OTHER_URL)
        await _until(lambda: listener.last() == "connected", timeout=4.0)
        assert loop.time() - started >= 1.9
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [ROUTE_URL, OTHER_URL]
        await runtime.close()

    asyncio.run(_run())


def test_a_new_runtime_waits_out_the_last_ones_retry_after(monkeypatch) -> None:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    async def _run() -> None:
        throttled = InvalidStatus(Response(429, "Too Many Requests", Headers({"Retry-After": "2"})))
        server = _Server(monkeypatch, throttled, _Socket)
        config = _config(proxy_mode="custom", http_proxy=ROUTE_URL)
        first = TwelveDataRuntime(config)
        await _subscribe(first, "AAPL:NASDAQ", _Listener())
        loop = asyncio.get_running_loop()
        started = loop.time()
        await first.start()
        await _until(lambda: len(server.calls) == 1)
        # The last chart closes during the wait; another opens.
        await first.close()
        second = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(second, "AAPL:NASDAQ", listener)
        await second.start()
        await asyncio.sleep(0.1)
        assert len(server.calls) == 1 and listener.last() == "unhealthy"
        await _until(lambda: listener.last() == "connected", timeout=4.0)
        assert loop.time() - started >= 1.9
        await second.close()

    asyncio.run(_run())


def test_a_subscriber_joining_during_a_wait_starts_on_rest(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[_route("route-a", exchanges=(), max_ws=1)])
        pool = get_proxy_pool()
        # A Binance chart holds the route's only place.
        binance = pool.acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        runtime = TwelveDataRuntime(config)
        first = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", first)
        await runtime.start()
        await _until(lambda: first.last() == "unhealthy")
        await asyncio.sleep(0.3)  # the wait was announced once, before this view opens
        second = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", second)
        assert second.last() == "unhealthy"
        pool.release_ws(binance)
        await _until(lambda: second.last() == "connected")
        # A view joining the streaming symbol is told so as well.
        third = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", third)
        assert third.last() == "connected"
        await runtime.close()

    asyncio.run(_run())


def test_a_throttle_without_retry_after_outlives_the_runtime_too(monkeypatch) -> None:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    monkeypatch.setattr(runtime_module, "_THROTTLE_SECONDS", 1.5)

    async def _run() -> None:
        throttled = InvalidStatus(Response(429, "Too Many Requests", Headers()))
        server = _Server(monkeypatch, throttled, _Socket)
        config = _config(proxy_mode="custom", http_proxy=ROUTE_URL)
        first = TwelveDataRuntime(config)
        await _subscribe(first, "AAPL:NASDAQ", _Listener())
        loop = asyncio.get_running_loop()
        started = loop.time()
        await first.start()
        await _until(lambda: len(server.calls) == 1)
        await first.close()
        second = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(second, "AAPL:NASDAQ", listener)
        await second.start()
        await _until(lambda: listener.last() == "connected", timeout=3.0)
        assert loop.time() - started >= 1.4
        await second.close()

    asyncio.run(_run())


def test_a_key_removed_in_settings_does_not_end_the_reconnect_loop(monkeypatch) -> None:
    from app.exchanges.plugins.twelvedata.adapter import TwelveDataConfigurationError

    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = TwelveDataRuntime(_config(proxy_mode="custom", http_proxy=ROUTE_URL))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")

        def removed(_config):
            raise TwelveDataConfigurationError("Twelve Data API key is not configured")

        # Settings drop the key; the open chart's socket then drops.
        monkeypatch.setattr(runtime_module, "twelve_data_api_key", removed)
        server.sockets[0].drop()
        await _until(lambda: len(server.sockets) == 2 and listener.last() == "connected")
        assert not runtime._run_task.done()
        await runtime.close()

    asyncio.run(_run())


def test_a_route_cooling_down_is_no_room_for_a_batch(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[
            _route("route-a", max_ws=2), _route("route-b", OTHER_URL, exchanges=(), max_ws=2),
        ])
        pool = get_proxy_pool()
        # Route B, the backup, carries a Binance chart in one of its two places.
        binance = pool.acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        runtime = TwelveDataRuntime(config)
        aapl, msft = _Listener(), _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", aapl)
        await _subscribe(runtime, "MSFT:NASDAQ", msft)
        await runtime.start()
        await _until(lambda: aapl.last() == "connected" and msft.last() == "connected")
        # Route A fails and cools down; its free places cannot be used meanwhile.
        route_a = next(route for route in pool.routes(config, "twelvedata") if route.id == "route-a")
        for _ in range(3):
            pool.record(route_a, "twelvedata", error=OSError("tunnel failed"), kind="ws")
        server.sockets[0].drop()
        # One symbol streams on route B; the other waits on REST.
        await _until(lambda: len(server.sockets) == 2 and aapl.last() == "connected")
        assert server.calls[-1][1]["proxy"] == OTHER_URL
        assert server.sockets[1].subscribed() == ["AAPL:NASDAQ"] and _parked(msft)
        pool.release_ws(binance)
        await runtime.close()

    asyncio.run(_run())


def test_symbols_that_do_not_fit_beside_others_on_the_backup_wait_on_rest(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[
            _route("route-a", max_ws=2), _route("route-b", OTHER_URL, exchanges=(), max_ws=2),
        ])
        pool = get_proxy_pool()
        # Route B, the backup, carries a Binance chart in one of its two places.
        binance = pool.acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        runtime = TwelveDataRuntime(config)
        aapl, msft = _Listener(), _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", aapl)
        await _subscribe(runtime, "MSFT:NASDAQ", msft)
        await runtime.start()
        await _until(lambda: aapl.last() == "connected" and msft.last() == "connected")
        # Settings disable route A: only one symbol fits on route B.
        config.update(proxy_routes=[
            _route("route-a", max_ws=2, enabled=False), _route("route-b", OTHER_URL, exchanges=(), max_ws=2),
        ])
        await runtime.reconfigure(config)
        await _until(lambda: len(server.sockets) == 2 and aapl.last() == "connected")
        assert server.calls[-1][1]["proxy"] == OTHER_URL
        assert server.sockets[1].subscribed() == ["AAPL:NASDAQ"] and _parked(msft)
        pool.release_ws(binance)
        await runtime.close()

    asyncio.run(_run())


def test_stopping_during_a_reconnect_close_keeps_the_route_until_the_socket_closes(monkeypatch) -> None:
    closing = asyncio.Event()

    class SlowClose(_Socket):
        async def close(self) -> None:
            await closing.wait()
            await super().close()

    async def _run() -> None:
        server = _Server(monkeypatch, SlowClose)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"]))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        pool = get_proxy_pool()
        released_open: list[bool] = []
        release_ws = pool.release_ws

        def release(lease) -> None:
            released_open.append(not server.sockets[0].closed)
            release_ws(lease)

        monkeypatch.setattr(pool, "release_ws", release)
        # The connection drops; the run loop starts closing it, the peer is slow.
        server.sockets[0].drop()
        await _until(lambda: listener.last() in ("reconnecting", "unhealthy"))
        await asyncio.sleep(0.05)
        # The last chart closes meanwhile: stopping cancels the run loop mid-close.
        stopping = asyncio.create_task(runtime.close())
        await asyncio.sleep(0.05)
        assert not server.sockets[0].closed and len(pool._ws_leases) == 1
        closing.set()
        await stopping
        assert server.sockets[0].closed and pool._ws_leases == {}
        assert released_open == [False]

    asyncio.run(_run())


def test_runtime_counts_other_sessions_on_the_route_while_disconnected(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        config = _config(proxy_mode="pool", proxy_routes=[_route("route-a", exchanges=(), max_ws=2)])
        # A Binance chart holds one of the route's two places.
        binance = get_proxy_pool().acquire_ws(config, [StreamDescriptor("BTCUSDT", StreamType.TICKER)])
        runtime = TwelveDataRuntime(config)
        await _subscribe(runtime, "AAPL:NASDAQ", _Listener())
        msft = _Listener()
        await _subscribe(runtime, "MSFT:NASDAQ", msft)
        assert _parked(msft) and runtime.snapshot()["parked_symbols"] == 1
        get_proxy_pool().release_ws(binance)
        await runtime.close()

    asyncio.run(_run())


def test_closing_a_chart_frees_its_place_on_an_overfull_route(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        # Two routes on one proxy address: Twelve Data's has two places,
        # Binance's four, and the address's load is shared.
        config = _config(proxy_mode="pool", proxy_routes=[
            _route("route-a", max_ws=2), _route("route-b", exchanges=("binance",), max_ws=4),
        ])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        token = await _subscribe(runtime, "MSFT:NASDAQ", _Listener())
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        pool = get_proxy_pool()
        pool.acquire_ws(config, [StreamDescriptor(symbol, StreamType.TICKER) for symbol in ("BTCUSDT", "ETHUSDT")])
        # Route A now carries four subscriptions against its two places.
        await runtime.unsubscribe(token)
        assert runtime.snapshot()["subscribed_symbols"] == 1
        [lease] = [lease for lease in pool._ws_leases.values() if lease.keys[0][0] == "twelvedata"]
        assert len(lease.keys) == 1 and "AAPL" in lease.keys[0][2]
        # MSFT's place went back: Binance can use it.
        pool.acquire_ws(config, [StreamDescriptor("SOLUSDT", StreamType.TICKER)])
        await runtime.close()
        assert all(lease.keys[0][0] != "twelvedata" for lease in pool._ws_leases.values())

    asyncio.run(_run())


def test_runtime_keeps_its_symbols_within_the_smallest_route(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        # The socket moves whole to the backup route when the primary fails.
        config = _config(proxy_mode="pool", proxy_routes=[
            _route("route-a", max_ws=2), _route("route-b", OTHER_URL, max_ws=1),
        ])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        msft = _Listener()
        await _subscribe(runtime, "MSFT:NASDAQ", msft)
        assert _parked(msft) and server.sockets[0].subscribed() == ["AAPL:NASDAQ"]
        await runtime.close()

    asyncio.run(_run())


def test_settings_change_cuts_a_reconnect_pause_short(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch, OSError("proxy refused the tunnel"), _Socket)
        config = _config(
            proxy_mode="custom", http_proxy=ROUTE_URL,
            ws_reconnect_delay_initial=30.0, ws_reconnect_delay_max=60.0,
        )
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: len(server.calls) == 1 and listener.last() == "reconnecting")
        # The user fixes the proxy during the 30-second pause.
        config.update(http_proxy=OTHER_URL)
        await _until(lambda: listener.last() == "connected", timeout=3.0)
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [ROUTE_URL, OTHER_URL]
        await runtime.close()

    asyncio.run(_run())


def test_session_releases_the_runtime_when_unsubscribing_fails() -> None:
    class Failing(_FakeRuntime):
        async def unsubscribe(self, _token: str) -> None:
            raise RuntimeError("route refused the resize")

    async def _run() -> None:
        pool = _FakePool(Failing())
        session = TwelveDataProviderSession(
            config=_config(),
            descriptor=StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock"),
            pool=pool,  # type: ignore[arg-type]
        )
        await session.start()
        with pytest.raises(RuntimeError, match="refused"):
            await session.stop()
        assert pool.released == 1

    asyncio.run(_run())


def test_dial_errors_hide_proxy_credentials(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch, ValueError("invalid proxy: http://alice:s3cret@127.0.0.1:7890/bad"), _Socket)
        runtime = TwelveDataRuntime(_config(proxy_mode="custom", http_proxy="http://alice:s3cret@127.0.0.1:7890/bad"))
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        await runtime.close()
        reasons = " ".join(event.reason for event in listener.states)
        assert "http://***@127.0.0.1:7890/bad" in reasons and "s3cret" not in reasons

    asyncio.run(_run())


def test_a_working_stream_resets_the_routes_failures_and_counts_its_traffic(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _pool_config(["twelvedata"])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        pool = get_proxy_pool()
        [route] = pool.routes(config, "twelvedata")
        health = pool.health(route, "twelvedata", "ws")
        # Three drops, each after prices came again.
        for drops in range(1, 4):
            await _until(lambda: len(server.sockets) == drops and listener.last() == "connected")
            server.sockets[-1].push({"event": "price", "symbol": "AAPL", "timestamp": 1_777_000_000, "price": "1"})
            await _until(lambda: len(listener.prices) == drops and health.failures == 0)
            server.sockets[-1].drop()
            # The failure is observed before asynchronous socket close and
            # the disconnect counter is updated only after close completes.
            await _until(lambda: health.failures == 1 and pool.ws_traffic(ROUTE_URL)["disconnects_total"] == drops)
        # No failure streak, so no cooldown.
        assert health.retry_at == 0
        traffic = pool.ws_traffic(ROUTE_URL)
        assert traffic["messages_total"] >= 6 and traffic["disconnects_total"] == 3
        await runtime.close()
        # Stopping is no disconnect.
        assert pool.ws_traffic(ROUTE_URL)["disconnects_total"] == 3

    asyncio.run(_run())


def test_acknowledged_subscriptions_alone_keep_the_failure_streak(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch, _Socket, _Socket, _QuietSocket)
        config = _pool_config(["twelvedata"])
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        pool = get_proxy_pool()
        [route] = pool.routes(config, "twelvedata")
        health = pool.health(route, "twelvedata", "ws")
        # The route acknowledges the subscription, then drops before any price, twice.
        for drops in (1, 2):
            await _until(lambda: len(server.sockets) == drops and runtime.snapshot()["messages"] >= drops)
            server.sockets[-1].drop()
            await _until(lambda: health.failures == drops)
        # Prices on the third connection end the streak.
        await _until(lambda: len(server.sockets) == 3 and listener.last() == "connected")
        server.sockets[-1].push({"event": "price", "symbol": "AAPL", "timestamp": 1_777_000_000, "price": "1"})
        await _until(lambda: health.failures == 0)
        await runtime.close()

    asyncio.run(_run())


def test_a_raised_route_capacity_takes_effect_on_the_open_socket(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _pool_config(["twelvedata"], max_ws_subscriptions=1)
        runtime = TwelveDataRuntime(config)
        listener = _Listener()
        await _subscribe(runtime, "AAPL:NASDAQ", listener)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        # Settings raise the route to two places.
        config.update(proxy_routes=[_route("route-a", max_ws=2)])
        await _subscribe(runtime, "MSFT:NASDAQ", _Listener())
        assert server.sockets[0].subscribed() == ["AAPL:NASDAQ", "MSFT:NASDAQ"] and len(server.sockets) == 1
        await runtime.close()

    asyncio.run(_run())


def test_the_apps_own_no_proxy_exempts_twelve_data(monkeypatch) -> None:
    calls: list[object] = []

    async def fake_fetch(**kwargs):
        calls.append(kwargs["proxy"])
        return {"symbol": "AAPL", "close": "101.5"}

    async def _run() -> None:
        # The app's .env (not the process environment) sets both the proxy and the exemption.
        _app_env_proxy(monkeypatch, no_proxy="localhost,.twelvedata.com")
        monkeypatch.setattr(snapshot_module, "fetch_catalog_json", fake_fetch)
        server = _Server(monkeypatch)
        await _dial_once(_config())
        await fetch_twelve_data_quote(_config(), symbol="AAPL:NASDAQ", market_type="stock")
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [None]

    asyncio.run(_run())
    assert calls == [None]


# ── One chart's session ─────────────────────────────────────


class _FakeRuntime:
    def __init__(self) -> None:
        self.raw_callback = None

    async def subscribe(self, **kwargs) -> str:
        self.raw_callback = kwargs["raw_callback"]
        return "token"

    async def unsubscribe(self, _token: str) -> None:
        return None

    def snapshot(self) -> dict:
        return {}


class _FakePool:
    def __init__(self, runtime: _FakeRuntime) -> None:
        self.runtime = runtime
        self.released = 0

    async def acquire(self, _config):
        return self.runtime

    async def release(self, _runtime) -> None:
        self.released += 1


def _price(timestamp: int) -> TwelveDataWsEvent:
    return TwelveDataWsEvent(
        payload={"event": "price", "symbol": "AAPL", "timestamp": timestamp, "price": "101.5"},
        received_at_ms=timestamp * 1000 + 100,
        generation=1,
    )


def test_session_keeps_delivering_after_one_event_is_refused() -> None:
    async def _run() -> None:
        runtime = _FakeRuntime()
        pool = _FakePool(runtime)
        session = TwelveDataProviderSession(
            config=_config(),
            descriptor=StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock"),
            pool=pool,  # type: ignore[arg-type]
        )
        seen: list[RawMessage] = []

        async def refusing(message: RawMessage) -> None:
            seen.append(message)
            if len(seen) == 1:
                raise RuntimeError("delivery journal is at capacity")

        session.on_message(refusing)
        await session.start()
        runtime.raw_callback(_price(1_777_000_001))
        await _until(lambda: len(seen) == 1)
        runtime.raw_callback(_price(1_777_000_002))
        await _until(lambda: len(seen) == 2)
        assert seen[1].payload["timestamp"] == 1_777_000_002
        counters = session.snapshot()["metrics"]["counters"]
        assert counters["delivery_failures"] == 1 and counters["events_forwarded"] == 1
        await session.stop()
        assert pool.released == 1

    asyncio.run(_run())


class _ConnectingRuntime(_FakeRuntime):
    async def subscribe(self, **kwargs) -> str:
        token = await super().subscribe(**kwargs)
        kwargs["lifecycle_callback"](TwelveDataLifecycleEvent(state="connected", reason="ok", generation=1))
        return token


def test_session_reads_the_quote_snapshot_again_after_a_failed_route(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "QUOTE_RETRY_SECONDS", 0.01)
    replies: list[object] = [
        CatalogHttpError("proxy refused the tunnel"),
        {"symbol": "AAPL", "timestamp": 1_777_000_000, "close": "101.5"},
    ]

    async def quote(*_args, **_kwargs):
        reply = replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(session_module, "fetch_twelve_data_quote", quote)

    async def _run() -> None:
        session = TwelveDataProviderSession(
            config=_config(),
            descriptor=StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock"),
            pool=_FakePool(_ConnectingRuntime()),  # type: ignore[arg-type]
        )
        seen: list[RawMessage] = []

        async def collect(message: RawMessage) -> None:
            seen.append(message)

        session.on_message(collect)
        await session.start()
        await _until(lambda: len(seen) == 1)
        assert seen[0].payload["close"] == "101.5"
        counters = session.snapshot()["metrics"]["counters"]
        assert counters["quote_snapshot_failures"] == 1 and counters["quote_snapshots"] == 1
        await session.stop()

    asyncio.run(_run())


def test_a_late_quote_of_an_earlier_connection_is_dropped(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "QUOTE_RETRY_SECONDS", 0.01)
    late = asyncio.Event()
    calls: list[int] = []

    async def quote(*_args, **_kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise CatalogHttpError("proxy refused the tunnel")
        if len(calls) == 2:  # the first connection's retry, still out at the reconnect
            await late.wait()
            return {"symbol": "AAPL", "timestamp": 1_777_000_000, "close": "100", "high": "999"}
        return {"symbol": "AAPL", "timestamp": 1_777_000_060, "close": "101", "high": "102"}

    monkeypatch.setattr(session_module, "fetch_twelve_data_quote", quote)

    async def _run() -> None:
        runtime = _FakeRuntime()
        lifecycle: list = []
        original = runtime.subscribe

        async def subscribe(**kwargs):
            lifecycle.append(kwargs["lifecycle_callback"])
            return await original(**kwargs)

        runtime.subscribe = subscribe  # type: ignore[method-assign]
        session = TwelveDataProviderSession(
            config=_config(),
            descriptor=StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock"),
            pool=_FakePool(runtime),  # type: ignore[arg-type]
        )
        seen: list[RawMessage] = []

        async def collect(message: RawMessage) -> None:
            seen.append(message)

        session.on_message(collect)
        await session.start()
        lifecycle[0](TwelveDataLifecycleEvent(state="connected", reason="ok", generation=1))
        await _until(lambda: len(calls) == 2)
        lifecycle[0](TwelveDataLifecycleEvent(state="connected", reason="ok", generation=2))
        await _until(lambda: len(seen) == 1)
        late.set()
        await asyncio.sleep(0.05)
        assert [message.payload["close"] for message in seen] == ["101"]
        assert session.snapshot()["metrics"]["counters"]["quote_snapshots_superseded"] == 1
        await session.stop()

    asyncio.run(_run())


def _quote_after_a_tick(monkeypatch, quote_reply: dict, tick_price: str, tick_time: int = 1_777_000_060) -> dict:
    """The quote snapshot a session sends when a tick streams while the quote is out."""
    [snapshot] = _quotes_after_a_tick(monkeypatch, [quote_reply], tick_price, tick_time)
    return snapshot


def _quotes_after_a_tick(monkeypatch, quote_replies: list[dict], tick_price: str, tick_time: int) -> list[dict]:
    """The quote snapshots a session sends, one per reply, when a tick streams while the first quote is out."""
    tick = {"event": "price", "symbol": "AAPL", "timestamp": tick_time, "price": tick_price}
    messages = _messages_after_ticks(monkeypatch, quote_replies, [tick])
    return [message.payload for message in messages if message.source.value == "http"]


def _messages_after_ticks(monkeypatch, quote_replies: list[dict], ticks: list[dict]) -> list[RawMessage]:
    """Every message a session sends when ``ticks`` stream while the first quote is out."""
    streamed = asyncio.Event()
    replies = list(quote_replies)

    async def quote(*_args, **_kwargs):
        await streamed.wait()
        return dict(replies.pop(0))

    monkeypatch.setattr(session_module, "fetch_twelve_data_quote", quote)
    seen: list[RawMessage] = []

    async def _run() -> None:
        runtime = _ConnectingRuntime()
        session = TwelveDataProviderSession(
            config=_config(),
            descriptor=StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock"),
            pool=_FakePool(runtime),  # type: ignore[arg-type]
        )

        async def collect(message: RawMessage) -> None:
            seen.append(message)

        session.on_message(collect)
        await session.start()
        for tick in ticks:
            runtime.raw_callback(TwelveDataWsEvent(
                payload=tick, received_at_ms=int(tick["timestamp"]) * 1000 + 100, generation=1,
            ))
        streamed.set()
        await _until(lambda: len(seen) == len(ticks) + len(quote_replies))
        await session.stop()

    asyncio.run(_run())
    return seen


QUOTE = {
    "symbol": "AAPL", "timestamp": 1_777_000_000, "close": "100", "previous_close": "100",
    "change": "0", "percent_change": "0", "high": "110", "volume": "5000",
}


def test_a_quote_older_than_a_streamed_price_keeps_that_price(monkeypatch) -> None:
    snapshot = _quote_after_a_tick(monkeypatch, QUOTE, "110")
    # The newer streamed price stays, with its change from the previous close;
    # the quote still brings the day's high and volume.
    assert (snapshot["price"], snapshot["close"], snapshot["timestamp"]) == (110.0, 110.0, 1_777_000_060)
    assert snapshot["percent_change"] == pytest.approx(10.0) and "change" not in snapshot
    assert (float(snapshot["high"]), float(snapshot["volume"])) == (110.0, 5000.0)


def test_a_tick_of_the_next_session_takes_the_quotes_close_as_previous_close(monkeypatch) -> None:
    # Read before the open: the quote is the last session's bar (opened at
    # 1_777_000_000, closed at 100 after 95 the session before). It returns
    # after the new session's first trade, at 110.
    quote = {
        "symbol": "AAPL", "timestamp": 1_777_000_000, "last_quote_at": 1_777_023_340,
        "open": "96", "high": "101", "low": "94", "close": "100", "volume": "5000",
        "previous_close": "95", "change": "5", "percent_change": "5.26316",
    }
    snapshot = _quote_after_a_tick(monkeypatch, quote, "110", tick_time=1_777_000_000 + 86_400 + 34_200)
    assert (snapshot["price"], snapshot["previous_close"]) == (110.0, 100.0)
    assert snapshot["percent_change"] == pytest.approx(10.0)
    # The last session's open, range and volume are not the new session's;
    # its range so far is the one price it streamed.
    assert not {"open", "volume", "change"} & snapshot.keys()
    assert (snapshot["high"], snapshot["low"]) == (110.0, 110.0)


def test_the_last_sessions_quote_is_read_again_until_the_daily_bar_rolls(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "QUOTE_SESSION_REREAD_SECONDS", 0.01)
    tick_time = 1_777_000_000 + 86_400 + 34_200
    last_session = {"symbol": "AAPL", "timestamp": 1_777_000_000, "close": "100", "previous_close": "95", "open": "96"}
    this_session = {
        "symbol": "AAPL", "timestamp": 1_777_086_400, "last_quote_at": tick_time + 60,
        "open": "108", "high": "111", "low": "107", "close": "110.5", "previous_close": "100", "volume": "300",
    }
    first, second = _quotes_after_a_tick(monkeypatch, [last_session, this_session], "110", tick_time)
    assert first[NEW_SESSION_FIELD] is True and first["previous_close"] == 100.0 and "open" not in first
    # The new session's own statistics replace the stand-ins.
    assert (second["open"], second["close"]) == ("108", "110.5") and NEW_SESSION_FIELD not in second


def test_a_late_quote_keeps_the_range_the_new_session_already_streamed(monkeypatch) -> None:
    opened = 1_777_000_000 + 86_400 + 34_200
    ticks = [
        {"event": "price", "symbol": "AAPL", "timestamp": opened, "price": "111", "day_volume": 1000},
        {"event": "price", "symbol": "AAPL", "timestamp": opened + 5, "price": "108", "day_volume": 1500},
    ]
    last_session = {"symbol": "AAPL", "timestamp": 1_777_000_000, "close": "100", "high": "101", "volume": "5000"}
    messages = _messages_after_ticks(monkeypatch, [last_session], ticks)
    descriptor = StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock")
    normalizer = TwelveDataNormalizer(_config(), descriptor)
    events = [normalizer.parse(message) for message in messages]
    # Shown after the late quote: the new session's own high, low and volume.
    data = events[-1].data
    assert (data["last_price"], data["high_price"], data["low_price"]) == (108.0, 111.0, 108.0)
    assert data["volume"] == 1500.0 and data["price_change_pct"] == pytest.approx(8.0)


def test_a_lagging_quote_of_the_same_session_keeps_the_streamed_range(monkeypatch) -> None:
    session_open = 1_777_000_000
    ticks = [
        {"event": "price", "symbol": "AAPL", "timestamp": session_open + 40_000, "price": "120", "day_volume": 1600},
        {"event": "price", "symbol": "AAPL", "timestamp": session_open + 40_005, "price": "108", "day_volume": 1700},
    ]
    # The quote is of the same session, but behind the stream.
    lagging = {
        "symbol": "AAPL", "timestamp": session_open, "last_quote_at": session_open + 39_000,
        "open": "100", "high": "110", "low": "99", "close": "109", "previous_close": "100", "volume": "500",
    }
    messages = _messages_after_ticks(monkeypatch, [lagging], ticks)
    snapshot = messages[-1].payload
    assert (snapshot["high"], snapshot["low"], snapshot["volume"]) == (120.0, 99.0, 1700.0)
    descriptor = StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock")
    normalizer = TwelveDataNormalizer(_config(), descriptor)
    data = [normalizer.parse(message) for message in messages][-1].data
    assert (data["last_price"], data["high_price"], data["low_price"], data["volume"]) == (108.0, 120.0, 99.0, 1700.0)


def test_a_new_session_price_drops_the_last_sessions_statistics() -> None:
    descriptor = StreamDescriptor("AAPL:NASDAQ", StreamType.TICKER, exchange="twelvedata", market_type="stock")
    normalizer = TwelveDataNormalizer(_config(), descriptor)

    def ticker(payload: dict):
        return normalizer.parse(RawMessage(
            payload=payload, source=DataSource.HTTP, stream_type=StreamType.TICKER,
            received_at_ms=1_777_200_000_000, endpoint="twelvedata+https://quote",
        ))

    ticker({"symbol": "AAPL", "timestamp": 1_777_000_000, "open": "96", "high": "101", "low": "94",
            "close": "100", "volume": "5000", "previous_close": "95", "percent_change": "5.3"})
    event = ticker({"symbol": "AAPL", "timestamp": 1_777_120_600, "price": 110.0, "close": 110.0,
                    "previous_close": 100.0, "percent_change": 10.0, NEW_SESSION_FIELD: True})
    assert event is not None
    assert event.data["open_price"] == 0.0 and event.data["high_price"] == event.data["low_price"] == 110.0
    assert event.data["price_change_pct"] == pytest.approx(10.0) and not event.data["volume_available"]


def test_a_quote_newer_than_the_streamed_price_is_kept_whole(monkeypatch) -> None:
    # The daily bar opened before the tick, but its last minute is newer.
    quote = {**QUOTE, "last_quote_at": 1_777_000_120}
    snapshot = _quote_after_a_tick(monkeypatch, quote, "110")
    assert (snapshot["close"], snapshot["percent_change"]) == ("100", "0") and "price" not in snapshot


def test_an_unusable_tick_price_never_replaces_the_quote(monkeypatch) -> None:
    snapshot = _quote_after_a_tick(monkeypatch, QUOTE, "NaN")
    assert (snapshot["close"], snapshot["percent_change"]) == ("100", "0") and "price" not in snapshot


# ── The quote snapshot over REST ────────────────────────────


def test_quote_snapshot_uses_the_apps_own_system_proxy(monkeypatch) -> None:
    calls: list[tuple[object, object]] = []

    async def fake_fetch(**kwargs):
        calls.append((kwargs["proxy"], kwargs.get("config")))
        return {"symbol": "AAPL", "close": "101.5"}

    _app_env_proxy(monkeypatch)
    monkeypatch.setattr(snapshot_module, "fetch_catalog_json", fake_fetch)
    configs = (
        _config(),
        _pool_config(["twelvedata"]),
        _config(proxy_mode="custom", http_proxy="http://127.0.0.1:7891"),
        _config(proxy_mode="none"),
    )

    async def _run() -> None:
        for config in configs:
            await fetch_twelve_data_quote(config, symbol="AAPL:NASDAQ", market_type="stock")

    asyncio.run(_run())
    # Pool mode: the request picks its route from the config it is given.
    assert [proxy for proxy, _ in calls] == [ENV_PROXY, None, "http://127.0.0.1:7891", None]
    assert all(sent is config for (_, sent), config in zip(calls, configs))


def test_quote_snapshot_keeps_the_system_bypass_per_endpoint(monkeypatch) -> None:
    calls: list[tuple[list[str], object]] = []

    async def fake_fetch(**kwargs):
        calls.append((kwargs["base_urls"], kwargs["proxy"]))
        if len(calls) == 1:
            raise CatalogHttpError("all endpoints failed")
        return {"symbol": "AAPL", "close": "101.5"}

    _app_env_proxy(monkeypatch)
    # NO_PROXY (or the OS bypass list) exempts the first host only.
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: host.startswith("direct.example"))
    monkeypatch.setattr(snapshot_module, "fetch_catalog_json", fake_fetch)
    config = _config(twelve_data_http_base_urls=["https://direct.example", "https://api.twelvedata.com"])

    asyncio.run(fetch_twelve_data_quote(config, symbol="AAPL:NASDAQ", market_type="stock"))
    # In order: the exempt host directly, then the next through the app's proxy.
    assert calls == [(["https://direct.example"], None), (["https://api.twelvedata.com"], ENV_PROXY)]


def test_quote_snapshot_tries_the_endpoints_before_a_malformed_one(monkeypatch) -> None:
    calls: list[tuple[list[str], object]] = []

    async def fake_fetch(**kwargs):
        calls.append((kwargs["base_urls"], kwargs["proxy"]))
        return {"symbol": "AAPL", "close": "101.5"}

    _app_env_proxy(monkeypatch)
    monkeypatch.setattr(snapshot_module, "fetch_catalog_json", fake_fetch)
    urls = ["https://api.twelvedata.com", "https://backup.example:port", "https://[backup.example"]
    config = _config(twelve_data_http_base_urls=urls)

    asyncio.run(fetch_twelve_data_quote(config, symbol="AAPL:NASDAQ", market_type="stock"))
    assert calls == [(urls, ENV_PROXY)]


@pytest.mark.anyio
async def test_qualified_prices_do_not_cross_listings(monkeypatch):
    server = _Server(monkeypatch)
    runtime = TwelveDataRuntime(_config(proxy_mode="none"))
    us, ca = _Listener(), _Listener()
    try:
        us_token = await _subscribe(runtime, "SHOP:NASDAQ", us)
        await _subscribe(runtime, "SHOP:TSX", ca)
        await runtime.start()
        await _until(lambda: server.sockets and server.sockets[0].subscribed())
        runtime._dispatch_price({"symbol": "SHOP", "exchange": "NASDAQ", "price": 10})
        runtime._dispatch_price({"symbol": "SHOP", "exchange": "TSX", "price": 20})
        runtime._dispatch_price({"symbol": "SHOP", "price": 30})
        runtime._dispatch_price({"symbol": "SHOP:TSX", "price": 40})
        assert [event.payload["price"] for event in us.prices] == [10]
        assert [event.payload["price"] for event in ca.prices] == [20, 40]
        assert set(server.sockets[0].subscribed()) == {"SHOP:NASDAQ", "SHOP:TSX"}
        runtime._handle_subscribe_status({"status": "ok", "fails": [{"symbol": "SHOP", "exchange": "TSX"}]})
        assert ca.last() == "unhealthy" and us.last() == "connected"
        await runtime.unsubscribe(us_token)
        ca.states.clear()
        runtime._handle_subscribe_status({"status": "error", "fails": [{"symbol": "SHOP:NASDAQ"}]})
        assert ca.states == []
        runtime._dispatch_price({"symbol": "SHOP", "exchange": "NASDAQ", "price": 50})
        runtime._dispatch_price({"symbol": "SHOP", "price": 60})
        runtime._dispatch_price({"symbol": "SHOP", "exchange": "TSX", "price": 70})
        assert [event.payload["price"] for event in ca.prices] == [20, 40, 70]
        assert runtime.snapshot()["subscribed_symbols"] == 1
    finally:
        await runtime.close()
