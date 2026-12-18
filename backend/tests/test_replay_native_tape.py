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
# Production falls back to Python on an older ABI-1 build without the walk.
requires_walk = pytest.mark.skipif(
    getattr(native, "equity_walk_v2", None) is None or getattr(native, "price_scan", None) is None,
    reason="installed tape extension predates the ONE_WAY equity walk",
)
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


def _walk_case(rng):
    from decimal import Decimal
    from tests.test_replay_multi_interval import leg

    tracks = rng.sample([f"track-{i}" for i in range(1, 9)], rng.randint(1, 8))
    places = {track: rng.randint(0, 6) for track in tracks}

    def literal(track):
        digits = rng.randint(1, 900000) * 10 ** rng.randint(0, 2)
        text = str(Decimal(digits).scaleb(-places[track]))
        if "." in text and rng.random() < 0.1:
            text += "0"  # trailing zeros keep their own exponent
        return text if "E" not in text else "1"

    lanes, events = [], []
    for track in tracks:
        times = tuple(sorted(rng.randrange(1, 120) for _ in range(rng.randint(0, 200))))
        prices = tuple(literal(track) for _ in times)
        first = rng.randint(0, len(times))
        sequence = rng.randrange(0, 1000)
        lanes.append((track, times, prices, first, len(times), sequence))
        events.extend((times[i], 20, track, sequence + i + 1, Decimal(prices[i]))
                      for i in range(first, len(times)))
    legs = [leg(track, rng.choice(["LONG", "SHORT"]), quantity=rng.choice(["0.001", "0.25", "3", "120"]),
                entry=rng.choice(["100", "99.5", "0.0123", "65003.2"]))
            for track in tracks if rng.random() < 0.7]
    args = dict(cash=Decimal(rng.choice(["10000", "9999.39896189", "12.5", "0"])), legs=legs,
                initial_prices={track: Decimal(rng.choice(["100", "0.5", "101.25", "65000"]))
                                for track in tracks})
    after = rng.randrange(0, 60)
    return args, [lane for lane in lanes if lane[3] < lane[4]], events, (after, rng.randrange(after, 130))


@requires_walk
def test_native_equity_walk_matches_reference_summary_rows_and_bounds():
    from decimal import Decimal
    from app.replay.training.multi_interval import ordered_equity_summary, ordered_tape_summary

    rng, native_runs = random.Random(917), 0
    for _ in range(400):
        args, lanes, events, partition = _walk_case(rng)
        if not events:
            continue
        expected = ordered_equity_summary(**args, events=events, _partition_after=partition)
        actual = ordered_tape_summary(**args, lanes=lanes, partition_after=partition)
        if actual is None:
            assert not expected["integer_path"] or max(abs(Decimal(v)) for v in (
                expected["peak"], expected["trough"], expected["max_drawdown"])) > 10**6
            continue
        native_runs += 1
        rows = actual.pop("ordered_events")
        bounds = actual.pop("price_bounds")
        reference_rows = expected.pop("ordered_events")
        assert actual == expected
        assert rows == [[*e[:4], str(e[4])] for e in reference_rows]
        pivot = expected["partition_time_ms"]
        for track, *_ in lanes:
            for ordinal, part in enumerate((
                [e[4] for e in reference_rows if e[2] == track and e[0] <= pivot],
                [e[4] for e in reference_rows if e[2] == track and e[0] > pivot],
            )):
                low, high = bounds[track][2 * ordinal:2 * ordinal + 2]
                if part:
                    assert (low, high) == (str(min(part)), str(max(part)))
                else:
                    assert low is high is None
    assert native_runs > 250


@requires_walk
def test_native_price_literals_accept_only_decimal_spellings():
    from decimal import Decimal, InvalidOperation

    rng = random.Random(918)
    candidates = ["1", "0.5", "100", "100.0", "1.50", "0.000001", "0.0000001", "0.0000010",
                  "01", "00.5", "0", "0.000", "1.", ".5", "+1", "-1", "1e5", "1E+2", "1_0",
                  " 1", "١", "999999999999999999", "9999999999999999999", "0.123456789012345678",
                  "1.0000000000000000000", "NaN", "inf", "", "1..2"]
    for _ in range(5000):
        whole = str(rng.randrange(0, 10 ** rng.randint(1, 12)))
        fraction = "".join(rng.choice("0123456789") for _ in range(rng.randint(0, 10)))
        candidates.append(whole + ("." + fraction if fraction else ""))
    for text in candidates:
        scanned = native.price_scan((text,), 0, 1)
        try:
            value = Decimal(text)
        except InvalidOperation:
            value = None
        if scanned is not None:
            assert str(value) == text and value > 0
            assert scanned == (-value.as_tuple().exponent, value.adjusted())
        elif value is not None and value.is_finite() and value > 0 and str(value) == text:
            # An exponent spelling or beyond the 64-bit coefficient.
            assert "E" in text or len(value.as_tuple().digits) > 18


