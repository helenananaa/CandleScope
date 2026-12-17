import asyncio
from contextlib import asynccontextmanager
import threading
import time
from types import SimpleNamespace

import pytest

from app.replay.errors import ReplayDomainError
from app.replay.sources.prepared_tape import TapeReadAhead, plan
from app.replay.sources.trade_reader import PagedReplayTradeReader
from app.replay.sources.trade_source import TradeReplaySource
from tests.fixtures.replay.trade_fakes import (
    START_MS, FakeRawAggTradeArchive, make_trade_dataset, make_trade_row,
)


pytestmark = pytest.mark.anyio


class Leases:
    def __init__(self):
        self.active = []
        self.order = []

    @asynccontextmanager
    async def _lease_handle(self, sid):
        assert not self.active
        self.active.append(sid)
        self.order.append(sid)
        try:
            yield
        finally:
            self.active.remove(sid)


async def test_only_speculative_decode_yields_to_risk_and_resumes_on_rollback(monkeypatch):
    ahead = TapeReadAhead()
    rows = [make_trade_row(i) for i in range(1025)]
    reader = PagedReplayTradeReader(FakeRawAggTradeArchive(rows), make_trade_dataset(len(rows)),
                                    page_rows=len(rows), validate_generation=False)
    expected = reader.read_page()
    waiting = asyncio.Event()
    loop = asyncio.get_running_loop()
    wait = ahead._decode_ready.wait

    def observed_wait():
        loop.call_soon_threadsafe(waiting.set)
        assert wait(timeout=5)

    monkeypatch.setattr(ahead._decode_ready, "wait", observed_wait)
    with pytest.raises(RuntimeError, match="rollback"):
        with ahead.risk_window():
            pending = asyncio.create_task(asyncio.to_thread(
                reader.read_page, read_ahead=True, decode_ready=ahead._decode_ready,
            ))
            await asyncio.wait_for(waiting.wait(), timeout=5)
            assert not pending.done()
            assert reader.read_page(decode_ready=ahead._decode_ready) == expected
            raise RuntimeError("rollback")
    assert await asyncio.wait_for(pending, timeout=5) == expected


async def candidate(*, offset=0, blind=False, consumed=3):
    archive = FakeRawAggTradeArchive([make_trade_row(i) for i in range(10)])
    reader = PagedReplayTradeReader(archive, make_trade_dataset(10), page_rows=6,
                                    validate_generation=False)
    source = TradeReplaySource(reader, time_offset_ms=offset, blind_mode=blind)
    await source.prepare_page()
    actor = SimpleNamespace(_source=source, _revision=1, _cursor_dict=lambda: {})
    target = START_MS + offset + consumed - 1
    block = plan(actor, target, 6)["prepared_tape"]
    return source, block.slice(0, consumed, 1, target), archive


def test_dynamic_mark_budget_accounts_for_time_density_and_actor_count():
    from app.replay.sources.prepared_tape import next_window_limit

    assert next_window_limit(3, [384] * 4, 0.05) == 8
    assert next_window_limit(3, [1152] * 4, 0.05) == 6
    assert next_window_limit(3, [60] * 8, 0.05) == 6
    assert next_window_limit(3, [384] * 4, 0.4) == 2
    assert next_window_limit(3, [8192] * 8, 1.0) == 1
    assert next_window_limit(8, [256] * 4, 0.24, write_elapsed=0.18) == 4
    assert next_window_limit(8, [256] * 4, 0.24, write_elapsed=0.09) == 8


