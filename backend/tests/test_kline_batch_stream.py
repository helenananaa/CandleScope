from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.stream import router as stream_router
from app.core import config
from app.data_engine.bar_basis import GATE_INVERSE_CONTRACTS
from app.data_engine.data_manager.models import (
    BarData,
    DataEvent,
    DataEventType,
    SeriesKey,
    StreamInfo,
    StreamStatus,
)
from app.data_engine.interval_resolution import (
    IntervalPurpose,
    IntervalResolutionError,
    IntervalResolutionErrorCode,
)


class _BatchDataManager:
    def __init__(
        self,
        *,
        fail_interval: str | None = None,
        emit: bool = False,
        ensure_delay: float = 0,
    ) -> None:
        self.fail_interval = fail_interval
        self.emit = emit
        self.ensure_delay = ensure_delay
        self.ensure_active = 0
        self.ensure_max_active = 0
        self.ensure_calls: list[dict] = []
        self.release_calls: list[dict] = []
        self.subscribe_calls: list[dict] = []
        self.unsubscribed: list[object] = []

    async def ensure_stream(self, symbol: str, interval: str, **kwargs):
        self.ensure_calls.append({"symbol": symbol, "interval": interval, **kwargs})
        self.ensure_active += 1
        self.ensure_max_active = max(self.ensure_max_active, self.ensure_active)
        try:
            if self.ensure_delay:
                await asyncio.sleep(self.ensure_delay)
            if interval == self.fail_interval:
                raise IntervalResolutionError(
                    IntervalResolutionErrorCode.NO_EXACT_BASE,
                    f"cannot reconstruct {interval}",
                    exchange=kwargs["exchange"],
                    market_type=kwargs["market_type"],
                    interval=interval,
                    purpose=IntervalPurpose.REALTIME,
                )
            return None
        finally:
            self.ensure_active -= 1

    async def release_stream(self, symbol: str, interval: str, **kwargs) -> None:
        self.release_calls.append({"symbol": symbol, "interval": interval, **kwargs})

    def subscribe(self, *, callback, symbol, interval, exchange, market_type, event_types,
                  on_recovery=None, series_identity=None):
        handle = object()
        self.subscribe_calls.append({
            "callback": callback,
            "symbol": symbol,
            "interval": interval,
            "exchange": exchange,
            "market_type": market_type,
            "event_types": event_types,
            "handle": handle,
            **({"series_identity": series_identity} if series_identity else {}),
        })
        if self.emit:
            async def _emit() -> None:
                await asyncio.sleep(0)
                await callback(DataEvent(
                    event_type=DataEventType.BAR_AMENDED,
                    key=SeriesKey.create(
                        symbol,
                        interval,
                        exchange=exchange,
                        market_type=market_type,
                        identity=series_identity,
                    ),
                    bar=BarData(
                        time=1_700_000_000,
                        open=1,
                        high=2,
                        low=0.5,
                        close=1.5,
                        volume=10,
                    ),
                ))
            asyncio.create_task(_emit())
        return handle

    def unsubscribe(self, handle: object) -> None:
        self.unsubscribed.append(handle)

    async def subscribe_async(self, **kwargs):
        return self.subscribe(**kwargs)

    async def unsubscribe_async(self, handle: object) -> None:
        self.unsubscribe(handle)


def _client(dm: _BatchDataManager) -> TestClient:
    app = FastAPI()
    app.include_router(stream_router, prefix="/api/v1")
    app.state.data_manager = dm
    return TestClient(app)


