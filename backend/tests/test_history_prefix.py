"""R129 prefix preparation against canonical SQLite, H127 and B130."""
import asyncio
import threading
from dataclasses import replace

import pytest

from app.data_engine.aggregation.blocks import BlockRevisionChanged, BlockUnavailable
from app.data_engine.aggregation.history_prefix import (
    PREFIX_BYTES,
    EmptyHistoryPrefix,
)
from app.data_engine.data_manager.history_prefix import HistoryPrefixReader
from tests import test_shared_blocks_integration
from tests.test_shared_aggregation_blocks import assert_idle
from tests.test_shared_blocks_integration import DAY, KEY, read_rows, write

dm = test_shared_blocks_integration.dm


@pytest.mark.parametrize('page_rows', [1, 7, 16, 33, 256])
def test_complete_prefix_folds_without_retaining_pages_and_reuses_shared_blocks(dm, page_rows):
    async def check():
        reader = HistoryPrefixReader(dm.query_engine)
        expected = sum(row.volume for row in read_rows(dm))
        async with reader.stage(KEY, 0, 120 * DAY, page_rows=page_rows) as prefix:
            assert prefix.summary.is_authoritative(0, 120 * DAY)
            assert prefix.summary.values.volume == pytest.approx(expected)
            assert prefix.summary.coverage.count == 120
            assert prefix.summary.coverage.ranges == ((0, 120 * DAY),)
            assert prefix.storage_rows == 120
            blocks = dm.shared_blocks.snapshot()
            assert blocks['leases'] == blocks['views'] == blocks['inflight'] == 0
            assert dm.memory_budget.snapshot()['reserved_bytes'] == PREFIX_BYTES * 2
        assert dm.memory_budget.snapshot()['reserved_bytes'] == 0
        async with reader.stage(KEY, 0, 120 * DAY, page_rows=page_rows) as warm:
            assert warm.summary == prefix.summary
            assert warm.storage_rows == 0 and warm.cache_hits > 0
    asyncio.run(check())


