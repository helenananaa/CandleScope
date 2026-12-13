"""The optional CPython tape worker must agree with the portable reducers."""

import asyncio
import random
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.replay import tape_acceleration as accel, trade_summary
from app.replay.actor.source_planning import SourcePlanningMixin
from app.replay.canonical import canonical_sha256
from app.replay.source_chain import next_source_chain_hash
from app.replay.sources.prepared_tape import PreparedTapeSlice
from app.replay.sources.trade_reader import _TRADE_VALUES
from app.replay.training.multitrack import (
    GLOBAL_ORDERING_VERSION, PreparedGlobalEventHashes, StableMarketEvent,
)
from tests.test_replay_execution_tape import _broker, _trade

native = accel._native_tape
requires_native = pytest.mark.skipif(native is None, reason="optional tape extension not installed")
SEED = "sha256:" + "a" * 64


def chain(previous, event, seq):
    return canonical_sha256(dict(previous=previous, event=event.to_dict(),
                                 schema_version="replay-source-chain.v1", source_sequence=seq))


@pytest.mark.parametrize("source,symbol,trade_id", [
    ("feed", "ETH", 23),
    ('with"quote', "BTC\\USD", 1),
    ("行情", "ß", 2**84),
])
@pytest.mark.parametrize("portable", [False, True])
def test_source_wire_matches_independent_encoder(monkeypatch, source, symbol, trade_id, portable):
    if portable:
        from app.replay import canonical
        monkeypatch.setattr(canonical, "orjson", None)
    trade = replace(_trade(0), source=source, symbol=symbol, agg_trade_id=trade_id)
    assert next_source_chain_hash(SEED, trade, 7) == chain(SEED, trade, 7)


@requires_native
@pytest.mark.parametrize("width,interval", [(60000, "1m"), (300000, "5m")])
def test_native_phases_preserve_every_digest_and_ordered_excursion(width, interval):
    rng = random.Random(822)
    rows = tuple(replace(_trade(
        i, price=f"{rng.randrange(1, 1000)}.{rng.randrange(10000):04d}",
        time_offset_ms=i // 3 * 777),
        quantity=("1.23", "0.000000000001", "0.12")[i % 3],
        quote_quantity=("0.2", "145", "712.00123456")[i % 3],
        is_buyer_maker=bool(i % 3), last_trade_id=10000 + i + i % 4)
        for i in range(8192))
    groups = tuple(rows[i:i+512] for i in range(0, len(rows), 512))
    receipts = accel._fold_lane(groups, SEED, 1024, interval, width)
    previous, seq = SEED, 1024
    for part, receipt in zip(groups, receipts, strict=True):
        assert receipt.trades is part and (receipt.start, receipt.previous) == (seq, previous)
        for trade in part:
            seq += 1
            previous = chain(previous, trade, seq)
        assert receipt.digest == previous
        assert receipt.summary == trade_summary._build_summary(part, interval, width, False)


@requires_native
def test_native_order_hashes_match_each_reference_including_partial_block():
    events = tuple(StableMarketEvent(1700000000000 + i // 4, 20, f"m-{i%4}", 1 + i // 4)
                   for i in range(1537))
    expected = tuple(canonical_sha256(dict(schema_version=GLOBAL_ORDERING_VERSION,
                                           events=[event.to_dict()])) for event in events)
    assert native.event_hashes(tuple(event.ordering_key for event in events)) == expected
    assert PreparedGlobalEventHashes.prepare(events).values == expected
    assert native.event_hashes(((10, 20, 'a"b', 9),)) is None
    assert native.event_hashes(((10, 20, "a", 2**70),)) is None


@requires_native
@pytest.mark.parametrize("change", [
    {"symbol": "外汇"}, {"source": "different"}, {"price": "0.0000000000001"},
    {"price": "10000000000000"}, {"first_trade_id": 2**62, "last_trade_id": 2**62},
    {"agg_trade_id": 9999}, {"trade_time_ms": 10}, {"exchange": 'a"b'},
])
def test_unsupported_lane_rejected_in_full(change):
    rows = (_trade(0), replace(_trade(1), **change))
    assert accel._fold_lane((rows,), SEED, 0, "1m", 60000) is None


@requires_native
def test_native_checks_integer_overflow_and_dimension_bounds():
    # Combining a large observation and a small tick can require more
    # than 64 bits even though every input fits the exact decimal domain.
    rows = tuple(replace(_trade(i, time_offset_ms=i),
                         price=["9999999999999.999999999999", "0.000000000001", "5.01"][i % 3],
                         quantity="9999999999.999999999", quote_quantity="9999999999999.999999999999",
                         is_buyer_maker=bool(i % 5)) for i in range(8192))
    result = accel._fold_lane((rows,), SEED, 0, "1m", 60000)
    assert result[0].summary == trade_summary._build_summary(rows, "1m", 60000, False)
    a = replace(rows[0], first_trade_id=0, last_trade_id=2**53-1)
    counts = tuple(replace(a, agg_trade_id=i) for i in range(2048))
    assert accel._fold_lane((counts,), SEED, 0, "1m", 60000) is None
    row = _TRADE_VALUES(a)
    for groups in (None, (), ((row,) * 8193,), ((row,),) * 17, ((row[:-1],),), ((None,),)):
        assert native.source_blocks(SEED, 0, 0, 60000, groups) is None
    assert native.source_blocks(SEED, 0, 0, 0, ((row,),)) is None


def lane(trades):
    broker = _broker()
    actor = SimpleNamespace(
        session_id="actor", _source=SimpleNamespace(cursor=lambda: SimpleNamespace(source_sequence=0)),
        _reducer=broker, _event_chain_hash=SEED, _next_chain_hash=SourcePlanningMixin._next_chain_hash,
        _invalidate_component_state=lambda: None, _metrics={"events_processed": 0},
        _clock=SimpleNamespace(advance_to=lambda _: None),
    )
    end = SimpleNamespace(fork=lambda: SimpleNamespace(exhausted=lambda: False))
    part = PreparedTapeSlice(trades, None, end, 1, trades[-1].trade_time_ms)
    return actor, SimpleNamespace(prepared_tape={"actor": part})


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["portable", "native", "changed-seed", "changed-trades", "precision"])
async def test_native_fold_respects_current_actor_and_exact_fallback(monkeypatch, mode):
    if mode == "portable":
        monkeypatch.setattr(accel, "_native_tape", None)
    elif native is None:
        pytest.skip("optional tape extension not installed")
    trades = tuple(_trade(i, time_offset_ms=i * 10, price=str(90+i%23)) for i in range(512))
    if mode == "precision":
        trades = trades[:-1] + (replace(trades[-1], price="98.0000000000001"),)
    actor, phase = lane(trades)
    await accel.prepare_lane(actor, (phase,))
    part = phase.prepared_tape["actor"]
    if mode == "changed-seed":
        actor._event_chain_hash = "sha256:" + "b"*64
    if mode == "changed-trades":
        trades = trades[:-1] + (replace(trades[-1], price="500"),)
        part = replace(part, trades=trades)
    expected = actor._event_chain_hash
    reference = _broker()
    for seq, trade in enumerate(trades, 1):
        expected = chain(expected, trade, seq)
        reference.apply_source_event(trade)
    await trade_summary.advance(actor, part.target, len(trades), prepared=part)
    assert actor._metrics.get("native_tape_events", 0) == (512 if mode == "native" else 0)
    assert actor._event_chain_hash == expected
    assert actor._reducer.snapshot() == reference.snapshot()


@pytest.mark.anyio
@requires_native
async def test_parallel_lanes_drain_cancel_without_publishing_partial_folds(monkeypatch):
    trades = tuple(_trade(i, time_offset_ms=i) for i in range(512))
    workers = threading.Barrier(2, timeout=10)
    entered, release = threading.Event(), threading.Event()
    original = accel._fold_lane

    def blocked(*args):
        workers.wait()
        entered.set()
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(accel, "_fold_lane", blocked)
    lanes = [lane(trades) for _ in range(2)]
    tasks = [asyncio.create_task(accel.prepare_lane(actor, (phase,))) for actor, phase in lanes]
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        tasks[0].cancel()
        await asyncio.sleep(0)
        assert not tasks[0].done()
    finally:
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError) and results[1] is None
    assert lanes[0][1].prepared_tape["actor"].fold is None
    assert lanes[1][1].prepared_tape["actor"].fold is not None
    assert all(actor._event_chain_hash == SEED for actor, _ in lanes)


