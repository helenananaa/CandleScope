"""Composed-history permissions through real DM, HTTP and the old scheduler."""
import asyncio
import sys
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.v1.klines as api
from app.core import config as core_config
from app.data_engine.data_manager import DataManager
from app.data_engine.data_manager.config import DataManagerConfig
from app.data_engine.history.cover_plan import CoverBudgetExceeded
from app.data_engine.interval_resolution import IntervalResolutionError
from app.data_engine.history.exchange_policy import ExchangeHistoryPolicyResolver
from app.data_engine.history.service import HistoryAvailabilityService
from app.data_engine.storage import klines_repo
from tests.test_mixed_backfill_plan import engine_for, gap
from tests.test_mixed_backfill_pipeline import Upstream, META
from tests.test_mixed_history_reader import row, MINUTE, FIELDS

CONTRACT = 'binance.usdm.trade-klines/base-utc/1'
WIDTH = 10007 * MINUTE


@pytest.mark.parametrize("inside", [False, True])
def test_sparse_old_write_does_not_disable_cold_cover_or_hide_finer_amendments(composed_dm, inside):
    from app.data_engine.backfill.mixed_plan import build_mixed_backfill_plan
    from app.data_engine.interval_policy import parse_interval_ms
    from app.data_engine.storage.revisions import ensure_acquisition
    query = composed_dm.query_engine
    engine = engine_for(query)
    target = gap()
    first = 111 * WIDTH
    target.start_ms = target.end_ms = first
    for interval, step in (("1m", MINUTE), ("1h", 60 * MINUTE)):
        query.storage.upsert_bars("BTCUSDT", interval, [row(0, step), row(120 * WIDTH, step)],
                                  source="backfill", market_type="futures")
    change = first + 960 * MINUTE
    if inside:
        query.storage.upsert_bars("BTCUSDT", "3m", [row(change, 3 * MINUTE)],
                                  source="data_manager_amended", market_type="futures")
    report = {}

    async def run():
        try:
            with ensure_acquisition(query.storage.revision_store.head()):
                return await build_mixed_backfill_plan(engine, [target],
                    {"required_history_composition": CONTRACT}, report)
        finally:
            await engine.close()

    plan = asyncio.run(run())
    assert report["mixed_plan_probe_reads"] > 0
    if inside:
        assert "mixed_cold_candidates" not in report and report["mixed_plan_refinements"] > 0
        if plan is not None:
            for task in plan.derived_source_windows:
                width = parse_interval_ms(task.interval)
                assert width <= 3 * MINUTE or not task.start_ms <= change < task.end_ms + width
    else:
        assert plan is not None and plan.estimated_requests <= 3
        assert report["mixed_cold_candidates"] > 0
        assert sum(task.estimated_bars * parse_interval_ms(task.interval)
                   for task in plan.derived_source_windows) == WIDTH


class ClosingUpstream(Upstream):
    async def close(self):
        pass


@pytest.fixture
def composed_dm(tmp_path, monkeypatch):
    database = tmp_path / 'composed.sqlite'
    monkeypatch.setattr(klines_repo, 'KLINES_DB_PATH', database)
    monkeypatch.setattr(core_config, 'KLINES_DB_PATH', database)
    klines_repo.init_klines_storage()
    config = DataManagerConfig()
    config.query.auto_backfill = False
    manager = DataManager(config)
    manager.set_storage(klines_repo.KlinesRepoAdapter())
    yield manager
    asyncio.run(manager.shutdown())
    assert manager.memory_budget.snapshot()['reserved_bytes'] == 0


def forbidden(*args, **kwargs):
    raise AssertionError('forbidden composed-history outlet: ' + sys._getframe(1).f_code.co_name)


def options(manager):
    return dict(start_ms=0, end_ms=WIDTH - 1, limit=1, market_type='futures',
        composition_contract=CONTRACT, min_revision=manager.query_engine.storage.revision_store.head())


def enough_count_to_reach_cover(manager):
    # Counts deliberately include the last day crossing a target boundary.
    # Their upper bound must never replace the actual exact-cover checks.
    day = 1440 * MINUTE
    manager.query_engine.storage.upsert_bars('BTCUSDT', '1d',
        [row(opened, day) for opened in range(0, 21 * day, day)],
        source='backfill', market_type='futures')
    manager.query_engine._cache.revision_consumer.sync(force=True)


