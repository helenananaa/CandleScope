"""Real SQLite canonical changes through the actual live aggregator boundary."""
import asyncio
import sqlite3
import threading
from dataclasses import replace

import pytest

from app.data_engine.bar_aggregator import BarAggregator
from app.data_engine.bar_aggregator.bar_state import ComponentSnapshotOHLCVMerge
from app.data_engine.bar_aggregator.history_prefix_runtime import HistoryPrefixRuntime
from app.data_engine.bar_aggregator.models import MergeMode
from app.data_engine.data_manager.models import DataEventType
from app.data_engine.ingestion.models import DataSource, MarketEvent, StreamType
from app.data_engine.storage import klines_repo
from tests import test_shared_blocks_integration
from tests.test_history_prefix_overlay import component, equal, state
from tests.test_shared_blocks_integration import DAY, KEY, read_rows, write

dm = test_shared_blocks_integration.dm
PRODUCTION_MIN_ROWS = HistoryPrefixRuntime.MIN_ROWS


@pytest.fixture(autouse=True)
def small_controlled_prefix(monkeypatch):
    monkeypatch.setattr(HistoryPrefixRuntime, 'MIN_ROWS', 64)


@pytest.fixture
def runtime(dm, monkeypatch):
    monkeypatch.setattr('time.time', lambda: 120 * DAY / 1000 + 30)
    agg = BarAggregator()
    agg.add_target('BTCUSDT', '121d', market_type='futures')
    recovery = []
    from app.data_engine.data_manager.history_prefix import HistoryPrefixReader
    service = HistoryPrefixRuntime(HistoryPrefixReader(dm.query_engine), agg, recovery.append)
    agg.history_prefix_runtime = service
    return agg, service, recovery


async def feed(agg, row, *, closed=False):
    incoming = replace(component(row, closed=closed), merge_mode=MergeMode.COMPONENT)
    await agg.ingest_bar_input('binance', 'futures', 'BTCUSDT', '121d', incoming,
                               emit_events=False)


def actual(agg):
    return agg.get_bucket_state('BTCUSDT', '121d', 0, market_type='futures')


def reference(dm, tail):
    target = state()
    merge = ComponentSnapshotOHLCVMerge()
    for row in read_rows(dm):
        merge.apply(target, component(row), is_new=False)
    merge.apply(target, component(tail, closed=False), is_new=False)
    return target


