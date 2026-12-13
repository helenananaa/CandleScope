"""Ownership and recovery across public market stream commands."""
import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.stream_kline_batch import KlineBatchConnection, KlineBatchLimits, _BatchSubscription
from app.api.v1.subscriptions import SetTierRequest, set_subscription_tier
from app.data_engine.data_manager import StreamCapacityError
from app.data_engine.data_manager.models import BarData, DataEvent, DataEventType
from app.data_engine.data_manager.subscriptions import SubscriptionService, SubscriptionTier
from tests.test_kline_batch_source_recovery import OTHER, Socket, build_fixture, timeout, until
from tests.test_kline_batch_stream import _BatchDataManager, _item
from tests.test_subscription_series_identity import _service


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["subscribe", "extend", "replace"])
async def test_capacity_failure_releases_new_intervals_but_not_existing_handles(action):
    class Manager(_BatchDataManager):
        async def ensure_stream(self, symbol, interval, **kwargs):
            if interval == "5m":
                raise StreamCapacityError(active=1, requested=1, maximum=1)
            return await super().ensure_stream(symbol, interval, **kwargs)

    dm = Manager()
    connection = KlineBatchConnection(Socket(), dm, limits=KlineBatchLimits.from_config())
    if action != "subscribe":
        assert (await connection._subscribe(_item("a", "BTCUSDT", ["15m"])))["ok"]
    try:
        symbol = "ETHUSDT" if action == "replace" else "BTCUSDT"
        ack = await connection._execute_item("update" if action == "replace" else "subscribe",
                                             _item("a", symbol, ["1m", "5m"]))
        assert ack["code"] == "kline_app_capacity"
        assert ack["active_intervals"] == ([] if action == "subscribe" else ["15m"])
        assert dm.unsubscribed == [dm.subscribe_calls[-1]["handle"]]
        assert [(row["symbol"], row["interval"]) for row in dm.release_calls] == [(symbol, "1m")]
        assert not connection._reserved_client_ids and not connection._reserved_logical_subscriptions
    finally:
        await connection.close()
    assert len(dm.release_calls) == len(dm.ensure_calls)


@pytest.mark.anyio
@pytest.mark.parametrize("remove", ["chart", "third"])
async def test_unsubscribe_during_reconnecting_notice_keeps_healthy_chart_live(remove):
    gaps, gap, socket, dm, connection = build_fixture()
    for name in ("healthy", "third"):
        connection.subscriptions[name] = _BatchSubscription(
            client_id=name, exchange="binance", market_type="spot", symbol="ETHUSDT",
            consumer_id=name, handles={"1s": SimpleNamespace(id=name, key=OTHER)})
    original = socket.send_json
    async def send(payload):
        if payload.get("status") == "reconnecting" and remove in connection.subscriptions:
            await connection._unsubscribe({"clientId": remove})
        await original(payload)
    socket.send_json = send
    forward = asyncio.create_task(connection._forward())
    recovery = asyncio.create_task(connection._require_resync(timeout()))
    try:
        await until(lambda: recovery.done() or dm.waits)
        if recovery.done():
            await recovery
        await connection._event_callback(connection.subscriptions["healthy"])(DataEvent(
            DataEventType.BAR_CLOSED, OTHER,
            BarData(time=2, open=1, high=2, low=1, close=2, volume=1, source="backfill")))
        await until(lambda: any(m.get("client_id") == "healthy" and m["type"] == "kline"
                                for m in socket.messages))
        assert not socket.closes
        assert not any(m.get("client_id") == "healthy" and m.get("status") == "reconnecting"
                       for m in socket.messages)
        if remove == "chart":
            assert not connection.snapshot()["source_recovery_wait"]
    finally:
        await connection.close()
        forward.cancel()
        await asyncio.gather(forward, recovery, return_exceptions=True)
        gaps.close()


@pytest.mark.anyio
@pytest.mark.parametrize("initial,requested", [("price", "full"), ("full", "price"), ("none", "price")])
async def test_tier_retry_after_sqlite_error_persists_and_restores_streams(tmp_path, initial, requested):
    service, dm = _service(tmp_path)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        data_manager=SimpleNamespace(get_subscription_service=lambda: service))))
    symbol = "binance:spot:BTCUSDT"
    if initial != "none":
        await service.set_tier(symbol, SubscriptionTier(initial), intervals=["1m"])
    body = SetTierRequest(tier=requested, intervals=["1m"])
    prior_intents = dm.held_intents.copy()
    with sqlite3.connect(tmp_path / "subs.db") as db:
        db.execute("CREATE TRIGGER refuse BEFORE INSERT ON subscriptions "
                   "BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END")
    with pytest.raises(HTTPException) as failure:
        await set_subscription_tier(request, symbol, body)
    assert failure.value.status_code == 503
    assert service.get_tier(symbol).value == initial
    assert SubscriptionService(tmp_path / "subs.db").get_tier(symbol).value == initial
    assert dm.held_intents == prior_intents
    assert len(dm.stream_started) - len(dm.stream_released) == int(initial == "full")
    if initial == "none":
        assert dm.price_started == dm.price_stopped
    with sqlite3.connect(tmp_path / "subs.db") as db:
        db.execute("DROP TRIGGER refuse")
    result = await set_subscription_tier(request, symbol, body)
    assert result["changed"]
    assert SubscriptionService(tmp_path / "subs.db").get_tier(symbol).value == requested


@pytest.mark.anyio
async def test_tier_retry_restores_exact_full_intervals_and_keeps_shared_claim(tmp_path):
    service, dm = _service(tmp_path)
    symbol = "binance:spot:BTCUSDT"
    await service.set_tier(symbol, SubscriptionTier.FULL, intervals=["1m", "5m"])
    prior_intents = dm.held_intents.copy()
    with sqlite3.connect(tmp_path / "subs.db") as db:
        db.execute("CREATE TRIGGER refuse BEFORE INSERT ON subscriptions "
                   "BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END")
    dm.series.clear()
    with pytest.raises(sqlite3.IntegrityError):
        await service.set_tier(symbol, SubscriptionTier.FULL, intervals=["1m", "15m"])
    assert service.get(symbol).intervals == ["1m", "5m"]
    assert dm.held_intents == prior_intents
    assert sorted(dm.series) == sorted([
        ("ensure", "15m", None), ("release", "15m", None),
        ("release", "5m", None), ("ensure", "5m", None),
    ])
    with sqlite3.connect(tmp_path / "subs.db") as db:
        db.execute("DROP TRIGGER refuse")
    await service.set_tier(symbol, SubscriptionTier.FULL, intervals=["1m", "15m"])
    assert SubscriptionService(tmp_path / "subs.db").get(symbol).intervals == ["1m", "15m"]


@pytest.mark.anyio
async def test_failed_registration_retains_existing_watchlist_intent(tmp_path):
    service, dm = _service(tmp_path)
    symbol = "binance:spot:BTCUSDT"
    service.sync_watchlist_storage_intents({symbol})
    prior = dm.held_intents.copy()
    with sqlite3.connect(tmp_path / "subs.db") as db:
        db.execute("CREATE TRIGGER refuse BEFORE INSERT ON subscriptions "
                   "BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        await service.set_tier(symbol, SubscriptionTier.FULL, intervals=["1m"])
    assert service.get(symbol) is None
    assert prior and dm.held_intents == prior
