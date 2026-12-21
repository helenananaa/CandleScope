"""Scheduler dedupe and merge follow the work a request plans, not its envelope.

A request with history_fetch_ranges fetches only those windows. Treating
its start/end envelope as coverage swallowed a later request for a hole
between them, so that hole was never fetched. Overlapping windows fetched
the same opens twice, and a parent without a history contract absorbed a
consumer that required one. ADR-DATA-001 S3, salvaged from the parked #467
(9258f0d2f); its aged-dispatch fairness and chunk diagnostics are not taken.
"""
import asyncio
import json
from collections import Counter

import pytest

from app.data_engine.data_manager.backfill_contracts import RepairRequest, RepairOutcome
from app.data_engine.data_manager.backfill_scheduler import BackfillScheduler
from app.data_engine.series_identity import KlineSeriesIdentity

MINUTE = 60_000


def request(first, last, *, name, interval='1m', metadata=None):
    width = int(interval[:-1])*MINUTE
    return RepairRequest('BTCUSDT', interval, first*width, last*width,
        market_type='futures', reason='visible_range_gap', request_id=name,
        metadata=dict(metadata or {}))


def scheduler_for(execute, *, chunk_bars=1000, concurrency=1):
    futures = {}
    def future_for(req):
        return futures.setdefault(req.request_id, asyncio.get_running_loop().create_future())
    def complete(req, result):
        future = future_for(req)
        if not future.done():
            future.set_result(result)
    async def finalize(*_):
        pass
    return BackfillScheduler(execute=execute, future_for=future_for, complete=complete,
        finalize=finalize, on_queued=lambda _:None, max_concurrency=concurrency, chunk_bars=chunk_bars)


def windows():
    return {'history_fetch_ranges':[{'start_ms':0,'end_ms':9*MINUTE},
                                    {'start_ms':20*MINUTE,'end_ms':29*MINUTE}]}


def test_composed_viewport_does_not_pop_every_waiting_chunk_while_interactive_slot_is_taken():
    async def run():
        entered = asyncio.Event()
        calls = []

        async def execute(req):
            entered.set()
            await asyncio.Event().wait()

        scheduler = scheduler_for(execute)
        pop = scheduler._pop_ready

        def counted():
            calls.append(True)
            return pop()

        scheduler._pop_ready = counted
        try:
            page = request(0, 127, name="page", interval="10007m",
                           metadata={"required_history_composition": "binance.usdm.trade-klines/base-utc/1"})
            scheduler.submit(page)
            await asyncio.wait_for(entered.wait(), 2)
            assert len(calls) == 1
            assert len(scheduler._ready) == 127
            scheduler._drain()
            assert len(calls) == 1
        finally:
            await scheduler.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize("original_reason", ["tail_gap", "background_gap_audit"])
def test_promoting_a_shared_multi_page_tail_dispatches_the_newest_open_first(original_reason):
    async def run():
        release = asyncio.Event()
        opens = []

        async def execute(req):
            if req.symbol == "ETHUSDT":
                await release.wait()
            else:
                opens.append(req.start_ms)
            return RepairOutcome(req, "completed", verified_contiguous=True)

        scheduler = scheduler_for(execute)
        try:
            blocker = request(0, 0, name="seed")
            blocker.symbol = "ETHUSDT"
            scheduler.submit(blocker)
            piece = request(0, 1423, name="tail", metadata={
                "symbol_history_piece": "tail",
                "demand_owner_id": "chart",
                "requires_trusted_finality": True,
            })
            piece.requester, piece.reason, piece.priority = "symbol_history", original_reason, 25
            handle, done = scheduler.submit(piece)
            scheduler.update_piece_priority(handle, "chart", "initial_history", 10)
            release.set()
            await asyncio.wait_for(done, 3)
            assert opens == [1000 * MINUTE, 0]
        finally:
            release.set()
            await scheduler.shutdown()
    asyncio.run(run())


