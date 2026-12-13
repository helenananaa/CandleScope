from __future__ import annotations

import asyncio
import hashlib
import io
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from functools import wraps

import pytest

from app.data_engine.ingestion.models import DataSource, MarketEvent, StreamType
from app.data_engine.market_data.append_hub import AppendBatchHub
from app.data_engine.market_data.models import MarketChannel, MarketStreamKey
from app.data_engine.market_data.trade_flow import NormalizedAggTrade, TradeFlowEngine
from app.data_engine.market_data.trade_flow_service import TradeFlowService
from app.data_engine.storage.raw_trade_archive import DisabledRawAggTradeArchive
from app.data_engine.storage.raw_trade_archive import (
    ParquetRawAggTradeArchive,
    RawAggTradeArchiveWriter,
)
from app.data_engine.storage.raw_trade_retention_lock import partition_lease
from app.data_engine.storage.trade_flow_store import SQLiteTradeFlowRollupStore
from app.data_engine.storage.trade_flow_writer import TradeFlowRollupWriter
from app.replay.trade_import import import_official_date_range
from tests.test_replay_trade_import import DAY as OFFICIAL_DAY, START_MS as OFFICIAL_START, _zip_bytes


MINUTE = 60_000
START_MS = 1_700_000_040_000
IDENTITY = ("binance", "futures", "BTCUSDT")


def _async_test(function):
    @wraps(function)
    def _wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return _wrapped


@dataclass
class _Handle:
    factory: "_Factory"
    identity: tuple[str, str, str]
    stopped: bool = False

    async def stop(self) -> None:
        self.factory.stop_invocations += 1
        if not self.stopped:
            if self.factory.stop_gate is not None:
                self.factory.stop_started.set()
                while True:
                    try:
                        await self.factory.stop_gate.wait()
                    except asyncio.CancelledError:
                        if not self.factory.stop_ignores_cancellation:
                            raise
                    else:
                        break
            if self.factory.stop_error is not None:
                raise self.factory.stop_error
            self.stopped = True
            self.factory.stop_calls.append(self.identity)


class _Factory:
    def __init__(self) -> None:
        self.start_calls = []
        self.start_gates: dict[str, asyncio.Event] = {}
        self.start_entered: dict[str, asyncio.Event] = {}
        self.stop_calls: list[tuple[str, str, str]] = []
        self.callbacks = {}
        self.gap_callbacks = {}
        self.fetch_calls = []
        self.repair_rows: dict[int, MarketEvent] = {}
        self.partial_repair = False
        self.fetch_failures_remaining = 0
        self.stop_gate: asyncio.Event | None = None
        self.stop_started = asyncio.Event()
        self.stop_error: Exception | None = None
        self.stop_ignores_cancellation = False
        self.stop_invocations = 0

    async def start_market(self, descriptor, callback, *, on_gap=None):
        identity = (
            descriptor.exchange,
            descriptor.market_type,
            descriptor.symbol,
        )
        self.start_calls.append(descriptor)
        gate = self.start_gates.get(descriptor.symbol)
        if gate is not None:
            self.start_entered.setdefault(descriptor.symbol, asyncio.Event()).set()
            await gate.wait()
        self.callbacks[identity] = callback
        self.gap_callbacks[identity] = on_gap
        return _Handle(self, identity)

    async def fetch_market(self, descriptor, **kwargs):
        self.fetch_calls.append((descriptor, kwargs))
        if self.fetch_failures_remaining:
            self.fetch_failures_remaining -= 1
            raise RuntimeError("temporary REST failure")
        start = int(kwargs["from_id"])
        limit = int(kwargs["limit"])
        ids = range(start, start + limit)
        rows = [self.repair_rows[item] for item in ids if item in self.repair_rows]
        if self.partial_repair:
            return rows[:1]
        return rows

    async def emit(self, event: MarketEvent) -> None:
        identity = (event.exchange, event.market_type, event.symbol)
        await self.callbacks[identity](event)


def _event(
    trade_id: int,
    *,
    symbol: str = "BTCUSDT",
    trade_time_ms: int | None = None,
    buyer_maker: bool = False,
    quantity: float = 1.0,
    source: DataSource = DataSource.WEBSOCKET,
) -> MarketEvent:
    timestamp = START_MS + trade_id if trade_time_ms is None else trade_time_ms
    return MarketEvent(
        event_type=StreamType.AGG_TRADE,
        symbol=symbol,
        exchange="binance",
        market_type="futures",
        event_time_ms=timestamp,
        received_at_ms=timestamp + 1,
        source=source,
        sequence=trade_id,
        data={
            "agg_trade_id": trade_id,
            "price": 100.0 + trade_id,
            "quantity": quantity,
            "trade_time_ms": timestamp,
            "is_buyer_maker": buyer_maker,
            "first_trade_id": trade_id * 2,
            "last_trade_id": trade_id * 2 + 1,
        },
    )


def _key(symbol: str = "BTCUSDT") -> MarketStreamKey:
    return MarketStreamKey.build(
        "binance",
        "futures",
        symbol,
        MarketChannel.AGG_TRADE,
    )


def _service(factory: _Factory, tmp_path, **kwargs) -> TradeFlowService:
    store = SQLiteTradeFlowRollupStore(tmp_path / "trade-flow.sqlite")
    writer = TradeFlowRollupWriter(store, flush_interval_seconds=0.01)
    use_default_idle_grace = kwargs.pop("use_default_idle_grace", False)
    if not use_default_idle_grace:
        kwargs.setdefault("physical_idle_grace_seconds", 0)
    return TradeFlowService(
        factory,
        engine=kwargs.pop(
            "engine",
            TradeFlowEngine(initial_bucket_complete=True),
        ),
        rollup_writer=writer,
        raw_archive=kwargs.pop("raw_archive", DisabledRawAggTradeArchive()),
        **kwargs,
    )


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    async def _wait() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_wait(), timeout=timeout)


@_async_test
async def test_consumer_leases_share_one_physical_feed(tmp_path) -> None:
    factory = _Factory()
    service = _service(factory, tmp_path)

    assert await service.ensure_stream(_key(), consumer_id="first") is True
    assert await service.ensure_stream(_key(), consumer_id="first") is False
    assert await service.ensure_stream(_key(), consumer_id="second") is True
    assert len(factory.start_calls) == 1
    assert factory.start_calls[0].stream_type is StreamType.AGG_TRADE
    assert service.engine.diagnostics()["active_streams"] == 1

    assert await service.release_stream(_key(), consumer_id="first") is True
    assert factory.stop_calls == []
    assert await service.release_stream(_key(), consumer_id="second") is True
    assert factory.stop_calls == [IDENTITY]
    assert service.engine.diagnostics()["active_streams"] == 0
    await service.shutdown()


@_async_test
async def test_last_consumer_release_enters_idle_grace_with_active_handle(
    tmp_path,
) -> None:
    factory = _Factory()
    service = _service(
        factory,
        tmp_path,
        use_default_idle_grace=True,
    )
    await service.ensure_stream(_key(), consumer_id="owner")

    assert await service.release_stream(_key(), consumer_id="owner") is True
    diagnostics = service.diagnostics()
    assert diagnostics["physical_streams"] == 1
    assert diagnostics["logical_leases"] == 0
    assert diagnostics["pending_idle_stops"] == 1
    assert diagnostics["physical_idle_grace_seconds"] == 30.0
    assert diagnostics["shutdown"]["physical_stop_timeout_seconds"] == 3.0
    assert diagnostics["physical"][0]["idle_stop_pending"] is True
    assert diagnostics["physical"][0]["stop_state"] == "active"
    assert factory.stop_invocations == 0
    with pytest.raises(RuntimeError, match="active leased physical streams"):
        service.attach(_key())
    await service.shutdown()