def test_batch_stream_preserves_contract_volume_identity():
    dm = _BatchDataManager(emit=True)
    item = dict(clientId="gate", exchange="gate", market_type="swap.inverse",
                symbol="BTC/USD:BTC", intervals=["5m"], **GATE_INVERSE_CONTRACTS.to_dict())
    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_json(dict(action="subscribe", items=[item]))
        messages = [ws.receive_json(), ws.receive_json()]
        by_type = {message["type"]: message for message in messages}
        assert by_type["subscription_ack"]["ok"]
        assert by_type["subscription_ack"]["volume_semantics"] == "contract_count"
        assert by_type["kline"]["volume_semantics"] == "contract_count"
        assert by_type["kline"]["data"]["volume"] == 10
        ws.send_json(dict(action="update", items=[{**item, "intervals": ["10m"]}]))
        failure = ws.receive_json()
        assert failure["code"] == "series_identity_unsupported"
    for calls in (dm.ensure_calls, dm.subscribe_calls, dm.release_calls):
        assert [call["series_identity"] for call in calls] == [GATE_INVERSE_CONTRACTS]


def test_cancelled_asgi_scope_drains_all_streams_before_unregistering() -> None:
    # Keep a cancellation regression bounded even if a future change spins at
    # AnyIO's cancelled checkpoints instead of letting owned cleanup run.
    script = '''
import asyncio
from types import SimpleNamespace
import anyio
from app.api.v1.stream_kline_batch import KlineBatchConnection, KlineBatchLimits, _BatchSubscription
events = []
class Manager:
    async def unsubscribe_async(self, handle):
        await asyncio.sleep(.01)
        events.append(("unsubscribe", handle))
    async def release_stream(self, symbol, interval, **kwargs):
        await asyncio.sleep(.01)
        events.append(("release", interval))
async def main():
    connection = KlineBatchConnection(SimpleNamespace(), Manager(), limits=KlineBatchLimits.from_config())
    for index in range(2):
        connection.subscriptions[str(index)] = _BatchSubscription(
            client_id=str(index), exchange="binance", market_type="spot", symbol="BTCUSDT",
            consumer_id=str(index), handles={"1m": index})
    with anyio.CancelScope() as scope:
        scope.cancel()
        await connection.close()
    assert scope.cancel_called and not connection.subscriptions
    assert events == [("unsubscribe", 0), ("release", "1m"), ("unsubscribe", 1), ("release", "1m")], events
asyncio.run(asyncio.wait_for(main(), timeout=2))
'''
    subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True,
        # Cold imports share the developer machine with other test processes.
        # Bound cleanup itself above; retain an outer guard for a spinning loop.
        cwd=os.path.dirname(os.path.dirname(__file__)), timeout=30,
    )


def _item(client_id: str, symbol: str, intervals: list[str]) -> dict:
    return {
        "clientId": client_id,
        "exchange": "binance",
        "marketType": "spot",
        "symbol": symbol,
        "intervals": intervals,
    }


def test_batch_subscribe_is_idempotent_and_forwards_amendment() -> None:
    dm = _BatchDataManager(emit=True)
    client = _client(dm)
    with client.websocket_connect("/api/v1/stream/klines_batch") as ws:
        connected = ws.receive_json()
        assert connected["type"] == "connected"
        assert connected["capabilities"]["maxSeriesPerClient"] == 64

        command = {
            "action": "subscribe",
            "request_id": "batch-1",
            "items": [_item("cell-1", "BTCUSDT", ["1m"])],
        }
        ws.send_json(command)
        ack = ws.receive_json()
        event = ws.receive_json()
        assert ack == {
            "type": "subscription_ack",
            "protocol": "candlescope.kline-batch/1",
            "action": "subscribe",
            "ok": True,
            "status": "ok",
            "client_id": "cell-1",
            "exchange": "binance",
            "market_type": "spot",
            "symbol": "BTCUSDT",
            "active_intervals": ["1m"],
            "failed": [],
            "request_id": "batch-1",
            "item_index": 0,
        }
        assert event["type"] == "kline"
        assert event["client_id"] == "cell-1"
        assert event["event_type"] == "bar.amended"
        assert event["data"]["is_closed"] is True

        diagnostics = client.app.state.kline_batch_registry.snapshot(limit=10)
        assert diagnostics["connections"][0]["sent_by_type"]["bar.amended"] == 1
        assert diagnostics["connections"][0]["sent_by_type"]["subscription_ack"] == 1
        assert diagnostics["sent_by_type"]["bar.amended"] == 1

        ws.send_json({**command, "request_id": "batch-2"})
        replay_ack = ws.receive_json()
        assert replay_ack["ok"] is True
        assert replay_ack["active_intervals"] == ["1m"]

    assert len(dm.ensure_calls) == 1
    assert len(dm.subscribe_calls) == 1
    assert len(dm.release_calls) == 1
    assert dm.release_calls[0]["consumer_id"] == dm.ensure_calls[0]["consumer_id"]
    retained = client.app.state.kline_batch_registry.snapshot(limit=10)
    assert retained["websocket_connections"] == 0
    assert retained["sent_by_type"]["bar.amended"] == 1