@requires_walk
def test_native_equity_walk_refuses_malformed_or_overflowing_input():
    from decimal import Decimal
    from app.replay.training.multi_interval import ordered_equity_summary, ordered_tape_summary
    from tests.test_replay_multi_interval import leg

    lane = ("track-1", (1, 2, 2, 3), ("10", "11", "12", "9"), 0, 4, 0, 5, 10, 0)
    assert native.equity_walk_v2((lane,), 1000, 0, 2) is not None
    assert native.equity_walk_v2((lane,), 0, 1000, 0, 2) is None  # the old global places
    for lanes in [
        (lane, lane),  # duplicate track
        (("track-2", *lane[1:]), lane),  # not in track id order
        (lane[:8],),  # no places
        (lane[:7],),
        ((*lane[:3], 3, 2, *lane[5:]),),  # first after last
        ((lane[0], (1, 3, 2, 4), *lane[2:]),),  # time goes back
        ((lane[0], (-1, 2, 2, 3), *lane[2:]),),
        ((*lane[:2], ("10", "11", "1.2", "9"), *lane[3:]),),  # more places than the lane's
        ((*lane[:8], 19),),
        ((*lane[:8], -1),),
        (),
        ((*lane[:6], 2**63, 10, 0),),
        ((*lane[:6], 2**62, 10, 0),),  # weight x price change overflows
        [lane],
    ]:
        assert native.equity_walk_v2(lanes, 1000, 0, 2) is None
    # A value that overflows int64 keeps the exact Python result.
    args = dict(cash=Decimal("10000"), legs=[leg("a", quantity="9999999", entry="1")],
                initial_prices={"a": Decimal("1")})
    lanes = [("a", (1, 2), ("1.0000001", "9999999.9999999"), 0, 2, 0)]
    events = [(1, 20, "a", 1, Decimal("1.0000001")), (2, 20, "a", 2, Decimal("9999999.9999999"))]
    assert ordered_tape_summary(**args, lanes=lanes, partition_after=(0, 1)) is None
    assert ordered_equity_summary(**args, events=events, _partition_after=(0, 1))["integer_path"]


@requires_walk
def test_native_walk_keeps_small_weights_on_coarse_price_tracks():
    # #931: with one price scale for every lane, a's integer weight int(0.001)
    # was 0 and its moves were lost. Each lane now keeps its own scale.
    from decimal import Decimal
    from app.replay.training.multi_interval import ordered_equity_summary, ordered_tape_summary
    from tests.test_replay_multi_interval import leg

    args = dict(cash=Decimal(10000),
                legs=[leg("a", quantity="0.001", entry="100000.5"), leg("b", quantity="10", entry="0.5123")],
                initial_prices={"a": Decimal("100000.5"), "b": Decimal("0.5123")})
    lanes = [("a", (1, 2), ("200000.5", "50000.5"), 0, 2, 0), ("b", (3,), ("0.6123",), 0, 1, 2)]
    events = [(1, 20, "a", 1, Decimal("200000.5")), (2, 20, "a", 2, Decimal("50000.5")),
              (3, 20, "b", 3, Decimal("0.6123"))]
    actual = ordered_tape_summary(**args, lanes=lanes, partition_after=(0, 1))
    expected = ordered_equity_summary(**args, events=events, _partition_after=(0, 1))
    actual.pop("price_bounds")
    assert actual.pop("ordered_events") == [[*e[:4], str(e[4])] for e in expected.pop("ordered_events")]
    assert actual == expected
    assert (actual["first"], actual["last"], actual["peak"], actual["trough"], actual["max_drawdown"]) == (
        "10000.0000", "9951.0000", "10100.0000", "9950.0000", "150.0000")