@_async_test
async def test_replacement_cancels_idle_stop_and_reuses_active_handle(tmp_path) -> None:
    factory = _Factory()
    service = _service(
        factory,
        tmp_path,
        physical_idle_grace_seconds=0.05,
    )
    await service.ensure_stream(_key(), consumer_id="owner")
    await service.release_stream(_key(), consumer_id="owner")

    assert await service.ensure_stream(_key(), consumer_id="replacement") is True
    diagnostics = service.diagnostics()
    assert diagnostics["pending_idle_stops"] == 0
    assert diagnostics["physical"][0]["idle_stop_pending"] is False
    assert diagnostics["physical"][0]["consumers"] == 1
    assert diagnostics["physical_idle_stops_cancelled"] == 1
    assert len(factory.start_calls) == 1
    assert factory.stop_invocations == 0
    await asyncio.sleep(0.07)
    assert factory.stop_invocations == 0
    await service.shutdown()


@_async_test
async def test_idle_grace_deadline_stops_physical_stream_once(tmp_path) -> None:
    factory = _Factory()
    service = _service(
        factory,
        tmp_path,
        physical_idle_grace_seconds=0.02,
    )
    await service.ensure_stream(_key(), consumer_id="owner")
    await service.release_stream(_key(), consumer_id="owner")

    await _wait_until(lambda: service.diagnostics()["physical_streams"] == 0)
    assert factory.stop_invocations == 1
    assert factory.stop_calls == [IDENTITY]
    assert service.diagnostics()["physical_idle_stops_expired"] == 1
    await asyncio.sleep(0.03)
    assert factory.stop_invocations == 1
    await service.shutdown()


@_async_test
async def test_shutdown_bypasses_idle_grace_and_stops_immediately(tmp_path) -> None:
    factory = _Factory()
    service = _service(
        factory,
        tmp_path,
        physical_idle_grace_seconds=30,
    )
    await service.ensure_stream(_key(), consumer_id="owner")
    await service.release_stream(_key(), consumer_id="owner")
    assert service.diagnostics()["pending_idle_stops"] == 1

    await asyncio.wait_for(service.shutdown(), timeout=0.2)
    assert factory.stop_invocations == 1
    assert factory.stop_calls == [IDENTITY]
    diagnostics = service.diagnostics()
    assert diagnostics["pending_idle_stops"] == 0
    assert diagnostics["physical_idle_stops_cancelled"] == 1
    assert diagnostics["physical_idle_stops_expired"] == 0
    assert diagnostics["physical_stops_attempted"] == 1


@_async_test
async def test_concurrent_replacements_cancel_one_idle_stop_without_restart(
    tmp_path,
) -> None:
    factory = _Factory()
    service = _service(
        factory,
        tmp_path,
        physical_idle_grace_seconds=0.1,
    )
    await service.ensure_stream(_key(), consumer_id="owner")
    await service.release_stream(_key(), consumer_id="owner")

    replacements = [
        asyncio.create_task(
            service.ensure_stream(_key(), consumer_id=f"replacement-{index}"),
        )
        for index in range(10)
    ]
    assert await asyncio.gather(*replacements) == [True] * 10
    diagnostics = service.diagnostics()
    assert diagnostics["logical_leases"] == 10
    assert diagnostics["pending_idle_stops"] == 0
    assert diagnostics["physical_idle_stops_cancelled"] == 1
    assert len(factory.start_calls) == 1
    assert factory.stop_invocations == 0

    await asyncio.sleep(0.12)
    assert factory.stop_invocations == 0
    for index in range(10):
        assert await service.release_stream(
            _key(),
            consumer_id=f"replacement-{index}",
        ) is True
    assert service.diagnostics()["pending_idle_stops"] == 1
    await service.shutdown()
    assert factory.stop_invocations == 1


@_async_test
async def test_concurrent_replacements_after_idle_deadline_share_cleanup_owner(
    tmp_path,
) -> None:
    factory = _Factory()
    factory.stop_gate = asyncio.Event()
    service = _service(
        factory,
        tmp_path,
        physical_idle_grace_seconds=0.01,
        physical_stop_timeout_seconds=0.2,
    )
    await service.ensure_stream(_key(), consumer_id="owner")
    await service.release_stream(_key(), consumer_id="owner")
    await factory.stop_started.wait()

    replacements = [
        asyncio.create_task(
            service.ensure_stream(_key(), consumer_id=f"replacement-{index}"),
        )
        for index in range(10)
    ]
    await asyncio.sleep(0.01)
    assert all(task.done() is False for task in replacements)
    assert factory.stop_invocations == 1
    factory.stop_gate.set()

    assert await asyncio.gather(*replacements) == [True] * 10
    assert factory.stop_invocations == 1
    assert len(factory.start_calls) == 2
    assert service.diagnostics()["logical_leases"] == 10
    await service.shutdown()


@_async_test
async def test_keyed_lifecycle_parallelizes_symbols_and_singleflights_identity(
    tmp_path,
) -> None:
    factory = _Factory()
    factory.start_gates["BTCUSDT"] = asyncio.Event()
    factory.start_entered["BTCUSDT"] = asyncio.Event()
    service = _service(factory, tmp_path)

    first = asyncio.create_task(
        service.ensure_stream(_key(), consumer_id="btc-one"),
    )
    await factory.start_entered["BTCUSDT"].wait()
    same_identity = asyncio.create_task(
        service.ensure_stream(_key(), consumer_id="btc-two"),
    )

    assert await asyncio.wait_for(
        service.ensure_stream(_key("ETHUSDT"), consumer_id="eth"),
        timeout=0.25,
    ) is True
    assert len(factory.start_calls) == 2
    assert not same_identity.done()

    factory.start_gates["BTCUSDT"].set()
    assert await first is True
    assert await same_identity is True
    assert len(factory.start_calls) == 2

    await service.shutdown()
    assert len(factory.stop_calls) == 2
    assert service.diagnostics()["physical_streams"] == 0
    assert service._identity_locks.active_keys == 0  # noqa: SLF001


@_async_test
async def test_last_consumer_release_drops_lease_and_reconciles_late_stop(
    tmp_path,
) -> None:
    factory = _Factory()
    factory.stop_gate = asyncio.Event()
    service = _service(
        factory,
        tmp_path,
        physical_stop_timeout_seconds=0.05,
    )
    await service.ensure_stream(_key(), consumer_id="bounded-release")

    released = await asyncio.wait_for(
        service.release_stream(_key(), consumer_id="bounded-release"),
        timeout=0.5,
    )

    assert released is False
    assert service.diagnostics()["physical_streams"] == 1
    assert service.diagnostics()["logical_leases"] == 0
    assert service.diagnostics()["physical"][0]["consumers"] == 0
    assert service.diagnostics()["physical"][0]["stop_state"] == "stopping"
    assert service.engine.diagnostics()["active_streams"] == 1
    assert service.diagnostics()["physical_stop_timeouts"] == 1
    assert service.diagnostics()["physical_stop_tasks_cancelled"] == 0
    with pytest.raises(RuntimeError, match="cleanup did not finish"):
        await service.ensure_stream(_key(), consumer_id="replacement")
    assert factory.stop_invocations == 1
    assert service.diagnostics()["logical_leases"] == 0
    assert service.diagnostics()["physical"][0]["stop_state"] == "stopping"

    factory.stop_gate.set()
    await _wait_until(
        lambda: service.diagnostics()["physical_streams"] == 0,
    )
    assert service.engine.diagnostics()["active_streams"] == 0
    assert await service.ensure_stream(_key(), consumer_id="replacement") is True
    assert len(factory.start_calls) == 2
    await service.shutdown()