def test_warm_prefix_live_tail_and_canonical_correction_match_full_recompute(dm, runtime):
    agg, service, recovery = runtime
    async def check():
        rows = read_rows(dm)
        tail = replace(rows[-1], time=120 * DAY // 1000, volume=4)
        await feed(agg, tail)
        assert await service.seed(KEY, '121d', 0, 120 * DAY)
        assert len(actual(agg).source_snapshots) == 1
        equal(actual(agg), reference(dm, tail))
        write([replace(rows[31], high=rows[31].close, volume=1)])
        tail = replace(tail, volume=8)
        await feed(agg, tail)
        equal(actual(agg), reference(dm, tail))
        assert service.metrics['refreshes'] == 1
        assert not recovery
        await service.close()
    asyncio.run(check())


@pytest.mark.parametrize("repeated", [False, True])
def test_live_prefix_refresh_restarts_at_most_once_with_the_original_floor(dm, runtime, monkeypatch, repeated):
    from app.data_engine.aggregation.blocks import BlockRevisionChanged
    agg, service, recovery = runtime

    async def check():
        rows = read_rows(dm)
        tail = replace(rows[-1], time=120 * DAY // 1000, volume=4)
        await feed(agg, tail)
        assert await service.seed(KEY, "121d", 0, 120 * DAY)
        previous = actual(agg)._history_prefix
        write([replace(rows[31], volume=31)])
        floor = dm.query_engine.storage.revision_store.head()
        read = service.reader._read_page
        calls = []

        def racing_read(*args, **kwargs):
            result = read(*args, **kwargs)
            calls.append(args[4])
            if len(calls) == 1 or repeated:
                write([replace(rows[35], volume=35 + len(calls))])
            return result

        monkeypatch.setattr(service.reader, "_read_page", racing_read)
        changed = replace(tail, volume=8)
        if repeated:
            with pytest.raises(BlockRevisionChanged):
                await feed(agg, changed)
            assert actual(agg)._history_prefix is previous and recovery
        else:
            await feed(agg, changed)
            equal(actual(agg), reference(dm, changed))
            assert actual(agg)._history_prefix.acquisition_revision == floor
            assert not recovery
        assert calls == [None, None]
        await service.close()

    asyncio.run(check())


def test_fresh_prefix_never_upgrades_the_acquisition_of_a_retained_live_tail(dm, runtime):
    agg, service, _ = runtime
    agg.acquisition_revision_provider = lambda: 1
    async def check():
        rows = read_rows(dm)
        tail = replace(rows[-1], time=120 * DAY // 1000, volume=4)
        await feed(agg, tail)
        assert await service.seed(KEY, '121d', 0, 120 * DAY)
        assert actual(agg)._history_prefix.acquisition_revision > 1
        assert actual(agg).acquisition_revision == 1
        write([replace(rows[31], volume=1)])
        await feed(agg, replace(tail, volume=5))
        assert actual(agg).acquisition_revision == 1
        await service.close()
    asyncio.run(check())


def test_failed_source_validation_signals_recovery_without_mutating_tail(dm, runtime, monkeypatch):
    from app.data_engine.aggregation.blocks import BlockUnavailable
    agg, service, recovery = runtime
    async def check():
        tail = replace(read_rows(dm)[-1], time=120 * DAY // 1000, volume=4)
        await feed(agg, tail)
        assert await service.seed(KEY, '121d', 0, 120 * DAY)
        previous = actual(agg)
        def fail(*_args, **_kwargs):
            raise BlockUnavailable('source cannot prove its revision')
        monkeypatch.setattr(service.reader, 'validate', fail)
        with pytest.raises(BlockUnavailable):
            await feed(agg, replace(tail, volume=5))
        equal(actual(agg), previous)
        assert recovery == [replace(KEY, interval='121d')]
        assert service.metrics['failures'] == 1
        await service.close()
    asyncio.run(check())


def test_initial_revision_race_keeps_bounded_owner_for_next_canonical_close(dm, runtime, monkeypatch):
    from app.data_engine.aggregation.blocks import BlockRevisionChanged
    agg, service, _ = runtime
    original = service.reader.validate_bound
    failed = False

    def fail_once(prefix):
        nonlocal failed
        if not failed:
            failed = True
            raise BlockRevisionChanged('canonical backfill advanced during first staging')
        return original(prefix)

    monkeypatch.setattr(service.reader, 'validate_bound', fail_once)

    async def check():
        rows = read_rows(dm)
        assert await service.seed(KEY, '121d', 0, 120 * DAY)
        assert service.owns_target(KEY, '121d')
        # Current previews remain a bounded fine overlay. A later confirmed
        # source input retries canonical staging instead of permanently
        # falling back to a full fine-grained history after one transient race.
        tail = replace(rows[-1], time=120 * DAY // 1000, volume=4)
        await feed(agg, tail)
        assert actual(agg)._history_prefix is None
        await feed(agg, rows[-1], closed=True)
        assert actual(agg)._history_prefix.complete
        equal(actual(agg), reference(dm, tail))
        adopted = service.metrics['adoptions']
        await feed(agg, rows[-2], closed=True)
        assert service.metrics['adoptions'] == adopted
        equal(actual(agg), reference(dm, tail))
        await service.close()

    asyncio.run(check())


@pytest.mark.parametrize("conflicts", [0, 1, 2])
def test_first_recovering_close_drains_delivery_and_restarts_from_page_one(
    dm, runtime, monkeypatch, conflicts
):
    from app.data_engine.aggregation.blocks import BlockRevisionChanged

    agg, service, recovery = runtime

    async def check():
        rows = read_rows(dm)
        dm.query_engine.storage.delete_bars(
            "BTCUSDT", "1d", start_ms=0, end_ms=120 * DAY, market_type="futures"
        )
        assert await service.seed(KEY, "121d", 0, 120 * DAY)
        tail = replace(rows[-1], time=120 * DAY // 1000, volume=4)
        floors = []

        async def flush_pending():
            write([replace(rows[-1], volume=42)])
            floors.append(dm.query_engine.storage.revision_store.head())

        service.flush_delivery = flush_pending
        await feed(agg, tail)
        assert not floors and actual(agg)._history_prefix is None
        write(rows[:-1])
        read = service.reader._read_page
        starts = []

        def racing_page(source, start, end, prefix, cursor, page_rows, cancel, complete):
            result = read(source, start, end, prefix, cursor, 32, cancel, complete)
            if cursor is None:
                starts.append(prefix)
                if len(starts) <= conflicts:
                    # A canonical commit invalidates this attempt's continuation.
                    write([replace(rows[12], volume=500 + len(starts))])
            return result

        monkeypatch.setattr(service.reader, "_read_page", racing_page)
        if conflicts == 2:
            with pytest.raises(BlockRevisionChanged):
                await feed(agg, rows[-1], closed=True)
            assert recovery and actual(agg)._history_prefix is None
        else:
            await feed(agg, rows[-1], closed=True)
            adopted = actual(agg)._history_prefix
            assert adopted.complete and adopted.acquisition_revision == floors[0]
            equal(actual(agg), reference(dm, tail))
            assert not recovery
        assert len(floors) == 1 and starts == [None] * min(1 + conflicts, 2)
        await service.close()

    asyncio.run(check())


@pytest.mark.parametrize("interrupt", ["detach", "cancel"])
def test_interrupted_first_close_discards_late_recovery_pages(
    dm, runtime, monkeypatch, interrupt
):
    from app.data_engine.aggregation.blocks import BlockRevisionChanged

    agg, service, _ = runtime

    async def check():
        rows = read_rows(dm)
        dm.query_engine.storage.delete_bars(
            "BTCUSDT", "1d", start_ms=0, end_ms=120 * DAY, market_type="futures"
        )
        assert await service.seed(KEY, "121d", 0, 120 * DAY)
        write(rows)
        reader = service.reader._read_page
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        calls = 0

        def hold_restart(*args):
            nonlocal calls
            calls += 1
            result = reader(*args)
            if calls == 1:
                write([replace(rows[15], volume=333)])
            else:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)
            return result

        monkeypatch.setattr(service.reader, "_read_page", hold_restart)
        task = asyncio.create_task(feed(agg, rows[-1], closed=True))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if interrupt == "detach":
                agg.remove_target("BTCUSDT", "121d", market_type="futures")
            else:
                task.cancel()
            release.set()
            with pytest.raises(
                BlockRevisionChanged if interrupt == "detach" else asyncio.CancelledError
            ):
                await task
            assert calls == 2 and actual(agg) is None
            assert not service.tasks and not service.metrics["adoptions"]
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await service.close()
        assert dm.memory_budget.snapshot()["reserved_bytes"] == 0

    asyncio.run(check())


def test_empty_delete_repeated_stale_input_and_partial_repair_never_resurrect(dm, runtime):
    agg, service, recovery = runtime
    async def check():
        rows = read_rows(dm)
        assert await service.seed(KEY, '121d', 0, 120 * DAY)
        dm.query_engine.storage.delete_bars('BTCUSDT', '1d', start_ms=0,
                                           end_ms=120 * DAY, market_type='futures')
        for _ in range(3):
            await feed(agg, rows[10], closed=True)
            assert actual(agg) is None
        assert recovery and service.metrics['empty'] == 1
        tail = replace(rows[-1], time=120 * DAY // 1000, volume=7)
        await feed(agg, tail)
        assert actual(agg).volume == 7 and actual(agg)._history_prefix is None
        await feed(agg, rows[10], closed=True)
        assert actual(agg).volume == 7
        write([rows[40]])
        await feed(agg, rows[10], closed=True)
        equal(actual(agg), reference(dm, tail))
        assert actual(agg)._history_prefix.summary.coverage.count == 1
        await service.close()
    asyncio.run(check())


def test_initial_pages_do_not_block_live_overlay_and_detach_discards_late_result(dm, runtime, monkeypatch):
    agg, service, recovery = runtime
    original = service.reader._read_page
    entered, release = threading.Event(), threading.Event()
    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(service.reader, '_read_page', blocked)
    async def check():
        task = asyncio.create_task(service.seed(KEY, '121d', 0, 120 * DAY))
        try:
            while not entered.is_set():
                await asyncio.sleep(.01)
            tail = replace(read_rows(dm)[-1], time=120 * DAY // 1000, volume=5)
            await asyncio.wait_for(feed(agg, tail), 1)
            assert actual(agg).volume == 5
            agg.remove_target('BTCUSDT', '121d', market_type='futures')
            release.set()
            assert await task
            assert actual(agg) is None and not service.targets
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await service.close()
        assert dm.memory_budget.snapshot()['reserved_bytes'] == 0
    asyncio.run(check())


def test_shutdown_waits_for_physical_page_and_releases_handoff_capacity(dm, runtime, monkeypatch):
    agg, service, _ = runtime
    original = service.reader._read_page
    entered, release = threading.Event(), threading.Event()
    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(service.reader, '_read_page', blocked)
    async def check():
        seed = asyncio.create_task(service.seed(KEY, '121d', 0, 120 * DAY))
        try:
            while not entered.is_set():
                await asyncio.sleep(.01)
            stopping = asyncio.create_task(service.close())
            await asyncio.sleep(.05)
            assert not stopping.done()
            release.set()
            await stopping
            assert seed.cancelled()
            assert not service.tasks and not service.targets
            assert actual(agg) is None
        finally:
            release.set()
            await asyncio.gather(seed, return_exceptions=True)
        assert dm.memory_budget.snapshot()['reserved_bytes'] == 0
    asyncio.run(check())


def test_actual_data_manager_warm_start_uses_bounded_storage_pages_and_cache(dm, monkeypatch):
    monkeypatch.setattr('time.time', lambda: 120 * DAY / 1000 + 30)
    original = dm.query_engine.storage.query_bars
    calls = []
    def query(*args, **kwargs):
        calls.append((threading.current_thread().name, kwargs.get('limit')))
        return original(*args, **kwargs)
    monkeypatch.setattr(dm.query_engine.storage, 'query_bars', query)
    async def check():
        dm.bar_aggregator.add_target('BTCUSDT', '121d', market_type='futures')
        await dm.warm_start.seed_if_needed('BTCUSDT', '121d', exchange='binance',
                                          market_type='futures', had_stream=True)
        current = actual(dm.bar_aggregator)
        assert current is not None and current._history_prefix is not None
        assert current.tick_count == 120 and not current.source_snapshots
        cached = dm.cache.get_latest(replace(KEY, interval='121d'), 1)
        assert len(cached) == 1 and cached[0].volume == current.volume
        assert calls and all(limit is not None and limit <= 257 for _thread, limit in calls)
        assert all(name != threading.main_thread().name for name, _limit in calls)
        assert dm.history_prefix_runtime.snapshot()['adoptions'] == 1
    asyncio.run(check())


def test_early_first_subscription_seeds_only_the_current_10007m_bucket(dm, monkeypatch):
    minute = 60_000
    start = 10007 * minute
    monkeypatch.setattr(HistoryPrefixRuntime, "MIN_ROWS", PRODUCTION_MIN_ROWS)
    monkeypatch.setattr("time.time", lambda: (start + 8 * minute + 30_000) / 1000)
    from tests.test_mixed_history_reader import row
    storage = dm.query_engine.storage
    storage.upsert_bars("BTCUSDT", "1m", [row(start + i * minute, minute) for i in range(-2, 8)],
                        source="backfill", market_type="futures")
    calls = []
    read = storage.query_bars
    def query(**kwargs):
        calls.append(kwargs["start_ms"])
        return read(**kwargs)
    monkeypatch.setattr(storage, "query_bars", query)
    async def check():
        dm.bar_aggregator.add_target("BTCUSDT", "10007m", market_type="futures")
        await dm.warm_start.seed_if_needed("BTCUSDT", "10007m", exchange="binance",
                                          market_type="futures", had_stream=True)
        assert calls == [start]
        current = dm.bar_aggregator.get_bucket_state("BTCUSDT", "10007m", start, market_type="futures")
        assert current.tick_count == current.volume == current.trades == 8
        assert not current._history_prefix
    asyncio.run(check())


def test_large_new_bucket_and_partial_history_do_not_query_previous_full_bucket(dm, monkeypatch):
    monkeypatch.setattr('time.time', lambda: 30)
    # An already admitted large prefix can become empty after deletion; that
    # recovery behavior is independent of the default size selection policy.
    monkeypatch.setattr(HistoryPrefixRuntime, 'MIN_ROWS', 0)
    original = dm.query_engine.storage.query_bars
    calls = []
    def query(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)
    monkeypatch.setattr(dm.query_engine.storage, 'query_bars', query)
    async def check():
        dm.bar_aggregator.add_target('BTCUSDT', '121d', market_type='futures')
        await dm.warm_start.seed_if_needed('BTCUSDT', '121d', exchange='binance',
                                          market_type='futures', had_stream=True)
        assert not calls and actual(dm.bar_aggregator) is None
        monkeypatch.setattr('time.time', lambda: 120 * DAY / 1000 + 30)
        dm.query_engine.storage.delete_bars('BTCUSDT', '1d', start_ms=0,
                                           end_ms=0, market_type='futures')
        await dm.warm_start.seed_if_needed('BTCUSDT', '121d', exchange='binance',
                                          market_type='futures', had_stream=True)
        current = actual(dm.bar_aggregator)
        assert current is not None and current._history_prefix is not None
        assert not current._history_prefix.complete
        assert calls and all(call.get('limit', 1000000) <= 257 for call in calls)
    asyncio.run(check())


def test_forming_fanout_reuses_reads_and_observes_a_mid_dispatch_commit(dm, runtime, monkeypatch):
    agg, service, _ = runtime
    intervals = ("121d", "122d")
    agg.add_target("BTCUSDT", intervals[1], market_type="futures")
    store = dm.query_engine.storage.revision_store
    original = store._read_versions
    reads = []

    def count_read(conn, keys):
        reads.append(conn)
        return original(conn, keys)

    async def check():
        for interval in intervals:
            assert await service.seed(KEY, interval, 0, 120 * DAY)
        monkeypatch.setattr(store, "_read_versions", count_read)
        rows = read_rows(dm)
        tail = replace(rows[-1], time=120 * DAY // 1000, volume=4)
        changed = replace(rows[31], volume=rows[31].volume / 2)
        arrivals = []
        amend = False

        async def dispatch(exchange, market_type, symbol, interval, incoming):
            await agg._handle_bar_input(exchange, market_type, symbol, interval, incoming,
                                        emit_events=False)
            arrivals.append(interval)
            if amend and len(arrivals) == 1:
                write([changed])

        agg._router.set_on_bar_input(dispatch)

        async def send(sequence, *, closed=False):
            await agg.on_market_event(MarketEvent(
                event_type=StreamType.KLINE, symbol="BTCUSDT", exchange="binance",
                market_type="futures", event_time_ms=120 * DAY + sequence,
                received_at_ms=120 * DAY + sequence, sequence=120 * DAY + sequence,
                source=DataSource.WEBSOCKET,
                data=dict(interval="1d", open_time=120 * DAY, close_time=121 * DAY - 1,
                          open=tail.open, high=tail.high, low=tail.low, close=tail.close,
                          volume=tail.volume, quote_volume=tail.quote_volume, trades=tail.trades,
                          taker_buy_base=tail.taker_buy_base, taker_buy_quote=tail.taker_buy_quote,
                          is_closed=closed),
            ))

        await send(1)
        assert set(arrivals) == set(intervals)
        assert len(reads) == 1
        # The connection lives only for that input.
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            reads[0].execute("SELECT 1")
        before = reference(dm, tail)
        arrivals.clear()
        reads.clear()
        amend = True
        await send(2)
        assert len(reads) >= 2 and reads[0] is reads[1]
        first, second = arrivals
        assert agg.get_bucket_state("BTCUSDT", first, 0, market_type="futures").volume == pytest.approx(before.volume)
        equal(agg.get_bucket_state("BTCUSDT", second, 0, market_type="futures"), reference(dm, tail))
        amend = False
        await send(3)
        for interval in intervals:
            equal(agg.get_bucket_state("BTCUSDT", interval, 0, market_type="futures"), reference(dm, tail))
        reads.clear()
        await send(4, closed=True)
        assert len(reads) == 2 and reads[0] is not reads[1]
        await service.close()

    asyncio.run(check())


def test_production_size_stream_warm_start_publishes_one_durable_close(dm, monkeypatch):
    monkeypatch.setattr(HistoryPrefixRuntime, "MIN_ROWS", PRODUCTION_MIN_ROWS)
    # A prime target width above the threshold resolves to the 1m source.
    interval = "2053m"
    step = 60_000
    count = 2053
    final_open = (count - 1) * step
    clock = [final_open + 1_000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)
    assert count - 1 >= PRODUCTION_MIN_ROWS
    values = dict(open=1.0, high=3.0, low=0.5, close=2.0, volume=2.0,
                  quote_volume=4.0, trades=1, taker_buy_base=1.0, taker_buy_quote=2.0)
    klines_repo.upsert_klines("BTCUSDT", "1m", [
        dict(values, open_time=index * step, close_time=(index + 1) * step - 1)
        for index in range(count - 1)
    ], source="backfill", market_type="futures")

    class CapturingIngestion:
        async def start(self, *, interval, on_market_event, **_identity):
            assert interval == "1m"
            self.on_market_event = on_market_event
            return self

        async def stop(self):
            pass

    ingestion = CapturingIngestion()
    dm.set_ingestion_factory(ingestion)
    closed = []
    published = asyncio.Event()

    async def observe(event):
        closed.append(event)
        published.set()

    async def check():
        try:
            await dm.start()
            await dm.subscribe_async(
                observe, symbol="BTCUSDT", interval=interval, market_type="futures",
                event_types={DataEventType.BAR_CLOSED}, continuity="gap_aware",
            )
            await dm.ensure_stream("BTCUSDT", interval, market_type="futures")
            prefix = dm.history_prefix_runtime.snapshot()["last_adoption"]
            assert prefix["accepted_slots"] == count - 1 and prefix["pages"] > 1
            assert prefix["complete"]
            clock[0] = count * step
            event = MarketEvent(
                event_type=StreamType.KLINE, symbol="BTCUSDT", exchange="binance",
                market_type="futures", event_time_ms=clock[0], received_at_ms=clock[0],
                sequence=clock[0], source=DataSource.WEBSOCKET,
                data=dict(values, interval="1m", open_time=final_open,
                          close_time=clock[0] - 1, is_closed=True),
            )
            await ingestion.on_market_event(event)
            await asyncio.wait_for(published.wait(), timeout=5)
            await ingestion.on_market_event(event)
            await asyncio.sleep(0)
            assert len(closed) == 1
            assert closed[0].bar.volume == 2 * count
            assert closed[0].detail["storage_revision"] > 0
            assert dm.bar_aggregator.get_bucket_state("BTCUSDT", interval, 0, market_type="futures") is None
            persisted = dm.query_engine.storage.query_bars(
                "BTCUSDT", interval, start_ms=0, end_ms=0, market_type="futures",
            )
            assert len(persisted) == 1 and persisted[0]["volume"] == 2 * count

        finally:
            await dm.shutdown()

    asyncio.run(check())


def test_default_size_selection_keeps_small_histories_on_legacy_path(dm, runtime, monkeypatch):
    agg, service, _ = runtime
    monkeypatch.setattr(HistoryPrefixRuntime, 'MIN_ROWS', 2048)
    async def check():
        assert not await service.seed(KEY, '121d', 0, 120 * DAY)
        assert not service.targets and actual(agg) is None
        await service.close()
    asyncio.run(check())


def test_new_bucket_warm_fallback_does_not_expand_an_owned_previous_prefix(dm, monkeypatch):
    monkeypatch.setattr('time.time', lambda: 120 * DAY / 1000 + 30)
    original = dm.query_engine.storage.query_bars
    calls = []
    def query(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)
    async def check():
        dm.bar_aggregator.add_target('BTCUSDT', '121d', market_type='futures')
        await dm.warm_start.seed_if_needed('BTCUSDT', '121d', exchange='binance',
                                          market_type='futures', had_stream=True)
        assert actual(dm.bar_aggregator)._history_prefix is not None
        monkeypatch.setattr('time.time', lambda: 121 * DAY / 1000 + 30)
        monkeypatch.setattr(dm.query_engine.storage, 'query_bars', query)
        await dm.warm_start.seed_if_needed('BTCUSDT', '121d', exchange='binance',
                                          market_type='futures', had_stream=True)
        assert calls and all(call['start_ms'] >= 121 * DAY for call in calls)
    asyncio.run(check())
