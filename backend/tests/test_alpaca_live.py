"""Live Alpaca K-lines from IEX minute bars (ADR-DATA-002 §7.6, D7b1)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from app.data_engine.history.calendar import CalendarRegistry
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.continuity import ContinuityLayer
from app.data_engine.ingestion.models import (
    DataSource,
    FeedMode,
    RawMessage,
    SessionHealth,
    StreamDescriptor,
    StreamType,
)
from app.data_engine.ingestion.normalize import NormalizeLayer
from app.data_engine.ingestion.recovery import RecoveryLayer
from app.exchanges.plugins.alpaca import iex_session as session_module
from app.exchanges.plugins.alpaca import iex_stream as stream_module
from app.exchanges.plugins.alpaca.identity import identity_for_venue
from app.exchanges.plugins.alpaca.iex_session import AlpacaLiveSession, seed_window
from app.exchanges.plugins.alpaca.iex_stream import (
    SYMBOL_LIMIT,
    AlpacaIexRuntime,
    AlpacaIexRuntimePool,
    IexBarEvent,
    IexLifecycleEvent,
)
from app.exchanges.plugins.alpaca.normalizer import AlpacaNormalizer
from app.exchanges.plugins.alpaca.plugin import AlpacaPlugin
from app.exchanges.plugins.alpaca.timeline import ALPACA_CALENDAR_ID, calendar

KEY_ID = "AKTESTKEYID00000"
SECRET = "server-secret-0000"
KEYS = IngestionConfig(
    alpaca_api_key_id=KEY_ID,
    alpaca_api_secret_key=SECRET,
    ws_reconnect_delay_initial=0.01,
    ws_reconnect_delay_max=0.02,
    ws_consecutive_failure_threshold=2,
)
MINUTE = 60_000
HOUR_MS = 60 * MINUTE


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _t(value_ms: int) -> str:
    return datetime.fromtimestamp(value_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _descriptor(interval: str = "5m", symbol: str = "AAPL", *, identity=True) -> StreamDescriptor:
    return StreamDescriptor(
        symbol, StreamType.KLINE, interval=interval, exchange="alpaca", market_type="stock",
        series_identity=identity_for_venue("xnas") if identity else None,
    )


def _minute(open_ms: int, *, o=10.0, h=11.0, l=9.0, c=10.5, v=100, kind="b", symbol="AAPL") -> dict:
    return {"T": kind, "S": symbol, "t": _t(open_ms), "o": o, "h": h, "l": l, "c": c, "v": v, "n": 3, "vw": 10.1}


async def _until(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


# ── The shared socket ───────────────────────────────────────


class _Socket:
    """An Alpaca stream server for one connection."""

    def __init__(self, *, greet: bool = True, auth_error: str | None = None, valid_key: str | None = None) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.subscribed: set[str] = set()
        self.closed = False
        self.auth_error = auth_error
        self.valid_key = valid_key
        if greet:
            self.push({"T": "success", "msg": "connected"})

    def push(self, *items: dict) -> None:
        self.inbox.put_nowait(json.dumps(list(items)))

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
        if message["action"] == "auth":
            if self.valid_key is not None and message["key"] != self.valid_key:
                self.push({"T": "error", "code": 402, "msg": "auth failed"})
            elif self.auth_error is not None:
                self.push({"T": "error", "code": 402, "msg": self.auth_error})
            else:
                self.push({"T": "success", "msg": "authenticated"})
        elif message["action"] == "subscribe":
            self.subscribed |= set(message["bars"])
            self.push({"T": "subscription", "bars": sorted(self.subscribed), "updatedBars": sorted(self.subscribed)})
        elif message["action"] == "unsubscribe":
            self.subscribed -= set(message["bars"])

    async def close(self) -> None:
        self.closed = True
        self.drop()


class _Server:
    def __init__(self, monkeypatch, *factories) -> None:
        self.sockets: list[_Socket] = []
        self.calls: list[tuple[str, dict]] = []
        self._factories = list(factories)

        async def connect(uri, **kwargs):
            self.calls.append((uri, kwargs))
            factory = self._factories.pop(0) if self._factories else _Socket
            socket = factory()
            self.sockets.append(socket)
            return socket

        monkeypatch.setattr(stream_module, "connect", connect)


class _Listener:
    def __init__(self) -> None:
        self.bars: list[IexBarEvent] = []
        self.states: list[IexLifecycleEvent] = []

    def bar(self, event: IexBarEvent) -> None:
        self.bars.append(event)

    def state(self, event: IexLifecycleEvent) -> None:
        self.states.append(event)

    def last(self) -> str | None:
        return self.states[-1].state if self.states else None


def test_runtime_authenticates_then_shares_one_subscription_per_symbol(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = AlpacaIexRuntime(KEYS)
        first, second, other = _Listener(), _Listener(), _Listener()
        token_first = await runtime.subscribe(symbol="AAPL", bar_callback=first.bar, lifecycle_callback=first.state)
        await runtime.start()
        await _until(lambda: first.last() == "connected")
        socket = server.sockets[0]
        assert server.calls[0][0] == "wss://stream.data.alpaca.markets/v2/iex"
        assert socket.sent == [
            {"action": "auth", "key": KEY_ID, "secret": SECRET},
            {"action": "subscribe", "bars": ["AAPL"], "updatedBars": ["AAPL"]},
        ]

        # A second chart of the same symbol shares its subscription.
        token_second = await runtime.subscribe(symbol="AAPL", bar_callback=second.bar, lifecycle_callback=second.state)
        await runtime.subscribe(symbol="msft", bar_callback=other.bar, lifecycle_callback=other.state)
        assert socket.sent[2:] == [{"action": "subscribe", "bars": ["MSFT"], "updatedBars": ["MSFT"]}]
        assert second.last() == "connected" and other.last() == "connected"

        socket.push(_minute(_ms("2025-06-02T15:00:00")), _minute(_ms("2025-06-02T15:00:00"), kind="u", symbol="MSFT"),
                    _minute(_ms("2025-06-02T15:00:00"), symbol="TSLA"), {"T": "t", "S": "AAPL"})
        await _until(lambda: len(other.bars) == 1)
        assert [event.payload["T"] for event in first.bars] == ["b"] == [event.payload["T"] for event in second.bars]
        assert other.bars[0].payload["T"] == "u" and other.bars[0].generation == 1

        await runtime.unsubscribe(token_first)
        assert len(socket.sent) == 3  # AAPL is still used
        await runtime.unsubscribe(token_second)
        assert socket.sent[3] == {"action": "unsubscribe", "bars": ["AAPL"], "updatedBars": ["AAPL"]}

        snapshot = json.dumps(runtime.snapshot())
        assert KEY_ID not in snapshot and SECRET not in snapshot
        await runtime.close()
        assert socket.closed

    asyncio.run(_run())


def test_runtime_refuses_a_symbol_past_the_free_plans_limit() -> None:
    async def _run() -> None:
        runtime = AlpacaIexRuntime(KEYS)
        listener = _Listener()
        for index in range(SYMBOL_LIMIT):
            await runtime.subscribe(symbol=f"S{index}", bar_callback=listener.bar, lifecycle_callback=listener.state)
        with pytest.raises(RuntimeError, match="30 symbols"):
            await runtime.subscribe(symbol="ONEMORE", bar_callback=listener.bar, lifecycle_callback=listener.state)
        # Another chart of a subscribed symbol takes no new slot.
        await runtime.subscribe(symbol="S0", bar_callback=listener.bar, lifecycle_callback=listener.state)

    asyncio.run(_run())


def test_runtime_sends_no_subscription_before_authentication(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch, lambda: _Socket(greet=False))
        runtime = AlpacaIexRuntime(KEYS)
        early = _Listener()
        await runtime.start()
        await _until(lambda: server.sockets)
        # A chart subscribes while the handshake is still running.
        await runtime.subscribe(symbol="AAPL", bar_callback=early.bar, lifecycle_callback=early.state)
        server.sockets[0].push({"T": "success", "msg": "connected"})
        await _until(lambda: early.last() == "connected")
        assert server.sockets[0].sent == [
            {"action": "auth", "key": KEY_ID, "secret": SECRET},
            {"action": "subscribe", "bars": ["AAPL"], "updatedBars": ["AAPL"]},
        ]
        await runtime.close()

    asyncio.run(_run())


def test_runtime_reconnects_resubscribes_and_reports_a_new_generation(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = AlpacaIexRuntime(KEYS)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.subscribe(symbol="MSFT", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        server.sockets[0].drop()
        await _until(lambda: len(server.sockets) == 2 and listener.last() == "connected")
        states = [event.state for event in listener.states]
        assert "reconnecting" in states
        assert listener.states[-1].generation == 2
        assert server.sockets[1].sent[1] == {"action": "subscribe", "bars": ["AAPL", "MSFT"], "updatedBars": ["AAPL", "MSFT"]}
        await runtime.close()

    asyncio.run(_run())


def test_runtime_auth_failure_turns_unhealthy_without_leaking_the_key(monkeypatch) -> None:
    async def _run() -> None:
        failing = lambda: _Socket(auth_error=f"auth failed for {SECRET}")  # noqa: E731
        server = _Server(monkeypatch, failing, failing, failing, failing)
        runtime = AlpacaIexRuntime(KEYS)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.start()
        await _until(lambda: listener.last() == "unhealthy")
        await runtime.close()
        assert len(server.sockets) >= 2
        reasons = " ".join(event.reason for event in listener.states) + json.dumps(runtime.snapshot())
        assert "402" in reasons and SECRET not in reasons and KEY_ID not in reasons

    asyncio.run(_run())


def test_symbol_limit_error_marks_only_the_unconfirmed_symbols(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = AlpacaIexRuntime(KEYS)
        confirmed, refused = _Listener(), _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=confirmed.bar, lifecycle_callback=confirmed.state)
        await runtime.start()
        await _until(lambda: confirmed.last() == "connected")
        socket = server.sockets[0]
        await runtime.subscribe(symbol="MSFT", bar_callback=refused.bar, lifecycle_callback=refused.state)
        await _until(lambda: refused.last() == "connected")
        # The account's plan allows fewer symbols than requested.
        socket.subscribed.discard("MSFT")
        socket.push({"T": "subscription", "bars": ["AAPL"], "updatedBars": ["AAPL"]},
                    {"T": "error", "code": 405, "msg": "symbol limit exceeded"})
        await _until(lambda: refused.last() == "unhealthy")
        assert confirmed.last() == "connected" and len(server.sockets) == 1
        await runtime.close()

    asyncio.run(_run())


def test_runtime_requires_a_secure_stream_url() -> None:
    runtime = AlpacaIexRuntime(IngestionConfig(
        alpaca_api_key_id=KEY_ID, alpaca_api_secret_key=SECRET,
        alpaca_data_ws_url="ws://stream.data.alpaca.markets/v2/iex",
    ))
    with pytest.raises(ValueError, match="wss"):
        runtime._uri()


def test_pool_shares_one_runtime_whatever_the_key_pair(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        pool = AlpacaIexRuntimePool()
        first = await pool.acquire(KEYS)
        # The free plan allows one connection: another pair shares it.
        again = await pool.acquire(IngestionConfig(alpaca_api_key_id="AKOTHERKEY000000", alpaca_api_secret_key="x" * 16))
        assert first is again and pool.snapshot()["runtime_count"] == 1
        await pool.release(first)
        assert pool.snapshot()["runtime_count"] == 1
        await pool.release(again)
        assert pool.snapshot()["runtime_count"] == 0

    asyncio.run(_run())


def test_runtime_uses_a_key_saved_after_it_started(monkeypatch) -> None:
    async def _run() -> None:
        pair = ["AKOLDKEY00000000", "old-secret-00000"]
        monkeypatch.setattr(stream_module, "configured_alpaca_credentials", lambda config: tuple(pair))
        server = _Server(monkeypatch, *[lambda: _Socket(valid_key="AKNEWKEY00000000")] * 50)
        runtime = AlpacaIexRuntime(KEYS)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.start()
        await _until(lambda: any(event.state == "reconnecting" for event in listener.states))
        # The user saves a new pair in Settings; the next connect uses it.
        pair[:] = ["AKNEWKEY00000000", "new-secret-00000"]
        await _until(lambda: listener.last() == "connected")
        assert server.sockets[-1].sent[0] == {"action": "auth", "key": "AKNEWKEY00000000", "secret": "new-secret-00000"}
        await runtime.close()

    asyncio.run(_run())


def _pool_config(exchanges: list[str]) -> IngestionConfig:
    return IngestionConfig(
        alpaca_api_key_id=KEY_ID, alpaca_api_secret_key=SECRET,
        ws_reconnect_delay_initial=0.01, ws_reconnect_delay_max=0.02, ws_consecutive_failure_threshold=2,
        proxy_mode="pool", proxy_routes=[{
            "id": "route-a", "name": "route-a", "url": "http://127.0.0.1:7890", "enabled": True,
            "exchanges": exchanges, "egress_group": "exit-a", "max_concurrency": 2,
        }],
    )


def test_runtime_connects_through_a_multi_route_lease_and_releases_it(monkeypatch) -> None:
    from app.core.proxy_pool import get_proxy_pool

    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = AlpacaIexRuntime(_pool_config(["alpaca"]))
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        assert server.calls[0][1]["proxy"] == "http://127.0.0.1:7890"
        assert len(get_proxy_pool()._ws_leases) == 1
        await runtime.close()
        assert get_proxy_pool()._ws_leases == {}

    asyncio.run(_run())


def test_runtime_without_an_allowed_route_does_not_connect(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        runtime = AlpacaIexRuntime(_pool_config(["binance"]))
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.start()
        await _until(lambda: listener.last() == "unhealthy")
        await runtime.close()
        assert server.calls == []
        assert "no enabled proxy route" in listener.states[-2].reason or any(
            "no enabled proxy route" in event.reason for event in listener.states)

    asyncio.run(_run())


# ── One chart's session ─────────────────────────────────────


class _Runtime:
    def __init__(self) -> None:
        self.subscriptions: dict[str, tuple] = {}

    async def subscribe(self, *, symbol, bar_callback, lifecycle_callback) -> str:
        token = f"token-{len(self.subscriptions)}"
        self.subscriptions[token] = (symbol, bar_callback, lifecycle_callback)
        return token

    async def unsubscribe(self, token: str) -> None:
        self.subscriptions.pop(token, None)

    def snapshot(self) -> dict:
        return {}

    def connect(self, generation: int) -> None:
        for _, _, callback in tuple(self.subscriptions.values()):
            callback(IexLifecycleEvent(state="connected", reason="ok", generation=generation))

    def bar(self, row: dict, received_at_ms: int, generation: int = 1) -> None:
        for _, callback, _ in tuple(self.subscriptions.values()):
            callback(IexBarEvent(payload=row, received_at_ms=received_at_ms, generation=generation))


class _Pool:
    def __init__(self, runtime: _Runtime) -> None:
        self.runtime = runtime
        self.released = 0

    async def acquire(self, config):
        return self.runtime

    async def release(self, runtime) -> None:
        self.released += 1


class _Chart:
    """A session with a fake socket, fake REST reads and a settable clock."""

    def __init__(self, interval: str = "5m", *, now: str, iex_rows=(), sip=None) -> None:
        self.now_ms = _ms(now)
        self.runtime = _Runtime()
        self.pool = _Pool(self.runtime)
        self.iex_rows = list(iex_rows)
        self.iex_reads: list[tuple[int, int]] = []
        self.sip_reads: list[tuple[int, int]] = []
        self.sip = sip or (lambda start, end: ([], False))
        self.messages: list[RawMessage] = []
        self.health: list[SessionHealth] = []
        self.descriptor = _descriptor(interval)
        self.session = AlpacaLiveSession(
            config=KEYS, descriptor=self.descriptor, pool=self.pool,
            fetch_minutes=self._fetch_minutes, fetch_sip=self._fetch_sip, now_ms=lambda: self.now_ms,
        )

        async def on_message(message: RawMessage) -> None:
            self.messages.append(message)

        async def on_health(health: SessionHealth, reason: str) -> None:
            self.health.append(health)

        self.session.on_message(on_message)
        self.session.on_health_change(on_health)

    async def _fetch_minutes(self, config, symbol, start_ms, end_ms):
        assert config is KEYS and symbol == "AAPL"
        self.iex_reads.append((start_ms, end_ms))
        return [row for row in self.iex_rows if start_ms <= _ms(row["t"][:-1]) <= end_ms]

    async def _fetch_sip(self, config, descriptor, start_ms, end_ms):
        assert descriptor is self.descriptor
        self.sip_reads.append((start_ms, end_ms))
        result = self.sip(start_ms, end_ms)
        if isinstance(result, BaseException):
            raise result
        return result

    def live(self) -> list[dict]:
        return [message.payload for message in self.messages if message.source == DataSource.WEBSOCKET]

    def corrections(self) -> list[dict]:
        return [message.payload for message in self.messages if message.source == DataSource.PLUGIN]

    def parse(self, message: RawMessage):
        return AlpacaNormalizer(KEYS, self.descriptor).parse(message)


def test_seed_window_reads_what_sip_cannot_serve_yet() -> None:
    now = _ms("2025-06-02T15:00:00")
    assert seed_window("1m", now) == (_ms("2025-06-02T14:44:00"), now)
    assert seed_window("5m", now) == (_ms("2025-06-02T14:40:00"), now)
    assert seed_window("30m", now) == (_ms("2025-06-02T14:30:00"), now)
    # Buckets already sent are not read again, except the newest one.
    assert seed_window("5m", now, after_ms=_ms("2025-06-02T14:55:00")) == (_ms("2025-06-02T14:55:00"), now)
    # Outside the session there is nothing to read.
    assert seed_window("5m", _ms("2025-06-02T23:00:00")) is None
    assert seed_window("5m", _ms("2025-06-02T12:00:00")) is None


def test_session_fills_from_iex_rest_then_streams_forming_buckets_in_order() -> None:
    async def _run() -> None:
        rest = [_minute(_ms("2025-06-02T14:40:00") + index * MINUTE, v=10 + index, c=10.0 + index / 100)
                for index in range(20)]
        chart = _Chart(now="2025-06-02T15:00:10", iex_rows=rest)
        await chart.session.start()
        assert chart.session.feed_mode == FeedMode.PLUGIN_STREAM
        assert chart.session.http_fallback_health_states == frozenset()

        # A stream bar before the REST read: held, and newer than the REST row.
        chart.runtime.bar(_minute(_ms("2025-06-02T14:59:00"), c=12.34, v=77), _ms("2025-06-02T15:00:02"))
        assert chart.live() == []
        chart.runtime.connect(1)
        await _until(lambda: len(chart.live()) == 4)
        assert chart.iex_reads == [(_ms("2025-06-02T14:40:00"), _ms("2025-06-02T15:00:10"))]
        assert [bar["open_ms"] for bar in chart.live()] == [
            _ms("2025-06-02T14:40:00"), _ms("2025-06-02T14:45:00"),
            _ms("2025-06-02T14:50:00"), _ms("2025-06-02T14:55:00"),
        ]
        newest = chart.live()[-1]
        assert newest["c"] == 12.34 and newest["v"] == 25 + 26 + 27 + 28 + 77 and newest["feed"] == "iex"
        assert SessionHealth.CONNECTED in chart.health

        # Extended hours never reach the chart.
        chart.runtime.bar(_minute(_ms("2025-06-02T20:05:00")), _ms("2025-06-02T20:06:00"))
        # The next bucket.
        chart.runtime.bar(_minute(_ms("2025-06-02T15:00:00"), o=20.0, h=21.0, l=19.0, c=20.5, v=50),
                          _ms("2025-06-02T15:01:01"))
        await _until(lambda: len(chart.live()) == 5)
        assert chart.live()[-1]["open_ms"] == _ms("2025-06-02T15:00:00")
        # A late bar of a bucket the chart has moved past is dropped.
        chart.runtime.bar(_minute(_ms("2025-06-02T14:52:00"), kind="u", v=999), _ms("2025-06-02T15:01:30"))
        # A late-trade update that would move the open and shrink the bar:
        # the bucket keeps its open, range and volume.
        chart.runtime.bar(_minute(_ms("2025-06-02T15:00:00"), kind="u", o=19.5, h=20.2, l=19.6, c=20.1, v=40),
                          _ms("2025-06-02T15:01:31"))
        await _until(lambda: len(chart.live()) == 6)
        clamped = chart.live()[-1]
        assert (clamped["open_ms"], clamped["o"], clamped["h"], clamped["l"], clamped["c"], clamped["v"]) == (
            _ms("2025-06-02T15:00:00"), 20.0, 21.0, 19.0, 20.1, 50)

        event = chart.parse(chart.messages[-1])
        assert event.data["is_closed"] is False and event.data["gap_evidence"] is False
        assert event.data["series_identity"] == identity_for_venue("xnas").to_dict()
        assert event.data["provider_meta"] == {"feed": "iex", "trade_count": 3, "vwap": 10.1, "built_from": "1m"}

        # A reconnect reads again from the newest bucket sent.
        chart.now_ms = _ms("2025-06-02T15:02:00")
        chart.runtime.connect(2)
        await _until(lambda: len(chart.iex_reads) == 2)
        assert chart.iex_reads[1] == (_ms("2025-06-02T15:00:00"), _ms("2025-06-02T15:02:00"))

        await chart.session.stop()
        assert chart.runtime.subscriptions == {} and chart.pool.released == 1
        assert chart.health[-1] == SessionHealth.DISCONNECTED

    asyncio.run(_run())


def _sip_rows(start_ms: int, end_ms: int, **fields) -> list[dict]:
    """SIP has a bar for every five minutes of [start_ms, end_ms], oldest first."""
    bar = {"o": 30.0, "h": 31.0, "l": 29.0, "c": 30.5, "v": 9000, "n": 90, "vw": 30.2, **fields}
    return [{"t": _t(open_ms), **bar} for open_ms in range(start_ms, end_ms + 1, 5 * MINUTE)]


def test_session_replaces_every_bucket_with_its_sip_bar_once_readable() -> None:
    async def _run() -> None:
        chart = _Chart(now="2025-06-02T14:50:30", sip=lambda start, end: (_sip_rows(start, end), False))
        await chart.session.start()
        chart.runtime.connect(1)
        # IEX has no trade from 14:30 to 14:40.
        for minute in ("14:40", "14:45", "14:50"):
            chart.runtime.bar(_minute(_ms(f"2025-06-02T{minute}:00")), _ms("2025-06-02T14:50:30"))
        await _until(lambda: len(chart.live()) == 3)
        await asyncio.sleep(0.05)
        assert chart.sip_reads == []  # nothing readable yet

        # History served the chart through 14:25. 14:30 to 14:45 are readable
        # 16 minutes after they end, IEX trades or not.
        chart.now_ms = _ms("2025-06-02T15:06:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: len(chart.corrections()) == 4)
        assert chart.sip_reads == [(_ms("2025-06-02T14:30:00"), _ms("2025-06-02T14:45:00"))]
        events = [chart.parse(message) for message in chart.messages if message.source == DataSource.PLUGIN]
        assert [event.data["open_time"] for event in events] == [
            _ms("2025-06-02T14:30:00"), _ms("2025-06-02T14:35:00"),
            _ms("2025-06-02T14:40:00"), _ms("2025-06-02T14:45:00"),
        ]
        for event in events:
            assert event.data["is_closed"] is True and event.data["is_correction"] is True
            assert event.data["provider_meta"]["feed"] == "sip" and "gap_evidence" not in event.data
            assert event.data["series_identity"] == identity_for_venue("xnas").to_dict()

        # No IEX bar is sent again for a bucket SIP has closed.
        count = len(chart.live())
        chart.session._sent_bucket = None  # as after the session's state was reset
        chart.runtime.bar(_minute(_ms("2025-06-02T14:46:00"), kind="u"), _ms("2025-06-02T15:06:01"))
        await asyncio.sleep(0.02)
        assert len(chart.live()) == count

        chart.now_ms = _ms("2025-06-02T15:11:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: len(chart.corrections()) == 5)
        assert chart.sip_reads[-1] == (_ms("2025-06-02T14:50:00"), _ms("2025-06-02T14:50:00"))
        assert chart.session.snapshot()["sip_cursor_ms"] == _ms("2025-06-02T14:55:00")
        await chart.session.stop()

    asyncio.run(_run())


def test_session_reads_again_what_a_short_failed_or_bad_sip_read_missed(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        window = (_ms("2025-06-02T14:30:00"), _ms("2025-06-02T14:45:00"))
        answers = [
            RuntimeError("Alpaca 500"),
            # Cut short: only the oldest bucket came back.
            (_sip_rows(window[0], window[0]), True),
            # 14:40 has a bad volume: 14:35 is settled, 14:40 is read again.
            (_sip_rows(_ms("2025-06-02T14:35:00"), _ms("2025-06-02T14:35:00"))
             + _sip_rows(_ms("2025-06-02T14:40:00"), _ms("2025-06-02T14:45:00"), v=-1), False),
            (_sip_rows(_ms("2025-06-02T14:40:00"), _ms("2025-06-02T14:45:00")), False),
        ]
        chart = _Chart(now="2025-06-02T14:50:30", sip=lambda start, end: answers.pop(0))
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T15:06:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: len(chart.corrections()) == 4)
        assert chart.sip_reads == [
            window, window,
            (_ms("2025-06-02T14:35:00"), window[1]),
            (_ms("2025-06-02T14:40:00"), window[1]),
        ]
        assert [row["t"] for row in chart.corrections()] == [
            "2025-06-02T14:30:00Z", "2025-06-02T14:35:00Z", "2025-06-02T14:40:00Z", "2025-06-02T14:45:00Z"]
        assert all(row["v"] == 9000 for row in chart.corrections())
        await chart.session.stop()

    asyncio.run(_run())


def test_session_moves_past_a_sip_bar_that_stays_bad(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        def sip(start, end):
            rows = _sip_rows(start, end)
            for row in rows:
                if row["t"] == "2025-06-02T14:35:00Z":
                    row["c"] = float("nan")
            return rows, False

        chart = _Chart(now="2025-06-02T14:50:30", sip=sip)
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T15:06:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: len(chart.corrections()) == 3)
        assert chart.session.snapshot()["sip_cursor_ms"] == _ms("2025-06-02T14:50:00")
        assert [row["t"] for row in chart.corrections()] == [
            "2025-06-02T14:30:00Z", "2025-06-02T14:40:00Z", "2025-06-02T14:45:00Z"]
        assert len(chart.sip_reads) == session_module.CONFIRM_REJECT_LIMIT
        await chart.session.stop()

    asyncio.run(_run())


def test_session_holds_a_reconnected_sockets_bars_until_its_rest_read() -> None:
    async def _run() -> None:
        chart = _Chart(now="2025-06-02T15:00:10")
        await chart.session.start()
        chart.runtime.connect(1)
        await _until(lambda: len(chart.iex_reads) == 1)
        chart.runtime.bar(_minute(_ms("2025-06-02T15:00:00")), _ms("2025-06-02T15:01:01"))
        await _until(lambda: len(chart.live()) == 1)

        # The socket drops at 15:01 and comes back at 15:12. Its first bar may
        # be dispatched before any other task runs, or even before the
        # connected notice.
        chart.now_ms = _ms("2025-06-02T15:12:05")
        chart.runtime.bar(_minute(_ms("2025-06-02T15:11:00")), _ms("2025-06-02T15:12:01"), generation=2)
        chart.runtime.connect(2)
        chart.runtime.bar(_minute(_ms("2025-06-02T15:11:00"), v=150), _ms("2025-06-02T15:12:02"), generation=2)
        assert len(chart.live()) == 1
        await _until(lambda: len(chart.iex_reads) == 2)
        # The read starts at the bucket sent before the drop, not the new bar's.
        assert chart.iex_reads[1] == (_ms("2025-06-02T15:00:00"), _ms("2025-06-02T15:12:05"))
        await chart.session.stop()

    asyncio.run(_run())


def test_session_refuses_intervals_and_series_it_cannot_stream() -> None:
    async def _run() -> None:
        for descriptor in (_descriptor("1d"), _descriptor("1w"), _descriptor("5m", identity=False)):
            session = AlpacaLiveSession(config=KEYS, descriptor=descriptor, pool=_Pool(_Runtime()))
            with pytest.raises(ValueError):
                await session.start()

    asyncio.run(_run())


# ── Normalizer, plugin and capabilities ─────────────────────


def test_normalizer_keeps_iex_bars_forming_and_sip_corrections_final() -> None:
    normalizer = AlpacaNormalizer(KEYS, _descriptor("1m"))
    open_ms = _ms("2025-06-02T15:00:00")
    live_row = {"open_ms": open_ms, "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 10, "feed": "iex"}
    live = normalizer.parse(RawMessage(payload=live_row, source=DataSource.WEBSOCKET, stream_type=StreamType.KLINE,
                                       received_at_ms=_ms("2025-06-02T23:00:00")))
    # Even long after SIP could serve it, an IEX bar is never final.
    assert live.data["is_closed"] is False and live.data["gap_evidence"] is False
    assert "built_from" not in live.data["provider_meta"]
    no_identity = AlpacaNormalizer(KEYS, _descriptor("1m", identity=False))
    assert no_identity.parse(RawMessage(payload=live_row, source=DataSource.WEBSOCKET,
                                        stream_type=StreamType.KLINE, received_at_ms=open_ms)) is None

    sip_row = {"t": "2025-06-02T15:00:00Z", "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 10}
    final = normalizer.parse(RawMessage(payload=sip_row, source=DataSource.PLUGIN, stream_type=StreamType.KLINE,
                                        received_at_ms=_ms("2025-06-02T15:17:00")))
    assert final.data["is_closed"] is True and final.data["is_correction"] is True
    early = normalizer.parse(RawMessage(payload=sip_row, source=DataSource.PLUGIN, stream_type=StreamType.KLINE,
                                        received_at_ms=_ms("2025-06-02T15:10:00")))
    assert early is None
    history = normalizer.parse(RawMessage(payload=sip_row, source=DataSource.HTTP_BACKFILL,
                                          stream_type=StreamType.KLINE, received_at_ms=_ms("2025-06-02T15:17:00")))
    assert history.data["is_closed"] is True
    assert "is_correction" not in history.data and "gap_evidence" not in history.data
    assert history.data["series_identity"] == identity_for_venue("xnas").to_dict()


def test_plugin_streams_intraday_stock_klines_with_keys_only() -> None:
    plugin = AlpacaPlugin()
    for interval in ("1m", "5m", "15m", "30m", "1h", "2h", "4h"):
        assert plugin.supports_provider_stream(_descriptor(interval))
    for interval in ("1d", "1w", "1M"):
        assert not plugin.supports_provider_stream(_descriptor(interval))
    trades = StreamDescriptor("AAPL", StreamType.TRADE, exchange="alpaca", market_type="stock")
    assert not plugin.supports_provider_stream(trades)

    assert plugin.create_stream_session(IngestionConfig(), _descriptor()) is None
    disabled = IngestionConfig(alpaca_api_key_id=KEY_ID, alpaca_api_secret_key=SECRET, alpaca_ws_enabled=False)
    assert plugin.create_stream_session(disabled, _descriptor()) is None
    assert plugin.create_stream_session(KEYS, _descriptor("1d")) is None
    assert isinstance(plugin.create_stream_session(KEYS, _descriptor()), AlpacaLiveSession)


def test_live_intervals_resolve_natively_and_daily_stays_history_only() -> None:
    from app.data_engine.interval_resolution import IntervalResolutionError, IntervalResolver, IntervalRouteKind

    capabilities = AlpacaPlugin().capabilities()

    class Registry:
        def get_capabilities(self, exchange):
            return capabilities

    resolver = IntervalResolver(Registry())
    for interval in ("1m", "5m", "15m", "30m", "1h", "2h", "4h"):
        route = resolver.resolve(exchange="alpaca", market_type="stock", interval=interval, purpose="realtime")
        assert (route.kind, route.native_interval) == (IntervalRouteKind.NATIVE, interval)
    for interval in ("1d", "1w", "1M"):
        with pytest.raises(IntervalResolutionError):
            resolver.resolve(exchange="alpaca", market_type="stock", interval=interval, purpose="realtime")


# ── Through the host ────────────────────────────────────────


def test_ingestion_layers_pass_sparse_iex_buckets_and_late_sip_corrections() -> None:
    """IEX skips buckets without IEX trades; neither that nor a correction is a gap."""

    async def _run() -> None:
        descriptor = _descriptor("5m")
        registry = CalendarRegistry()
        registry.register(ALPACA_CALENDAR_ID, calendar())
        normalize = NormalizeLayer(KEYS, descriptor)
        continuity = ContinuityLayer(KEYS, object(), descriptor,
                                     calendar_resolver=lambda *_: ALPACA_CALENDAR_ID, calendar_registry=registry)
        recovery = RecoveryLayer(KEYS, object(), descriptor, gap_repair_owner="data_manager")
        delivered, gaps = [], []

        async def deliver(event) -> None:
            delivered.append(event)

        async def gap(marker) -> None:
            gaps.append(marker)

        normalize.on_event(continuity.ingest)
        continuity.on_event(recovery.ingest_event)
        continuity.on_gap(gap)
        recovery.on_event(deliver)
        recovery.on_gap(gap)

        def live(open_ms: int, volume: int) -> RawMessage:
            return RawMessage(payload={"open_ms": open_ms, "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": volume,
                                       "feed": "iex"},
                              source=DataSource.WEBSOCKET, stream_type=StreamType.KLINE,
                              received_at_ms=open_ms + MINUTE)

        await normalize.ingest(live(_ms("2025-06-02T14:40:00"), 10))
        # No IEX trade from 14:45 to 14:50.
        await normalize.ingest(live(_ms("2025-06-02T14:50:00"), 10))
        await normalize.ingest(live(_ms("2025-06-02T14:50:00"), 20))
        await normalize.ingest(RawMessage(
            payload={"t": "2025-06-02T14:40:00Z", "o": 1.1, "h": 2.5, "l": 0.4, "c": 1.6, "v": 900},
            source=DataSource.PLUGIN, stream_type=StreamType.KLINE, received_at_ms=_ms("2025-06-02T15:06:00"),
        ))
        await normalize.ingest(live(_ms("2025-06-02T14:55:00"), 5))
        assert gaps == []
        assert [(event.data["open_time"], event.data["is_closed"]) for event in delivered] == [
            (_ms("2025-06-02T14:40:00"), False),
            (_ms("2025-06-02T14:50:00"), False),
            (_ms("2025-06-02T14:50:00"), False),
            (_ms("2025-06-02T14:40:00"), True),
            (_ms("2025-06-02T14:55:00"), False),
        ]

    asyncio.run(_run())


def test_data_manager_never_stores_iex_bars_and_stores_the_sip_correction(monkeypatch) -> None:
    from app.data_engine.data_manager import DataManager
    from app.data_engine.data_manager import aggregator_bridge
    from app.data_engine.data_manager.models import SeriesKey

    async def _run() -> None:
        stored: list[tuple[str, int, float, float]] = []
        published: list[tuple[str, int, float, bool]] = []
        persist = aggregator_bridge.AggregatorBridge._persist_bar_event
        publish = aggregator_bridge.AggregatorBridge._publish

        async def spy_persist(self, bar_state, event_type, source):
            if source is not None:
                stored.append((source, bar_state.bucket_start_ms, bar_state.open, bar_state.high))
            return await persist(self, bar_state, event_type, source)

        async def spy_publish(self, event):
            if event.bar is not None:
                published.append((event.event_type.value, event.bar.time_ms, event.bar.open, event.bar.is_closed))
            return await publish(self, event)

        monkeypatch.setattr(aggregator_bridge.AggregatorBridge, "_persist_bar_event", spy_persist)
        monkeypatch.setattr(aggregator_bridge.AggregatorBridge, "_publish", spy_publish)

        callbacks = []

        class _Handle:
            async def stop(self) -> None:
                pass

        class _Factory:
            async def start(self, symbol, interval, on_market_event, exchange="binance", market_type="spot",
                            on_gap=None):
                callbacks.append(on_market_event)
                return _Handle()

        identity = identity_for_venue("xnas")
        descriptor = _descriptor("5m")
        normalizer = AlpacaNormalizer(KEYS, descriptor)
        manager = DataManager()
        manager.set_ingestion_factory(_Factory())
        manager._started = True  # the production bridge, without storage or sockets
        await manager.ensure_stream("AAPL", "5m", exchange="alpaca", market_type="stock",
                                    series_identity=identity, consumer_id="test:alpaca-live")
        first, second = _ms("2025-06-02T14:40:00"), _ms("2025-06-02T14:45:00")

        async def send(payload: dict, source: DataSource, received_at_ms: int) -> None:
            event = normalizer.parse(RawMessage(payload=payload, source=source, stream_type=StreamType.KLINE,
                                                received_at_ms=received_at_ms))
            assert event is not None
            await callbacks[0](event)

        await send({"open_ms": first, "o": 10.0, "h": 11.0, "l": 9.0, "c": 10.5, "v": 10, "feed": "iex"},
                   DataSource.WEBSOCKET, first + MINUTE)
        await send({"open_ms": first, "o": 10.0, "h": 11.5, "l": 9.0, "c": 11.2, "v": 20, "feed": "iex"},
                   DataSource.WEBSOCKET, first + 2 * MINUTE)
        await send({"open_ms": second, "o": 11.2, "h": 11.4, "l": 11.0, "c": 11.3, "v": 5, "feed": "iex"},
                   DataSource.WEBSOCKET, second + MINUTE)
        assert stored == []
        assert all(not closed for *_, closed in published)

        # SIP's bar for the first bucket opens elsewhere and replaces the IEX bar.
        await send({"t": "2025-06-02T14:40:00Z", "o": 9.8, "h": 11.9, "l": 8.9, "c": 11.1, "v": 4000},
                   DataSource.PLUGIN, _ms("2025-06-02T15:01:00"))
        assert stored == [("data_manager_exchange_closed", first, 9.8, 11.9)]
        assert published[-1] == ("bar.closed", first, 9.8, True)
        key = SeriesKey("AAPL", "5m", exchange="alpaca", market_type="stock", **identity.to_dict())
        cached = {bar.time_ms: (bar.open, bar.high, bar.is_closed) for bar in manager.cache.get_latest(key, 5)}
        assert cached == {first: (9.8, 11.9, True), second: (11.2, 11.4, False)}

        # The newest bucket is still forming when its SIP bar arrives. SIP has
        # the same open but a lower high (an IEX trade was cancelled): the
        # stored final bar is SIP's, not the larger range of both.
        await send({"t": "2025-06-02T14:45:00Z", "o": 11.2, "h": 11.35, "l": 10.9, "c": 11.3, "v": 3000},
                   DataSource.PLUGIN, _ms("2025-06-02T15:06:00"))
        assert stored[-1] == ("data_manager_exchange_closed", second, 11.2, 11.35)
        latest = {bar.time_ms: (bar.high, bar.low, bar.volume, bar.is_closed)
                  for bar in manager.cache.get_latest(key, 5)}
        assert latest[second] == (11.35, 10.9, 3000.0, True)

    asyncio.run(_run())


# ── Round-2 review cases ────────────────────────────────────


def test_chart_batch_stream_admits_alpaca_stock_identities_on_live_intervals(monkeypatch) -> None:
    from dataclasses import replace

    from app.core import config as app_config
    from tests.test_kline_batch_stream import _BatchDataManager, _client

    # Main removed the switch (#757, #758): the batch stream is then always on.
    monkeypatch.setattr(app_config, "KLINE_BATCH_STREAM_ENABLED", True, raising=False)
    identity = identity_for_venue("xnas")
    item = dict(clientId="aapl", exchange="alpaca", market_type="stock", symbol="AAPL", intervals=["5m"],
                **identity.to_dict())
    dm = _BatchDataManager()
    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json(dict(action="subscribe", items=[item]))
        ack = ws.receive_json()
        assert ack["type"] == "subscription_ack" and ack["ok"], ack
        # Daily bars are history only.
        ws.send_json(dict(action="update", items=[{**item, "intervals": ["1d"]}]))
        assert ws.receive_json()["code"] == "series_identity_unsupported"
        # Another provider's or an unknown listing's identity is refused.
        other = {**item, "clientId": "other", **replace(identity, venue="xlon").to_dict()}
        ws.send_json(dict(action="subscribe", items=[other]))
        assert ws.receive_json()["code"] == "series_identity_unsupported"
    assert [(call["interval"], call["series_identity"]) for call in dm.ensure_calls] == [("5m", identity)]


def test_session_waits_for_queue_room_rather_than_dropping_sip_bars(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "QUEUE_SIZE", 2)

    async def _run() -> None:
        # A long outage: three sessions of 5m buckets to catch up.
        chart = _Chart(now="2025-06-02T14:50:30", sip=lambda start, end: (_sip_rows(start, end), False))
        await chart.session.start()
        chart.now_ms = _ms("2025-06-04T20:30:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: chart.session.snapshot()["sip_cursor_ms"] == _ms("2025-06-05T13:30:00"))
        from app.exchanges.plugins.alpaca.timeline import bar_open_ms

        regular = [row for row in _sip_rows(_ms("2025-06-02T14:30:00"), _ms("2025-06-04T19:55:00"))
                   if bar_open_ms("5m", row["t"]) is not None]
        assert len(regular) == 66 + 78 + 78
        await _until(lambda: len(chart.corrections()) == len(regular), timeout=5)
        assert chart.sip_reads == [(_ms("2025-06-02T14:30:00"), _ms("2025-06-04T19:55:00"))]
        await chart.session.stop()

    asyncio.run(_run())


def test_reconnect_refreshes_minutes_kept_from_the_dropped_connection() -> None:
    async def _run() -> None:
        rest = [_minute(_ms("2025-06-02T15:00:00"), v=150), _minute(_ms("2025-06-02T15:01:00"), v=100),
                _minute(_ms("2025-06-02T15:02:00"), v=10)]
        chart = _Chart(now="2025-06-02T15:00:10", iex_rows=[])
        await chart.session.start()
        chart.runtime.connect(1)
        await _until(lambda: len(chart.iex_reads) == 1)
        chart.runtime.bar(_minute(_ms("2025-06-02T15:00:00"), v=100), _ms("2025-06-02T15:01:01"))
        await _until(lambda: len(chart.live()) == 1)

        # Dropped before 15:00's late-trade update; back at 15:03.
        chart.iex_rows = rest
        chart.now_ms = _ms("2025-06-02T15:03:05")
        chart.runtime.connect(2)
        # The new connection's own bar for 15:02 is newer than REST's.
        chart.runtime.bar(_minute(_ms("2025-06-02T15:02:00"), v=40), _ms("2025-06-02T15:03:01"), generation=2)
        await _until(lambda: len(chart.live()) == 2)
        assert chart.live()[-1]["v"] == 150 + 100 + 40
        await chart.session.stop()

    asyncio.run(_run())


def test_runtime_reconnects_with_new_proxy_settings_instead_of_opening_a_second_socket(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        pool = AlpacaIexRuntimePool()
        first = IngestionConfig(alpaca_api_key_id=KEY_ID, alpaca_api_secret_key=SECRET, proxy_mode="custom",
                                http_proxy="http://127.0.0.1:7890", ws_reconnect_delay_initial=0.01,
                                ws_reconnect_delay_max=0.02)
        runtime = await pool.acquire(first)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await _until(lambda: listener.last() == "connected")
        # The user switches the proxy, then opens another chart.
        second = IngestionConfig(alpaca_api_key_id=KEY_ID, alpaca_api_secret_key=SECRET, proxy_mode="custom",
                                 http_proxy="http://127.0.0.1:7891", ws_reconnect_delay_initial=0.01,
                                 ws_reconnect_delay_max=0.02)
        assert await pool.acquire(second) is runtime
        await _until(lambda: len(server.calls) == 2 and listener.last() == "connected")
        assert [kwargs["proxy"] for _, kwargs in server.calls] == ["http://127.0.0.1:7890", "http://127.0.0.1:7891"]
        assert server.sockets[0].closed and pool.snapshot()["runtime_count"] == 1
        await pool.release(runtime)
        await pool.release(runtime)

    asyncio.run(_run())


def test_runtime_refuses_a_symbol_its_proxy_route_has_no_room_for(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        config = _pool_config(["alpaca"])
        config.proxy_routes[0]["max_ws_subscriptions"] = 1
        runtime = AlpacaIexRuntime(config)
        first, second = _Listener(), _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=first.bar, lifecycle_callback=first.state)
        await runtime.start()
        await _until(lambda: first.last() == "connected")
        with pytest.raises(RuntimeError, match="no room"):
            await runtime.subscribe(symbol="MSFT", bar_callback=second.bar, lifecycle_callback=second.state)
        assert server.sockets[0].sent[1:] == [{"action": "subscribe", "bars": ["AAPL"], "updatedBars": ["AAPL"]}]
        # AAPL still reconnects on the same route.
        server.sockets[0].drop()
        await _until(lambda: len(server.sockets) == 2 and first.last() == "connected")
        await runtime.close()

    asyncio.run(_run())


def test_runtime_uses_the_apps_own_system_proxy(monkeypatch) -> None:
    from app.data_engine.ingestion import transport as transport_module

    async def _run() -> None:
        monkeypatch.setattr(transport_module, "app_getenv",
                            lambda name, default=None: "http://127.0.0.1:8888" if name == "HTTPS_PROXY" else default)
        server = _Server(monkeypatch)
        runtime = AlpacaIexRuntime(KEYS)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.start()
        await _until(lambda: listener.last() == "connected")
        assert server.calls[0][1]["proxy"] == "http://127.0.0.1:8888"
        await runtime.close()

    asyncio.run(_run())


# ── Round-3 review cases ────────────────────────────────────


def test_runtime_counts_a_refused_subscription_as_a_failure(monkeypatch) -> None:
    class Refusing(_Socket):
        async def send(self, text: str) -> None:
            message = json.loads(text)
            if message["action"] == "subscribe":
                self.sent.append(message)
                self.push({"T": "error", "code": 409, "msg": "insufficient subscription"})
                return
            await super().send(text)

    async def _run() -> None:
        _Server(monkeypatch, *[Refusing] * 50)
        runtime = AlpacaIexRuntime(KEYS)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await runtime.start()
        await _until(lambda: listener.last() == "unhealthy")
        await runtime.close()
        assert "connected" not in [event.state for event in listener.states]

    asyncio.run(_run())


def test_runtime_reconnects_after_settings_change_the_config_in_place(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        pool = AlpacaIexRuntimePool()
        config = IngestionConfig(alpaca_api_key_id=KEY_ID, alpaca_api_secret_key=SECRET, proxy_mode="custom",
                                 http_proxy="http://127.0.0.1:7890", ws_reconnect_delay_initial=0.01,
                                 ws_reconnect_delay_max=0.02)
        runtime = await pool.acquire(config)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await _until(lambda: listener.last() == "connected")
        # Settings → Network Connection updates the shared config object.
        config.update(http_proxy="http://127.0.0.1:7891")
        assert await pool.acquire(config) is runtime
        await _until(lambda: len(server.calls) == 2 and listener.last() == "connected")
        assert server.calls[1][1]["proxy"] == "http://127.0.0.1:7891"
        await pool.release(runtime)
        await pool.release(runtime)

    asyncio.run(_run())


def test_runtime_checks_route_room_while_disconnected(monkeypatch) -> None:
    async def _run() -> None:
        config = _pool_config(["alpaca"])
        config.proxy_routes[0]["max_ws_subscriptions"] = 1
        runtime = AlpacaIexRuntime(config)  # not connected: no route lease
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        with pytest.raises(RuntimeError, match="no room"):
            await runtime.subscribe(symbol="MSFT", bar_callback=listener.bar, lifecycle_callback=listener.state)
        assert runtime.snapshot()["subscribed_symbols"] == 1

    asyncio.run(_run())


def test_session_moves_past_a_sip_row_without_a_usable_time(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        def sip(start, end):
            rows = _sip_rows(start, end)
            # Every read that reaches 14:40 has a timeless row just before it,
            # so a read starting at 14:40 settles nothing until the row is skipped.
            at = next((i for i, row in enumerate(rows) if row["t"] == "2025-06-02T14:40:00Z"), None)
            if at is not None:
                rows.insert(at, {"t": "not a time", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1})
            return rows, False

        chart = _Chart(now="2025-06-02T14:50:30", sip=sip)
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T15:06:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: len(chart.corrections()) == 4)
        assert chart.session.snapshot()["sip_cursor_ms"] == _ms("2025-06-02T14:50:00")
        assert [row["t"] for row in chart.corrections()] == [
            "2025-06-02T14:30:00Z", "2025-06-02T14:35:00Z", "2025-06-02T14:40:00Z", "2025-06-02T14:45:00Z"]
        await chart.session.stop()

    asyncio.run(_run())


# ── Round-4 review cases ────────────────────────────────────


def test_live_rest_reads_use_the_apps_own_system_proxy(monkeypatch) -> None:
    from app.data_engine.ingestion import transport as transport_module

    calls: list[object] = []

    async def fake_fetch(**kwargs):
        calls.append(kwargs["proxy"])
        return {"bars": {"AAPL": []}}

    monkeypatch.setattr(transport_module, "app_getenv",
                        lambda name, default=None: "http://127.0.0.1:8888" if name == "HTTPS_PROXY" else default)
    monkeypatch.setattr(session_module, "fetch_catalog_json", fake_fetch)

    async def _run() -> None:
        start, end = _ms("2025-06-02T14:30:00"), _ms("2025-06-02T14:45:00")
        # System mode leaves http_proxy empty; the app's own .env supplies the proxy.
        await session_module.fetch_iex_minutes(KEYS, "AAPL", start, end)
        await session_module.fetch_sip_bars(KEYS, _descriptor("5m"), start, end)
        # Pool mode: catalog requests choose their route themselves.
        await session_module.fetch_sip_bars(_pool_config(["alpaca"]), _descriptor("5m"), start, end)

    asyncio.run(_run())
    assert calls == ["http://127.0.0.1:8888", "http://127.0.0.1:8888", None]


def test_pool_drops_the_reference_of_a_cancelled_start(monkeypatch) -> None:
    async def _run() -> None:
        _Server(monkeypatch)
        pool = AlpacaIexRuntimePool()
        first = await pool.acquire(KEYS)
        entered, hold = asyncio.Event(), asyncio.Event()

        async def slow_reconfigure(config) -> None:
            entered.set()
            await hold.wait()

        monkeypatch.setattr(first, "reconfigure", slow_reconfigure)
        second = asyncio.create_task(pool.acquire(KEYS))
        await entered.wait()
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        # Only the first chart holds the runtime: releasing it closes the socket.
        await pool.release(first)
        assert pool.snapshot()["runtime_count"] == 0
        assert first._run_task is None and not first._running

    asyncio.run(_run())


# ── Round-5 review cases ────────────────────────────────────


def test_runtime_redials_when_settings_change_during_a_dial(monkeypatch) -> None:
    async def _run() -> None:
        server = _Server(monkeypatch)
        dialing, release = asyncio.Event(), asyncio.Event()
        plain = stream_module.connect

        async def slow_first_dial(uri, **kwargs):
            if not server.calls:
                dialing.set()
                await release.wait()
            return await plain(uri, **kwargs)

        monkeypatch.setattr(stream_module, "connect", slow_first_dial)
        pool = AlpacaIexRuntimePool()
        config = IngestionConfig(alpaca_api_key_id=KEY_ID, alpaca_api_secret_key=SECRET, proxy_mode="custom",
                                 http_proxy="http://127.0.0.1:7890", ws_reconnect_delay_initial=0.01,
                                 ws_reconnect_delay_max=0.02)
        runtime = await pool.acquire(config)
        listener = _Listener()
        await runtime.subscribe(symbol="AAPL", bar_callback=listener.bar, lifecycle_callback=listener.state)
        await dialing.wait()
        # The proxy changes and another chart opens while the first dial is out.
        config.update(http_proxy="http://127.0.0.1:7891")
        assert await pool.acquire(config) is runtime
        release.set()
        await _until(lambda: listener.last() == "connected")
        assert [kwargs["proxy"] for _, kwargs in server.calls] == ["http://127.0.0.1:7890", "http://127.0.0.1:7891"]
        assert runtime.snapshot()["consecutive_failures"] == 0
        await pool.release(runtime)
        await pool.release(runtime)

    asyncio.run(_run())


def test_session_retries_a_sip_reply_without_bars(monkeypatch) -> None:
    replies = [{"message": "upstream busy"}, {"bars": {"AAPL": []}, "next_page_token": None}]

    async def fake_fetch(**kwargs):
        return replies.pop(0)

    monkeypatch.setattr(session_module, "fetch_catalog_json", fake_fetch)

    async def _run() -> None:
        start, end = _ms("2025-06-02T14:30:00"), _ms("2025-06-02T14:45:00")
        with pytest.raises(ValueError, match="object with bars"):
            await session_module.fetch_sip_bars(KEYS, _descriptor("5m"), start, end)
        assert await session_module.fetch_sip_bars(KEYS, _descriptor("5m"), start, end) == ([], False)

    asyncio.run(_run())


# ── GitHub review cases ─────────────────────────────────────


def test_session_retries_a_failed_iex_read_on_connect(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "SEED_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        rest = [_minute(_ms("2025-06-02T14:40:00") + index * MINUTE) for index in range(20)]
        chart = _Chart(now="2025-06-02T15:00:10", iex_rows=rest)
        replies: list[object] = [RuntimeError("timeout"), {"message": "proxy status page"}]

        async def flaky(config, symbol, start_ms, end_ms):
            if replies:
                reply = replies.pop(0)
                if isinstance(reply, BaseException):
                    raise reply

                async def status_page(**kwargs):
                    return reply

                monkeypatch.setattr(session_module, "fetch_catalog_json", status_page)
                return await session_module.fetch_iex_minutes(config, symbol, start_ms, end_ms)
            return await chart._fetch_minutes(config, symbol, start_ms, end_ms)

        chart.session._fetch_minutes = flaky
        await chart.session.start()
        chart.runtime.connect(1)
        await _until(lambda: len(chart.live()) == 4)
        assert [bar["open_ms"] for bar in chart.live()][0] == _ms("2025-06-02T14:40:00")
        assert chart.session.snapshot()["metrics"]["counters"]["seed_failures"] == 2
        await chart.session.stop()

    asyncio.run(_run())


def test_session_keeps_delivering_after_one_event_is_refused() -> None:
    async def _run() -> None:
        chart = _Chart(now="2025-06-02T15:00:10")
        seen: list[RawMessage] = []

        async def refusing(message: RawMessage) -> None:
            if not seen:
                seen.append(message)
                raise RuntimeError("delivery journal is at capacity")
            seen.append(message)

        chart.session.on_message(refusing)
        await chart.session.start()
        chart.runtime.connect(1)
        chart.runtime.bar(_minute(_ms("2025-06-02T14:55:00")), _ms("2025-06-02T14:56:01"))
        await _until(lambda: len(seen) == 1)
        chart.runtime.bar(_minute(_ms("2025-06-02T15:00:00")), _ms("2025-06-02T15:01:01"))
        await _until(lambda: len(seen) == 2)
        assert chart.session.snapshot()["metrics"]["counters"]["delivery_failures"] == 1
        await chart.session.stop()

    asyncio.run(_run())


def test_session_releases_live_bars_when_the_iex_read_hangs(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "SEED_DEADLINE_SECONDS", 0.2)

    async def _run() -> None:
        chart = _Chart(now="2025-06-02T15:00:10")

        async def hangs(config, symbol, start_ms, end_ms):
            await asyncio.Event().wait()

        chart.session._fetch_minutes = hangs
        await chart.session.start()
        chart.runtime.bar(_minute(_ms("2025-06-02T14:59:00"), c=12.34), _ms("2025-06-02T15:00:02"))
        chart.runtime.connect(1)
        # The socket works while REST hangs: its bars go out after the deadline.
        await _until(lambda: len(chart.live()) == 1)
        assert chart.live()[0]["c"] == 12.34
        await chart.session.stop()

    asyncio.run(_run())


def test_seed_deadline_runs_across_reconnects(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "SEED_DEADLINE_SECONDS", 0.3)

    async def _run() -> None:
        chart = _Chart(now="2025-06-02T15:00:10")

        async def hangs(config, symbol, start_ms, end_ms):
            await asyncio.Event().wait()

        chart.session._fetch_minutes = hangs
        await chart.session.start()
        chart.runtime.bar(_minute(_ms("2025-06-02T14:59:00"), c=12.34), _ms("2025-06-02T15:00:02"))
        loop = asyncio.get_running_loop()
        started = loop.time()
        # The socket reconnects every 0.1 s, each time before the deadline.
        for generation in range(1, 6):
            chart.runtime.connect(generation)
            if chart.live():
                break
            await asyncio.sleep(0.1)
        await _until(lambda: len(chart.live()) == 1)
        # Restarting the deadline per reconnect would release no earlier than 0.7 s.
        assert loop.time() - started < 0.6
        await chart.session.stop()

    asyncio.run(_run())


def test_seed_gives_up_at_once_when_the_rate_limit_outlasts_the_deadline(monkeypatch) -> None:
    from app.exchanges.rate_limits import RateLimitAdmission, RateLimitDeferred

    async def _run() -> None:
        chart = _Chart(now="2025-06-02T15:00:10")
        reads: list[int] = []

        async def deferred(config, symbol, start_ms, end_ms):
            reads.append(1)
            raise RateLimitDeferred(RateLimitAdmission(
                allowed=False, bucket_key="alpaca:rest", cost=1, reason="429", retry_after_seconds=60.0,
                retry_at_monotonic=None, retry_at_ms=None, rule_name="alpaca_rest"))

        chart.session._fetch_minutes = deferred
        await chart.session.start()
        chart.runtime.bar(_minute(_ms("2025-06-02T14:59:00"), c=12.34), _ms("2025-06-02T15:00:02"))
        chart.runtime.connect(1)
        # A 60 s wait cannot fit in the 30 s deadline: the bar goes out now.
        await _until(lambda: len(chart.live()) == 1, timeout=1.0)
        assert reads == [1]
        await chart.session.stop()

    asyncio.run(_run())


def test_reconnect_seed_gets_its_own_deadline_when_no_bar_waits(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "SEED_DEADLINE_SECONDS", 0.3)

    async def _run() -> None:
        rest = [_minute(_ms("2025-06-02T14:40:00") + index * MINUTE) for index in range(20)]
        chart = _Chart(now="2025-06-02T15:00:10", iex_rows=rest)
        healthy = False

        async def recovering(config, symbol, start_ms, end_ms):
            if not healthy:
                await asyncio.Event().wait()
            await asyncio.sleep(0.1)
            return await chart._fetch_minutes(config, symbol, start_ms, end_ms)

        chart.session._fetch_minutes = recovering
        await chart.session.start()
        chart.runtime.connect(1)
        await asyncio.sleep(0.25)
        # REST recovers and the socket reconnects just before the first read's
        # deadline; no live bar was waiting, so the new read has its own 0.3 s.
        healthy = True
        chart.runtime.connect(2)
        await _until(lambda: len(chart.live()) == 4)
        assert chart.live()[0]["open_ms"] == _ms("2025-06-02T14:40:00")
        await chart.session.stop()

    asyncio.run(_run())


def test_seed_deadline_lets_the_request_finish_for_the_rate_limiter(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "SEED_DEADLINE_SECONDS", 0.2)

    async def _run() -> None:
        chart = _Chart(now="2025-06-02T15:00:10")
        finished: list[str] = []

        async def slow_429(config, symbol, start_ms, end_ms):
            try:
                await asyncio.sleep(0.4)  # headers arrived; the body is slow
            except asyncio.CancelledError:
                finished.append("cancelled")
                raise
            finished.append("recorded")  # fetch_catalog_json records the cooldown here
            raise RuntimeError("Alpaca HTTP 429")

        chart.session._fetch_minutes = slow_429
        await chart.session.start()
        chart.runtime.bar(_minute(_ms("2025-06-02T14:59:00"), c=12.34), _ms("2025-06-02T15:00:02"))
        chart.runtime.connect(1)
        await _until(lambda: len(chart.live()) == 1)
        assert finished == []
        await _until(lambda: finished == ["recorded"])
        await chart.session.stop()

    asyncio.run(_run())


def test_sip_catch_up_leaves_queue_room_for_live_bars(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "QUEUE_SIZE", 4)

    async def _run() -> None:
        chart = _Chart(now="2025-06-02T14:50:30", sip=lambda start, end: (_sip_rows(start, end), False))
        gate = asyncio.Event()
        delivered: list[RawMessage] = []

        async def slow(message: RawMessage) -> None:
            await gate.wait()
            delivered.append(message)

        chart.session.on_message(slow)
        await chart.session.start()
        chart.runtime.connect(1)
        await _until(lambda: len(chart.iex_reads) == 1)
        # Two days of SIP catch-up while delivery is stalled.
        chart.now_ms = _ms("2025-06-04T19:00:30")
        chart.session._confirm_wakeup.set()
        # Corrections have taken their share (one stalled in delivery, one queued).
        await _until(lambda: chart.session._correction_room.locked() and chart.session.snapshot()["queue_size"] >= 1)
        await asyncio.sleep(0.05)
        # A live bar during the catch-up still fits.
        chart.runtime.bar(_minute(_ms("2025-06-04T18:59:00"), c=42.0), _ms("2025-06-04T19:00:01"))
        assert "raw_queue_overflows" not in chart.session.snapshot()["metrics"]["counters"]
        gate.set()
        await _until(lambda: any(m.source == DataSource.WEBSOCKET and m.payload["c"] == 42.0 for m in delivered),
                     timeout=5)
        await chart.session.stop()

    asyncio.run(_run())


# ── D7b2: 1h, 2h and 4h on the session grid ─────────────────


from app.exchanges.plugins.alpaca.built_bars import combine_rows  # noqa: E402


def _sip_half_hours(start_ms: int, end_ms: int, *, skip=()) -> list[dict]:
    """SIP's 30m bars from start_ms to end_ms (inclusive), extended hours included."""
    rows = []
    for index, open_ms in enumerate(range(start_ms, end_ms + 1, 30 * MINUTE)):
        if open_ms in skip:
            continue
        rows.append({"t": _t(open_ms), "o": 30.0 + index, "h": 31.0 + index, "l": 29.0 + index,
                     "c": 30.5 + index, "v": 1000 + index, "n": 10, "vw": 30.2 + index})
    return rows