def test_batch_partial_failure_and_item_ack_are_isolated() -> None:
    dm = _BatchDataManager(fail_interval="7s")
    client = _client(dm)
    with client.websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({
            "action": "subscribe",
            "request_id": "mixed",
            "items": [
                _item("cell-1", "BTCUSDT", ["7s", "1m"]),
                _item("cell-2", "ETHUSDT", ["5m"]),
            ],
        })
        first = ws.receive_json()
        second = ws.receive_json()
        diagnostics = client.app.state.kline_batch_registry.snapshot(limit=10)
        connection = diagnostics["connections"][0]
        assert connection["interval_failures"] == 1
        assert connection["recent_failures"] == [{
            "action": "subscribe",
            "client_id": "cell-1",
            "interval": "7s",
            "code": "no_exact_base",
            "message": "cannot reconstruct 7s",
        }]
        assert connection["subscriptions_by_client"]["cell-2"] == {
            "exchange": "binance",
            "market_type": "spot",
            "symbol": "ETHUSDT",
            "intervals": ["5m"],
        }

    assert first["status"] == "partial"
    assert first["active_intervals"] == ["1m"]
    assert first["failed"] == [{
        "interval": "7s",
        "code": "no_exact_base",
        "message": "cannot reconstruct 7s",
    }]
    assert second["status"] == "ok"
    assert second["client_id"] == "cell-2"
    assert second["active_intervals"] == ["5m"]
    assert {call["symbol"] for call in dm.ensure_calls} == {"BTCUSDT", "ETHUSDT"}


class _BackfillBatchDataManager(_BatchDataManager):
    def subscribe(self, *, callback, symbol, interval, exchange, market_type, event_types,
                  on_recovery=None, series_identity=None):
        handle = super().subscribe(
            callback=callback, symbol=symbol, interval=interval, exchange=exchange,
            market_type=market_type, event_types=event_types, on_recovery=on_recovery,
            series_identity=series_identity,
        )

        async def _emit() -> None:
            await asyncio.sleep(0)
            await callback(DataEvent(
                event_type=DataEventType.BACKFILL_COMPLETED,
                key=SeriesKey.create(symbol, interval, exchange=exchange, market_type=market_type),
                detail={"bars_count": 2},
            ))
        asyncio.create_task(_emit())
        return handle


class _StoppedBatchDataManager(_BatchDataManager):
    async def ensure_stream(self, symbol: str, interval: str, **kwargs) -> StreamInfo:
        await super().ensure_stream(symbol, interval, **kwargs)
        return StreamInfo(
            SeriesKey(symbol, interval, exchange=kwargs["exchange"], market_type=kwargs["market_type"]),
            status=StreamStatus.STOPPED,
            error="ingestion disabled",
        )


def test_batch_forwards_backfill_completed_event() -> None:
    dm = _BackfillBatchDataManager()
    client = _client(dm)
    with client.websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({"action": "subscribe", "items": [_item("cell-1", "BTCUSDT", ["1m"])]})
        assert ws.receive_json()["active_intervals"] == ["1m"]
        message = ws.receive_json()

    assert message["type"] == "backfill_completed"
    assert message["client_id"] == "cell-1"
    assert message["interval"] == "1m"
    assert message["detail"] == {"bars_count": 2}
    assert [call["interval"] for call in dm.release_calls] == ["1m"]


