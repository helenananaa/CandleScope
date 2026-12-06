"""Twelve Data live session: proxy routes, resolved proxies and delivery (ADR-DATA-002, D7b1 parity)."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.core.proxy_pool import get_proxy_pool
from app.data_engine.ingestion import transport as transport_module
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import RawMessage, StreamDescriptor, StreamType
from app.exchanges.plugins.twelvedata import runtime as runtime_module
from app.exchanges.plugins.twelvedata import snapshot as snapshot_module
from app.exchanges.plugins.twelvedata.runtime import (
    TwelveDataLifecycleEvent,
    TwelveDataRuntime,
    TwelveDataWsEvent,
)
from app.exchanges.plugins.twelvedata.session import TwelveDataProviderSession
from app.exchanges.plugins.twelvedata.snapshot import fetch_twelve_data_quote

API_KEY = "td-test-key-0000"
ROUTE_URL = "http://127.0.0.1:7890"
ENV_PROXY = "http://127.0.0.1:8888"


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


def _pool_config(exchanges: list[str], *, max_ws_subscriptions: int = 64) -> IngestionConfig:
    return _config(proxy_mode="pool", proxy_routes=[{
        "id": "route-a", "name": "route-a", "url": ROUTE_URL, "enabled": True,
        "exchanges": exchanges, "egress_group": "exit-a", "max_concurrency": 2,
        "max_ws_subscriptions": max_ws_subscriptions,
    }])


def _app_env_proxy(monkeypatch) -> None:
    """The app's own .env sets HTTPS_PROXY; Settings leaves http_proxy empty in system mode."""
    monkeypatch.setattr(
        transport_module, "app_getenv",
        lambda name, default=None: ENV_PROXY if name == "HTTPS_PROXY" else default,
    )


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
        self._factories = list(factories)

        async def connect(uri, **kwargs):
            self.calls.append((uri, kwargs))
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


def test_runtime_records_a_failed_dial_against_its_route(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch, OSError("proxy refused the tunnel"), _Socket)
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


def test_runtime_refuses_a_symbol_its_proxy_route_has_no_room_for(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"], max_ws_subscriptions=1))
        first, second = _Listener(), _Listener()
        token = await _subscribe(runtime, "AAPL:NASDAQ", first)
        await runtime.start()
        await _until(lambda: first.last() == "connected")
        with pytest.raises(RuntimeError, match="no room"):
            await _subscribe(runtime, "MSFT:NASDAQ", second)
        assert runtime.snapshot()["subscribed_symbols"] == 1
        assert server.sockets[0].subscribed() == ["AAPL"]
        # AAPL still reconnects on the same route.
        server.sockets[0].drop()
        await _until(lambda: len(server.sockets) == 2 and first.last() == "connected")
        # Once AAPL closes, the route has room for MSFT on the open socket.
        await runtime.unsubscribe(token)
        await _subscribe(runtime, "MSFT:NASDAQ", second)
        assert server.sockets[1].subscribed() == ["AAPL", "MSFT"]
        [lease] = get_proxy_pool()._ws_leases.values()
        assert len(lease.keys) == 1 and "MSFT" in lease.keys[0][2]
        await runtime.close()

    asyncio.run(_run())


def test_runtime_refuses_a_symbol_no_route_has_room_for_while_disconnected(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        runtime = TwelveDataRuntime(_pool_config(["twelvedata"], max_ws_subscriptions=1))
        await _subscribe(runtime, "AAPL:NASDAQ", _Listener())
        # Not started: the next connect would ask one route for both symbols.
        with pytest.raises(RuntimeError, match="no room"):
            await _subscribe(runtime, "MSFT:NASDAQ", _Listener())
        assert runtime.snapshot()["subscribed_symbols"] == 1
        await runtime.close()

    asyncio.run(_run())


def test_runtime_uses_the_apps_own_system_proxy(monkeypatch) -> None:
    async def _run() -> None:
        _app_env_proxy(monkeypatch)
        server = _Server(monkeypatch)
        for config in (_config(), _config(proxy_mode="none")):
            runtime = TwelveDataRuntime(config)
            listener = _Listener()
            await _subscribe(runtime, "AAPL:NASDAQ", listener)
            await runtime.start()
            await _until(lambda: listener.last() == "connected")
            await runtime.close()
        # System mode: the app's proxy, not the library's own detection.
        # "No proxy" stays direct whatever the environment says.
        assert [kwargs["proxy"] for _, kwargs in server.calls] == [ENV_PROXY, None]

    asyncio.run(_run())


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
