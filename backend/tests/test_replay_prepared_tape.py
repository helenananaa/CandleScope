from decimal import Decimal
from types import SimpleNamespace
import random

import pytest

from app.replay.sources.prepared_tape import plan
from app.replay.sources.trade_reader import PagedReplayTradeReader
from app.replay.sources.trade_source import TradeReplaySource
from app.replay.training.multi_interval import ordered_equity_summary
from tests.fixtures.replay.trade_fakes import (
    START_MS, FakeRawAggTradeArchive, make_trade_dataset, make_trade_row,
)
from tests.test_replay_multi_interval import leg


@pytest.mark.anyio
@pytest.mark.parametrize("blind", [False, True])
async def test_background_page_lookahead_keeps_live_cursor_and_reuses_exact_boundary(monkeypatch, blind):
    import threading
    from app.replay.sources.prepared_tape import plan_async

    reader = PagedReplayTradeReader(
        FakeRawAggTradeArchive([make_trade_row(i) for i in range(9)]),
        make_trade_dataset(9), page_rows=3, validate_generation=False,
    )
    source = TradeReplaySource(reader, blind_mode=blind, time_offset_ms=1000)
    actor = SimpleNamespace(_source=source, _revision=1, _cursor_dict=lambda: {})
    main = threading.get_ident()
    calls = []
    original = reader.read_page

    def observe(*args, **kwargs):
        assert threading.get_ident() != main
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(reader, "read_page", observe)
    await source.prepare_page()
    initial = source.cursor()
    target = START_MS + 1002
    await source.prepare_page(count=3, through=target - 1)
    assert len(calls) == 1
    await source.prepare_page(count=3, through=target)
    assert source.cursor() == initial and source.actual_cursor is None
    plan_result = await plan_async(actor, target, 3)
    block = plan_result["prepared_tape"]
    assert len(calls) == 2
    assert plan_result["event_times_ms"] == (target - 2, target - 1, target)
    assert source.cursor() == initial
    end = block.slice(0, 3, 1, target).end
    assert end.peek().trade_time_ms == target + 1
    assert end.cursor().source_sequence == 3
    assert source.advance_until(target) == block.trades
    assert source.peek() == end.peek()
    assert len(calls) == 2
    # Seeking back must not inherit a page fetched at a newer cursor.
    reset = block.position(0).fork_at_sequence(0, last_event_time_ms=None)
    await reset.prepare_page()
    assert reset.peek() == block.trades[0] and calls[-1] is None