def test_batch_rejects_explicit_stopped_stream_info() -> None:
    dm = _StoppedBatchDataManager()
    client = _client(dm)
    with client.websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({"action": "subscribe", "items": [_item("cell-1", "BTCUSDT", ["1m"])]})
        ack = ws.receive_json()

    assert ack["active_intervals"] == []
    assert ack["failed"] == [{
        "interval": "1m",
        "code": "stream_subscription_failed",
        "message": "stream 1m is stopped: ingestion disabled",
    }]
    assert dm.subscribe_calls == []
    assert [call["interval"] for call in dm.release_calls] == ["1m"]


def test_batch_dedupes_semantic_interval_aliases() -> None:
    dm = _BatchDataManager()
    client = _client(dm)
    with client.websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({"action": "subscribe", "items": [_item("cell-1", "BTCUSDT", ["60m", "1h"])]})
        ack = ws.receive_json()

    assert ack["active_intervals"] == ["1h"]
    assert [call["interval"] for call in dm.ensure_calls] == ["1h"]
    assert [call["interval"] for call in dm.subscribe_calls] == ["1h"]


def test_batch_initial_subscribe_admits_upstream_streams_in_bounded_groups() -> None:
    dm = _BatchDataManager(ensure_delay=0.02)
    items = [
        _item(f"cell-{index}", f"ASSET{index}USDT", ["1m"])
        for index in range(9)
    ]

    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({"action": "subscribe", "request_id": "bounded", "items": items})
        acknowledgements = [ws.receive_json() for _index in items]

    assert [ack["item_index"] for ack in acknowledgements] == list(range(len(items)))
    assert all(ack["ok"] is True for ack in acknowledgements)
    assert dm.ensure_max_active == 4


def test_batch_update_and_unsubscribe_release_only_owned_intervals() -> None:
    dm = _BatchDataManager()
    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({
            "action": "subscribe",
            "items": [_item("cell-1", "BTCUSDT", ["1m", "5m"])],
        })
        assert ws.receive_json()["active_intervals"] == ["1m", "5m"]

        ws.send_json({
            "action": "update",
            "items": [_item("cell-1", "BTCUSDT", ["5m", "15m"])],
        })
        assert ws.receive_json()["active_intervals"] == ["15m", "5m"]

        ws.send_json({
            "action": "unsubscribe",
            "items": [{"clientId": "cell-1", "intervals": ["5m"]}],
        })
        assert ws.receive_json()["active_intervals"] == ["15m"]

    released = [call["interval"] for call in dm.release_calls]
    assert released.count("1m") == 1
    assert released.count("5m") == 1
    assert released.count("15m") == 1


def test_batch_unsubscribe_without_intervals_releases_the_whole_client() -> None:
    # The browser closes a chart this way: it cannot know which intervals the
    # server holds while an earlier subscribe or update is unacknowledged.
    dm = _BatchDataManager()
    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({
            "action": "subscribe",
            "items": [_item("cell-1", "BTCUSDT", ["1m", "5m"])],
        })
        assert ws.receive_json()["active_intervals"] == ["1m", "5m"]

        closing = {key: value for key, value in _item("cell-1", "BTCUSDT", ["1m"]).items() if key != "intervals"}
        ws.send_json({"action": "unsubscribe", "items": [closing]})
        ack = ws.receive_json()
        assert ack["ok"] is True
        assert ack["active_intervals"] == []

        ws.send_json({"action": "unsubscribe", "items": [closing]})
        assert ws.receive_json()["status"] == "already_absent"

    assert sorted(call["interval"] for call in dm.release_calls) == ["1m", "5m"]