def test_deferred_seed_keeps_its_turn_ahead_of_older_planner_pieces_without_blocking_other_symbols():
    from app.exchanges.rate_limits import RateLimitAdmission, RateLimitDeferred
    import time

    async def run():
        observed = []

        async def execute(req):
            observed.append((req.symbol, req.start_ms))
            if len(observed) == 1:
                raise RateLimitDeferred(RateLimitAdmission(
                    False, "binance:futures:request_weight:ip", 1, "probe_in_flight", .12,
                    time.monotonic() + .12, int(time.time() * 1000) + 120, "binance_futures_klines"))
            return RepairOutcome(req, "completed", verified_contiguous=True)

        scheduler = scheduler_for(execute)
        try:
            latest = request(4, 4, name="seed", metadata={"symbol_history_piece": "p1"})
            latest.priority, latest.reason = 5, "visible_seed_gap"
            older = request(0, 3, name="history", metadata={"symbol_history_piece": "p2"})
            older.priority, older.reason = 10, "initial_history"
            other = request(0, 0, name="other", metadata={"symbol_history_piece": "p3"})
            other.symbol, other.priority = "ETHUSDT", 20
            work = [scheduler.submit(item)[1] for item in (latest, older, other)]
            await asyncio.wait_for(asyncio.gather(*work), 3)
            assert observed == [("BTCUSDT", 4 * MINUTE), ("ETHUSDT", 0),
                                ("BTCUSDT", 4 * MINUTE), ("BTCUSDT", 0)]
            assert scheduler.snapshot()["deferred_chunks"] == 0
        finally:
            await scheduler.shutdown()
    asyncio.run(run())


def test_active_envelope_cannot_swallow_a_hole_outside_its_actual_plan():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def execute(req):
            calls.append(req)
            if len(calls)==1:
                entered.set(); await release.wait()
            return RepairOutcome(req, 'completed', verified_contiguous=True)
        scheduler = scheduler_for(execute)
        try:
            first, done = scheduler.submit(request(0,29,name='parent',metadata=windows()))
            await entered.wait()
            second, other = scheduler.submit(request(15,15,name='hole'))
            assert first != second, 'envelope coverage is not planned coverage'
            release.set()
            await asyncio.wait_for(asyncio.gather(done,other),2)
            opened = {at for r in calls for at in range(r.start_ms,r.end_ms+1,MINUTE)}
            assert 15*MINUTE in opened and 10*MINUTE not in opened
        finally:
            release.set(); await scheduler.shutdown()
    asyncio.run(run())


def test_large_cold_groups_yield_to_another_interactive_chart_until_its_page_finishes():
    async def run():
        phase = {"peer_done": False}
        offers = []

        async def execute(req):
            if req.interval == "10007m":
                offers.append((phase["peer_done"], req._cold_group is not None))
            elif req.start_ms == 0:
                phase["peer_done"] = True
            return RepairOutcome(req, "completed", verified_contiguous=True)

        scheduler = scheduler_for(execute)
        try:
            large = request(0, 15, name="large", interval="10007m", metadata={
                "required_history_composition": "binance.usdm.trade-klines/base-utc/1",
                "query_reason": "query_empty", "history_calendar_id": "crypto.24x7.utc",
            })
            peer = request(0, 2999, name="peer", metadata={"symbol_history_piece": "1m-source"})
            for req in (large, peer):
                req.priority, req.reason = 10, "initial_history"
            _, complete = scheduler.submit(large)
            _, shared = scheduler.submit(peer)
            await asyncio.wait_for(asyncio.gather(complete, shared), 3)
            assert offers.count((False, False)) >= 2
            assert (False, True) not in offers
            assert (True, True) in offers
        finally:
            await scheduler.shutdown()
    asyncio.run(run())


def test_finished_viewport_in_a_longer_warm_tail_no_longer_prevents_cold_grouping():
    async def run():
        seen = []

        async def execute(req):
            seen.append((req.interval, req.priority, req._cold_group is not None))
            return RepairOutcome(req, "completed", verified_contiguous=True)

        scheduler = scheduler_for(execute)
        try:
            page = request(0, 15, name="page", interval="10007m", metadata={
                "required_history_composition": "binance.usdm.trade-klines/base-utc/1",
                "query_reason": "query_empty", "history_calendar_id": "crypto.24x7.utc",
            })
            page.priority, page.reason = 10, "initial_history"
            tail = request(0, 1999, name="tail")
            tail.requester, tail.priority, tail.reason = "warm_start_custom_tail", 25, "visible_seed_gap"
            visible = request(1000, 1999, name="visible")
            visible.requester, visible.priority, visible.reason = "klines_history", 10, "initial_history"
            _, complete = scheduler.submit(page)
            handle, shared = scheduler.submit(tail)
            assert scheduler.submit(visible)[0] == handle
            await asyncio.wait_for(asyncio.gather(complete, shared), 3)
            # The parent retains priority 10. Only the 25-priority chunk
            # remains once the shared visible half has finished.
            first = seen.index(("1m", 10, False))
            last = seen.index(("1m", 25, False))
            assert ("10007m", 10, True) in seen[first + 1:last]
        finally:
            await scheduler.shutdown()
    asyncio.run(run())