@pytest.mark.parametrize("first", [79, 80, 119, 120])
def test_sparse_live_prefix_skips_only_empty_pages_and_keeps_the_gap(
    dm, monkeypatch, first
):
    storage = dm.query_engine.storage
    storage.delete_bars(
        "BTCUSDT", "1d", start_ms=0, end_ms=first * DAY - 1, market_type="futures"
    )
    reader = HistoryPrefixReader(dm.query_engine)
    read = reader._read_page
    seen = []

    def counted(*args):
        value, receipt = read(*args)
        seen.append(receipt.page_range[0] // DAY)
        return value, receipt

    monkeypatch.setattr(reader, "_read_page", counted)

    async def stage():
        async with reader.stage(
            KEY, 0, 120 * DAY, page_rows=16, require_complete=False
        ) as prefix:
            assert not prefix.complete and prefix.start_ms == 0
            assert prefix.summary.coverage.ranges == ((first * DAY, 120 * DAY),)
            assert prefix.pages == len(seen)
            return prefix.summary

    if first == 120:
        with pytest.raises(EmptyHistoryPrefix):
            asyncio.run(stage())
        assert seen == [0, 112]
    else:
        actual = asyncio.run(stage())
        assert seen == [0, *range(first // 16 * 16, 120, 16)]
        seen.clear()
        monkeypatch.setattr(storage, "query_bars_range_presence", None)
        assert asyncio.run(stage()) == actual
        assert seen == list(range(0, 120, 16))
    assert_idle(dm.shared_blocks)
    assert dm.memory_budget.snapshot()["reserved_bytes"] == 0


@pytest.mark.parametrize("bad_result", ["short", "non_boolean", "failed"])
def test_failed_sparse_probe_is_not_an_empty_prefix(dm, monkeypatch, bad_result):
    storage = dm.query_engine.storage
    storage.delete_bars(
        "BTCUSDT", "1d", start_ms=0, end_ms=80 * DAY - 1, market_type="futures"
    )

    def broken(symbol, interval, ranges, **kwargs):
        if bad_result == "failed":
            raise OSError("cannot read canonical ranges")
        if bad_result == "short":
            return [False] * (len(ranges) - 1)
        return [0] * len(ranges)

    monkeypatch.setattr(storage, "query_bars_range_presence", broken)

    async def check():
        reader = HistoryPrefixReader(dm.query_engine)
        with pytest.raises(BlockUnavailable, match="presence"):
            async with reader.stage(
                KEY, 0, 120 * DAY, page_rows=16, require_complete=False
            ):
                pytest.fail("an unverified page skip was adopted")

    asyncio.run(check())
    assert_idle(dm.shared_blocks)
    assert dm.memory_budget.snapshot()["reserved_bytes"] == 0


@pytest.mark.parametrize("retry", [False, True])
def test_sparse_prefix_detects_a_commit_inside_a_skipped_page(dm, monkeypatch, retry):
    storage = dm.query_engine.storage
    rows = read_rows(dm)
    storage.delete_bars(
        "BTCUSDT", "1d", start_ms=0, end_ms=80 * DAY - 1, market_type="futures"
    )
    floor = storage.revision_store.head()
    probe = storage.query_bars_range_presence
    attempts = []

    def racing_probe(*args, **kwargs):
        flags = probe(*args, **kwargs)
        attempts.append(flags)
        if len(attempts) == 1:
            write([rows[20]])
        return flags

    monkeypatch.setattr(storage, "query_bars_range_presence", racing_probe)

    async def stage():
        reader = HistoryPrefixReader(dm.query_engine)
        async with reader.stage(
            KEY, 0, 120 * DAY, page_rows=16, require_complete=False,
            retry_current=lambda: retry,
        ) as prefix:
            assert prefix.acquisition_revision == floor
            assert prefix.summary.coverage.count == 41
            assert prefix.summary.coverage.ranges == (
                (20 * DAY, 21 * DAY), (80 * DAY, 120 * DAY)
            )

    if retry:
        asyncio.run(stage())
        assert len(attempts) == 2
    else:
        with pytest.raises(BlockRevisionChanged):
            asyncio.run(stage())
        assert len(attempts) == 1
    assert_idle(dm.shared_blocks)
    assert dm.memory_budget.snapshot()["reserved_bytes"] == 0


def test_gap_discards_partial_prefix_without_inventing_completion(dm):
    dm.query_engine.storage.delete_bars('BTCUSDT', '1d', start_ms=17 * DAY,
                                       end_ms=17 * DAY, market_type='futures')
    async def check():
        with pytest.raises(BlockUnavailable):
            async with HistoryPrefixReader(dm.query_engine).stage(KEY, 0, 120 * DAY, page_rows=16):
                pytest.fail('gap prefix adopted')
    asyncio.run(check())
    assert_idle(dm.shared_blocks)
    assert dm.memory_budget.snapshot()['reserved_bytes'] == 0


def test_acquisition_floor_precedes_all_pages_and_is_not_upgraded_after_read(dm, monkeypatch):
    reader = HistoryPrefixReader(dm.query_engine)
    floor = dm.query_engine.storage.revision_store.head()
    original = reader._read_page
    called = False
    def writing_before_first_page(*args, **kwargs):
        nonlocal called
        if not called:
            called = True
            write([replace(read_rows(dm)[0], volume=3)])
        return original(*args, **kwargs)
    monkeypatch.setattr(reader, '_read_page', writing_before_first_page)
    async def check():
        async with reader.stage(KEY, 0, 120 * DAY) as prefix:
            assert prefix.acquisition_revision == floor
            assert dm.query_engine.storage.revision_store.head() > floor
    asyncio.run(check())


def test_live_validation_uses_one_durable_read_without_a_new_block_view(dm, monkeypatch):
    async def check():
        reader = HistoryPrefixReader(dm.query_engine)
        async with reader.stage(KEY, 0, 120 * DAY) as prefix:
            pass
        store = dm.query_engine.storage.revision_store
        original = store.read_versions
        calls = []
        def read(series):
            calls.append(series)
            return original(series)
        monkeypatch.setattr(store, 'read_versions', read)
        monkeypatch.setattr(store, 'changes_since', lambda *_a, **_k: pytest.fail('live validation must not consume the shared invalidation cursor'))
        reader.validate(prefix, storage=dm.query_engine.storage, manager=dm.shared_blocks,
                        policy=dm.query_engine.history_policy)
        assert len(calls) == 1
    asyncio.run(check())


@pytest.mark.parametrize('when', ['between_pages', 'after_last_page'])
def test_revision_change_never_returns_a_mixed_prefix(dm, monkeypatch, when):
    reader = HistoryPrefixReader(dm.query_engine)
    original = reader._read_page
    calls = 0
    def changing(*a, **kw):
        nonlocal calls
        result = original(*a, **kw)
        calls += 1
        if calls == (1 if when == 'between_pages' else 8):
            write([replace(read_rows(dm)[0], volume=3)])
        return result
    monkeypatch.setattr(reader, '_read_page', changing)
    async def check():
        with pytest.raises(BlockRevisionChanged):
            async with reader.stage(KEY, 0, 120 * DAY, page_rows=16):
                pytest.fail('stale prefix adopted')
    asyncio.run(check())
    assert_idle(dm.shared_blocks)
    assert dm.memory_budget.snapshot()['reserved_bytes'] == 0


def test_cancel_running_page_drains_physical_work_and_releases_reservation(dm, monkeypatch):
    reader = HistoryPrefixReader(dm.query_engine)
    original = reader._read_page
    entered, release = threading.Event(), threading.Event()
    def blocked(*a, **kw):
        entered.set()
        assert release.wait(5)
        return original(*a, **kw)
    monkeypatch.setattr(reader, '_read_page', blocked)
    async def check():
        async def acquire():
            async with reader.stage(KEY, 0, 120 * DAY):
                pytest.fail('cancelled prefix adopted')
        task = asyncio.create_task(acquire())
        try:
            for _ in range(500):
                if entered.is_set():
                    break
                await asyncio.sleep(.01)
            assert entered.is_set()
            task.cancel()
            await asyncio.sleep(.02)
            assert not task.done()
            assert dm.memory_budget.snapshot()['reserved_bytes'] >= PREFIX_BYTES * 2
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(check())
    assert_idle(dm.shared_blocks)
    assert dm.memory_budget.snapshot()['reserved_bytes'] == 0


def test_oversized_range_is_rejected_before_io(dm, monkeypatch):
    reader = HistoryPrefixReader(dm.query_engine)
    monkeypatch.setattr(reader, '_read_page', lambda *a, **kw: pytest.fail('oversized read'))
    async def check():
        with pytest.raises(ValueError):
            async with reader.stage(KEY, 0, 65_537 * DAY):
                pytest.fail('oversized prefix')
    asyncio.run(check())