def test_batch_capacity_rejects_new_items_without_disturbing_existing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "KLINE_BATCH_MAX_SERIES_PER_CLIENT", 1)
    monkeypatch.setattr(config, "KLINE_BATCH_MAX_TOTAL_SUBSCRIPTIONS", 1)
    dm = _BatchDataManager()
    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({
            "action": "subscribe",
            "items": [_item("cell-1", "BTCUSDT", ["1m"])],
        })
        assert ws.receive_json()["ok"] is True

        ws.send_json({
            "action": "subscribe",
            "items": [_item("cell-2", "ETHUSDT", ["1m"])],
        })
        rejected = ws.receive_json()
        assert rejected["ok"] is False
        assert rejected["code"] == "series_limit"

        ws.send_json({
            "action": "subscribe",
            "items": [_item("cell-1", "BTCUSDT", ["1m"])],
        })
        assert ws.receive_json()["active_intervals"] == ["1m"]

    assert [call["symbol"] for call in dm.ensure_calls] == ["BTCUSDT"]


def test_batch_default_64_series_boundary_rejects_only_the_new_item() -> None:
    dm = _BatchDataManager()
    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        items = [
            _item(f"cell-{index:02d}", f"ASSET{index:02d}USDT", ["1m"])
            for index in range(64)
        ]
        ws.send_json({"action": "subscribe", "items": items})
        assert all(ws.receive_json()["ok"] is True for _index in range(64))

        ws.send_json({
            "action": "subscribe",
            "items": [_item("cell-overflow", "OVERFLOWUSDT", ["1m"])],
        })
        rejected = ws.receive_json()
        assert rejected["code"] == "series_limit"

        ws.send_json({"action": "subscribe", "items": [items[0]]})
        assert ws.receive_json()["active_intervals"] == ["1m"]

    assert len(dm.ensure_calls) == 64


def test_batch_default_128_logical_subscription_boundary_is_fail_closed() -> None:
    dm = _BatchDataManager()
    intervals = [f"{index}m" for index in range(1, 17)]
    with _client(dm).websocket_connect("/api/v1/stream/klines_batch") as ws:
        ws.receive_json()
        ws.send_json({
            "action": "subscribe",
            "items": [
                _item(f"cell-{index}", f"ASSET{index}USDT", intervals)
                for index in range(9)
            ],
        })
        accepted = [ws.receive_json() for _index in range(8)]
        rejected = ws.receive_json()

        assert all(item["ok"] is True for item in accepted)
        assert rejected["ok"] is False
        assert rejected["code"] == "total_subscription_limit"
        assert len(dm.ensure_calls) == 128


def test_cancel_between_stream_claim_and_callback_registration_releases_claim():
    """A disconnected client owns a lease even before it owns a bus handle."""
    import json

    from app.api.v1.stream_kline_batch import KlineBatchConnection, KlineBatchLimits

    async def run():
        registering = asyncio.Event()
        cleanup_started = asyncio.Event()
        finish_release = asyncio.Event()

        class Manager:
            claimed = False

            async def ensure_stream(self, *args, **kwargs):
                self.claimed = True

            async def subscribe_async(self, **kwargs):
                registering.set()
                await asyncio.Event().wait()

            async def release_stream(self, *args, **kwargs):
                cleanup_started.set()
                await finish_release.wait()
                self.claimed = False

        class Socket:
            async def receive_text(self):
                return json.dumps({"action": "subscribe", "intervals": ["1m"]})

        dm, socket = Manager(), Socket()
        connection = KlineBatchConnection(socket, dm, limits=KlineBatchLimits.from_config())
        subscription = connection._new_subscription({
            "client_id": "cancelled", "exchange": "binance",
            "market_type": "spot", "symbol": "BTCUSDT",
        })
        work = connection._add_intervals(subscription, ["1m"])
        task = asyncio.create_task(work)
        await asyncio.wait_for(registering.wait(), .5)
        task.cancel()
        try:
            await asyncio.wait_for(cleanup_started.wait(), .5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done(), "cancellation abandoned an owned stream claim"
        finally:
            finish_release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not dm.claimed, "callback admission cancellation leaked a stream lease"

    asyncio.run(run())