@_async_test
async def test_replacement_waits_for_cancelled_releaser_cleanup_without_dead_lease(
    tmp_path,
) -> None:
    factory = _Factory()
    factory.stop_gate = asyncio.Event()
    factory.stop_ignores_cancellation = True
    service = _service(
        factory,
        tmp_path,
        physical_stop_timeout_seconds=0.05,
    )
    await service.ensure_stream(_key(), consumer_id="cancelled-release")

    release = asyncio.create_task(
        service.release_stream(_key(), consumer_id="cancelled-release"),
    )
    await factory.stop_started.wait()
    release.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release

    diagnostics = service.diagnostics()
    assert diagnostics["physical_streams"] == 1
    assert diagnostics["physical"][0]["stop_state"] == "stopping"
    assert diagnostics["physical"][0]["consumers"] == 0
    assert diagnostics["physical_stop_wait_cancellations"] == 1
    assert service.engine.diagnostics()["active_streams"] == 1

    replacement = asyncio.create_task(
        service.ensure_stream(_key(), consumer_id="replacement"),
    )
    await asyncio.sleep(0.01)
    assert replacement.done() is False
    assert factory.stop_invocations == 1
    factory.stop_gate.set()

    assert await replacement is True
    assert service.engine.diagnostics()["active_streams"] == 1
    assert service.diagnostics()["physical"][0]["stop_state"] == "active"
    assert service.diagnostics()["physical"][0]["consumers"] == 1
    assert len(factory.start_calls) == 2
    assert factory.stop_invocations == 1
    await service.shutdown()


@_async_test
async def test_pending_stop_does_not_block_a_different_identity(tmp_path) -> None:
    factory = _Factory()
    factory.stop_gate = asyncio.Event()
    service = _service(
        factory,
        tmp_path,
        physical_stop_timeout_seconds=0.05,
    )
    await service.ensure_stream(_key(), consumer_id="btc")

    release = asyncio.create_task(
        service.release_stream(_key(), consumer_id="btc"),
    )
    await factory.stop_started.wait()
    assert await asyncio.wait_for(
        service.ensure_stream(_key("ETHUSDT"), consumer_id="eth"),
        timeout=0.02,
    ) is True

    factory.stop_gate.set()
    assert await release is True
    assert await service.release_stream(
        _key("ETHUSDT"),
        consumer_id="eth",
    ) is True
    await service.shutdown()


@_async_test
async def test_cancel_after_start_returns_cleans_unpublished_reservation(
    tmp_path,
) -> None:
    factory = _Factory()
    factory.start_gates["BTCUSDT"] = asyncio.Event()
    service = _service(factory, tmp_path)
    starting = asyncio.create_task(
        service.ensure_stream(_key(), consumer_id="cancelled-start"),
    )
    await factory.start_entered.setdefault("BTCUSDT", asyncio.Event()).wait()

    async with service._lifecycle_lock:
        factory.start_gates["BTCUSDT"].set()
        await asyncio.sleep(0)
        assert len(factory.start_calls) == 1
        assert starting.done() is False
        starting.cancel()
        await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        await starting

    assert factory.stop_invocations == 1
    assert service.diagnostics()["physical_streams"] == 0
    assert service.engine.diagnostics()["active_streams"] == 0
    assert await service.ensure_stream(_key(), consumer_id="replacement") is True
    assert len(factory.start_calls) == 2
    await service.shutdown()


@_async_test
async def test_failed_stop_is_cleaned_before_replacement_can_start(tmp_path) -> None:
    factory = _Factory()
    factory.stop_error = RuntimeError("transport stop failed")
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="owner")

    assert await service.release_stream(_key(), consumer_id="owner") is False
    diagnostics = service.diagnostics()
    assert diagnostics["logical_leases"] == 0
    assert diagnostics["physical"][0]["stop_state"] == "stop_failed"
    with pytest.raises(RuntimeError, match="unavailable after a failed stop"):
        await service.ensure_stream(_key(), consumer_id="replacement")
    assert len(factory.start_calls) == 1
    assert factory.stop_invocations == 2

    factory.stop_error = None
    assert await service.ensure_stream(_key(), consumer_id="replacement") is True
    assert len(factory.start_calls) == 2
    assert service.diagnostics()["physical"][0]["stop_state"] == "active"
    await service.shutdown()


@_async_test
async def test_failed_stop_has_one_cleanup_owner_for_concurrent_replacements(
    tmp_path,
) -> None:
    factory = _Factory()
    factory.stop_gate = asyncio.Event()
    factory.stop_error = RuntimeError("transport stop failed")
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="owner")

    release = asyncio.create_task(
        service.release_stream(_key(), consumer_id="owner"),
    )
    await factory.stop_started.wait()
    replacements = [
        asyncio.create_task(
            service.ensure_stream(_key(), consumer_id=f"replacement-{index}"),
        )
        for index in range(10)
    ]
    await asyncio.sleep(0.01)
    assert all(task.done() is False for task in replacements)

    factory.stop_gate.set()
    assert await release is False
    results = await asyncio.gather(*replacements, return_exceptions=True)
    assert all(
        isinstance(result, RuntimeError)
        and "unavailable after a failed stop" in str(result)
        for result in results
    )
    assert factory.stop_invocations == 1
    assert len(factory.start_calls) == 1
    assert service.diagnostics()["physical_stops_attempted"] == 1

    factory.stop_error = None
    assert await service.ensure_stream(_key(), consumer_id="recovered") is True
    assert factory.stop_invocations == 2
    assert len(factory.start_calls) == 2
    await service.shutdown()


@_async_test
async def test_physical_stream_limit_fails_before_engine_lru_eviction(tmp_path) -> None:
    factory = _Factory()
    service = _service(
        factory,
        tmp_path,
        engine=TradeFlowEngine(max_streams=1, initial_bucket_complete=True),
    )

    await service.ensure_stream(_key("BTCUSDT"), consumer_id="btc")
    with pytest.raises(RuntimeError, match=r"physical stream limit reached \(1\)"):
        await service.ensure_stream(_key("ETHUSDT"), consumer_id="eth")
    assert len(factory.start_calls) == 1

    await service.release_stream(_key("BTCUSDT"), consumer_id="btc")
    assert await service.ensure_stream(_key("ETHUSDT"), consumer_id="eth") is True
    assert len(factory.start_calls) == 2
    await service.shutdown()


@_async_test
async def test_finalized_rollup_is_persisted_with_store_vocabulary(tmp_path) -> None:
    factory = _Factory()
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="rollup")

    await factory.emit(_event(1, trade_time_ms=START_MS + 1))
    await factory.emit(_event(2, trade_time_ms=START_MS + MINUTE + 1))
    await _wait_until(lambda: service.diagnostics()["commands_processed"] == 2)
    await _wait_until(
        lambda: service.diagnostics()["rollup_writer"]["rows_written"] >= 1,
    )

    rows = await service.rollup_store.query_rollups(
        exchange="binance",
        market_type="futures",
        symbol="BTCUSDT",
    )
    assert rows[0]["bucket_open_ms"] == START_MS
    assert rows[0]["buy_base_volume"] == 1.0
    assert rows[0]["buy_quote_volume"] == 101.0
    assert rows[0]["trade_count"] == 2
    assert rows[0]["is_final"] == 1
    assert rows[0]["is_complete"] == 1

    await service.shutdown()