@pytest.mark.parametrize("blind", [False, True])
async def test_pipeline_reuses_only_verified_resident_prefixes(blind):
    from app.replay.sources.prepared_tape import TapePipeline

    _, part, archive = await candidate(blind=blind, offset=500, consumed=2)
    ahead = TapeReadAhead()
    job = TapePipeline(ahead, {"s": part}, START_MS + 600, 1, {"s": 2}, {"s": 8}, time.perf_counter())
    job.ready()
    job.ready()  # A busy retry can signal twice.
    await asyncio.sleep(0)
    await job.finish(True)
    hint = ahead.take_plans()["s"]
    assert not ahead.take_plans()
    assert len(archive.scan_limits) == 1
    actor = SimpleNamespace(_source=part.end.fork(), _revision=2,
                            _clock=SimpleNamespace(virtual_time_ms=part.target), _cursor_dict=lambda: {})
    for target, limit in [(part.target, 8), (part.target + 2, 8), (part.target + 3, 1)]:
        expected = plan(actor, target, limit)
        got = hint.match(actor, target, limit)
        actual_block = got.pop("prepared_tape")
        expected_block = expected.pop("prepared_tape")
        assert got == expected
        if actual_block:
            assert actual_block.trades == expected_block.trades
            assert actual_block.next_time == expected_block.next_time
    assert hint.match(actor, START_MS + 600, 8) is None
    actor._revision += 1
    assert hint.match(actor, part.target + 1, 8) is None
    actor._revision -= 1
    actor._clock.virtual_time_ms += 1
    assert hint.match(actor, part.target + 1, 8) is None
    actor._clock.virtual_time_ms -= 1
    actor._source.next()
    assert hint.match(actor, part.target + 1, 8) is None
    assert part.end.cursor().source_sequence == 2 and len(archive.scan_limits) == 1


@pytest.mark.parametrize("cancel", [False, True])
async def test_pipeline_discards_and_drains_uncommitted_work(monkeypatch, cancel):
    from app.replay.sources import prepared_tape

    _, part, archive = await candidate()
    started, release = threading.Event(), threading.Event()
    ahead = TapeReadAhead()
    worker = prepared_tape._plan_resident

    def wait(*args):
        started.set()
        assert release.wait(10)
        return worker(*args)

    monkeypatch.setattr(prepared_tape, "_plan_resident", wait)
    job = prepared_tape.TapePipeline(ahead, {"s": part}, START_MS + 9, 1,
                                    {"s": 3}, {"s": 6}, time.perf_counter())
    job.ready()
    try:
        assert await asyncio.to_thread(started.wait, 5)
        draining = asyncio.create_task(job.finish(cancel))
        await asyncio.sleep(0)
        if cancel:
            draining.cancel()
            await asyncio.sleep(0)
        assert not draining.done()
    finally:
        release.set()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await draining
    else:
        await draining
    assert job.task.done() and not ahead.take_plans() and ahead.window_limit == 3
    assert len(archive.scan_limits) == 1


async def test_pipeline_respects_stop_at_writer_and_defers_bad_future_rows():
    from app.replay.sources.prepared_tape import TapePipeline

    _, part, archive = await candidate()
    ahead = TapeReadAhead()
    stop = asyncio.Event()
    job = TapePipeline(ahead, {"s": part}, START_MS + 9, 1, {"s": 3}, {"s": 6},
                       time.perf_counter(), stop_event=stop)
    stop.set()
    job.ready()
    await asyncio.sleep(0)
    await job.finish(True)
    assert job.task is None and not ahead.take_plans()

    # A future invalid trade must still be reported at its actual cursor.
    from dataclasses import replace
    page = list(part.end._page)
    page[3] = replace(page[3], agg_trade_id=999)
    part.end._page = tuple(page)
    pending = TapePipeline(ahead, {"s": part}, START_MS + 9, 1,
                           {"s": 3}, {"s": 6}, time.perf_counter())
    pending.ready()
    await asyncio.sleep(0)
    await pending.finish(True)
    assert not ahead.take_plans() and len(archive.scan_limits) == 1
    with pytest.raises(ReplayDomainError):
        part.end.next()


@pytest.mark.parametrize("blind", [False, True])
async def test_staggered_read_ahead_only_warms_the_committed_page(monkeypatch, blind):
    from app.replay.sources import trade_source

    monkeypatch.setattr(trade_source, "_PACK_PAGE_ROWS", 1)
    service = Leases()
    ahead = TapeReadAhead()
    _, later, _ = await candidate(offset=100)
    original, first, archive = await candidate(offset=50, blind=blind)
    _, far, _ = await candidate(consumed=1)
    slices = {"a": later, "b": first, "c": far}
    ahead.schedule(service, slices, START_MS + 54)
    await ahead.drain()
    assert not service.order
    cursor = first.end.cursor()
    ahead.schedule(service, slices, START_MS + 105)
    committed = first.end.fork()
    await ahead.drain()
    assert service.order == ["b"] and not service.active
    assert original._prefetched is None and original.cursor().source_sequence == 0
    assert committed.cursor() == cursor
    assert committed.fork_at_sequence(0, last_event_time_ms=None)._prefetched is None
    ahead.schedule(service, slices, START_MS + 105)
    await ahead.drain()
    assert service.order == ["b", "a"]
    await committed.prepare_page(count=3, through=START_MS + 55)
    assert committed.cursor() == cursor
    rows = committed.advance_until(START_MS + 59)
    assert [t.trade_time_ms for t in rows] == list(range(START_MS + 53, START_MS + 60))
    assert [t.agg_trade_id for t in rows] == list(range(4, 11) if blind else range(103, 110))
    assert committed.cursor().at_end and len(archive.scan_limits) == 2