def test_composed_restart_keeps_its_contract_floor_and_gets_a_turn_before_old_ledger_audit():
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator

    async def run():
        width = 10007 * MINUTE
        contract = "binance.usdm.trade-klines/base-utc/1"
        def recovery(index, first, metadata):
            recovered = BackfillCoordinator._repair_request_from_ledger_row({
                "symbol": "BTCUSDT", "interval": "10007m", "market_type": "futures", "exchange": "binance",
                "id": index, "status": "repairing", "start_ms": first * width, "end_ms": 10 * width,
                "reason": "initial_history" if index == 2 else "background_gap_audit",
                "metadata_json": json.dumps(metadata),
            })
            recovered.reason = "ledger_recovery"
            recovered.priority = 35
            return recovered

        calls = []
        async def execute(req):
            calls.append((req.start_ms // width, req.metadata.get("required_history_composition")))
            return RepairOutcome(req, "completed", verified_contiguous=True)

        scheduler = scheduler_for(execute)
        try:
            audit = recovery(1, 0, {"requires_trusted_finality": True})
            page = recovery(2, 5, {"required_history_composition": contract, "acquisition_revision": 17})
            assert page.metadata.get("required_history_composition") == contract
            assert page.metadata["acquisition_revision"] == 17
            first, older = scheduler.submit(audit)
            second, recent = scheduler.submit(page)
            assert first != second
            await asyncio.wait_for(asyncio.gather(older, recent), 3)
            assert calls[:2] == [(0, None), (10, contract)]
            assert sorted(t for t, c in calls if c == contract) == list(range(5, 11))
        finally:
            await scheduler.shutdown()

    asyncio.run(run())


def test_composed_reread_can_repair_a_discarded_chunk_before_the_older_parent_finishes():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        width = 10007 * MINUTE
        calls = []
        async def execute(req):
            calls.append((req.request_id, req.start_ms))
            if req.start_ms == 2 * width:
                entered.set()
                await release.wait()
            return RepairOutcome(req, "completed", verified_contiguous=True)

        def read(first, last, name):
            req = request(first, last, name=name, interval="10007m", metadata={
                "required_history_composition": "binance.usdm.trade-klines/base-utc/1",
                "query_reason": "query_interior_gap",
            })
            req.requester = "klines_history" if name == "parent" else "klines_range"
            req.priority = 10 if name == "parent" else 20
            return req

        scheduler = scheduler_for(execute)
        try:
            parent, done = scheduler.submit(read(0, 3, "parent"))
            await asyncio.wait_for(entered.wait(), 3)
            # Another chart's finer source write has discarded the newest
            # projection. A read reports it missing while bucket 2 is busy.
            assert scheduler.submit(read(1, 1, "still-pending"))[0] == parent
            assert scheduler.submit(read(2, 2, "active"))[0] == parent
            assert scheduler.submit(read(0, 3, "broad-poll"))[0] == parent
            successor, repaired = scheduler.submit(read(3, 3, "discarded"))
            assert successor != parent
            assert scheduler.submit(read(3, 3, "poll"))[0] == successor
            release.set()
            await asyncio.wait_for(asyncio.gather(done, repaired), 3)
            assert calls.count((successor, 3 * width)) == 1
            assert calls.index((successor, 3 * width)) < calls.index((parent, 0))
        finally:
            release.set()
            await scheduler.shutdown()
    asyncio.run(run())


def test_pending_envelope_merge_keeps_incoming_hole_in_actual_work():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def execute(req):
            calls.append(req)
            if req.request_id=='blocker':
                entered.set(); await release.wait()
            return RepairOutcome(req,'completed',verified_contiguous=True)
        scheduler = scheduler_for(execute)
        try:
            _, blocker = scheduler.submit(request(100,100,name='blocker'))
            await entered.wait()
            first, done = scheduler.submit(request(0,29,name='parent',metadata=windows()))
            second, other = scheduler.submit(request(15,15,name='hole'))
            assert first == second and done is other
            chunks=[c.request for c in scheduler._chunks.values() if c.parent_id==first]
            assert any(c.start_ms<=15*MINUTE<=c.end_ms for c in chunks), 'covered consumer hole was dropped'
            release.set()
            await asyncio.wait_for(asyncio.gather(blocker,done),2)
        finally:
            release.set(); await scheduler.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('incoming_contract',['required_history_composition','bounded_history_batch_contract'])
def test_active_plain_parent_cannot_consume_a_different_execution_contract(incoming_contract):
    async def run():
        entered,release=asyncio.Event(),asyncio.Event()
        calls=[]
        async def execute(req):
            calls.append(req)
            if len(calls)==1:
                entered.set();await release.wait()
            return RepairOutcome(req,'completed',verified_contiguous=True)
        scheduler=scheduler_for(execute)
        contract=scheduler._interval_resolver.history_composition_routes(
            exchange='binance',market_type='futures',interval='89m')[0].contract_id
        try:
            first,done=scheduler.submit(request(0,3,name='plain',interval='89m'))
            await entered.wait()
            second,other=scheduler.submit(request(0,3,name='qualified',interval='89m',metadata={incoming_contract:contract}))
            assert first!=second, 'source/batch contract was lost to envelope dedupe'
            release.set();await asyncio.wait_for(asyncio.gather(done,other),2)
            assert any(c.metadata.get(incoming_contract)==contract for c in calls)
            assert incoming_contract not in calls[0].metadata
        finally:
            release.set();await scheduler.shutdown()
    asyncio.run(run())


def test_overlapping_planned_ranges_execute_each_requested_open_once():
    async def run():
        calls=[]
        async def execute(req):
            calls.append(req)
            return RepairOutcome(req,'completed',verified_contiguous=True)
        scheduler=scheduler_for(execute)
        try:
            _,done=scheduler.submit(request(0,8,name='overlap',metadata={'history_fetch_ranges':[
                {'start_ms':0,'end_ms':4*MINUTE},{'start_ms':2*MINUTE,'end_ms':8*MINUTE}]}))
            await asyncio.wait_for(done,2)
            counts=Counter(at for r in calls for at in range(r.start_ms,r.end_ms+1,MINUTE))
            assert counts == Counter({i*MINUTE:1 for i in range(9)})
        finally:
            await scheduler.shutdown()
    asyncio.run(run())



@pytest.mark.parametrize("market", ["spot", "futures"])
@pytest.mark.parametrize("period,per_page", [(89, 3), (97, 3), (101, 2)])
def test_okx_minute_page_counts_only_fetched_buckets_and_reserves_local_lookaround(market, period, per_page):
    scheduler = scheduler_for(None)
    width = period * MINUTE
    requested = RepairRequest("BTC-USDT", f"{period}m", 0, 7 * width, exchange="okx",
        market_type=market, reason="initial_history", requester="klines_history",
        metadata={"history_page_size": 300, "history_calendar_id": "crypto.24x7.utc",
                  "series_identity": KlineSeriesIdentity.for_exchange("okx").to_dict()})
    chunks = scheduler._split_request(requested)
    assert len(chunks) == (8 + per_page - 1) // per_page
    assert sorted(t for c in chunks for t in range(c.request.start_ms, c.request.end_ms + 1, width)) == [
        i * width for i in range(8)]
    for chunk in chunks:
        plan = chunk.request.metadata["interval_work_plan"]
        actual = (chunk.request.end_ms - chunk.request.start_ms) // width + 1
        assert actual == plan["effective_target_bars"] <= per_page
        assert actual * plan["source_factor"] <= 300
        assert plan["planned_source_rows"] == (actual + 3) * period <= plan["source_row_budget"] <= 1000


@pytest.mark.parametrize("metadata", [
    {"history_calendar_id": "different-calendar"}, {"bounded_history_batch_contract": "explicit"},
    {"required_history_composition": "explicit"}, {"series_identity": {"provider_id": "other"}},
])
def test_okx_page_lookaround_optimization_excludes_other_contracts(metadata):
    scheduler = scheduler_for(None)
    requested = RepairRequest("BTC-USDT", "89m", 0, 2 * 89 * MINUTE, exchange="okx",
        market_type="spot", reason="initial_history", requester="klines_history",
        metadata={"history_page_size": 300, "history_calendar_id": "crypto.24x7.utc", **metadata})
    assert len(scheduler._split_request(requested)) == 3


@pytest.mark.parametrize('period',[89,97,101,10007])
@pytest.mark.parametrize('count',[1,7,16,128,203])
@pytest.mark.parametrize('contract_key',[None,'bounded_history_batch_contract','required_history_composition'])
def test_page_chunks_keep_exact_target_coverage_and_honest_source_budget(period,count,contract_key):
    scheduler=scheduler_for(None)
    metadata={}
    if contract_key:
        contract=scheduler._interval_resolver.history_composition_routes(
            exchange='binance',market_type='futures',interval=f'{period}m')[0].contract_id
        metadata[contract_key]=contract
    chunks=scheduler._split_request(request(0,count-1,name='page',interval=f'{period}m',metadata=metadata))
    width=period*MINUTE
    assert Counter(at for c in chunks for at in range(c.request.start_ms,c.request.end_ms+1,width)) == Counter({i*width:1 for i in range(count)})
    for chunk in chunks:
        r=chunk.request; plan=r.metadata['interval_work_plan']; actual=(r.end_ms-r.start_ms)//width+1
        assert plan['effective_target_bars']==actual
        assert plan['planned_source_rows']==(actual+plan['source_padding_bars'])*plan['source_factor']
        assert plan['planned_source_rows']<=plan['source_row_budget']
        assert r.metadata['ledger_range']=={'start_ms':0,'end_ms':(count-1)*width}
        assert bool(r.metadata.get('required_history_composition')) == (contract_key=='required_history_composition')




@pytest.mark.anyio
async def test_left_boundary_keeps_newer_deferred_chunk():
    from app.data_engine.data_manager.backfill_contracts import RepairRetryDeferred

    calls = []

    async def execute(req):
        calls.append(req.start_ms)
        if len(calls) == 1:
            raise RepairRetryDeferred(0.05, 1)
        if req.start_ms == MINUTE:
            return RepairOutcome(req, "completed", terminal_reason="provider_exhausted",
                                 exhausted_before_ms=2 * MINUTE, verified_contiguous=False)
        return RepairOutcome(req, "completed", verified_contiguous=True, bars_loaded=1)

    scheduler = scheduler_for(execute, chunk_bars=1)
    try:
        _, done = scheduler.submit(request(0, 2, name="left-edge"))
        result = await asyncio.wait_for(done, 2)
        assert calls == [2 * MINUTE, MINUTE, 2 * MINUTE]
        assert result.bars_loaded == 1
        assert result.terminal_reason == "provider_exhausted"
        assert result.verified_contiguous is False
    finally:
        await scheduler.shutdown()


@pytest.mark.parametrize("start", ["2024-03-09T05:00Z", "2024-11-02T04:00Z"])
def test_zoned_day_chunks_follow_local_midnight(start):
    from datetime import datetime
    from app.data_engine.interval_policy import parse_interval_spec

    interval = "1d~c1~America/New_York"
    spec = parse_interval_spec(interval)
    opens = [int(datetime.fromisoformat(start).timestamp() * 1000)]
    for _ in range(3):
        opens.append(spec.next_ms(opens[-1]))
    req = RepairRequest("BTCUSDT", interval, opens[0], opens[-1], reason="initial_history")
    scheduler = scheduler_for(None, chunk_bars=1)
    chunks = scheduler._split_request(req)
    assert [(c.request.start_ms, c.request.end_ms) for c in chunks] == [(t, t) for t in reversed(opens)]


def test_partial_cold_group_resumes_only_the_original_members_grid():
    from tests.test_backfill_coordinator import _quota_deferral

    async def run():
        members = set()
        resumed = set()

        async def execute(req):
            group = req._cold_group
            if group is not None and not members:
                members.update(range(group.start_ms, group.end_ms + 1, 10007 * MINUTE))
                # The execution layer sets this on the temporary request
                # after a partial native commit, before yielding its slot.
                group.metadata["resume_cold_cover"] = True
                raise _quota_deferral(.01)
            if req.metadata.get("resume_cold_cover"):
                assert group is None
                resumed.add(req.start_ms)
            return RepairOutcome(req, "completed", verified_contiguous=True)

        scheduler = scheduler_for(execute)
        try:
            page = request(0, 15, name="page", interval="10007m", metadata={
                "required_history_composition": "binance.usdm.trade-klines/base-utc/1",
                "query_reason": "query_empty", "history_calendar_id": "crypto.24x7.utc",
            })
            page.priority, page.reason = 10, "initial_history"
            _, done = scheduler.submit(page)
            await asyncio.wait_for(done, 3)
            assert len(members) == 4 and resumed == members
        finally:
            await scheduler.shutdown()

    asyncio.run(run())