def test_missing_composed_sources_submit_the_target_with_the_same_contract(composed_dm, monkeypatch):
    manager = composed_dm
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    submissions = []
    manager.set_backfill_trigger(lambda *args, **kwargs: submissions.append((args, kwargs)) or 'composed-1')
    result = manager.query_composed('BTCUSDT', '10007m', auto_backfill=True, **options(manager))
    assert not result.bars and not result.complete and result.retryable
    assert result.history_state == 'pending' and result.backfill_triggered
    assert len(submissions) == 1 and submissions[0][0][1] == '10007m'
    assert submissions[0][1]['metadata']['required_history_composition'] == CONTRACT


@pytest.mark.parametrize('fault', ['disabled', 'contract', 'calendar'])
def test_unsupported_composed_mode_never_enters_the_legacy_reader(composed_dm, monkeypatch, fault):
    manager = composed_dm
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    arguments = options(manager)
    if fault == 'disabled':
        manager.query_engine._cfg.mixed_custom_history = False
    elif fault == 'contract':
        arguments['composition_contract'] = 'unavailable-version'
    else:
        monkeypatch.setattr(manager.query_engine, '_calendar_for', lambda *args: None)
        manager.query_engine.set_history_policy(ExchangeHistoryPolicyResolver(HistoryAvailabilityService()))
    with pytest.raises(IntervalResolutionError) as failed:
        manager.query_composed('BTCUSDT', '10007m', **arguments)
    assert failed.value.code.value == 'history_composition_unavailable'


def test_planning_work_limit_retains_stored_partial_without_new_repair(composed_dm, monkeypatch):
    manager = composed_dm
    enough_count_to_reach_cover(manager)
    manager.query_engine.storage.upsert_bars('BTCUSDT', '10007m', [row(0, WIDTH)],
        source='backfill_aggregated', market_type='futures')
    @contextmanager
    def exhausted(*args, **kwargs):
        raise CoverBudgetExceeded('controlled work bound')
        yield
    monkeypatch.setattr(manager.query_engine, 'read_mixed_history_blocks', exhausted)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    manager.set_backfill_trigger(forbidden)
    result = manager.query_composed('BTCUSDT', '10007m', **{
        **options(manager), 'end_ms': 2 * WIDTH - 1, 'limit': 2, 'auto_backfill': True})
    assert len(result.bars) == 1 and result.bars[0].trusted_final
    assert not result.complete and result.retryable and result.history_state == 'pending'
    assert result.metadata['history_composition_deferred']
    assert not result.missing_ranges and not result.backfill_triggered
    assert result.metadata['target_materialized_written'] == 0


@pytest.mark.parametrize('wait', [0, 1500])
def test_real_http_work_deferral_cannot_become_a_verification_repair(composed_dm, monkeypatch, wait):
    manager = composed_dm
    enough_count_to_reach_cover(manager)
    monkeypatch.setattr('time.time', lambda: (2 * WIDTH + 1000) / 1000)
    entered = []
    @contextmanager
    def exhausted(*args, **kwargs):
        entered.append(True)
        raise CoverBudgetExceeded('controlled work bound')
        yield
    monkeypatch.setattr(manager.query_engine, 'read_mixed_history_blocks', exhausted)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    monkeypatch.setattr(api, '_submit_verification_repairs', forbidden)
    monkeypatch.setattr(api, '_schedule_related_interval_warmup', forbidden)
    manager.set_backfill_trigger(forbidden)
    app = FastAPI()
    app.state.data_manager = manager
    app.include_router(api.router, prefix='/api/v1')
    with TestClient(app) as client:
        response = client.get('/api/v1/klines/history/composed', params=dict(symbol='BTCUSDT',
            interval='10007m', count_back=2, market_type='futures', max_wait_ms=wait,
            composition_contract=CONTRACT))
    assert entered
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result['complete'] and result['retryable'] and result['history_state'] == 'pending'
    assert not result['backfill_triggered'] and result['cache']['history_composition_deferred']


def test_required_composition_cannot_fall_back_when_engine_rollout_is_off(composed_dm):
    engine = engine_for(composed_dm.query_engine)
    engine.config.mixed_custom_history = False
    upstream = ClosingUpstream()
    engine._fetcher = upstream
    async def run():
        try:
            return await engine.run('BTCUSDT', intervals=['10007m'], range_start_ms=0,
                range_end_ms=0, exchange='binance', market_type='futures',
                metadata={**META, 'required_history_composition': CONTRACT})
        finally:
            await engine.close()
    report = asyncio.run(run())
    assert report.status.value == 'failed' and not upstream.calls
    assert any('composed history' in error.lower() for error in report.errors)