@pytest.mark.parametrize(
    ("resume_id", "repair", "saved_complete", "archive_enabled", "duplicate"),
    [
        pytest.param(102, False, True, False, False, id="contiguous"),
        pytest.param(102, False, True, False, True, id="duplicate"),
        pytest.param(104, True, True, False, False, id="repaired"),
        pytest.param(104, False, True, False, False, id="unrepaired"),
        pytest.param(105, False, True, False, False, id="over-repair-budget"),
        pytest.param(104, True, False, False, False, id="incomplete"),
        pytest.param(102, False, True, True, False, id="archive"),
        pytest.param(102, False, False, True, False, id="archive-incomplete"),
    ],
)
@_async_test
async def test_same_minute_restart_preserves_rollup(
    tmp_path, monkeypatch, resume_id, repair, saved_complete, archive_enabled, duplicate,
) -> None:
    if archive_enabled:
        pytest.importorskip("pyarrow")
        archive = ParquetRawAggTradeArchive(tmp_path / "archive")
    else:
        archive = DisabledRawAggTradeArchive()
    identity = dict(zip(("exchange", "market_type", "symbol"), IDENTITY))
    factory = _Factory()
    service = _service(factory, tmp_path, raw_archive=archive)
    await service.ensure_stream(_key(), consumer_id="first")
    await factory.emit(_event(99, trade_time_ms=START_MS - 1))
    await factory.emit(_event(100))
    await factory.emit(_event(101, buyer_maker=True, quantity=3.0))
    await service.shutdown()
    saved, = await service.rollup_store.query_rollups(**identity, start_ms=START_MS)
    assert not saved["is_final"]
    if not saved_complete:
        await service.rollup_store.upsert_rollups([{**saved, "is_complete": False}])

    factory = _Factory()
    if repair:
        factory.repair_rows = {
            i: _event(i, source=DataSource.HTTP_BACKFILL) for i in range(102, resume_id)
        }
    service = _service(
        factory, tmp_path, raw_archive=archive, engine=TradeFlowEngine(),
        max_repair_attempts=1, max_repair_trades_per_gap=2,
    )
    read_rollups = service.rollup_store.query_rollups
    reads = []

    async def record_read(**kwargs):
        reads.append(kwargs)
        return await read_rollups(**kwargs)

    monkeypatch.setattr(service.rollup_store, "query_rollups", record_read)
    await service.ensure_stream(_key(), consumer_id="restart")
    if duplicate:
        await factory.emit(_event(100))
        await factory.emit(_event(101, buyer_maker=True, quantity=3.0))
    await factory.emit(_event(resume_id))
    await factory.emit(_event(resume_id + 1, trade_time_ms=START_MS + MINUTE))
    await service.shutdown()

    row, = await read_rollups(**identity, start_ms=START_MS, end_ms=START_MS)
    new_buy_ids = range(102 if repair else resume_id, resume_id + 1)
    assert row["agg_trade_count"] == 2 + len(new_buy_ids)
    assert row["buy_trade_count"] == 2 + 2 * len(new_buy_ids)
    assert row["sell_trade_count"] == 2
    assert row["trade_count"] == 2 * row["agg_trade_count"]
    assert row["buy_base_volume"] == 1 + len(new_buy_ids)
    assert row["sell_base_volume"] == 3.0
    assert row["buy_quote_volume"] == 200 + sum(100 + i for i in new_buy_ids)
    assert row["sell_quote_volume"] == row["max_agg_trade_quote"] == 603.0
    assert row["base_volume_delta"] == row["buy_base_volume"] - row["sell_base_volume"]
    assert row["quote_volume_delta"] == row["buy_quote_volume"] - row["sell_quote_volume"]
    assert row["first_agg_trade_id"] == 100
    assert row["last_agg_trade_id"] == resume_id
    assert row["is_final"] == 1
    assert row["is_complete"] == int(saved_complete and (resume_id == 102 or repair))
    assert row["revision"] > saved["revision"]
    bucket = service.engine.bucket_snapshot(IDENTITY)[0]
    assert bucket.buy_agg_trade_count is None
    assert bucket.sell_agg_trade_count is None
    assert reads == [dict(**identity, start_ms=START_MS, end_ms=START_MS, limit=1)]
    assert service.engine.diagnostics()["out_of_order_rejected"] == int(duplicate)
    assert service.engine.diagnostics()["duplicates_rejected"] == int(duplicate)
    assert service.diagnostics()["archive_bootstraps_queued"] == 0
    assert service.diagnostics()["hub"]["explicit_discontinuities"] == 0
    if resume_id == 104:
        assert [kwargs for _, kwargs in factory.fetch_calls] == [
            {"from_id": 102, "limit": 2, "history": True},
        ]
    else:
        assert not factory.fetch_calls
    if resume_id > 102 and not repair:
        gap, = service.engine.gap_snapshot(IDENTITY)
        assert gap.left_trade_time_ms == START_MS
    assert service.diagnostics()["repair_budget_exceeded"] == int(resume_id == 105)


@pytest.mark.parametrize(
    ("symbol", "offset", "final"),
    [
        pytest.param("BTCUSDT", MINUTE, False, id="older-minute"),
        pytest.param("BTCUSDT", 1, True, id="final-row"),
        pytest.param("ETHUSDT", 1, False, id="other-identity"),
    ],
)
@_async_test
async def test_restart_only_restores_matching_provisional_rollup(tmp_path, symbol, offset, final) -> None:
    factory = _Factory()
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="first")
    await factory.emit(_event(100))
    await service.shutdown()
    query = dict(exchange="binance", market_type="futures", symbol="BTCUSDT", end_ms=START_MS)
    saved, = await service.rollup_store.query_rollups(**query)
    if final:
        saved["is_final"] = 1
        await service.rollup_store.upsert_rollups([saved])

    factory = _Factory()
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(symbol), consumer_id="restart")
    await factory.emit(_event(102, symbol=symbol, trade_time_ms=START_MS + offset))
    await service.shutdown()

    bucket, = service.engine.bucket_snapshot(("binance", "futures", symbol))
    assert bucket.first_agg_trade_id == bucket.last_agg_trade_id == 102
    assert not factory.fetch_calls
    assert await service.rollup_store.query_rollups(**query) == [saved]


@_async_test
async def test_failed_cold_rollup_read_keeps_first_minute_incomplete(tmp_path, monkeypatch, caplog) -> None:
    factory = _Factory()
    service = _service(factory, tmp_path, engine=TradeFlowEngine())
    reads = 0

    async def failed_read(**kwargs):
        nonlocal reads
        reads += 1
        raise OSError("injected rollup read failure")

    monkeypatch.setattr(service.rollup_store, "query_rollups", failed_read)
    await service.ensure_stream(_key(), consumer_id="restart")
    await factory.emit(_event(100))
    await factory.emit(_event(101, trade_time_ms=START_MS + MINUTE))
    await service.shutdown()

    first, second = service.engine.bucket_snapshot(IDENTITY)
    assert first.agg_trade_count == second.agg_trade_count == 1
    assert not first.is_complete
    assert second.is_complete
    assert reads == 1
    assert "injected rollup read failure" in caplog.text


@_async_test
async def test_engine_gap_repairs_exact_rest_id_range_and_restores_complete(tmp_path) -> None:
    factory = _Factory()
    factory.repair_rows = {
        2: _event(2, source=DataSource.HTTP_BACKFILL),
        3: _event(3, source=DataSource.HTTP_BACKFILL),
    }
    service = _service(factory, tmp_path, repair_page_size=1000)
    await service.ensure_stream(_key(), consumer_id="repair")

    await factory.emit(_event(1))
    await factory.emit(_event(4))
    await _wait_until(lambda: service.diagnostics()["repairs_succeeded"] == 1)

    assert [
        trade.agg_trade_id for trade in service.engine.raw_snapshot(IDENTITY)
    ] == [1, 2, 3, 4]
    assert service.engine.gap_snapshot(IDENTITY) == ()
    recent = service.recent(_key())
    assert [trade.agg_trade_id for trade in recent] == [1, 2, 3, 4]
    rollups = await service.recent_rollups(_key())
    assert rollups[-1]["agg_trade_count"] == 4
    assert rollups[-1]["volume_delta_base"] == 4.0
    assert rollups[-1]["bucket_start_ms"] == START_MS
    assert rollups[-1]["is_complete"] is True
    assert factory.fetch_calls[0][1] == {
        "from_id": 2,
        "limit": 2,
        "history": True,
    }
    await service.shutdown()