@pytest.mark.anyio
async def test_cancelled_page_read_drains_worker_and_failure_does_not_publish(monkeypatch):
    import asyncio
    import threading
    from app.replay.errors import ReplayDomainError

    archive = FakeRawAggTradeArchive([make_trade_row(i) for i in range(6)])
    reader = PagedReplayTradeReader(archive, make_trade_dataset(6), page_rows=3, validate_generation=False)
    source = TradeReplaySource(reader, blind_mode=True)
    await source.prepare_page()
    cursor = source.cursor()
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = reader.read_page

    def gated(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(reader, "read_page", gated)
    task = asyncio.create_task(source.prepare_page(count=3))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    archive.inject_overlap = True
    with pytest.raises(ReplayDomainError) as failure:
        await source.prepare_page(count=3)
    assert failure.value.details["blind_redacted"]
    assert source.cursor() == cursor and source._prefetched is None
    archive.inject_overlap = False
    await source.prepare_page(count=3)
    assert source.cursor() == cursor


@pytest.mark.parametrize("quantity", ["0.07", "0.000000000000000000000000000001"])
def test_fixed_mark_interval_matches_all_prints_with_ties_and_staggered_tracks(quantity):
    from app.replay.training.tape_interval import prepare_intervals

    prices = {"a": Decimal("100.000"), "b": Decimal("110.50")}
    tracks = {"a": (1, 2, 2, 5), "b": (2, 3, 4, 5)}
    args = dict(cash=Decimal("12000.50"), initial_prices=prices,
                legs=(leg("a", quantity=quantity), leg("b", "SHORT", quantity="2.0")))
    context = dict(**args, valuation="PINNED_HEDGE_MARK", input_cursors=({"a": 1, "b": 1}, 0))
    snapshots = [
        (dict(track_id=tid, adapter_session_id=tid), dict(cursor={"source_sequence": 12}))
        for tid in tracks
    ]
    intervals, endpoints = prepare_intervals(
        context, snapshots, tracks, {}, [1, 2, 3, 4, 5], current=0,
        binding={"adapter_session_id": "unselected"},
    )
    assert endpoints == [2, 5]
    assert [len(item["basis"]["events"]) for item in intervals] == [4, 4]
    for interval in intervals:
        rows = interval["basis"]["events"]
        assert rows == sorted(rows)
        events = [(t, phase, tid, seq, Decimal(p)) for t, phase, tid, seq, p in rows]
        assert interval["summary"] == ordered_equity_summary(**args, events=events)


def test_one_node_fixed_mark_interval_keeps_every_print_in_one_range():
    from app.replay.training.tape_interval import prepare_intervals

    prices = {"a": Decimal("100.000"), "b": Decimal("110.50")}
    tracks = {"a": (1, 2, 2, 5), "b": (2, 3, 4, 5)}
    args = dict(cash=Decimal("12000.50"), initial_prices=prices,
                legs=(leg("a", quantity="0.07"), leg("b", "SHORT", quantity="2.0")))
    context = dict(**args, valuation="PINNED_HEDGE_MARK", input_cursors=({"a": 1, "b": 1}, 0))
    snapshots = [
        (dict(track_id=tid, adapter_session_id=tid), dict(cursor={"source_sequence": 12}))
        for tid in tracks
    ]

    def prepare(nodes):
        return prepare_intervals(
            context, snapshots, tracks, {}, [1, 2, 3, 4, 5], current=0,
            binding={"adapter_session_id": "unselected"}, nodes=nodes,
        )

    split, split_ends = prepare(2)
    (whole,), ends = prepare(1)
    # Runs created before training schema v33 still split at the median.
    assert split_ends == [2, 5] and ends == [5]
    assert whole["basis"]["events"] == split[0]["basis"]["events"] + split[1]["basis"]["events"]
    assert len(whole["basis"]["events"]) == 8
    assert (whole["basis"]["start_time_ms"], whole["basis"]["end_time_ms"]) == (0, 5)
    # The account is level at the pinned marks, so the summary only counts
    # the prints of the longer range.
    assert whole["summary"] == dict(split[0]["summary"], events=8)
    assert {k: v for k, v in whole["basis"].items() if k not in ("events", "start_time_ms")} == {
        k: v for k, v in split[1]["basis"].items() if k not in ("events", "start_time_ms")}


def test_one_way_intervals_ignore_the_hedge_review_rule():
    from app.replay.training.tape_interval import prepare_intervals

    context, snapshots, plans, prices, times = _one_way_inputs(
        random.Random(934), ("99.5", "100", "100.0", "100.25", "101.125", "98.75", "100.50"))
    prepared = [
        _interval_bytes(*prepare_intervals(
            context, snapshots, plans, prices, times, current=0, nodes=nodes,
            binding={"adapter_session_id": "adapter-1", "time_disclosure_policy": "NONE"},
        ))
        for nodes in (1, 2)
    ]
    assert prepared[0] == prepared[1] and len(prepared[0][0]) == 2


def test_mark_prefix_stops_before_funding_and_rejects_unsafe_or_mixed_inputs():
    from dataclasses import replace
    from app.replay.training.hedge_inputs import HedgeInputEvent
    from app.replay.training.hedge_tape_interval import plan_mark_prefix
    from app.replay.training.hedge_timeline import IndexedHedgeSnapshot

    context = dict(target=99, input_cursors=({"a": 1}, 0), prices={"a": Decimal("100")},
                   archives={"a": {"bound_range_end_ms": 1500}}, cash=Decimal("50"),
                   legs=(leg("a"),), margin_mode="CROSS", reserved=Decimal("0"))
    binding = dict(synthetic_origin_ms=0, actual_replay_start_ms=1000)
    mark = HedgeInputEvent("PUBLIC", "source", 2, 1100, 30, "MARK_INDEX", 1, "", "",
                           {"mark_price": "102", "index_price": "101"}, "a")
    funding = replace(mark, event_sequence=3, event_time_ms=1300, event_phase=40, event_kind="FUNDING")

    def plan(*events):
        return plan_mark_prefix(context, IndexedHedgeSnapshot(events, ()), binding, 1000)

    planned = plan(mark, funding)
    assert (planned.virtual_time_ms, planned.target) == (100, 299)
    assert planned.cursors == ({"a": 2}, 0) and context["input_cursors"] == ({"a": 1}, 0)
    assert planned.prices == {"a": Decimal("102")} and context["prices"] == {"a": Decimal("100")}
    assert plan(mark).target == 500
    assert plan(mark, replace(funding, event_time_ms=1100)) is None
    assert plan(replace(mark, payload={"mark_price": "1", "index_price": "1"})) is None

    from app.replay.training.hedge_tape_interval import following_mark_prefixes

    second = replace(mark, event_time_ms=1200, event_sequence=3)
    later = replace(funding, event_sequence=4)
    snapshot = IndexedHedgeSnapshot((mark, second, later), ())
    chain = following_mark_prefixes(plan(mark, second, later), context, snapshot, binding, 1000)
    assert [(p.virtual_time_ms, p.target) for p in chain] == [(100, 199), (200, 299)]
    assert chain[-1].cursors == ({"a": 3}, 0)
    unsafe = replace(second, payload={"mark_price": "1", "index_price": "1"})
    snapshot = IndexedHedgeSnapshot((mark, unsafe), ())
    assert following_mark_prefixes(chain[0], context, snapshot, binding, 1000) == chain[:1]


@pytest.mark.parametrize("second_lane,cap,expected", [
    ([12, 22, 32], 39, 3),
    ([12, 20, 22, 32], 39, 1),  # trade coincides with the second mark
    ([12, 32], 39, 1),           # one market skips a window
    ([12, 22, 32], 21, 1),       # insufficient lookahead in the second window
    ([12, 22, 32], 22, 2),
    ([10, 12, 22, 32], 39, 0),
])
def test_complete_mark_windows_stop_at_first_unproven_gap(second_lane, cap, expected):
    from app.replay.training.hedge_tape_interval import complete_mark_windows

    markers = [SimpleNamespace(virtual_time_ms=t, target=t + 9) for t in (10, 20, 30)]
    lanes = {"a": [11, 21, 31], "b": second_lane}
    times = sorted(set(lanes["a"] + second_lane))
    windows = complete_mark_windows(markers, lanes, times, cap)
    assert [marker for marker, _ in windows] == markers[:expected]
    assert all(marker.virtual_time_ms < stamp <= min(marker.target, cap)
               for marker, selected in windows for stamp in selected)


@pytest.mark.parametrize("packed", [True, False])
@pytest.mark.parametrize("blind", [False, True])
@pytest.mark.parametrize("prefix", [0, 1, 4])
def test_prepared_positions_share_pages_without_consuming_again(blind, prefix, monkeypatch, packed):
    from app.replay.sources import trade_source

    if packed:
        monkeypatch.setattr(trade_source, "_PACK_PAGE_ROWS", 1)
    rows = [make_trade_row(i) for i in range(20)]
    source = TradeReplaySource(PagedReplayTradeReader(
        FakeRawAggTradeArchive(rows), make_trade_dataset(20),
        page_rows=3, validate_generation=False,
    ), blind_mode=blind, time_offset_ms=1000)
    for _ in range(prefix):
        source.next()
    actor = SimpleNamespace(_source=source, _revision=7, _cursor_dict=lambda: {})
    prepared = plan(actor, START_MS + 1000000, 15)["prepared_tape"]
    monkeypatch.setattr(trade_source, "_PACK_PAGE_ROWS", 2048)
    reference = TradeReplaySource(source._reader, blind_mode=blind, time_offset_ms=1000)
    for _ in range(prefix):
        reference.next()
    assert len(prepared.sources) <= 6
    for i in range(16):
        actual = prepared.position(i)
        assert actual.cursor() == reference.cursor()
        assert actual.actual_cursor == reference.actual_cursor
        assert actual.peek() == reference.peek()
        if i < 15:
            assert reference.next() == prepared.trades[i]
    target = prepared.trades[6].trade_time_ms
    selected = prepared.slice(0, 7, 7, target)
    selected.validate(actor, target)
    with pytest.raises(ValueError, match="basis changed"):
        selected.validate(actor, target + 1)
    actor._revision += 1
    with pytest.raises(ValueError, match="basis changed"):
        selected.validate(actor, target)
    actor._revision -= 1
    actor._source = source.fork()
    actor._source.next()
    with pytest.raises(ValueError, match="basis changed"):
        selected.validate(actor, target)
    def forbidden(*args):
        raise AssertionError("prepared positioning rescanned the source")
    monkeypatch.setattr(TradeReplaySource, "next", forbidden)
    for i in range(16):
        prepared.position(i)


@pytest.mark.parametrize("fault", ["time", "duplicate", "gap"])
def test_prepared_page_detects_same_invalid_successor_as_single_step(fault):
    from dataclasses import replace
    from app.replay.errors import ReplayDomainError

    source = TradeReplaySource(PagedReplayTradeReader(
        FakeRawAggTradeArchive([make_trade_row(i) for i in range(4)]),
        make_trade_dataset(4), page_rows=4, validate_generation=False,
    ))
    source.peek()
    first, second, third, last = source._page
    bad = {
        "time": replace(third, trade_time_ms=second.trade_time_ms - 1),
        "duplicate": second,
        "gap": replace(third, agg_trade_id=third.agg_trade_id + 1),
    }[fault]
    source._page = (first, second, bad, last)
    actor = SimpleNamespace(_source=source, _revision=0, _cursor_dict=lambda: {})
    reference = source.fork()
    reference.next()
    reference.next()
    with pytest.raises(ReplayDomainError) as scalar:
        reference.next()
    with pytest.raises(ReplayDomainError) as batch:
        plan(actor, START_MS + 100000, 4)
    assert batch.value.code == scalar.value.code
    assert source.cursor().source_sequence == 0


def test_prepared_slice_rejects_split_cohort_and_terminal():
    rows = [make_trade_row(i, trade_time_ms=START_MS + i // 2) for i in range(6)]
    source = TradeReplaySource(PagedReplayTradeReader(
        FakeRawAggTradeArchive(rows), make_trade_dataset(6),
        page_rows=3, validate_generation=False,
    ))
    actor = SimpleNamespace(_source=source, _revision=0, _cursor_dict=lambda: {})
    block = plan(actor, START_MS + 100000, 6)["prepared_tape"]
    with pytest.raises(ValueError, match="complete nonterminal cohort"):
        block.slice(0, 1, 0, START_MS)
    block.slice(0, 2, 0, START_MS)
    with pytest.raises(ValueError, match="complete nonterminal cohort"):
        block.slice(0, 6, 0, START_MS + 2)


@pytest.mark.parametrize("precision", ["0.01", "0.000000000000000000000000000001"])
def test_partitioned_summary_matches_independent_phase_valuation(precision):
    rng = random.Random(149)
    positions = [leg("a", quantity=precision), leg("b", "SHORT", quantity="0.7")]
    initial = {"a": Decimal("100"), "b": Decimal("100")}
    events = [(i // 3 + 1, 20, "ab"[i % 2], i + 1,
               Decimal(rng.randrange(50, 150)) + Decimal(precision)) for i in range(120)]
    args = dict(cash=Decimal("10000"), legs=positions, initial_prices=initial)
    full = ordered_equity_summary(**args, events=events, _partition_after=(0, 20))
    pivot = full["partition_time_ms"]
    for ordinal, subset in enumerate((
        [e for e in events if e[0] <= pivot], [e for e in events if e[0] > pivot],
    )):
        expected = ordered_equity_summary(**args, events=subset)
        actual = full["partitions"][ordinal]
        for key in ("first", "last", "peak", "trough", "max_drawdown"):
            assert Decimal(actual[key]) == Decimal(expected[key])
        assert actual["events"] == expected["events"]
        assert actual["trough_time_ms"] == expected["trough_time_ms"]
        for e in sorted(subset, key=lambda e: e[:4]):
            initial[e[2]] = e[4]


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [779, 780, 781, 2048])
async def test_packed_plan_materializes_only_requested_rows_without_splitting_a_cohort(monkeypatch, limit):
    from app.replay.sources.trade_reader import _ResidentTrades
    rows = [make_trade_row(i, trade_time_ms=START_MS + i // 3) for i in range(3000)]
    source = TradeReplaySource(PagedReplayTradeReader(
        FakeRawAggTradeArchive(rows), make_trade_dataset(len(rows)), page_rows=3000,
    ))
    await source.prepare_page()
    actor = SimpleNamespace(_source=source, _revision=2, _cursor_dict=lambda: {})
    calls = []
    read = _ResidentTrades.__getitem__

    def observed(self, key):
        if not isinstance(key, slice):
            calls.append(key)
        return read(self, key)

    monkeypatch.setattr(_ResidentTrades, "__getitem__", observed)
    target = START_MS + 259
    initial = source.cursor()
    result = plan(actor, target, limit)
    block = result["prepared_tape"]
    assert result["event_count"] == min(780, limit)
    assert result["has_more_before_target"] == (limit < 780)
    assert isinstance(block.trades, _ResidentTrades)
    if limit < 780:
        with pytest.raises(ValueError, match="complete nonterminal cohort"):
            block.slice(0, limit, 2, target)
    else:
        part = block.slice(0, 780, 2, target)
        assert part.end.cursor().source_sequence == 780
        assert part.end.peek().trade_time_ms == target + 1
    assert source.cursor() == initial and len(calls) < 10
    scalar = source.fork()
    expected = tuple(scalar.next() for _ in range(result["event_count"]))
    assert tuple(block.trades) == expected
    assert result["event_times_ms"] == tuple(t.trade_time_ms for t in expected)
    assert result["event_prices"] == tuple(t.price for t in expected)
    assert block.position(len(expected)).actual_cursor == scalar.actual_cursor


@pytest.mark.anyio
async def test_packed_plan_checks_page_junction_and_keeps_terminal_lookahead():
    from app.data_engine.storage.raw_trade_archive import RawAggTradeCursor
    from app.replay.errors import ReplayDomainError, ReplayErrorCode
    rows = [make_trade_row(i) for i in range(2050)]
    source = TradeReplaySource(PagedReplayTradeReader(
        FakeRawAggTradeArchive(rows), make_trade_dataset(len(rows)), page_rows=2048,
    ))
    await source.prepare_page()
    actor = SimpleNamespace(_source=source, _revision=2, _cursor_dict=lambda: {})
    boundary = plan(actor, START_MS + 2047, 2048)["prepared_tape"]
    assert boundary.next_time == START_MS + 2048
    assert boundary.position(2048).peek().trade_time_ms == boundary.next_time
    assert plan(actor, START_MS + 2049, 3000)["prepared_tape"].next_time is None
    source._last_actual = RawAggTradeCursor(START_MS, rows[0]["agg_trade_id"])
    with pytest.raises(ReplayDomainError) as error:
        plan(actor, START_MS + 1023, 1024)
    assert error.value.code == ReplayErrorCode.DATASET_MISMATCH


def _without_points(summary):
    return {key: value for key, value in summary.items() if key != "points"}


@pytest.mark.parametrize("legs", [
    pytest.param(lambda: [leg("b", quantity="0.3"), leg("c", "SHORT", quantity="2")], id="flat-track"),
    pytest.param(lambda: [], id="flat-account"),
    # 0.001 scales to an integer weight of zero against four-place prices,
    # so the reference walk already ignores track a. Skipping it must agree.
    pytest.param(lambda: [leg("a", quantity="0.001", entry="100000.5"), leg("b", quantity="10")],
                 id="weight-below-scale"),
])
def test_zero_weight_tracks_skip_the_walk_without_changing_summaries(legs):
    rng = random.Random(917)
    events = []
    for at in range(1, 400):
        # Cohorts made only of track-a prints, including the first, the
        # last and the ones around the midpoint, observe an unchanged value.
        tracks = "a" if at % 7 in (0, 1) or at in (1, 399) else rng.choice(["ab", "bc", "abc", "c"])
        for track in tracks:
            events.append((at, 20, track, len(events) + 1,
                           Decimal(rng.randrange(900000, 1100000)) / 10000))
    args = dict(cash=Decimal("10000"), legs=legs(),
                initial_prices={"a": Decimal("100"), "b": Decimal("100"), "c": Decimal("100")})
    rng.shuffle(events)
    for after, fallback in ((0, 200), (0, 7), (0, 399), (210, 350)):
        actual = ordered_equity_summary(**args, events=events, _partition_after=(after, fallback))
        # A sampled walk visits every cohort, as the walk did before.
        reference = ordered_equity_summary(
            **args, events=events, sample_times=set(), _partition_after=(after, fallback),
        )
        assert actual == _without_points(reference)
    assert ordered_equity_summary(**args, events=events) == _without_points(
        ordered_equity_summary(**args, events=events, sample_times=set())
    )


def _one_way_inputs(rng, literals):
    """Three ONE_WAY lanes with shared and staggered times and tied prices."""
    plans, prices, snapshots = {}, {}, []
    for index, (tid, step) in enumerate((("track-2", 3), ("track-1", 2), ("track-3", 5))):
        sid = f"adapter-{index}"
        times = tuple(sorted(rng.randrange(1, 900) * step for _ in range(300)))
        plans[sid] = times
        prices[sid] = tuple(rng.choice(literals) for _ in times)
        position = dict(quantity="1", entry_price="100", mark_price="100")
        snapshots.append((
            dict(track_id=tid, adapter_session_id=sid),
            dict(cursor={"source_sequence": 40 * index}, revision=index, revealed=False,
                 components=dict(position=position, account=dict(cash_balance="5000"),
                                 ledger=dict(tail_hash="h"))),
        ))
    times = sorted({t for values in plans.values() for t in values})
    context = dict(
        cash=Decimal("9000.12345678"),
        legs=[leg("track-1", quantity="0.25", entry="100.5"),
              leg("track-2", "SHORT", quantity="3", entry="99.25")],
        initial_prices={"track-1": Decimal("100"), "track-2": Decimal("99.9"), "track-3": Decimal("101")},
    )
    return context, snapshots, plans, prices, times


def _interval_bytes(intervals, endpoints):
    from app.replay.canonical import canonical_json, canonical_json_bytes

    return endpoints, [
        (canonical_json(item["summary"]), canonical_json_bytes(item["basis"]),
         [canonical_json_bytes(curve["basis"]) for curve in item["curves"]],
         {sid: (str(low), str(high)) for sid, (low, high) in item["price_bounds"].items()})
        for item in intervals
    ]


@pytest.mark.parametrize("literals", [
    pytest.param(("99.5", "100", "100.0", "100.25", "101.125", "98.75", "100.50"), id="plain"),
    # Decimal spells this price "1.23E-8", so rows keep the reference path.
    pytest.param(("99.5", "100", "0.0000000123"), id="scientific"),
])
@pytest.mark.parametrize("module", ["installed", "missing", "older"])
def test_one_way_intervals_match_reference_with_or_without_native_walk(monkeypatch, literals, module):
    from app.replay import tape_acceleration
    from app.replay.training.tape_interval import prepare_intervals

    def prepare():
        context, snapshots, plans, prices, times = _one_way_inputs(random.Random(917), literals)
        intervals, endpoints = prepare_intervals(
            context, snapshots, plans, prices, times, current=0,
            binding={"adapter_session_id": "adapter-1", "time_disclosure_policy": "NONE"},
        )
        # Each phase's bounds are the first lowest and highest Decimal of
        # each track's prints, as the writer computed them before.
        previous = 0
        for interval, end in zip(intervals, endpoints, strict=True):
            expected = {}
            for sid, values in plans.items():
                selected = [Decimal(p) for t, p in zip(values, prices[sid]) if previous < t <= end]
                if selected:
                    expected[sid] = min(selected), max(selected)
            assert {k: (str(a), str(b)) for k, (a, b) in interval["price_bounds"].items()} == {
                k: (str(a), str(b)) for k, (a, b) in expected.items()}
            previous = end
        return _interval_bytes(intervals, endpoints)

    from app.replay.training import tape_interval

    monkeypatch.setattr(tape_acceleration, "_native_tape", None)
    reference = prepare()
    monkeypatch.undo()
    if module == "missing":
        monkeypatch.setattr(tape_acceleration, "_native_tape", None)
    elif module == "older":
        # A module built before the walk existed keeps the same ABI.
        monkeypatch.setattr(tape_acceleration, "_native_tape", SimpleNamespace(TAPE_ABI=1))
    walked = []
    summary = tape_interval.ordered_tape_summary
    monkeypatch.setattr(tape_interval, "ordered_tape_summary",
                        lambda **kwargs: walked.append(summary(**kwargs)) or walked[-1])
    assert prepare() == reference
    native = getattr(tape_acceleration._native_tape, "equity_walk_v2", None) is not None
    assert (walked[0] is not None) == (native and "0.0000000123" not in literals)