@pytest.mark.parametrize('endpoint,parameters', [
    ('/history/before/composed', {'before': 2 * WIDTH // 1000, 'bars': 2, 'max_wait_ms': 0}),
    ('/range/composed', {'start_ms': 0, 'end_ms': 2 * WIDTH - 1, 'repair': 'async'}),
])
def test_pagination_and_range_http_work_limits_cannot_expand_legacy_sources(composed_dm, monkeypatch, endpoint, parameters):
    manager = composed_dm
    enough_count_to_reach_cover(manager)
    monkeypatch.setattr('time.time', lambda: (3 * WIDTH + 1000) / 1000)
    @contextmanager
    def exhausted(*args, **kwargs):
        raise CoverBudgetExceeded('controlled work bound')
        yield
    monkeypatch.setattr(manager.query_engine, 'read_mixed_history_blocks', exhausted)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query_before', forbidden)
    monkeypatch.setattr(api, '_submit_verification_repairs', forbidden)
    manager.set_backfill_trigger(forbidden)
    app = FastAPI()
    app.state.data_manager = manager
    app.include_router(api.router, prefix='/api/v1')
    with TestClient(app) as client:
        response = client.get('/api/v1/klines' + endpoint, params={**parameters,
            'symbol': 'BTCUSDT', 'interval': '10007m', 'market_type': 'futures',
            'composition_contract': CONTRACT})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert not payload['complete'] and payload['retryable'] and not payload['backfill_triggered']
    assert payload['cache']['history_composition_deferred']


def test_missing_composed_manager_method_fails_closed_over_http(composed_dm, monkeypatch):
    monkeypatch.setattr(composed_dm, 'query_composed', None)
    monkeypatch.setattr(composed_dm, 'query', forbidden)
    app = FastAPI()
    app.state.data_manager = composed_dm
    app.include_router(api.router, prefix='/api/v1')
    with TestClient(app) as client:
        response = client.get('/api/v1/klines/history/composed', params={
            'symbol': 'BTCUSDT', 'interval': '10007m', 'market_type': 'futures',
            'composition_contract': CONTRACT, 'count_back': 128, 'max_wait_ms': 0})
    assert response.status_code == 503


@pytest.mark.parametrize("first, size", [(2879, 4), (2880, 4), (2881, 2), (2881, 4)])
def test_cold_execution_order_cannot_change_the_grid_used_for_a_target(composed_dm, first, size):
    from app.data_engine.backfill.mixed_plan import build_mixed_backfill_plan
    from app.data_engine.interval_policy import parse_interval_ms
    from app.data_engine.storage.revisions import ensure_acquisition

    query = composed_dm.query_engine
    engine = engine_for(query)

    async def planned(index, count):
        requested = gap(count=count)
        requested.start_ms += index * WIDTH
        requested.end_ms += index * WIDTH
        report = {}
        with ensure_acquisition(query.storage.revision_store.head()):
            result = await build_mixed_backfill_plan(engine, [requested],
                {"required_history_composition": CONTRACT}, report, cold_group=count > 1)
        assert result is not None, report
        return sorted((t.interval, at) for t in result.derived_source_windows
                      for at in range(t.start_ms, t.end_ms + 1, parse_interval_ms(t.interval)))

    async def run():
        try:
            grouped = await planned(first, size)
            singles = []
            for index in range(first, first + size):
                singles.extend(await planned(index, 1))
            assert grouped == sorted(singles)
        finally:
            await engine.close()
    asyncio.run(run())


@pytest.mark.parametrize("page", [500, 1000])
def test_cold_fetch_can_span_a_native_bar_per_seam_without_widening_the_reducer(composed_dm, page):
    from app.data_engine.backfill.mixed_plan import build_mixed_backfill_plan
    from app.data_engine.interval_policy import parse_interval_ms
    from app.data_engine.storage.revisions import BLOCK_CHANGE_WINDOW, ensure_acquisition

    query = composed_dm.query_engine
    engine = engine_for(query)
    engine.config.fetch_batch_size = page
    requested = gap(count=3)
    requested.start_ms += 2880 * WIDTH
    requested.end_ms += 2880 * WIDTH
    report = {}

    async def run():
        try:
            with ensure_acquisition(query.storage.revision_store.head()):
                return await build_mixed_backfill_plan(engine, [requested],
                    {"required_history_composition": CONTRACT}, report, cold_group=True)
        finally:
            await engine.close()

    plan = asyncio.run(run())
    assert plan is not None, report
    assert all(t.estimated_bars <= page for t in plan.tasks)
    assert plan.estimated_bars <= BLOCK_CHANGE_WINDOW
    assert plan.estimated_bars == sum(t.estimated_bars for t in plan.tasks)
    assert sum(t.estimated_bars * parse_interval_ms(t.interval)
               for t in plan.derived_source_windows) == 3 * WIDTH
    interiors = [t for t in plan.tasks if t.interval == "4h"]
    assert len([t for t in plan.derived_source_windows if t.interval == "4h"]) == 3
    assert len(interiors) == 1
    assert interiors[0].metadata["ledger_range"] == {
        "start_ms": interiors[0].start_ms, "end_ms": interiors[0].end_ms}
    assert plan.estimated_bars == report["mixed_source_rows"] + 2


def test_group_exceeding_its_budget_declines_without_choosing_a_different_grid(composed_dm):
    from app.data_engine.backfill.mixed_plan import build_mixed_backfill_plan
    from app.data_engine.storage.revisions import ensure_acquisition

    query = composed_dm.query_engine
    engine = engine_for(query)
    requested = gap(count=4)
    requested.start_ms += 2865 * WIDTH
    requested.end_ms += 2865 * WIDTH
    report = {}

    async def run():
        try:
            with ensure_acquisition(query.storage.revision_store.head()):
                return await build_mixed_backfill_plan(engine, [requested],
                    {"required_history_composition": CONTRACT}, report, cold_group=True)
        finally:
            await engine.close()

    # One standalone target chooses a 15m interior. Switching the entire
    # batch to hours would fit, but could change the values on reordering.
    assert asyncio.run(run()) is None
    assert report["mixed_plan_fallback"] == "group_cost"
    assert report["mixed_plan_input_rows"] == 0


def test_extra_native_bar_cannot_fill_a_missing_minute_across_a_seam(composed_dm):
    from app.data_engine.backfill.models import BackfillStatus

    first, last = 2880 * WIDTH, 2883 * WIDTH
    seam = first + WIDTH
    query = composed_dm.query_engine
    engine = engine_for(query)

    class MissingMinute(ClosingUpstream):
        async def fetch(self, tasks, **kwargs):
            results = await super().fetch(tasks, **kwargs)
            for result in results:
                if result.task.interval == "1m":
                    result.bars[:] = [bar for bar in result.bars if bar.open_time != seam]
            return results

    engine._fetcher = MissingMinute()

    async def run():
        try:
            return await engine.run("BTCUSDT", intervals=["10007m"], range_start_ms=first,
                range_end_ms=last, exchange="binance", market_type="futures", _cold_group=True,
                metadata={**META, "required_history_composition": CONTRACT})
        finally:
            await engine.close()

    report = asyncio.run(run())
    assert report.metadata["mixed_extra_native_rows"] == 2
    assert report.status != BackfillStatus.COMPLETED
    hour = seam - seam % (240 * MINUTE)
    assert query.storage.count_bars("BTCUSDT", "4h", hour, hour, market_type="futures") == 1
    assert query.storage.count_bars("BTCUSDT", "10007m", seam, seam, market_type="futures") == 0
    assert query.storage.count_bars("BTCUSDT", "10007m", first, last, market_type="futures") == 3


@pytest.mark.parametrize("mode", ["cold", "finer", "defer", "probe", "poll"])
def test_large_composed_page_can_join_seams_but_keeps_single_bucket_recovery(composed_dm, mode, monkeypatch):
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
    from app.data_engine.storage.gap_ledger import GapLedger
    from tests.test_backfill_coordinator import _quota_deferral

    manager = composed_dm
    engine = engine_for(manager.query_engine)
    attempts = []
    first, stop = 2865, 2881
    amendment = (stop - 4) * WIDTH + MINUTE
    if mode == "finer":
        manager.query_engine.storage.upsert_bars("BTCUSDT", "1m",
            [{**row(amendment, MINUTE), "volume": 37}], source="data_manager_amended", market_type="futures")

    class Observed(ClosingUpstream):
        async def fetch(self, tasks, **kwargs):
            gap = tasks[0].parent_gap
            attempts.append((gap.start_ms // WIDTH, gap.end_ms // WIDTH))
            if mode == "probe" and len(attempts) == 1:
                import time
                from app.exchanges.rate_limits import RateLimitAdmission, RateLimitDeferred
                raise RateLimitDeferred(RateLimitAdmission(
                    False, "binance:futures:request_weight:ip", 1, "probe_in_flight", .05,
                    time.monotonic() + .05, int(time.time() * 1000) + 50, "binance_futures_klines"))
            if mode == "defer" and len(attempts) == 2:
                raise _quota_deferral(.05)
            results = await super().fetch(tasks, **kwargs)
            if mode == "cold":
                for result in results:
                    for bar in result.bars:
                        if bar.open_time // WIDTH != bar.close_time // WIDTH:
                            # A full native hour straddles two target candles.
                            # Neither target can derive any part of it.
                            bar.volume = 123456
                            bar.trades = 123456
            return results

    engine._fetcher = upstream = Observed()
    polls = []
    if mode == "poll":
        from app.data_engine.storage.revisions import acquisition_scope
        write = engine.reconciler._write_custom_materialization

        async def poll_before_commit(**kwargs):
            if len(kwargs["bars"]) > 1 and not polls:
                opened = kwargs["bars"][0].open_time
                with acquisition_scope(None):
                    polls.append(manager.query_composed("BTCUSDT", "10007m", **{
                        **options(manager), "start_ms": opened, "end_ms": opened + WIDTH - 1,
                        "auto_backfill": False,
                    }))
            return await write(**kwargs)
        monkeypatch.setattr(engine.reconciler, "_write_custom_materialization", poll_before_commit)

    async def run():
        coordinator = BackfillCoordinator(storage=manager.query_engine.storage,
            bars_backfilled=manager.on_bars_backfilled, emit_event=manager.emit_event,
            source_available=manager.source_storage_available, engine=engine,
            loop=asyncio.get_running_loop(), gap_ledger=GapLedger(klines_repo.KLINES_DB_PATH),
            max_concurrency=1, chunk_bars=1000, max_retries=1)
        manager.set_backfill_trigger(coordinator.trigger)
        try:
            window = {**options(manager), "start_ms": first * WIDTH, "end_ms": stop * WIDTH - 1,
                      "limit": stop - first}
            initial = manager.query_composed("BTCUSDT", "10007m", **window,
                auto_backfill=True, backfill_reason="initial_history", backfill_requester="klines_history",
                backfill_metadata={"history_calendar_id": "crypto.24x7.utc"})
            outcome = await asyncio.wait_for(coordinator.wait_for_request(
                initial.metadata["backfill_request_ids"][0]), 40)
            if mode == "poll":
                assert len(polls) == 1 and polls[0].complete and polls[0].bars[0].volume == 10007
                assert polls[0].metadata["target_materialization_role"] == "repair_pending"
                assert polls[0].metadata["target_materialized_written"] == 0
                assert len(upstream.calls) <= 38
            assert outcome.verified_contiguous and not outcome.remaining_missing_bars, outcome.error
            result = manager.query_composed("BTCUSDT", "10007m", **window)
            assert result.complete and len(result.bars) == stop - first
            assert all(bar.trusted_final and bar.trades == 10007 for bar in result.bars)
            assert [bar.volume for bar in result.bars] == [
                10043 if mode == "finer" and index == stop - 4 else 10007 for index in range(first, stop)]
            assert attempts[0] == (stop - 1, stop - 1)
            assert all(first <= lo <= hi < stop and hi - lo <= 3 for lo, hi in attempts)
            assert any(lo < hi for lo, hi in attempts), attempts
            if mode == "cold":
                # Keep each open's single-target inputs, including 15m and
                # 4h interiors. Sharing still saves a request per target.
                assert len(upstream.calls) <= 2 * (stop - first), attempts
            if mode == "finer":
                assert all(lo == hi for lo, hi in attempts if lo <= stop - 4 <= hi)
            if mode == "defer":
                assert attempts[1][0] < attempts[1][1]
                assert (stop - 2, stop - 2) in attempts[2:]
            assert all(task.metadata["required_history_composition"] == CONTRACT for task in upstream.calls)
        finally:
            await coordinator.shutdown()
    asyncio.run(run())


def test_existing_source_aware_scheduler_completes_the_full_composed_demand(composed_dm):
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
    from app.data_engine.storage.gap_ledger import GapLedger
    manager = composed_dm
    engine = engine_for(manager.query_engine)
    upstream = ClosingUpstream()
    engine._fetcher = upstream
    async def run():
        coordinator = BackfillCoordinator(storage=manager.query_engine.storage,
            bars_backfilled=manager.on_bars_backfilled, emit_event=manager.emit_event,
            source_available=manager.source_storage_available, engine=engine,
            loop=asyncio.get_running_loop(), gap_ledger=GapLedger(klines_repo.KLINES_DB_PATH),
            max_concurrency=1, chunk_bars=1000, max_retries=1)
        manager.set_backfill_trigger(coordinator.trigger)
        try:
            initial = manager.query_composed('BTCUSDT', '10007m', **{
                **options(manager), 'end_ms': 8 * WIDTH - 1, 'limit': 8, 'auto_backfill': True,
                'backfill_reason': 'initial_history', 'backfill_requester': 'klines_history',
                'backfill_metadata': {'history_calendar_id': 'crypto.24x7.utc'}})
            assert not initial.complete and initial.backfill_triggered
            outcome = await asyncio.wait_for(coordinator.wait_for_request(
                initial.metadata['backfill_request_ids'][0]), timeout=30)
            assert outcome.verified_contiguous is True and outcome.remaining_missing_bars == 0, outcome.error
            result = manager.query_composed('BTCUSDT', '10007m', **{
                **options(manager), 'end_ms': 8 * WIDTH - 1, 'limit': 8})
            assert result.complete and len(result.bars) == 8
            assert all(bar.trusted_final and bar.volume == bar.trades == 10007 for bar in result.bars)
            assert {task.metadata['chunk_sequence'] for task in upstream.calls} == set(range(8))
            assert all(task.metadata['required_history_composition'] == CONTRACT for task in upstream.calls)
            assert len(upstream.calls) < 40
        finally:
            await coordinator.shutdown()
    asyncio.run(run())


def test_required_composition_reuses_complete_fine_inputs_without_fetch(composed_dm):
    manager = composed_dm
    manager.query_engine.storage.upsert_bars('BTCUSDT', '1m',
        [row(opened, MINUTE) for opened in range(0, WIDTH, MINUTE)],
        source='backfill', market_type='futures')
    engine = engine_for(manager.query_engine)
    upstream = ClosingUpstream()
    engine._fetcher = upstream
    async def run():
        try:
            return await engine.run('BTCUSDT', intervals=['10007m'], range_start_ms=0,
                range_end_ms=0, exchange='binance', market_type='futures',
                metadata={**META, 'required_history_composition': CONTRACT})
        finally:
            await engine.close()
    report = asyncio.run(run())
    assert report.status.value == 'completed', report.errors
    assert not upstream.calls and report.reconcile_result.custom_bars_written == 1
    result = manager.query_composed('BTCUSDT', '10007m', **options(manager))
    assert result.complete and len(result.bars) == 1 and result.bars[0].volume == 10007


@pytest.mark.parametrize('partial_targets', [0, 20])
@pytest.mark.parametrize('explicit', [False, True])
def test_obvious_local_coverage_shortage_skips_cover_planning_without_losing_partial(composed_dm, monkeypatch, partial_targets, explicit):
    manager = composed_dm
    if partial_targets:
        manager.query_engine.storage.upsert_bars('BTCUSDT', '10007m',
            [row(index * WIDTH, WIDTH) for index in range(128-partial_targets, 128)],
            source='backfill_aggregated', market_type='futures')
    monkeypatch.setattr(manager.query_engine, 'read_mixed_history_blocks', forbidden)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    arguments = {**options(manager), 'end_ms': 128 * WIDTH - 1, 'limit': 128}
    if not explicit:
        arguments.pop('composition_contract')
    result = manager.query('BTCUSDT', '10007m', **arguments)
    assert not result.complete and result.retryable and result.history_state == 'pending'
    assert len(result.bars) == partial_targets
    assert all(bar.trusted_final and bar.volume == 10007 for bar in result.bars)
    assert result.metadata['mixed_impossible_local_cover']
    assert result.metadata['mixed_local_coverage_upper_ms'] == 0
    assert result.metadata['mixed_count_reads'] == 6 and result.metadata['mixed_page_reads'] == 0
    assert result.metadata['target_materialized_written'] == 0
    assert [(gap.start_ms, gap.end_ms) for gap in result.missing_ranges] == [(0, (127-partial_targets)*WIDTH)]


def test_overlapping_or_cross_boundary_counts_never_prove_a_complete_cover(composed_dm, monkeypatch):
    manager = composed_dm
    enough_count_to_reach_cover(manager)
    original = manager.query_engine.read_mixed_history_blocks
    calls = []
    def read(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(manager.query_engine, 'read_mixed_history_blocks', read)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    result = manager.query_composed('BTCUSDT', '10007m', **options(manager))
    assert calls and result.metadata['mixed_local_coverage_upper_ms'] >= WIDTH
    assert not result.complete and result.history_state == 'pending' and not result.bars
    assert not result.metadata.get('mixed_impossible_local_cover')
    assert result.metadata['target_materialized_written'] == 0


def test_resident_coarse_summary_keeps_its_original_read_chance(composed_dm, monkeypatch):
    from app.data_engine.data_manager.models import SeriesKey
    from app.data_engine.history.cover_plan import FixedHistorySource
    manager = composed_dm
    enough_count_to_reach_cover(manager)
    day = 1440 * MINUTE
    native = SeriesKey('BTCUSDT', '1d', market_type='futures')
    target = SeriesKey('BTCUSDT', '6d', market_type='futures')
    source = FixedHistorySource(native, day, 0, ((0, 6*day),), FIELDS, CONTRACT)
    with manager.read_mixed_history_blocks(target, 0, 6*day, (source,), required_fields=FIELDS) as read:
        pass
    assert read.summary.is_authoritative(0, 6*day)
    assert manager.shared_blocks.memory_usage()['entries'] > 0
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    result = manager.query_composed('BTCUSDT', '10007m', **{
        **options(manager), 'end_ms': 128*WIDTH-1, 'limit':128})
    assert not result.complete and result.history_state == 'pending'
    assert not result.metadata.get('mixed_impossible_local_cover')
    assert result.metadata['mixed_cache_hits'] >= 1
    assert result.metadata['target_materialized_written'] == 0


def test_coverage_count_failure_cannot_authorize_a_new_repair(composed_dm, monkeypatch):
    manager = composed_dm
    storage = manager.query_engine.storage
    original = storage.count_bars
    def count(*args, **kwargs):
        if kwargs.get('interval') == '4h':
            raise OSError('controlled count failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(storage, 'count_bars', count)
    monkeypatch.setattr(manager.query_engine, 'read_mixed_history_blocks', forbidden)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    manager.set_backfill_trigger(forbidden)
    result = manager.query_composed('BTCUSDT', '10007m', **{**options(manager), 'auto_backfill': True})
    assert not result.complete and result.retryable and not result.backfill_triggered
    assert not result.missing_ranges and result.metadata['history_composition_deferred']
    assert result.metadata['mixed_count_failures'] == 1


@pytest.mark.parametrize('fault', ['revision_unavailable', 'memory_budget_deferred'])
@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize('endpoint,parameters', [
    ('/history/composed', {'count_back': 2, 'max_wait_ms': 1500}),
    ('/range/composed', {'start_ms': 0, 'end_ms': 2 * WIDTH - 1, 'repair': 'async'}),
])
def test_durable_or_memory_read_deferral_never_becomes_verification_repair(composed_dm, monkeypatch, fault, endpoint, parameters, explicit):
    from app.data_engine.memory_budget import MemoryBudgetExceeded
    manager = composed_dm
    if fault == 'revision_unavailable':
        # Keep the legitimate cache poll watermark behind a new SQLite commit.
        consumer = manager.query_engine._cache.revision_consumer
        consumer.sync(force=True)
        consumer.poll_seconds = 60
        manager.query_engine.storage.upsert_bars('BTCUSDT', '1d', [row(0, 1440*MINUTE)],
            source='backfill', market_type='futures')
    else:
        original_reserve = manager.memory_budget.reserve
        def reserve(owner, *args, **kwargs):
            if owner == 'history-query':
                raise MemoryBudgetExceeded('controlled history reservation refusal')
            return original_reserve(owner, *args, **kwargs)
        monkeypatch.setattr(manager.memory_budget, 'reserve', reserve)
    monkeypatch.setattr(api, '_submit_verification_repairs', forbidden)
    manager.set_backfill_trigger(forbidden)
    app = FastAPI()
    app.state.data_manager = manager
    app.include_router(api.router, prefix='/api/v1')
    with TestClient(app) as client:
        response = client.get('/api/v1/klines'+(endpoint if explicit else endpoint.removesuffix('/composed')),
            params={**parameters, 'symbol':'BTCUSDT','interval':'10007m','market_type':'futures',
                **({'composition_contract':CONTRACT} if explicit else {})})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['cache'][fault] and not result['complete'] and result['retryable']
    assert not result['backfill_triggered']


@pytest.mark.parametrize('endpoint,parameters', [
    ('/', {}), ('/latest', {'repair':'none'}), ('/latest', {'repair':'wait','max_wait_ms':1500}),
])
@pytest.mark.parametrize('stored_targets', [0, 2])
def test_latest_stream_start_failure_preserves_bounded_targets_without_repair(composed_dm, monkeypatch, endpoint, parameters, stored_targets):
    from tests.test_data_manager_gc import _ErrorStatusCoordinator
    manager = composed_dm
    manager.coordinator = _ErrorStatusCoordinator()
    width = 89 * MINUTE
    if stored_targets:
        manager.query_engine.storage.upsert_bars('BTCUSDT', '89m',
            [row(index*width, width) for index in range(stored_targets)],
            source='backfill_aggregated', market_type='futures')
        # set_storage() polled the cache revision before this write. A read that
        # starts just inside that 50 ms poll window is a legitimate
        # storage_revision_conflict with no bars; this test is not about that.
        manager.query_engine._cache.revision_consumer.sync(force=True)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query', forbidden)
    monkeypatch.setattr(manager.query_engine.custom_intervals, '_base_query_before', forbidden)
    manager.set_backfill_trigger(forbidden)
    app = FastAPI()
    app.state.data_manager = manager
    app.include_router(api.router, prefix='/api/v1')
    with TestClient(app) as client:
        response = client.get('/api/v1/klines'+endpoint, params=dict(symbol='BTCUSDT', interval='89m',
            market_type='futures', limit=2, **parameters))
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(result['data']) == stored_targets
    assert all(bar['is_closed'] for bar in result['data'])
    assert not result['complete'] and result['retryable'] and result['history_state'] == 'pending'
    assert result['cache']['latest_stream_pending'] and result['cache']['latest_stream_interval'] == '1m'
    assert not result['backfill_triggered'] and not result['missing_ranges']
    assert manager._stream_leases == {} and manager.storage_intents.snapshot()['intent_count'] == 0
    assert manager.coordinator.stopped


def test_pending_stream_target_probe_preserves_the_requested_revision_floor(composed_dm):
    from tests.test_data_manager_gc import _ErrorStatusCoordinator
    manager = composed_dm
    manager.coordinator = _ErrorStatusCoordinator()
    width = 89 * MINUTE
    manager.query_engine.storage.upsert_bars('BTCUSDT','89m',[row(0,width)],
        source='backfill_aggregated',market_type='futures')
    required = manager.query_engine.storage.revision_store.head()+1
    app = FastAPI()
    app.state.data_manager = manager
    app.include_router(api.router,prefix='/api/v1')
    with TestClient(app) as client:
        response = client.get('/api/v1/klines/',params=dict(symbol='BTCUSDT',interval='89m',
            market_type='futures',limit=2,min_revision=required))
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result['data'] and result['cache']['min_revision_pending']
    assert result['cache']['required_revision'] == required
    assert not result['complete'] and result['retryable'] and not result['backfill_triggered']


def test_unexpected_stream_start_errors_remain_visible(composed_dm, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError('controlled unexpected failure')
    manager = composed_dm
    monkeypatch.setattr(manager, 'ensure_stream', broken)
    monkeypatch.setattr(manager, 'query_materialized', forbidden)
    app = FastAPI()
    app.state.data_manager = manager
    app.include_router(api.router,prefix='/api/v1')
    with TestClient(app) as client:
        response = client.get('/api/v1/klines/latest',params={'symbol':'BTCUSDT','interval':'89m','market_type':'futures'})
    assert response.status_code == 500
    assert 'controlled unexpected failure' in response.json()['detail']