@_async_test
async def test_gap_fill_is_not_broadcast_and_live_gap_requires_resync(tmp_path) -> None:
    factory = _Factory()
    factory.repair_rows = {
        2: _event(2, source=DataSource.HTTP_BACKFILL),
        3: _event(3, source=DataSource.HTTP_BACKFILL),
    }
    hub = AppendBatchHub(max_pending_records=64, max_batch_size=64)
    service = _service(
        factory,
        tmp_path,
        hub=hub,
        flush_interval_seconds=0.1,
    )
    await service.ensure_stream(_key(), consumer_id="ordered-live")
    attachment = service.attach(_key(), recent_limit=0)

    await factory.emit(_event(1))
    await factory.emit(_event(4))
    await _wait_until(lambda: service.diagnostics()["repairs_succeeded"] == 1)
    service.hub.flush_all()
    await _wait_until(lambda: attachment.subscription.pending_batch_count > 0)
    batches = []
    while attachment.subscription.pending_batch_count:
        batch = await attachment.subscription.receive()
        assert batch is not None
        batches.append(batch)

    assert [
        trade.agg_trade_id
        for batch in batches
        for trade in batch.records
    ] == [1, 4]
    assert any(batch.resync_required for batch in batches)
    assert all(
        trade.source is DataSource.WEBSOCKET
        for batch in batches
        for trade in batch.records
    )
    await attachment.subscription.close()
    await service.shutdown()


@_async_test
async def test_attach_rejects_identity_while_gap_is_open(tmp_path) -> None:
    factory = _Factory()
    factory.partial_repair = True
    factory.repair_rows = {2: _event(2, source=DataSource.HTTP_BACKFILL)}
    service = _service(
        factory,
        tmp_path,
        repair_retry_backoff_seconds=0.2,
    )
    await service.ensure_stream(_key(), consumer_id="open-gap")
    await factory.emit(_event(1))
    await factory.emit(_event(4))
    await _wait_until(lambda: bool(service.engine.gap_snapshot(IDENTITY)))

    with pytest.raises(RuntimeError, match="unresolved or collapsed gap"):
        service.attach(_key())

    await service.shutdown()


@_async_test
async def test_attach_rebases_on_contiguous_tail_after_old_gap(tmp_path) -> None:
    factory = _Factory()
    service = _service(
        factory,
        tmp_path,
        engine=TradeFlowEngine(raw_ring_size=4, initial_bucket_complete=True),
        max_repair_attempts=1,
    )
    await service.ensure_stream(_key(), consumer_id="recovered-tail")

    await factory.emit(_event(1))
    await factory.emit(_event(4))
    await _wait_until(lambda: service.diagnostics()["repairs_exhausted"] == 1)
    for trade_id in range(5, 10):
        await factory.emit(_event(trade_id))
    await _wait_until(lambda: service.diagnostics()["commands_processed"] == 7)

    assert service.engine.gap_snapshot(IDENTITY)
    attachment = service.attach(_key(), recent_limit=4)
    assert [
        trade.agg_trade_id
        for trade in attachment.recent[IDENTITY]
    ] == [6, 7, 8, 9]

    await factory.emit(_event(10))
    await _wait_until(lambda: attachment.subscription.pending_batch_count > 0)
    batch = await attachment.subscription.receive()
    assert batch is not None
    assert batch.continuity is True
    assert [trade.agg_trade_id for trade in batch.records] == [10]

    await attachment.subscription.close()
    await service.shutdown()


@_async_test
async def test_transient_repair_failure_retries_and_recovers(tmp_path) -> None:
    factory = _Factory()
    factory.fetch_failures_remaining = 1
    factory.repair_rows = {
        2: _event(2, source=DataSource.HTTP_BACKFILL),
        3: _event(3, source=DataSource.HTTP_BACKFILL),
    }
    service = _service(
        factory,
        tmp_path,
        repair_retry_backoff_seconds=0.001,
    )
    await service.ensure_stream(_key(), consumer_id="transient-repair")

    await factory.emit(_event(1))
    await factory.emit(_event(4))
    await _wait_until(lambda: service.diagnostics()["repairs_succeeded"] == 1)

    diagnostics = service.diagnostics()
    assert diagnostics["repair_retries"] == 1
    assert diagnostics["repairs_exhausted"] == 0
    assert diagnostics["degraded"] is False
    assert service.engine.gap_snapshot(IDENTITY) == ()
    assert [
        trade.agg_trade_id for trade in service.engine.raw_snapshot(IDENTITY)
    ] == [1, 2, 3, 4]
    await service.shutdown()


@_async_test
async def test_cancelled_shutdown_can_be_awaited_again_to_completion(tmp_path) -> None:
    factory = _Factory()
    factory.stop_gate = asyncio.Event()
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="shutdown")

    first_waiter = asyncio.create_task(service.shutdown())
    await factory.stop_started.wait()
    first_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_waiter
    assert service.diagnostics()["state"] == "closing"

    # Cancelling the shutdown caller must not close intake before the feed's
    # stop owner has had a chance to flush its final callbacks.
    await factory.emit(_event(1))
    factory.stop_gate.set()
    await service.shutdown()

    assert service.diagnostics()["state"] == "closed"
    assert service.engine.diagnostics()["active_streams"] == 0
    assert service.diagnostics()["events_after_stop"] == 0
    rows = await service.rollup_store.query_rollups(
        exchange="binance", market_type="futures", symbol="BTCUSDT",
    )
    assert rows[0]["agg_trade_count"] == 1


@_async_test
async def test_hung_physical_stop_times_out_but_durability_drains(tmp_path) -> None:
    factory = _Factory()
    factory.stop_gate = asyncio.Event()
    service = _service(
        factory,
        tmp_path,
        physical_stop_timeout_seconds=0.01,
    )
    await service.ensure_stream(_key(), consumer_id="hung-stop")
    await factory.emit(_event(1, trade_time_ms=START_MS + 1))
    await factory.emit(_event(2, trade_time_ms=START_MS + MINUTE + 1))

    await asyncio.wait_for(service.shutdown(), timeout=1)

    rows = await service.rollup_store.query_rollups(
        exchange="binance",
        market_type="futures",
        symbol="BTCUSDT",
    )
    diagnostics = service.diagnostics()
    assert rows and rows[0]["bucket_open_ms"] == START_MS
    assert diagnostics["state"] == "closed"
    assert diagnostics["degraded"] is True
    assert diagnostics["shutdown"]["degraded"] is True
    assert diagnostics["physical_stops_attempted"] == 1
    assert diagnostics["physical_stop_timeouts"] == 1
    assert diagnostics["physical_stop_tasks_cancelled"] == 0
    assert diagnostics["rollup_writer"]["durable_batches_pending"] == 0
    assert diagnostics["last_physical_stop_error"]
    assert diagnostics["shutdown"]["pending_physical_stop_tasks"] == 1

    # Timeout seals intake even though the transport's cleanup is still alive.
    processed = diagnostics["commands_processed"]
    await factory.emit(_event(3))
    assert service.diagnostics()["events_after_stop"] == 1
    assert service.diagnostics()["commands_processed"] == processed

    factory.stop_gate.set()
    await _wait_until(
        lambda: service.diagnostics()["shutdown"][
            "pending_physical_stop_tasks"
        ] == 0,
    )
    await _wait_until(
        lambda: service.diagnostics()["physical_stops_late_succeeded"] == 1,
    )