async def test_failed_speculation_retries_on_demand_without_skipping_or_exposing_future_rows():
    service, ahead = Leases(), TapeReadAhead()
    _, part, archive = await candidate(blind=True)
    cursor = part.end.cursor()
    archive.inject_overlap = True
    ahead.schedule(service, {"s": part}, START_MS + 9)
    await ahead.drain()
    ahead.schedule(service, {"s": part}, START_MS + 9)
    await ahead.drain()
    assert len(archive.scan_limits) == 2
    with pytest.raises(ReplayDomainError) as failure:
        await part.end.prepare_page(count=3)
    assert failure.value.details["blind_redacted"]
    assert part.end.cursor() == cursor and not service.active
    archive.inject_overlap = False
    await part.end.prepare_page(count=3)
    assert len(part.end.advance_until(START_MS + 9)) == 7
    assert len(archive.scan_limits) == 4


@pytest.mark.parametrize("cancel", [False, True])
async def test_inflight_read_is_shared_and_drains_before_lease_release(monkeypatch, cancel):
    service, ahead = Leases(), TapeReadAhead()
    _, part, archive = await candidate()
    _, other, _ = await candidate()
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    read = part.end._reader.read_page

    def gated(*args, **kwargs):
        assert threading.get_ident() != main_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        return read(*args, **kwargs)

    main_thread = threading.get_ident()
    monkeypatch.setattr(part.end._reader, "read_page", gated)
    ahead.schedule(service, {"s": part}, START_MS + 9)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        ahead.schedule(service, {"other": other}, START_MS + 9)
        assert other.end._prefetched is None
        demand = asyncio.create_task(part.end.fork().prepare_page(count=3))
        draining = asyncio.create_task(ahead.drain())
        await asyncio.sleep(0)
        if cancel:
            draining.cancel()
            await asyncio.sleep(0)
        assert service.active == ["s"]
        assert not demand.done() and not draining.done()
    finally:
        release.set()
    results = await asyncio.wait_for(
        asyncio.gather(draining, demand, return_exceptions=True), 5
    )
    assert results[1] is None
    if cancel:
        assert isinstance(results[0], asyncio.CancelledError)
    else:
        assert results[0] is None
    assert not service.active and len(archive.scan_limits) == 2


async def test_two_held_markets_load_next_pages_in_distinct_batches(tmp_path, monkeypatch):
    from dataclasses import replace
    from app.replay.training import tape_phases
    from app.replay.training.control_rules import virtual_event_time_ms
    from tests.test_replay_hedge_tape_interval import C, fixtures, make_run

    settings = fixtures.replay_settings
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 18)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 25 * 60000)
    monkeypatch.setattr(fixtures, "replay_settings",
                        lambda path: replace(settings(path), trade_page_rows=24))
    service, run, sid, req, send = await make_run(
        tmp_path / "pages", enabled=True, track_count=2, sides=("LONG",),
        track_marks=[str(200 + i % 4) for i in range(19)],
    )
    try:
        binding = await service.training.store.run_binding(run)
        start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
        await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
        batch = 0
        reads = []
        advance, read = tape_phases.try_advance, PagedReplayTradeReader.read_page

        async def count_batch(*args, **kwargs):
            nonlocal batch
            batch += 1
            return await advance(*args, **kwargs)

        def observe(reader, *args, **kwargs):
            reads.append((reader.dataset_ref.symbol, batch, threading.get_ident()))
            return read(reader, *args, **kwargs)

        monkeypatch.setattr(tape_phases, "try_advance", count_batch)
        monkeypatch.setattr(PagedReplayTradeReader, "read_page", observe)
        target = virtual_event_time_ms(binding, req.requested_start_ms + 16 * 60000 - 1)
        await send("cross", C.ADVANCE_TO, dict(virtual_time_ms=target, stop_on_event=False))
        assert sorted(symbol for symbol, _, _ in reads) == ["BTCUSDT", "ETHUSDT"]
        assert len({number for _, number, _ in reads}) == 2
        assert all(tid != threading.get_ident() for _, _, tid in reads)
        assert (await service.get_session_state(sid))["cursor"]["source_sequence"] == 32
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=3)


