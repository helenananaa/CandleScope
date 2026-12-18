"""Cold SQL/CCXT handoff through the actual scheduler, with no live network."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.data_engine.backfill.fetcher import HistoricalFetcher
from app.data_engine.backfill.lookahead import ColdTurn, _ReadAhead
from app.data_engine.backfill.models import BackfillTask
from app.data_engine.data_manager.backfill_contracts import RepairRequest
from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
from app.data_engine.data_manager.backfill_scheduler import (
    BackfillScheduler,
    _FetchChunk,
)
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import (
    StreamDescriptor,
    StreamType,
    TransportRequest,
)
from app.data_engine.ingestion.transport import TransportError, TransportLayer
from app.data_engine.interval_policy import parse_interval_ms
from app.data_engine.storage import kline_sources, klines_repo
from app.data_engine.storage.gap_ledger import GapLedger
from app.data_engine.storage.revisions import Acquisition, acquisition_scope
from app.exchanges.ccxt_ext.venue_history import (
    _binance_snapshot_time,
    _fetch_binance_raw,
)
from app.exchanges.rate_limits import RateLimitManager
from tests.test_binance_backfill_fetcher import _make_binance_rows
from tests.test_ccxt_fork_kline import MARKET, fork_exchange
from tests.test_mixed_backfill_composed_admission import (
    WIDTH,
    engine_for,
    options,
)
from tests.test_mixed_backfill_composed_admission import composed_dm as composed_dm  # noqa: PLC0414 - re-export shared pytest fixture


@pytest.mark.parametrize(
    "mode", ["reuse", "disabled", "tight_memory", "cancel", "failure", "truncated", "off_grid"]
)
def test_cold_lookahead_needs_matching_dispatch_to_journal(composed_dm, monkeypatch, mode):
    manager = composed_dm
    engine = engine_for(manager.query_engine)
    engine.config.mixed_history_lookahead = mode != "disabled"
    if mode == "tight_memory":
        budget = manager.memory_budget
        budget.unregister("history-backfill")
        budget.register("history-backfill", limit_bytes=24 * 1024 * 1024, usage=dict)
    ingestion = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=True)
    transport = TransportLayer(ingestion)
    fetcher = HistoricalFetcher(engine.config, transport, ingestion)
    engine._fetcher = fetcher
    fetcher._rate_limit_manager = RateLimitManager()
    exchange = fork_exchange()
    width = WIDTH
    start, stop = 2981, 2993
    seen, staged, problems, normal = [], [], [], []
    active = peak = 0
    entered = asyncio.Event()

    async def clock(params):
        return (stop + 1) * width

    async def fetch(params):
        step = parse_interval_ms(params["interval"])
        rows = _make_binance_rows(params["limit"], step)
        for row in rows:
            row[0] += params["startTime"]
            row[6] += params["startTime"]
            # Give every grid the same per-minute volumes and counts.
            for i in (5, 7, 9, 10):
                row[i] = str(float(row[i]) * (step // 60_000))
            row[8] *= step // 60_000
        await asyncio.sleep(0)
        return rows

    exchange.fetch_time = clock
    exchange.fapiPublicGetKlines = fetch

    class Pool:
        @asynccontextmanager
        async def request(self, selection):
            yield exchange

        async def resolve_symbol(self, *args, **kwargs):
            return MARKET["symbol"]

    async def read(req):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        key = req.interval, req.start_ms, req.end_ms
        try:
            if req.staged_page is not None:
                staged.append(key)
                entered.set()
                if mode == "cancel":
                    await asyncio.Future()
                if mode == "failure":
                    raise TransportError("preview unavailable")
            else:
                normal.append(key)
            messages = await _fetch_binance_raw(req, ingestion, Pool())
            seen.append(key)
            if req.staged_page is not None:
                if mode == "truncated":
                    return messages[:-1]
                if mode == "off_grid":
                    messages[-1].payload["timestamp"] += 1
                    return messages
                if any("_source_receipt" in msg.payload for msg in messages):
                    problems.append("issued receipt ahead of admission")
                if kline_sources.latest(req.descriptor, req.start_ms) is not None:
                    problems.append("premature selection")
            return messages
        finally:
            active -= 1

    monkeypatch.setattr(transport, "_http_fetch", read)

    async def run():
        coordinator = BackfillCoordinator(
            storage=manager.query_engine.storage,
            bars_backfilled=manager.on_bars_backfilled,
            emit_event=manager.emit_event,
            source_available=manager.source_storage_available,
            engine=engine,
            loop=asyncio.get_running_loop(),
            gap_ledger=GapLedger(klines_repo.KLINES_DB_PATH),
            max_concurrency=1,
            chunk_bars=1000,
            max_retries=1,
        )
        manager.set_backfill_trigger(coordinator.trigger)
        params = {
            **options(manager),
            "start_ms": start * width,
            "end_ms": stop * width - 1,
            "limit": stop - start,
        }
        try:
            query = manager.query_composed(
                "BTCUSDT",
                "10007m",
                **params,
                auto_backfill=True,
                backfill_reason="initial_history",
                backfill_requester="klines_history",
                backfill_metadata={"history_calendar_id": "crypto.24x7.utc"},
            )
            if mode == "cancel":
                await asyncio.wait_for(entered.wait(), 10)
                return
            result = await asyncio.wait_for(
                coordinator.wait_for_request(query.metadata["backfill_request_ids"][0]), 20
            )
            assert result.verified_contiguous and not result.remaining_missing_bars, result.error
            final = manager.query_composed("BTCUSDT", "10007m", **params)
            assert final.complete and len(final.bars) == stop - start
            assert all(
                bar.trusted_final and bar.trades == 100070 and bar.volume == 15010.5 for bar in final.bars
            )
        finally:
            await coordinator.shutdown()
            await exchange.close()

    asyncio.run(run())
    assert bool(staged) == (mode not in {"disabled", "tight_memory"})
    assert not problems and active == 0 and peak <= 2
    assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
    assert not fetcher._semaphore.locked()

    def opens(calls):
        return [(unit, ts) for unit, lo, hi in calls for ts in range(lo, hi + 1, parse_interval_ms(unit))]

    if mode == "reuse":
        # A minute page can also span two candles *within* a single
        # scheduler group. Only cross-group pages feed two consumers.
        slices = fetcher.metrics.get_counter("lookahead_slices")
        assert slices >= 2 and slices % 2 == 0
        assert fetcher.metrics.get_counter("lookahead_hits") == len(staged) + slices // 2
        # A shared HTTP page is consumed as two disjoint journal slices.
        assert fetcher.metrics.get_counter("http_pages_fetched") == len(seen)
        assert len(opens(seen)) == len(set(opens(seen)))
        for interval, lo, hi in staged:
            desc = StreamDescriptor("BTCUSDT", StreamType.KLINE, interval=interval, market_type="futures")
            assert all(len(kline_sources.observations(desc, ts)) == 1 for ts in (lo, hi))
    elif mode in {"failure", "truncated", "off_grid"}:
        # Fall back to ordinary windows. No optimistic absence proof.
        assert fetcher.metrics.get_counter("lookahead_hits") == 0
        assert set(opens(staged)) <= set(opens(normal))
    elif mode == "cancel":
        for interval, first, _ in staged:
            desc = StreamDescriptor("BTCUSDT", StreamType.KLINE, interval=interval, market_type="futures")
            assert kline_sources.latest(desc, first) is None


def test_concurrent_snapshot_check_reuses_only_sufficient_time():
    async def run():
        calls = 0

        async def clock(_params):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            return 90_000

        exchange = SimpleNamespace(fetch_time=clock)
        req = TransportRequest(
            StreamDescriptor("BTCUSDT", StreamType.KLINE, interval="1m", market_type="futures"),
            end_ms=0,
            history_projection=True,
        )
        await asyncio.gather(*(_binance_snapshot_time(exchange, req, futures=True) for _ in range(3)))
        assert calls == 1
        await _binance_snapshot_time(exchange, replace(req, end_ms=60_000), futures=True)
        assert calls == 2

    asyncio.run(run())


@pytest.mark.parametrize("change", ["deletion", "rebind", "disabled", "smaller_cap"])
def test_lookahead_rechecks_owner_and_budget_after_io(composed_dm, change):
    engine = engine_for(composed_dm.query_engine)
    ingestion = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=True)
    transport = TransportLayer(ingestion)
    fetcher = HistoricalFetcher(engine.config, transport, ingestion)
    engine._fetcher = fetcher
    task = BackfillTask("BTCUSDT", "1m", 60_000, 120_000, exchange="binance", market_type="futures")

    async def run():
        owner = _ReadAhead(engine, 0, lambda: True, None)
        turn = ColdTurn(owner, None)
        turn.binding = SimpleNamespace(validate=lambda: None)
        req = fetcher._pagination_policy(task).first_request(task, batch_size=1000, now_ms=10**12)

        async def response():
            if change == "disabled":
                engine.config.mixed_history_lookahead = False
            if change == "rebind":
                engine._fetcher = HistoricalFetcher(engine.config, transport, ingestion)
            if change == "smaller_cap":
                engine.config.fetch_max_total_bars = 1
            # The consumer must decline before any receipt is requested.
            return req, [object(), object()]

        turn.pages[task.task_key] = asyncio.create_task(response())
        with acquisition_scope(Acquisition(1, delete_revision=int(change == "deletion"))):
            assert await turn.take(fetcher, task) is None

    asyncio.run(run())


def _single_lane():
    return BackfillScheduler(
        execute=None,
        future_for=None,
        complete=None,
        finalize=None,
        on_queued=None,
        max_concurrency=1,
    )


def test_successor_yields_to_a_new_chart_and_drops_replaced_or_delayed_chunks():
    scheduler = _single_lane()
    request = RepairRequest(
        "BTCUSDT",
        "10007m",
        WIDTH,
        WIDTH,
        market_type="futures",
        reason="initial_history",
        metadata={
            "interval_work_plan": {"source_factor": 10007, "source_padding_bars": 3},
            "required_history_composition": True,
            "query_reason": "query_empty",
            "history_calendar_id": "crypto.24x7.utc",
        },
    )
    active = _FetchChunk("a:1", "a", request, 1)
    peer = _FetchChunk("a:0", "a", replace(request, start_ms=0, end_ms=0), 0)
    scheduler._tasks[active.chunk_id] = object()
    scheduler._chunks.update({"a:1": active, "a:0": peer})
    scheduler._requests["a"] = SimpleNamespace(
        completed=1,
        request=request,
        stale=False,
        cancel_requested=False,
        failed=None,
    )
    original, _, live = scheduler._lookahead_successor(active, WIDTH)
    assert original is peer and live()
    scheduler._requests["b"] = SimpleNamespace(stale=False, cancel_requested=False, failed=None)
    scheduler._chunks["b:1"] = _FetchChunk("b:1", "b", replace(request, symbol="ETHUSDT"), 1)
    assert not live() and scheduler._lookahead_successor(active, WIDTH) is None
    # Visible peers finish first. Lower-priority seed/tail maintenance
    # still pending afterwards must not permanently disable the handoff.
    scheduler._chunks["b:1"].request.priority = request.priority + 1
    assert live()
    scheduler._chunks["b:1"].request.priority = request.priority - 1
    assert not live()
    del scheduler._chunks["b:1"]
    assert live()
    peer.eligible_at_monotonic = float("inf")
    assert not live()
    peer.eligible_at_monotonic = 0
    scheduler._chunks["a:0"] = replace(peer)
    assert not live()


def test_shutdown_drains_previews_if_new_owner_never_starts(composed_dm):
    async def run():
        scheduler = _single_lane()
        engine = engine_for(composed_dm.query_engine)
        config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=True)
        engine._fetcher = HistoricalFetcher(engine.config, TransportLayer(config), config)
        request = RepairRequest("BTCUSDT", "10007m", 0, 0, market_type="futures")
        owner = _FetchChunk("a:0", "a", request, 0)
        turn = ColdTurn(None, None)
        turn.peer = owner
        preview = turn.outgoing = _ReadAhead(engine, 0, lambda: True, None)
        preview.lease.enter_context(engine.memory_budget.reserve("history-backfill", 8192))
        draining = asyncio.Event()

        async def blocked():
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                draining.set()

        preview.job = asyncio.create_task(blocked())
        await asyncio.sleep(0)
        scheduler._chunks[owner.chunk_id] = owner
        task = scheduler._tasks[owner.chunk_id] = asyncio.create_task(scheduler._run_chunk(owner))
        await turn.finish(task)
        await scheduler.shutdown()
        assert draining.is_set() and preview.job.cancelled()
        assert engine.memory_budget.snapshot()["reserved_bytes"] == 0

    asyncio.run(run())