@_async_test
async def test_physical_stop_failure_is_degraded_but_shutdown_closes(tmp_path) -> None:
    factory = _Factory()
    factory.stop_error = RuntimeError("transport stop failed")
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="failed-stop")

    await service.shutdown()

    diagnostics = service.diagnostics()
    assert diagnostics["state"] == "closed"
    assert diagnostics["shutdown"]["degraded"] is True
    assert diagnostics["physical_stops_attempted"] == 1
    assert diagnostics["physical_stop_failures"] == 1
    assert diagnostics["physical_stops_succeeded"] == 0
    assert "transport stop failed" in diagnostics["last_physical_stop_error"]

    await factory.emit(_event(1))
    assert service.diagnostics()["events_after_stop"] == 1
    assert service.diagnostics()["commands_processed"] == 0


@_async_test
async def test_invalid_rest_repair_keeps_bucket_incomplete(tmp_path) -> None:
    factory = _Factory()
    factory.repair_rows = {
        2: _event(2, source=DataSource.HTTP_BACKFILL),
        3: _event(3, source=DataSource.HTTP_BACKFILL),
    }
    factory.partial_repair = True
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="repair-failure")

    await factory.emit(_event(1))
    await factory.emit(_event(4))
    await _wait_until(lambda: service.diagnostics()["repairs_failed"] == 1)

    assert service.engine.gap_snapshot(IDENTITY)[0].start_id == 2
    assert service.engine.gap_snapshot(IDENTITY)[0].end_id == 3
    rollups = await service.recent_rollups(_key())
    assert rollups[-1]["is_complete"] is False
    assert service.diagnostics()["last_repair_error"]
    await service.shutdown()


@_async_test
async def test_disabled_archive_is_explicit_and_coverage_fails_closed(tmp_path) -> None:
    factory = _Factory()
    service = _service(factory, tmp_path)
    await service.ensure_stream(_key(), consumer_id="no-archive")
    await factory.emit(_event(1))
    await _wait_until(lambda: service.diagnostics()["commands_processed"] == 1)

    diagnostics = service.diagnostics()
    assert diagnostics["archive_writer"]["state"] == "disabled"
    assert diagnostics["archive_forwarded"] == 0
    coverage = await service.archive_coverage(
        _key(),
        expected_start_agg_trade_id=1,
        expected_end_agg_trade_id=1,
    )
    assert coverage.enabled is False
    assert coverage.backend == "disabled"
    assert coverage.row_count == 0
    assert coverage.complete is False
    await service.shutdown()


@_async_test
async def test_archive_forwarding_enqueues_without_waiting_for_debounce(
    tmp_path,
) -> None:
    pytest.importorskip("pyarrow")
    factory = _Factory()
    store = SQLiteTradeFlowRollupStore(tmp_path / "trade-flow.sqlite")
    archive = ParquetRawAggTradeArchive(tmp_path / "raw-trades")
    archive_writer = RawAggTradeArchiveWriter(
        archive,
        flush_interval_seconds=0.2,
        max_pending_batches=4,
    )
    service = TradeFlowService(
        factory,
        engine=TradeFlowEngine(initial_bucket_complete=True),
        rollup_writer=TradeFlowRollupWriter(store, flush_interval_seconds=0.01),
        archive_writer=archive_writer,
        archive_forward_batch_size=1,
    )
    await service.ensure_stream(_key(), consumer_id="archive-enqueue")

    await factory.emit(_event(1))
    await _wait_until(lambda: service.diagnostics()["commands_processed"] == 1)
    await asyncio.sleep(0.03)
    await factory.emit(_event(2))
    await _wait_until(lambda: service.diagnostics()["commands_processed"] == 2)
    await _wait_until(
        lambda: service.diagnostics()["archive_forward_queue"]["pending"] == 0,
    )

    # Both batches transfer before the debounce expires. The writer may already
    # have merged them into its internal buffer, so queue length is not durability.
    assert service.diagnostics()["archive_writer"]["batches_written"] == 0
    await service.shutdown()
    assert service.diagnostics()["archive_forwarded"] == 2
    assert service.diagnostics()["archive_writer"]["rows_archived"] == 2


@_async_test
async def test_slow_multiplexed_consumer_gets_resync_continuity_marker(tmp_path) -> None:
    factory = _Factory()
    hub = AppendBatchHub(max_pending_records=64, max_batch_size=1)
    service = _service(
        factory,
        tmp_path,
        hub=hub,
        flush_interval_seconds=0.02,
    )
    await service.ensure_stream(_key(), consumer_id="slow")
    attachment = service.attach_many(
        [_key()],
        recent_limit=20_000,
        max_pending_records=2,
    )
    assert attachment.recent[IDENTITY] == ()

    for trade_id in range(1, 6):
        await factory.emit(_event(trade_id))
        await _wait_until(
            lambda expected=trade_id: service.diagnostics()["hub"][
                "published_records"
            ]
            >= expected,
        )

    batches = [await attachment.subscription.receive() for _ in range(2)]
    assert any(batch is not None and batch.resync_required for batch in batches)
    assert attachment.subscription.dropped_records == 3
    await attachment.subscription.close()
    await service.shutdown()


def test_capability_validation_fails_closed(tmp_path) -> None:
    async def _run() -> None:
        service = _service(_Factory(), tmp_path)
        with pytest.raises(ValueError, match="Unknown exchange"):
            await service.ensure_stream(
                ("missing", "futures", "BTCUSDT"),
                consumer_id="unknown",
            )
        await service.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("local_ids", "conflict", "failures", "expected_calls", "reused"),
    [
        ([2, 3, 4, 5, 6], False, 0, [], 5),
        ([2, 4, 6], False, 0, [(3, 1), (5, 1)], 3),
        ([2, 4, 6], False, 1, [(3, 1), (3, 1), (5, 1)], 3),
        ([2, 3, 4, 5, 6], True, 0, [(2, 5)], 0),
    ],
)
@_async_test
async def test_repair_reuses_local_parquet_and_only_fetches_unproved_id_runs(
    tmp_path, local_ids, conflict, failures, expected_calls, reused,
) -> None:
    pytest.importorskip("pyarrow")
    root = tmp_path / "archive"
    archive = ParquetRawAggTradeArchive(root)
    archive.append([NormalizedAggTrade.from_market_event(_event(i)).to_dict() for i in local_ids])
    if conflict:
        # A conflicting copy outside the live time bracket must also veto reuse.
        archive.append([NormalizedAggTrade.from_market_event(
            _event(4, trade_time_ms=START_MS + 86_400_000),
        ).to_dict()])

    factory = _Factory()
    factory.fetch_failures_remaining = failures
    factory.repair_rows = {i: _event(i, source=DataSource.HTTP_BACKFILL) for i in range(2, 7)}
    store = SQLiteTradeFlowRollupStore(tmp_path / "rollups.sqlite")
    service = TradeFlowService(
        factory, engine=TradeFlowEngine(initial_bucket_complete=True),
        rollup_store=store, raw_archive=ParquetRawAggTradeArchive(root),
    )
    await service.ensure_stream(_key(), consumer_id="archive-repair")
    await factory.emit(_event(1))
    await factory.emit(_event(7))
    await _wait_until(lambda: service.diagnostics()["repairs_succeeded"] == 1)
    assert service.engine.gap_snapshot(IDENTITY) == ()
    bucket, = service.engine.bucket_snapshot(IDENTITY)
    assert bucket.is_complete and bucket.agg_trade_count == 7
    assert [(kwargs["from_id"], kwargs["limit"]) for _, kwargs in factory.fetch_calls] == expected_calls
    await service.shutdown()
    diagnostics = service.diagnostics()
    assert diagnostics["repair_rows_reused_from_archive"] == reused
    assert diagnostics["repair_archive_reads_rejected"] == int(conflict)
    assert diagnostics["archive_writer"]["rows_archived"] == 7 - reused