async def test_batch_limit_does_not_add_a_review_point_inside_the_last_minute(tmp_path, monkeypatch):
    from app.replay.canonical import canonical_sha256
    from app.replay.sources import prepared_tape
    from app.replay.training import tape_phases
    from app.replay.training.control_rules import virtual_event_time_ms
    from app.replay.training.review import ReviewRecorder
    from tests.test_replay_hedge_tape_interval import C, fixtures, make_run

    generate = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "_multi_trade_sources", lambda *a, **kw: generate(
        *a, **kw, trades_per_minute=12,
    ))
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 14)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 20 * 60000)
    # Two complete minutes fit, followed by a partial third minute on
    # both markets. The number of speculative minutes must not change
    # review anchors, ordering or valuation history.
    monkeypatch.setattr(tape_phases, "MAX_EVENTS_PER_TRACK", 34)

    async def run_to_limit(limit):
        service, run, _, req, send = await make_run(
            tmp_path / str(limit), enabled=True, track_count=2, sides=("LONG",),
            track_marks=[str(200 + i % 4) for i in range(15)],
        )
        try:
            binding = await service.training.store.run_binding(run)
            start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
            await send("start", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
            target = virtual_event_time_ms(binding, req.requested_start_ms + 12 * 60000 - 1)
            init = prepared_tape.TapeReadAhead.__init__

            def choose(ahead):
                init(ahead)
                ahead.window_limit = limit

            with monkeypatch.context() as patch:
                patch.setattr(prepared_tape.TapeReadAhead, "__init__", choose)
                patch.setattr(prepared_tape, "next_window_limit", lambda *a, **kw: limit)
                reply = await send("go", C.ADVANCE_TO, dict(virtual_time_ms=target, stop_on_event=True))
            assert reply["cursor"]["source_sequence"] == 144
            assert (await service.training.audit_account(run))["status"] == "PASS"

            def frames(c):
                return [(row["event_hash"], canonical_sha256(ReviewRecorder.decode_event_projection(c, event=row)))
                        for row in c.execute("SELECT * FROM replay_review_timeline_event "
                                             "WHERE run_id=? ORDER BY timeline_sequence", (run,))]

            return (reply["cursor"], await service.training.store.global_events(run),
                    await service.store.run_extension_read(frames))
        finally:
            await service.shutdown(step_timeout=3)

    reference = await run_to_limit(1)
    assert await run_to_limit(6) == reference


@pytest.mark.parametrize("nodes", [1, 2])
async def test_writer_commits_while_next_plan_runs_and_preserves_public_history(tmp_path, monkeypatch, nodes):
    from app.replay.canonical import canonical_json_bytes
    from app.replay.training.review import ReviewRecorder
    from app.replay.sources import prepared_tape
    from app.replay.training.control_rules import virtual_event_time_ms
    from tests.test_replay_hedge_tape_interval import C, fixtures, make_run

    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 22)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 30 * 60000)
    answers, writes = [], []
    for enabled in (False, True):
        service, run, sid, req, send = await make_run(
            tmp_path / str(enabled), enabled=True, track_count=2, sides=("LONG",),
            track_marks=[str(200 + i % 4) for i in range(23)], review_nodes=nodes,
        )
        entered, release = threading.Event(), threading.Event()
        groups, reused = [], []
        try:
            binding = await service.training.store.run_binding(run)
            start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
            await send("start", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
            commit = service.store.commit_command_phases
            plan_worker = prepared_tape._plan_resident
            match = prepared_tape.ResidentPlan.match

            def blocked(*args):
                entered.set()
                assert release.wait(10)
                return plan_worker(*args)

            def observed(*args):
                result = match(*args)
                if result and result["event_count"]:
                    reused.append(result["event_count"])
                return result

            async def wrapped(phases, *, before_commit=None):
                groups.append(len(phases))
                if not enabled or len(groups) > 1:
                    return await commit(phases, before_commit=before_commit)

                def signal():
                    before_commit()
                    assert entered.wait(5)  # worker started before COMMIT

                try:
                    result = await commit(phases, before_commit=signal)
                    # SQLite has released the writer although the next
                    # market scan is still blocked.
                    assert not release.is_set()
                    return result
                finally:
                    release.set()

            target = virtual_event_time_ms(binding, req.requested_start_ms + 20 * 60000 - 1)
            with monkeypatch.context() as patch:
                if enabled:
                    patch.setattr(prepared_tape, "_TARGET_BATCH_SECONDS", 30)
                    patch.setattr(prepared_tape, "_plan_resident", blocked)
                    patch.setattr(prepared_tape.ResidentPlan, "match", observed)
                else:
                    patch.setattr(prepared_tape.TapePipeline, "ready", lambda self: None)
                patch.setattr(service.store, "commit_command_phases", wrapped)
                reply = await asyncio.wait_for(send("long", C.ADVANCE_TO, dict(
                    virtual_time_ms=target, stop_on_event=True,
                )), 30)
            # Eight or three mark windows, one or two phases each.
            if enabled:
                assert reused and 8 * nodes in groups
            else:
                assert max(groups) == 3 * nodes
            writes.append(len(groups))
            assert (await service.training.audit_account(run))["status"] == "PASS"
            # Batch boundaries determine which full frames own the shared
            # fields. Verify the stored commitment and every expanded value.
            def read_timeline(db):
                return [
                    (row["event_hash"], canonical_json_bytes(ReviewRecorder.decode_event_projection(db, event=row)))
                    for row in db.execute(
                        "SELECT * FROM replay_review_timeline_event WHERE run_id=? ORDER BY timeline_sequence",
                        (run,),
                    )
                ]

            timeline = await service.store.run_extension_read(read_timeline)
            answers.append((reply["cursor"], reply["data"]["stable_order"], timeline,
                            await service.training.store.global_events(run)))
        finally:
            release.set()
            await service.shutdown(step_timeout=5)
    assert writes[1] < writes[0] and answers[1] == answers[0]


async def test_late_sql_failure_discards_lookahead_and_busy_retry_starts_only_once(tmp_path, monkeypatch):
    import sqlite3
    from app.replay.sources import prepared_tape
    from app.replay.training import tape_phases
    from app.replay.training.control_rules import virtual_event_time_ms
    from tests.test_replay_hedge_tape_interval import C, fixtures, make_run
    from tests.test_replay_tape_phases import arguments

    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 16)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 20 * 60000)
    service, run, sid, req, send = await make_run(
        tmp_path / "retry", enabled=True, track_count=2, sides=("LONG",),
        track_marks=[str(200 + i % 4) for i in range(17)],
    )
    ahead = TapeReadAhead()
    try:
        binding = await service.training.store.run_binding(run)
        start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
        await send("start", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
        kwargs = await arguments(service, run, sid)
        kwargs.update(target=start + 600000, read_ahead=ahead,
                      runtime_snapshot=await service.training.hedge_inputs.runtime_snapshot(run))
        heads = [await service.get_session_state(key) for key in service._sessions]
        events = await service.training.store.global_events(run)
        original = service.store.commit_command_phases
        worker = prepared_tape._plan_resident
        started = threading.Event()
        scans, attempts = [], []

        def scan(*args):
            scans.append(1)
            started.set()
            return worker(*args)

        async def inject(phases, *, before_commit):
            def fail():
                before_commit()
                assert started.wait(5)
                attempts.append(1)
                if len(attempts) == 1:
                    raise RuntimeError("late writer error")
                if len(attempts) == 2:
                    raise sqlite3.OperationalError("database is locked")
            return await original(phases, before_commit=fail)

        monkeypatch.setattr(prepared_tape, "_plan_resident", scan)
        monkeypatch.setattr(service.store, "commit_command_phases", inject)
        with pytest.raises(RuntimeError, match="late writer error"):
            await tape_phases.try_advance(service.training, **kwargs)
        assert not ahead.take_plans() and ahead.window_limit == 3
        assert [await service.get_session_state(key) for key in service._sessions] == heads
        assert await service.training.store.global_events(run) == events
        started.clear()
        assert await tape_phases.try_advance(service.training, **kwargs) is not None
        assert len(attempts) == 3 and len(scans) == 2
        assert set(ahead.take_plans()) == set(service._sessions)
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await ahead.drain()
        await service.shutdown(step_timeout=5)