def test_hourly_session_buckets_open_at_the_session_open_and_end_at_the_close() -> None:
    async def _run() -> None:
        # 11:00 New York (EDT): the 9:30 bucket is readable from SIP, 10:30 is not.
        rest = [_minute(_ms("2025-06-02T14:30:00") + index * MINUTE, v=1) for index in range(30)]
        chart = _Chart("1h", now="2025-06-02T15:00:10", iex_rows=rest)
        await chart.session.start()
        chart.runtime.connect(1)
        await _until(lambda: len(chart.live()) == 1)
        assert chart.iex_reads == [(_ms("2025-06-02T14:30:00"), _ms("2025-06-02T15:00:10"))]
        first = chart.live()[0]
        assert (first["open_ms"], first["v"]) == (_ms("2025-06-02T14:30:00"), 30)
        # 11:29 is still the 10:30 bucket; 11:30 opens the next one.
        chart.runtime.bar(_minute(_ms("2025-06-02T15:29:00"), v=5), _ms("2025-06-02T15:30:01"))
        chart.runtime.bar(_minute(_ms("2025-06-02T15:30:00"), v=7), _ms("2025-06-02T15:31:01"))
        await _until(lambda: len(chart.live()) == 3)
        assert [(bar["open_ms"], bar["v"]) for bar in chart.live()[1:]] == [
            (_ms("2025-06-02T14:30:00"), 35), (_ms("2025-06-02T15:30:00"), 7)]
        event = chart.parse(chart.messages[-1])
        assert (event.data["open_time"], event.data["close_time"]) == (
            _ms("2025-06-02T15:30:00"), _ms("2025-06-02T16:30:00") - 1)
        await chart.session.stop()

        # 15:45: the last bucket of the day ends at the 16:00 close.
        late = _Chart("1h", now="2025-06-02T19:45:10",
                      iex_rows=[_minute(_ms("2025-06-02T19:30:00") + index * MINUTE) for index in range(15)])
        await late.session.start()
        late.runtime.connect(1)
        await _until(lambda: len(late.live()) == 1)
        # After the close the stream's bars are extended hours: never sent.
        late.runtime.bar(_minute(_ms("2025-06-02T20:05:00")), _ms("2025-06-02T20:06:00"))
        event = late.parse(late.messages[-1])
        assert (event.data["open_time"], event.data["close_time"]) == (
            _ms("2025-06-02T19:30:00"), _ms("2025-06-02T20:00:00") - 1)
        assert len(late.live()) == 1
        await late.session.stop()

    asyncio.run(_run())