@pytest.mark.parametrize(
    ("case", "calls", "verified_count", "rejected"),
    [
        ("verified-only", [], 5, 0),
        ("retention-busy", [], 5, 0),
        ("partial", [(5, 1)], 3, 0),
        ("conflict", [(4, 1)], 4, 0),
        ("midnight", [(5, 2)], 3, 0),
        ("corrupt", [(2, 5)], 0, 1),
        ("orphan", [(2, 5)], 0, 0),
        ("wrong-time", [(2, 5)], 0, 1),
    ],
)
@_async_test
async def test_repair_consumes_committed_official_days_without_download(
    tmp_path, monkeypatch, case, calls, verified_count, rejected,
):
    pytest.importorskip("pyarrow")
    verified_root = tmp_path / "verified"
    start = OFFICIAL_START + (86_400_000 - 5 if case == "midnight" else 100)
    official_ids = range(2, 5) if case in {"partial", "midnight"} else range(2, 7)
    rows = [[str(i), str(100 + i), "1", str(i * 2), str(i * 2 + 1),
             str(start + i + (10 if case == "wrong-time" else 0)), "false"]
            for i in official_ids]
    body, filename = _zip_bytes(rows)
    checksum = f"{hashlib.sha256(body).hexdigest()}  {filename}\n".encode()
    import_official_date_range(
        archive_dir=verified_root, exchange="binance", market_type="futures",
        symbol="BTCUSDT", start=OFFICIAL_DAY, end=OFFICIAL_DAY, require_checksum=True,
        max_rows_per_file=2, opener=lambda url, **_: io.BytesIO(checksum if url.endswith(".CHECKSUM") else body),
    )
    if case == "corrupt":
        local = ParquetRawAggTradeArchive(verified_root)
        next(local.root.rglob("*.parquet")).write_bytes(b"damaged")
    elif case == "orphan":
        next(verified_root.rglob("_verified_import.json")).unlink()

    observed = None
    if case in {"partial", "conflict"}:
        observed = ParquetRawAggTradeArchive(tmp_path / "observed")
        i = 6 if case == "partial" else 4
        observed.append([NormalizedAggTrade.from_market_event(
            _event(i, trade_time_ms=start + i, buyer_maker=case == "conflict"),
        ).to_dict()])
    factory = _Factory()
    factory.repair_rows = {i: _event(i, trade_time_ms=start + i, source=DataSource.HTTP_BACKFILL)
                           for i in range(2, 7)}
    service = TradeFlowService(
        factory, engine=TradeFlowEngine(initial_bucket_complete=True),
        rollup_store=SQLiteTradeFlowRollupStore(tmp_path / "flow.sqlite"),
        raw_archive=observed, verified_archive_root=verified_root,
    )
    try:
        with ExitStack() as locks:
            if case == "retention-busy":
                monkeypatch.setattr(
                    "app.data_engine.market_data.trade_flow_service._VERIFIED_REPAIR_WAIT_SECONDS", 3.0,
                )
                partition = next(verified_root.rglob("_verified_import.json")).parent
                path = ParquetRawAggTradeArchive(verified_root).retention_lease_path(
                    partition.relative_to(verified_root).as_posix(),
                )
                locks.enter_context(partition_lease(path, shared=False, create=True))
            await service.ensure_stream(_key(), consumer_id="verified-repair")
            await factory.emit(_event(1, trade_time_ms=start + 1))
            await factory.emit(_event(7, trade_time_ms=start + 7))
            if case == "retention-busy":
                await _wait_until(lambda: service.diagnostics()["repair_verified_acquisition_waits"] == 1)
                assert not factory.fetch_calls
        await _wait_until(lambda: service.diagnostics()["repairs_succeeded"] == 1)
        assert service.engine.gap_snapshot(IDENTITY) == ()
        assert sum(bucket.agg_trade_count for bucket in service.engine.bucket_snapshot(IDENTITY)) == 7
        assert [(args["from_id"], args["limit"]) for _, args in factory.fetch_calls] == calls
        diagnostics = service.diagnostics()
        assert diagnostics["repair_rows_reused_from_verified_archive"] == verified_count
        assert diagnostics["repair_archive_reads_rejected"] == rejected
        assert diagnostics["repair_archive_id_conflicts"] == int(case == "conflict")
    finally:
        await service.shutdown()