@pytest.mark.anyio
@pytest.mark.parametrize("time_policy,buffer,page", [
    ("NONE", 10000, 50000), ("HIDE_ALL", 10000, 50000),
    ("NONE", 64, 100), ("HIDE_ALL", 64, 100),
], ids=["normal", "blind", "small-buffer", "small-buffer-blind"])
async def test_dense_tape_reply_keeps_exact_count_and_only_the_public_tail(
    tmp_path, monkeypatch, time_policy, buffer, page,
):
    from app.replay.training import control_rules
    from tests.test_replay_hedge_tape_interval import C, fixtures, make_run

    source = fixtures._multi_trade_sources
    archive, settings = fixtures.ParquetRawAggTradeArchive, fixtures.replay_settings
    monkeypatch.setattr(fixtures, "ParquetRawAggTradeArchive",
                        lambda *a, **kw: archive(*a, **{**kw, "max_rows_per_file": 50000}))
    monkeypatch.setattr(fixtures, "replay_settings",
                        lambda path: replace(settings(path), event_buffer_size=buffer, trade_page_rows=page))
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 9)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 18 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=384, **kw))
    service, run, sid, req, send = await make_run(
        tmp_path / "dense", enabled=True, track_count=2, time_policy=time_policy, sides=("LONG",),
        track_marks=[str(200 + i % 5) for i in range(10)],
    )
    try:
        binding = await service.training.store.run_binding(run)
        start = control_rules.virtual_event_time_ms(binding, req.requested_start_ms)
        await send("start", C.ADVANCE_TO, dict(virtual_time_ms=start + 125000, stop_on_event=False))
        previous = len(await service.training.store.global_events(run))
        result = await send("jump", C.ADVANCE_TO, dict(virtual_time_ms=start + 8*60000 - 1, stop_on_event=False))
        added = (await service.training.store.global_events(run))[previous:]
        data = result["data"]
        limit = control_rules.STABLE_ORDER_RESPONSE_EVENTS
        assert data["consumed"] == len(added) > limit
        assert data["stable_order_truncated"]
        assert data["stable_order"] == [
            dict(actual_event_time_ms=e["actual_event_time_ms"], event_phase=e["event_phase"],
                 market_track_stable_id=e["track_id"], source_sequence=e["source_sequence"])
            for e in added[-limit:]
        ]
        for handle in service._sessions.values():
            used = handle.actor._metrics.get("native_tape_events", 0)
            assert (used > 0) == (native is not None and buffer >= 512)
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=5)