def test_sip_replaces_an_hourly_bucket_with_the_bar_built_from_its_half_hours() -> None:
    async def _run() -> None:
        reads: list[tuple[int, int]] = []

        def sip(start, end):
            reads.append((start, end))
            # The two half hours of each bucket, and 8:00–9:30 pre-market rows.
            return _sip_half_hours(start - 90 * MINUTE, end + 30 * MINUTE), False

        chart = _Chart("1h", now="2025-06-02T15:00:10", sip=sip)
        await chart.session.start()
        assert chart.session.snapshot()["sip_cursor_ms"] == _ms("2025-06-02T14:30:00")
        # 12:00 New York: the 10:30 bucket (14:30–15:30 UTC) is readable.
        chart.now_ms = _ms("2025-06-02T16:00:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: len(chart.corrections()) == 1)
        assert reads == [(_ms("2025-06-02T14:30:00"), _ms("2025-06-02T14:30:00"))]
        built = chart.corrections()[0]
        # Rows 3 and 4 of the read: 14:30 and 15:00 UTC.
        assert (built["open_ms"], built["o"], built["h"], built["l"], built["c"], built["v"]) == (
            _ms("2025-06-02T14:30:00"), 33.0, 35.0, 32.0, 34.5, 1003 + 1004)
        event = chart.parse(chart.messages[-1])
        assert event.data["is_closed"] and event.data["authoritative_close"]
        assert event.data["close_time"] == _ms("2025-06-02T15:30:00") - 1
        assert chart.session.snapshot()["sip_cursor_ms"] == _ms("2025-06-02T15:30:00")
        await chart.session.stop()

    asyncio.run(_run())


def test_a_cut_short_or_broken_sip_page_never_sends_a_partial_hourly_bucket(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        first = _ms("2025-06-02T13:30:00")
        pages: list[tuple[list[dict], bool]] = [
            # Cut short after the 10:30 bucket's first half hour.
            (_sip_half_hours(first, first + 90 * MINUTE), True),
            # A row without a usable time in the 10:30 bucket.
            (_sip_half_hours(first + HOUR_MS, first + 90 * MINUTE)[:1] + [{"t": "not a time"}], False),
            (_sip_half_hours(first + HOUR_MS, first + 3 * HOUR_MS), False),
        ]
        chart = _Chart("1h", now="2025-06-02T14:00:10", sip=lambda start, end: pages.pop(0))
        await chart.session.start()
        assert chart.session.snapshot()["sip_cursor_ms"] == first
        chart.now_ms = _ms("2025-06-02T17:00:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: not pages and len(chart.corrections()) >= 3)
        opens = [row["open_ms"] for row in chart.corrections()]
        # 9:30 from the cut page; 10:30 only once whole, never from the half hour before the bad row.
        assert opens[:2] == [first, first + HOUR_MS]
        assert chart.corrections()[1]["v"] == 1000 + 1001
        await chart.session.stop()

    asyncio.run(_run())


def _from(rows: list[dict]):
    """A fake SIP read of ``rows`` from its start on (rows without a usable time stay in place)."""
    def read(start, end):
        kept, keep = [], False
        for row in rows:
            try:
                keep = _ms(row["t"][:-1]) >= start
            except ValueError:
                pass
            if keep:
                kept.append(dict(row))
        return kept, False
    return read


@pytest.mark.parametrize(("position", "sent"), [
    # Inside the 10:30 bucket: 9:30 goes before the skip, 11:30 after it.
    (3, [0, 2]),
    # Between 9:30 and 10:30: it may belong to either, so neither is sent.
    (2, [2]),
])
def test_a_skipped_bad_sip_row_withholds_its_hourly_bucket_and_keeps_the_others(monkeypatch, position, sent) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        first = _ms("2025-06-02T13:30:00")
        half_hours = _sip_half_hours(first, first + 150 * MINUTE)
        # A row without a usable time, in every read.
        rows = half_hours[:position] + [{"t": "not a time"}] + half_hours[position:]
        chart = _Chart("1h", now="2025-06-02T14:00:10", sip=_from(rows))
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T17:00:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: chart.session.snapshot()["sip_cursor_ms"] == first + 3 * HOUR_MS
                     and len(chart.corrections()) >= len(sent))
        # Skipped after the third read; a bucket that may lack a half hour is never sent.
        assert [row["open_ms"] for row in chart.corrections()] == [first + index * HOUR_MS for index in sent]
        assert chart.corrections()[-1]["v"] == 1004 + 1005
        assert len(chart.sip_reads) == session_module.CONFIRM_REJECT_LIMIT
        await chart.session.stop()

    asyncio.run(_run())


def test_a_bad_time_and_a_bad_bar_are_counted_apart(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        first = _ms("2025-06-02T13:30:00")
        half_hours = _sip_half_hours(first, first + 150 * MINUTE)
        half_hours[0]["v"] = -1  # the 9:30 bar the normalizer rejects
        # A row without a usable time inside 11:30.
        rows = half_hours[:5] + [{"t": "not a time"}] + half_hours[5:]
        chart = _Chart("1h", now="2025-06-02T14:00:10", sip=_from(rows))
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T17:00:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: chart.session.snapshot()["sip_cursor_ms"] == first + 3 * HOUR_MS
                     and len(chart.corrections()) >= 1)
        # Each is skipped after its third read; 10:30 between them is sent.
        assert [row["open_ms"] for row in chart.corrections()] == [first + HOUR_MS]
        assert len(chart.sip_reads) == session_module.CONFIRM_REJECT_LIMIT
        await chart.session.stop()

    asyncio.run(_run())


def test_bad_times_in_two_hourly_buckets_do_not_reset_each_other(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        first = _ms("2025-06-02T13:30:00")
        half_hours = _sip_half_hours(first, first + 210 * MINUTE)
        # Between 9:30 and 10:30, and between 10:30 and 11:30.
        rows = half_hours[:2] + [{"t": "bad 1"}] + half_hours[2:4] + [{"t": "bad 2"}] + half_hours[4:]
        chart = _Chart("1h", now="2025-06-02T14:00:10", sip=_from(rows))
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T18:00:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: chart.session.snapshot()["sip_cursor_ms"] == first + 4 * HOUR_MS
                     and len(chart.corrections()) >= 1)
        # Each is skipped after its own third read; only 12:30 is surely whole.
        assert [row["open_ms"] for row in chart.corrections()] == [first + 3 * HOUR_MS]
        assert chart.corrections()[0]["v"] == 1006 + 1007
        assert len(chart.sip_reads) == 2 * session_module.CONFIRM_REJECT_LIMIT - 1
        await chart.session.stop()

    asyncio.run(_run())


def test_a_skipped_bad_row_on_short_sip_pages_still_moves_the_cursor(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)
    first = _ms("2025-06-02T13:30:00")
    half_hours = _sip_half_hours(first, first + 150 * MINUTE)
    rows = half_hours[:1] + [{"t": "not a time"}] + half_hours[1:]

    async def fake_fetch(**kwargs):
        # Two rows a page, from the request's start (as _from keeps them).
        params = kwargs["params"]
        kept = _from(rows)(_ms(params["start"][:-5]), 0)[0]
        kept = [row for row in kept if "not" in row["t"] or _ms(row["t"][:-1]) <= _ms(params["end"][:-5])]
        offset = int(params.get("page_token", "p0")[1:])
        token = f"p{offset + 2}" if offset + 2 < len(kept) else None
        return {"bars": {"AAPL": kept[offset:offset + 2]}, "next_page_token": token}

    monkeypatch.setattr(session_module, "fetch_catalog_json", fake_fetch)

    async def _run() -> None:
        chart = _Chart("1h", now="2025-06-02T14:00:10")
        chart.session._fetch_sip = session_module.fetch_sip_bars
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T17:00:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: chart.session.snapshot()["sip_cursor_ms"] == first + 3 * HOUR_MS
                     and len(chart.corrections()) >= 2)
        # 9:30 (it may lack the bad row) is left out but settled; the rest follow.
        assert [row["open_ms"] for row in chart.corrections()] == [first + HOUR_MS, first + 2 * HOUR_MS]
        await chart.session.stop()

    asyncio.run(_run())


def test_two_bad_rows_of_one_hourly_bucket_count_apart(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "CONFIRM_RETRY_SECONDS", 0.01)

    async def _run() -> None:
        first = _ms("2025-06-02T13:30:00")
        half_hours = _sip_half_hours(first, first + 150 * MINUTE)
        replies = [
            # Twice a bad row after 9:30, then one after 10:00, then none.
            half_hours[:1] + [{"t": "bad"}] + half_hours[1:],
            half_hours[:1] + [{"t": "bad"}] + half_hours[1:],
            half_hours[:2] + [{"t": "bad"}] + half_hours[2:],
        ]
        chart = _Chart("1h", now="2025-06-02T14:00:10",
                       sip=lambda start, end: (replies.pop(0) if replies else list(half_hours), False))
        await chart.session.start()
        chart.now_ms = _ms("2025-06-02T17:00:00")
        chart.session._confirm_wakeup.set()
        await _until(lambda: len(chart.corrections()) >= 3)
        # The second bad row is not skipped on the first one's count: 9:30 is sent whole.
        assert [row["open_ms"] for row in chart.corrections()] == [first, first + HOUR_MS, first + 2 * HOUR_MS]
        assert chart.corrections()[0]["v"] == 1000 + 1001
        await chart.session.stop()

    asyncio.run(_run())


def test_sip_pages_are_followed_until_an_hourly_bucket_is_whole(monkeypatch) -> None:
    first = _ms("2025-06-02T13:30:00")
    half_hours = _sip_half_hours(first, first + 150 * MINUTE)
    calls: list[dict] = []

    def serve(replies):
        async def fake_fetch(**kwargs):
            calls.append(kwargs["params"])
            return replies.pop(0)
        monkeypatch.setattr(session_module, "fetch_catalog_json", fake_fetch)

    async def _run() -> None:
        start, end = first, first + 2 * HOUR_MS
        # Cut short inside the 9:30 bucket, then inside 10:30: two pages hold a whole bucket.
        serve([{"bars": {"AAPL": half_hours[:1]}, "next_page_token": "p2"},
               {"bars": {"AAPL": half_hours[1:3]}, "next_page_token": "p3"},
               {"bars": {"AAPL": half_hours[3:]}, "next_page_token": None}])
        rows, cut_short = await session_module.fetch_sip_bars(KEYS, _descriptor("1h"), start, end)
        assert rows == half_hours[:3] and cut_short
        assert ["page_token" in params for params in calls] == [False, True]
        assert calls[1]["page_token"] == "p2"
        # A native interval is never followed.
        calls.clear()
        serve([{"bars": {"AAPL": half_hours[:1]}, "next_page_token": "p2"}])
        assert await session_module.fetch_sip_bars(KEYS, _descriptor("30m"), start, end) == (half_hours[:1], True)
        assert len(calls) == 1
        # Pages that never leave one bucket stop after SIP_FOLLOW_PAGES more.
        calls.clear()
        serve([{"bars": {"AAPL": []}, "next_page_token": f"p{index}"} for index in range(10)])
        assert await session_module.fetch_sip_bars(KEYS, _descriptor("4h"), start, end) == ([], True)
        assert len(calls) == 1 + session_module.SIP_FOLLOW_PAGES
        # A continuation whose rows are not an array fails the read, never ends the range.
        serve([{"bars": {"AAPL": half_hours[:1]}, "next_page_token": "p2"},
               {"bars": {"AAPL": {}}, "next_page_token": None}])
        with pytest.raises(ValueError, match="must be an array"):
            await session_module.fetch_sip_bars(KEYS, _descriptor("1h"), start, end)

    asyncio.run(_run())


def test_data_manager_buckets_live_hourly_alpaca_bars_on_the_session_grid(monkeypatch, tmp_path) -> None:
    from app.data_engine.bar_aggregator.time_bucket import SessionBucketCalculator
    from app.data_engine.data_manager import DataManager
    from app.data_engine.data_manager import aggregator_bridge
    from tests.test_identity_history_planning import _policy

    async def _run() -> None:
        published: list[tuple[str, int, float, bool]] = []
        publish = aggregator_bridge.AggregatorBridge._publish

        async def spy_publish(self, event):
            if event.bar is not None:
                published.append((event.event_type.value, event.bar.time_ms, event.bar.high, event.bar.is_closed))
            return await publish(self, event)

        monkeypatch.setattr(aggregator_bridge.AggregatorBridge, "_publish", spy_publish)
        callbacks = []

        class _Handle:
            async def stop(self) -> None:
                pass

        class _Factory:
            async def start(self, symbol, interval, on_market_event, exchange="binance", market_type="spot",
                            on_gap=None):
                callbacks.append(on_market_event)
                return _Handle()

        identity = identity_for_venue("xnas")
        normalizer = AlpacaNormalizer(KEYS, _descriptor("1h"))
        manager = DataManager()
        manager.set_history_policy(_policy(tmp_path))
        manager.set_ingestion_factory(_Factory())
        manager._started = True
        await manager.ensure_stream("AAPL", "1h", exchange="alpaca", market_type="stock",
                                    series_identity=identity, consumer_id="test:alpaca-hourly")
        pipeline = manager.bar_aggregator._pipelines[manager.bar_aggregator._pipeline_key("1h", "alpaca", identity)]
        assert isinstance(pipeline.time_bucket._custom_calculator, SessionBucketCalculator)

        async def send(payload: dict, source: DataSource, received_at_ms: int) -> None:
            event = normalizer.parse(RawMessage(payload=payload, source=source, stream_type=StreamType.KLINE,
                                                received_at_ms=received_at_ms))
            assert event is not None
            await callbacks[0](event)

        ten_thirty = _ms("2025-06-02T14:30:00")
        await send({"open_ms": ten_thirty, "o": 10.0, "h": 11.0, "l": 9.0, "c": 10.5, "v": 10, "feed": "iex"},
                   DataSource.WEBSOCKET, ten_thirty + MINUTE)
        # On the UTC grid this bar would have opened a 14:00 bucket.
        assert published[-1][:2] == ("bar.created", ten_thirty)
        await send({"open_ms": ten_thirty, "o": 10.0, "h": 11.5, "l": 9.0, "c": 10.7, "v": 20, "feed": "iex"},
                   DataSource.WEBSOCKET, ten_thirty + 40 * MINUTE)
        assert published[-1][:2] == ("bar.updated", ten_thirty)
        # SIP's bar, built from the two half hours, closes it.
        await send(combine_rows(ten_thirty, _sip_half_hours(ten_thirty, ten_thirty + 30 * MINUTE)),
                   DataSource.PLUGIN, _ms("2025-06-02T15:47:00"))
        assert published[-1] == ("bar.closed", ten_thirty, 32.0, True)

    asyncio.run(_run())