@pytest.mark.parametrize("outcome", ["commit", "abort", "timeout", "already-filled", "local-filled"])
@_async_test
async def test_live_repair_observes_a_separate_official_day_publisher(tmp_path, monkeypatch, outcome):
    pytest.importorskip("pyarrow")
    verified_root = tmp_path / "verified"
    start = OFFICIAL_START + 100
    body, filename = _zip_bytes([
        [str(i), str(100 + i), "1", str(i * 2), str(i * 2 + 1), str(start + i), "false"]
        for i in range(2, 7)
    ])
    archive_file = tmp_path / filename
    archive_file.write_bytes(body)
    publisher_script = """
import hashlib
import io
import sys
from datetime import date
from pathlib import Path
import pyarrow.parquet
from app.data_engine.storage.raw_trade_archive import ParquetRawAggTradeArchive
from app.replay.trade_import import import_official_date_range, trade_archive_day_acquisition

root, source, day = Path(sys.argv[1]), Path(sys.argv[2]), date.fromisoformat(sys.argv[3])
identity = dict(exchange="binance", market_type="futures", symbol="BTCUSDT")
with trade_archive_day_acquisition(ParquetRawAggTradeArchive(root), day=day, **identity) as owns:
    assert owns
    sys.stdout.buffer.write(b"locked\\n")
    sys.stdout.buffer.flush()
    if sys.stdin.readline().strip() == "commit":
        body = source.read_bytes()
        checksum = f"{hashlib.sha256(body).hexdigest()}  {source.name}\\n".encode()
        import_official_date_range(
            archive_dir=root, start=day, end=day, require_checksum=True, **identity,
            opener=lambda url, **_: io.BytesIO(checksum if url.endswith(".CHECKSUM") else body),
        )
"""
    publisher = await asyncio.create_subprocess_exec(
        sys.executable, "-c", publisher_script, str(verified_root), str(archive_file),
        OFFICIAL_DAY.isoformat(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    monkeypatch.setattr(
        "app.data_engine.market_data.trade_flow_service._VERIFIED_REPAIR_WAIT_SECONDS",
        0.2 if outcome == "timeout" else 3.0,
    )
    factory = _Factory()
    factory.repair_rows = {i: _event(i, trade_time_ms=start + i, source=DataSource.HTTP_BACKFILL)
                           for i in range(2, 7)}
    if outcome == "local-filled":
        observed = ParquetRawAggTradeArchive(tmp_path / "observed")
        observed.append([
            NormalizedAggTrade.from_market_event(_event(i, trade_time_ms=start + i)).to_dict()
            for i in range(2, 7)
        ])
        service = TradeFlowService(
            factory, engine=TradeFlowEngine(initial_bucket_complete=True),
            rollup_store=SQLiteTradeFlowRollupStore(tmp_path / "flow.sqlite"),
            raw_archive=observed, verified_archive_root=verified_root,
        )
    else:
        service = _service(factory, tmp_path, verified_archive_root=verified_root)
    try:
        ready = await asyncio.wait_for(publisher.stdout.readline(), timeout=15)
        assert ready.rstrip(b"\r\n") == b"locked"
        await service.ensure_stream(_key(), consumer_id="in-flight-official")
        await factory.emit(_event(1, trade_time_ms=start + 1))
        await factory.emit(_event(7, trade_time_ms=start + 7))
        if outcome != "local-filled":
            await _wait_until(lambda: service.diagnostics()["repair_verified_acquisition_waits"] == 1)
        assert not factory.fetch_calls
        if outcome in {"commit", "abort"}:
            publisher.stdin.write(f"{outcome}\n".encode())
            await publisher.stdin.drain()
            assert await asyncio.wait_for(publisher.wait(), timeout=10) == 0
        elif outcome == "already-filled":
            for i in range(2, 7):
                await service._adopt_repair_trade(
                    IDENTITY, NormalizedAggTrade.from_market_event(factory.repair_rows[i]),
                )
        await _wait_until(lambda: service.diagnostics()["repairs_succeeded"] == 1, timeout=5)
        assert service.engine.gap_snapshot(IDENTITY) == ()
        calls = [(args["from_id"], args["limit"]) for _, args in factory.fetch_calls]
        assert calls == ([(2, 5)] if outcome in {"abort", "timeout"} else [])
        diagnostics = service.diagnostics()
        if outcome == "local-filled":
            assert publisher.returncode is None
            assert diagnostics["repair_verified_acquisition_waits"] == 0
            assert diagnostics["repair_rows_reused_from_archive"] == 5
        assert diagnostics["repair_rows_reused_from_verified_archive"] == (5 if outcome == "commit" else 0)
        assert diagnostics["repair_verified_acquisition_wait_expired"] == int(outcome == "timeout")
    finally:
        if publisher.returncode is None:
            publisher.terminate()
            await publisher.wait()
        await service.shutdown()


@pytest.mark.parametrize(
    ("archived", "proven", "expected_count"),
    [
        ([(10, -1), (11, 0), (12, 10)], True, 3),
        ([(12, -1)], True, 1),
        ([(10, 0), (11, 1), (12, 10)], False, 1),
        ([(10, -1), (12, 10)], False, 1),
        ([(10, -1), (11, 40), (12, 10)], False, 1),
    ],
)
@_async_test
async def test_live_initial_bucket_requires_archive_boundary_and_contiguous_prefix(
    tmp_path, archived, proven, expected_count,
) -> None:
    pytest.importorskip("pyarrow")
    archive = ParquetRawAggTradeArchive(tmp_path / "archive")
    archive.append([
        NormalizedAggTrade.from_market_event(_event(i, trade_time_ms=START_MS + offset)).to_dict()
        for i, offset in archived
    ])
    factory = _Factory()
    store = SQLiteTradeFlowRollupStore(tmp_path / "rollups.sqlite")
    service = TradeFlowService(
        factory, engine=TradeFlowEngine(raw_ring_size=1),
        rollup_store=store, raw_archive=archive,
    )
    await service.ensure_stream(_key(), consumer_id="archive-initial-minute")
    await service.ensure_stream(_key(), consumer_id="archive-initial-sibling")
    await factory.emit(_event(13, trade_time_ms=START_MS + 25))
    await factory.emit(_event(14, trade_time_ms=START_MS + MINUTE))
    await service.shutdown()

    assert not factory.fetch_calls
    assert service.diagnostics()["archive_bootstraps_queued"] == 1
    assert service.diagnostics()["archive_bootstraps_applied"] == int(proven)
    assert service.diagnostics()["archive_writer"]["rows_archived"] == 2
    bucket, next_bucket = service.engine.bucket_snapshot(IDENTITY)
    assert bucket.is_complete is proven
    assert bucket.is_final
    assert bucket.agg_trade_count == expected_count
    assert next_bucket.agg_trade_count == 1
    assert [row.agg_trade_id for row in service.engine.raw_tail(IDENTITY, 1)] == [14]
    reopened = SQLiteTradeFlowRollupStore(tmp_path / "rollups.sqlite")
    stored, = await reopened.query_rollups(
        exchange="binance", market_type="futures", symbol="BTCUSDT",
        start_ms=START_MS, end_ms=START_MS,
    )
    assert stored["is_final"] == 1
    assert stored["is_complete"] == int(proven)
    assert stored["agg_trade_count"] == expected_count


@_async_test
async def test_gap_resync_only_reaches_subscribers_of_the_gapped_symbol(tmp_path):
    factory = _Factory()
    service = _service(factory, tmp_path)
    try:
        for symbol in ("BTCUSDT", "ETHUSDT"):
            await service.ensure_stream(_key(symbol), consumer_id="two-streams")
        btc = service.attach(_key(), recent_limit=0).subscription
        eth = service.attach(_key("ETHUSDT"), recent_limit=0).subscription
        both = service.attach_many([_key(), _key("ETHUSDT")], recent_limit=0).subscription
        await factory.emit(_event(1))
        await service._command_queue.join()
        service.hub.flush_all()
        await btc.receive()
        await both.receive()
        await factory.emit(_event(3))
        await service._command_queue.join()
        service.hub.flush_all()
        assert (await btc.receive()).resync_required
        assert (await both.receive()).resync_required
        await factory.emit(_event(1, symbol="ETHUSDT"))
        await service._command_queue.join()
        service.hub.flush_all()
        healthy = await eth.receive()
        assert healthy.continuity and not healthy.resync_required and healthy.dropped_before == 0
    finally:
        await service.shutdown()


@_async_test
async def test_repair_recovers_after_fast_retries_exhausted(tmp_path):
    factory = _Factory()
    factory.fetch_failures_remaining = 3
    factory.repair_rows = {2: _event(2, source=DataSource.HTTP_BACKFILL)}
    service = _service(factory, tmp_path, repair_retry_backoff_seconds=0.001)
    try:
        await service.ensure_stream(_key(), consumer_id="retry")
        await factory.emit(_event(1))
        await factory.emit(_event(3))
        await _wait_until(lambda: service.diagnostics()["repairs_exhausted"] == 1)
        assert service.diagnostics()["degraded"]
        await factory.emit(_event(4, trade_time_ms=START_MS + 60_000))
        await service._command_queue.join()
        before = service.engine.bucket_snapshot(IDENTITY)[0]
        assert before.is_final and not before.is_complete
        await _wait_until(lambda: service.diagnostics()["repairs_succeeded"] == 1)
        assert len(factory.fetch_calls) == 4
        assert not service.engine.gap_snapshot(IDENTITY)
        assert service.engine.bucket_snapshot(IDENTITY)[0].is_complete
        assert not service.diagnostics()["degraded"]
    finally:
        await asyncio.wait_for(service.shutdown(), 2)

    reopened = SQLiteTradeFlowRollupStore(tmp_path / "trade-flow.sqlite")
    stored, = await reopened.query_rollups(
        exchange="binance", market_type="futures", symbol="BTCUSDT",
        start_ms=START_MS, end_ms=START_MS,
    )
    assert stored["is_final"] and stored["is_complete"]
    assert stored["agg_trade_count"] == 3


@_async_test
async def test_shutdown_wakes_slow_trade_repair_during_persistent_outage(tmp_path):
    factory = _Factory()
    factory.fetch_failures_remaining = 100
    service = _service(factory, tmp_path, repair_retry_backoff_seconds=0.001)
    try:
        await service.ensure_stream(_key(), consumer_id="outage")
        await factory.emit(_event(1))
        await factory.emit(_event(3))
        await _wait_until(lambda: service.diagnostics()["repairs_exhausted"] == 1)
        assert service._pending_repair_tasks
        assert not service.engine.bucket_snapshot(IDENTITY)[0].is_complete
    finally:
        await asyncio.wait_for(service.shutdown(), 0.8)
    assert len(factory.fetch_calls) == 3
    assert not service._pending_repair_tasks
    assert service.diagnostics()["degraded"]
