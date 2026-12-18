from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from threading import Event
from time import perf_counter

import pytest
from app.replay.bars.builder import ReplayDisplayBar
from app.replay.errors import ReplayDomainError
from app.replay.training.indicator_history import IndicatorHistoryChunk
from app.replay.training.models import TimeDisclosurePolicy
from app.replay.training.tape_chart_builder import TapeChartBuilder
from app.replay.training.tape_projection import TapeDisplayProjection

from tests import test_replay_v2_training_phase5 as phase5
from tests.test_replay_tape_phases import setup_tape
from tests.test_replay_tape_projection import prepare, source

pytestmark = pytest.mark.anyio


async def dense_source(tmp_path, monkeypatch, *, blind=False):
    original = phase5._multi_trade_sources

    def dense(*args, **kwargs):
        return original(
            *args, **kwargs, trades_per_minute=256, coalesce_trade_timestamps=True
        )

    monkeypatch.setattr(phase5, "_multi_trade_sources", dense)
    service = await phase5._trade_service(
        tmp_path / "run.db", archive_root=tmp_path / "tape", symbols=("BTCUSDT",)
    )
    service.settings = replace(service.settings, controller_ttl_seconds=60)
    request = replace(
        await phase5._trade_request(service),
        time_disclosure_policy=TimeDisclosurePolicy.HIDE_ALL
        if blind
        else TimeDisclosurePolicy.NONE,
    )
    created = await service.training.create_run(request)
    run, session = created["run"]["run_id"], created["run"]["adapter_session_id"]
    await phase5._acquire(
        service, run_id=run, selected_session_id=session, command_id="acquire"
    )
    await prepare(service, run, session)
    snapshot, _, frozen, terminal, trades = await source(service, session)
    common = {
        "binding": await service.training.store.history_binding(
            session_id=session, track_id="track-1"
        ),
        "persisted": await service.store.load_dataset(session),
        "archive": service.raw_trade_archive,
        "data_epoch": snapshot["data_epoch"],
        "cancelled": Event(),
    }
    return service, session, snapshot, frozen, terminal, trades, common


def published_builder(frozen, terminal, trades, sequence, *, blind):
    """The bar builder an actor publishes after ``sequence`` trades.

    A blind session renumbers trades from one (TradeReplaySource._public_trade).
    """
    from app.replay.bars.trade_builder import TradeReplayBarBuilder

    execution = TradeReplayBarBuilder(
        base_interval="1m", display_interval="1m", replay_start_ms=frozen.replay_start_ms,
        replay_end_time_ms=terminal, warmup_bars=frozen.warmup_rows, max_closed_bars=500,
    )
    origin = trades[0].first_trade_id
    for index, trade in enumerate(trades[:sequence]):
        execution.apply_trade(trade.with_public_identity(
            agg_trade_id=index + 1, first_trade_id=trade.first_trade_id - origin + 1,
            last_trade_id=trade.last_trade_id - origin + 1,
        ) if blind else trade)
    return execution.snapshot()


def ready(projection, **request):
    for _ in range(200):
        result = projection.compute(**request)
        if result["status"] == "ready":
            return result
    pytest.fail("projection preparation did not converge")


@pytest.mark.parametrize("blind", [False, True])
async def test_forward_windows_reduce_only_new_trades_and_match_cold_reconstruction(
    tmp_path, monkeypatch, blind
):
    service, session, snapshot, _, _, trades, common = await dense_source(
        tmp_path, monkeypatch, blind=blind
    )
    original = TapeChartBuilder.apply_trades_final_state
    original_validation = service.raw_trade_archive.validate_dataset
    counts = {"warm": 0, "cold": 0, "warm_validations": 0, "cold_validations": 0}
    mode = "warm"

    def counted(builder, rows):
        counts[mode] += len(rows)
        return original(builder, rows)

    monkeypatch.setattr(TapeChartBuilder, "apply_trades_final_state", counted)

    def validated(reference):
        counts[mode + "_validations"] += 1
        return original_validation(reference)

    monkeypatch.setattr(service.raw_trade_archive, "validate_dataset", validated)
    measurements = []
    try:
        for interval in ("1m", "90m", "1M"):
            counts.update(warm=0, cold=0, warm_validations=0, cold_validations=0)
            projection = TapeDisplayProjection(page_rows=64, pages_per_call=2)
            elapsed = {"warm": 0.0, "cold": 0.0}
            saved = {}
            for sequence in range(64, 513, 32):
                request = dict(
                    **common,
                    display_interval=interval,
                    source_sequence=sequence,
                    revealed_boundary_ms=trades[sequence - 1].trade_time_ms,
                    limit=3,
                )
                mode = "warm"
                started = perf_counter()
                actual = ready(projection, **request)
                elapsed[mode] += perf_counter() - started
                mode = "cold"
                started = perf_counter()
                expected = ready(TapeDisplayProjection(), **request)
                elapsed[mode] += perf_counter() - started
                assert actual == expected
                saved[sequence] = (request, expected)
            measurements.append(
                dict(interval=interval, blind=blind, **counts, seconds=elapsed)
            )
            # A newer cached builder cannot mutate an earlier prefix, including
            # a same-millisecond cursor, after it has been evicted/reconstructed.
            for sequence in (64, 256, 512, 128):
                request, expected = saved[sequence]
                assert ready(projection, **request) == expected
            assert len(projection._cache) <= projection.capacity
            assert len(projection._selections) <= projection.capacity * 4
        assert (await service.get_session(session))["snapshot"] == snapshot
        print("FORWARD_WINDOW_WORK=" + json.dumps(measurements))
        assert all(row["warm"] <= 512 for row in measurements), measurements
        assert all(row["cold"] > 4000 for row in measurements), measurements
        assert all(row["warm_validations"] == 1 for row in measurements), measurements
        assert all(row["cold_validations"] == 15 for row in measurements), measurements
    finally:
        await service.shutdown(step_timeout=3)


@pytest.mark.parametrize("completed_window_churn", [False, True])
async def test_changed_forming_targets_continue_partial_context_without_restarting(
    tmp_path,
    completed_window_churn,
):
    service, run, session = await setup_tape(tmp_path)
    try:
        await prepare(service, run, session)
        snapshot, _, frozen, _, trades = await source(service, session)
        stop = frozen.warmup_rows[0].open_time_ms
        reads = []

        class Context:
            origin_ms = stop - 40 * 60000
            history_epoch = "sha256:" + "d" * 64

            def read(self, start, end):
                reads.append((start, end))
                end = min(end, start + 10 * 60000)
                rows = tuple(
                    ReplayDisplayBar(
                        open_time_ms=at,
                        close_time_ms=at + 59999,
                        open="100",
                        high="102",
                        low="99",
                        close="101",
                        volume="2",
                        quote_volume=None,
                        trades=None,
                        taker_buy_base=None,
                        taker_buy_quote=None,
                        first_base_open_ms=at,
                        last_base_open_ms=at,
                        component_count=1,
                        expected_components=1,
                        is_closed=True,
                        synthetic=False,
                    )
                    for at in range(start, end, 60000)
                )
                return IndicatorHistoryChunk(start, end, rows, ())

        common = {
            "binding": await service.training.store.history_binding(
                session_id=session, track_id="track-1"
            ),
            "persisted": await service.store.load_dataset(session),
            "archive": service.raw_trade_archive,
            "data_epoch": snapshot["data_epoch"],
            "cancelled": Event(),
            "context_history": Context(),
            "display_interval": "90m",
            "limit": 500,
        }
        clock = [0.0]
        projection = TapeDisplayProjection(
            pages_per_call=1, capacity=3, clock=lambda: clock[0]
        )
        for sequence in range(1, 5):
            result = projection.compute(
                **common,
                source_sequence=sequence,
                revealed_boundary_ms=trades[sequence - 1].trade_time_ms,
            )
            assert (
                result["context_prepared_before_ms"] == stop - (4 - sequence) * 600000
            )
            if completed_window_churn:
                # Other chart/indicator origin probes are cheap completed
                # windows. They must not discard an in-progress cold chart.
                for limit in (1, 2, 3):
                    empty = projection.compute(
                        **{**common, "limit": limit},
                        source_sequence=sequence,
                        revealed_boundary_ms=trades[sequence - 1].trade_time_ms,
                        before_ms=result["history_boundary_ms"],
                    )
                    assert empty["status"] == "ready" and empty["bars"] == []
                    assert len(projection._cache) <= projection.capacity
        final_request = dict(
            **common, source_sequence=4, revealed_boundary_ms=trades[3].trade_time_ms
        )
        final = ready(projection, **final_request)
        assert len(reads) == 4
        assert final == ready(TapeDisplayProjection(), **final_request)
        # A different history identity must reconstruct rather than borrowing
        # an old generation's prepared values.
        common["context_history"].history_epoch = "sha256:" + "e" * 64
        changed = projection.compute(
            **common, source_sequence=4, revealed_boundary_ms=trades[3].trade_time_ms
        )
        assert changed["context_prepared_before_ms"] == stop - 30 * 60000
        assert changed["history_epoch"] != final["history_epoch"]
        if completed_window_churn:
            # An abandoned observer eventually loses its grace period, so a
            # cache full of cancelled charts cannot disable ready-window reuse.
            clock[0] += 121
            for limit in (1, 2, 3):
                ready(
                    projection,
                    **{
                        **final_request,
                        "limit": limit,
                        "before_ms": changed["history_boundary_ms"],
                    },
                )
            restarted = projection.compute(**final_request)
            assert (
                restarted["context_prepared_before_ms"]
                == changed["context_prepared_before_ms"]
            )
            assert len(projection._cache) <= projection.capacity
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=3)


async def test_waiting_for_a_mutating_predecessor_is_cancellable(tmp_path, monkeypatch):
    service, session, snapshot, _, _, trades, common = await dense_source(
        tmp_path, monkeypatch
    )
    projection = TapeDisplayProjection(page_rows=32, pages_per_call=1)
    request = dict(
        **common,
        display_interval="90m",
        limit=3,
        source_sequence=64,
        revealed_boundary_ms=trades[63].trade_time_ms,
    )
    entered, release, waiting, cancel = Event(), Event(), Event(), Event()
    original = TapeChartBuilder.apply_trades_final_state
    extend = projection._extend_prefix

    def held(builder, rows):
        entered.set()
        assert release.wait(5)
        return original(builder, rows)

    def watched(key, target, cancelled):
        if target.target_sequence == 128:
            waiting.set()
        return extend(key, target, cancelled)

    old = later = None
    try:
        initial = projection.compute(**request)
        assert initial["status"] == "preparing" and initial["prepared_sequence"] == 32
        monkeypatch.setattr(TapeChartBuilder, "apply_trades_final_state", held)
        monkeypatch.setattr(projection, "_extend_prefix", watched)
        old = asyncio.create_task(asyncio.to_thread(projection.compute, **request))
        assert await asyncio.to_thread(entered.wait, 3)
        later = asyncio.create_task(
            asyncio.to_thread(
                projection.compute,
                **{
                    **request,
                    "source_sequence": 128,
                    "revealed_boundary_ms": trades[127].trade_time_ms,
                    "cancelled": cancel,
                },
            )
        )
        assert await asyncio.to_thread(waiting.wait, 3)
        cancel.set()
        with pytest.raises(InterruptedError):
            await asyncio.wait_for(later, 1)
        release.set()
        final = await asyncio.wait_for(old, 2)
        assert final["status"] == "ready"
        assert final == ready(TapeDisplayProjection(), **request)
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (old, later) if task), return_exceptions=True
        )
        await service.shutdown(step_timeout=3)


async def test_reader_reuse_requires_the_whole_manifest_and_ends_with_cache_lifetime(
    tmp_path, monkeypatch
):
    service, session, snapshot, _, _, trades, common = await dense_source(
        tmp_path, monkeypatch
    )
    projection = TapeDisplayProjection()
    original = service.raw_trade_archive.validate_dataset
    validations = 0

    def counted(reference):
        nonlocal validations
        validations += 1
        return original(reference)

    monkeypatch.setattr(service.raw_trade_archive, "validate_dataset", counted)
    request = dict(
        **common,
        display_interval="90m",
        limit=3,
        source_sequence=64,
        revealed_boundary_ms=trades[63].trade_time_ms,
    )
    try:
        ready(projection, **request)
        request.update(
            source_sequence=128, revealed_boundary_ms=trades[127].trade_time_ms
        )
        ready(projection, **request)
        assert validations == 1
        corrupt = dict(common["persisted"])
        payload = json.loads(corrupt["snapshot_blob"])
        payload["trade_dataset_ref"]["objects"][0]["parquet_sha256"] = "f" * 64
        corrupt["snapshot_blob"] = json.dumps(payload).encode()
        request.update(
            source_sequence=192, revealed_boundary_ms=trades[191].trade_time_ms
        )
        with pytest.raises(ReplayDomainError, match="checksum validation"):
            ready(projection, **{**request, "persisted": corrupt})
        assert validations == 2
        projection._cache.clear()
        ready(projection, **request)
        assert validations == 3
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=3)


@pytest.mark.parametrize("blind", [False, True])
async def test_larger_tape_viewport_reuses_only_the_complete_retained_prefix(tmp_path, monkeypatch, blind):
    service, session, snapshot, _, _, trades, common = await dense_source(
        tmp_path, monkeypatch, blind=blind
    )
    try:
        projection = TapeDisplayProjection()
        first = dict(**common, display_interval="4h", limit=128,
                     source_sequence=257, revealed_boundary_ms=trades[256].trade_time_ms)
        next_view = dict(first, limit=500, source_sequence=512,
                         revealed_boundary_ms=trades[511].trade_time_ms)
        original = ready(projection, **first)
        expected = ready(TapeDisplayProjection(), **next_view)
        batches = []
        apply = TapeChartBuilder.apply_trades_final_state

        def observe(builder, trades):
            batches.append(len(trades))
            return apply(builder, trades)

        monkeypatch.setattr(TapeChartBuilder, "apply_trades_final_state", observe)
        assert ready(projection, **next_view) == expected
        assert sum(batches) == 512 - 257
        assert ready(projection, **first) == original
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=3)


@pytest.mark.parametrize("blind", [False, True])
async def test_published_tape_seed_matches_cold_queries_and_same_time_extension(tmp_path, monkeypatch, blind):
    from app.replay.training.errors import TrainingRunError

    service, session, snapshot, frozen, terminal, trades, common = await dense_source(
        tmp_path, monkeypatch, blind=blind
    )
    try:
        original = TapeChartBuilder.apply_trades_final_state
        seen = []

        def observe(builder, selected):
            seen.append(len(selected))
            return original(builder, selected)

        monkeypatch.setattr(TapeChartBuilder, "apply_trades_final_state", observe)
        # Split an equal-ms group inside a partly formed minute.
        sequence = next(index for index in range(300, 510)
                        if trades[index - 1].trade_time_ms == trades[index].trade_time_ms)
        published = published_builder(frozen, terminal, trades, sequence, blind=blind)
        for interval, limit in (("1m", 1), ("1m", 500), ("4h", 128), ("1M", 500)):
            initial = dict(**common, display_interval=interval, limit=limit, source_sequence=sequence,
                           revealed_boundary_ms=trades[sequence - 1].trade_time_ms)
            later = dict(initial, source_sequence=sequence + 1)
            expected = ready(TapeDisplayProjection(), **initial)
            after = ready(TapeDisplayProjection(), **later)
            seeded = TapeDisplayProjection(page_rows=16, pages_per_call=2)
            seen.clear()
            assert ready(seeded, published=published, **initial) == expected
            assert not seen
            assert ready(seeded, published=published, **later) == after
            assert sum(seen) == 1
            assert ready(seeded, **initial) == expected
        # Two base minutes cannot fit a single-row work budget.
        bounded = TapeDisplayProjection(page_rows=1, pages_per_call=1)
        partial = bounded.compute(published=published, **initial)
        assert partial["status"] == "preparing" and partial["prepared_sequence"] == 1
        assert partial["bars"] == []
        for rejected in (
            dict(published, last_agg_trade_id=published["last_agg_trade_id"] + 1),
            dict(published, display_interval="5m"),
            dict(published, replay_events_applied=sequence + 1),
        ):
            seen.clear()
            assert ready(TapeDisplayProjection(page_rows=32), published=rejected, **initial) == expected
            assert sum(seen) == sequence
        # Without closed minutes the trades are folded until they reach the
        # published forming minute, which then needs no closed row.
        seen.clear()
        without_closed = dict(published, bar_builder=dict(published["bar_builder"], closed_bars=[]))
        assert ready(TapeDisplayProjection(page_rows=32), published=without_closed, **initial) == expected
        forming_start = next(index for index, trade in enumerate(trades)
                             if trade.trade_time_ms >= published["next_base_open_ms"])
        assert forming_start <= sum(seen) < sequence
        with pytest.raises(TrainingRunError, match="ahead"):
            ready(TapeDisplayProjection(), published=published,
                  **dict(initial, revealed_boundary_ms=trades[sequence - 1].trade_time_ms - 1))
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=3)


async def test_published_tail_seeds_windows_with_live_rows_before_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.replay.bars import builder as builder_module
    from app.replay.bars.trade_builder import TradeReplayBarBuilder
    from app.replay.service import ReplayService

    service, session, snapshot, frozen, terminal, trades, common = await dense_source(tmp_path, monkeypatch)
    try:
        original = TapeChartBuilder.apply_trades_final_state
        seen = []

        def observe(builder, selected):
            seen.append(len(selected))
            return original(builder, selected)

        monkeypatch.setattr(TapeChartBuilder, "apply_trades_final_state", observe)
        # A one-bar serialized tail stands for 64 bars: the windows below need
        # more closed minutes than the published state carries.
        monkeypatch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 1)

        def execution_builder(prices=False):
            built = TradeReplayBarBuilder(
                base_interval="1m", display_interval="1m", replay_start_ms=frozen.replay_start_ms,
                replay_end_time_ms=terminal, warmup_bars=frozen.warmup_rows, max_closed_bars=500,
            )
            for trade in trades[:sequence]:
                built.apply_trade(replace(trade, price=str(int(float(trade.price)) + 1)) if prices else trade)
            return built

        sequence = next(index for index in range(700, len(trades))
                        if trades[index - 1].trade_time_ms == trades[index].trade_time_ms)
        execution = execution_builder()
        published = execution.snapshot()
        nested = published["bar_builder"]
        assert nested["schema_version"] == "replay-bar-builder-state.v2"
        assert len(nested["closed_bars"]) == 1 < nested["closed_prefix_count"]
        tail_open = nested["closed_bars"][0]["open_time_ms"]
        before_tail = sum(trade.trade_time_ms < tail_open for trade in trades[:sequence])
        assert before_tail
        epoch = common["data_epoch"]

        def handle(live, data_epoch=epoch):
            return SimpleNamespace(actor=SimpleNamespace(
                _data_epoch=data_epoch, _reducer=SimpleNamespace(_bar_builder=live)))

        seeded_state = ReplayService._with_published_head(handle(execution), epoch, published)
        rows = seeded_state["bar_builder"]["closed_bars"]
        assert len(rows) == len(execution.closed_bars)
        assert rows[:] == [bar.to_dict() for bar in execution.closed_bars]
        for limit in (128, 500):
            initial = dict(**common, display_interval="1m", limit=limit, source_sequence=sequence,
                           revealed_boundary_ms=trades[sequence - 1].trade_time_ms)
            expected = ready(TapeDisplayProjection(), **initial)
            seen.clear()
            assert ready(TapeDisplayProjection(page_rows=16, pages_per_call=2),
                         published=seeded_state, **initial) == expected
            assert not seen
            # The tail alone cannot seed the window from its start, so every
            # trade before the tail is folded. Once the fold reaches the tail,
            # its published minutes can replace the rest.
            seen.clear()
            assert ready(TapeDisplayProjection(page_rows=16, pages_per_call=2),
                         published=published, **initial) == expected
            assert before_tail <= sum(seen) <= sequence
        # No head when the data epoch changed, when the live row after the
        # head differs, or when the window does not reach the tail (a fresh
        # restore).
        fresh = TradeReplayBarBuilder(
            base_interval="1m", display_interval="1m", replay_start_ms=frozen.replay_start_ms,
            replay_end_time_ms=terminal, warmup_bars=frozen.warmup_rows, max_closed_bars=500,
        )
        fresh.restore(published)
        for rejected in (
            handle(execution, "sha256:" + "0" * 64),
            handle(execution_builder(prices=True)),
            handle(fresh),
            SimpleNamespace(actor=SimpleNamespace(_data_epoch=epoch, _reducer=SimpleNamespace())),
        ):
            assert ReplayService._with_published_head(rejected, epoch, published) is published
    finally:
        await service.shutdown(step_timeout=3)


@pytest.mark.parametrize("blind", [False, True])
async def test_forked_tape_window_takes_published_minutes_instead_of_the_trades(tmp_path, monkeypatch, blind):
    """A fast-forward leaves an observer far behind: its next window forks the
    cached one and must not fold every skipped trade again."""
    service, session, snapshot, frozen, terminal, trades, common = await dense_source(
        tmp_path, monkeypatch, blind=blind
    )
    try:
        original = TapeChartBuilder.apply_trades_final_state
        seen = []

        def observe(builder, selected):
            seen.append(len(selected))
            return original(builder, selected)

        monkeypatch.setattr(TapeChartBuilder, "apply_trades_final_state", observe)
        start, sequence = 70, 470
        published = published_builder(frozen, terminal, trades, sequence, blind=blind)
        for interval, limit in (("1m", 500), ("1m", 3), ("5m", 128), ("4h", 500)):
            earlier = dict(**common, display_interval=interval, limit=limit, source_sequence=start,
                           revealed_boundary_ms=trades[start - 1].trade_time_ms)
            selected = dict(earlier, source_sequence=sequence,
                            revealed_boundary_ms=trades[sequence - 1].trade_time_ms)
            later = dict(selected, source_sequence=sequence + 1,
                         revealed_boundary_ms=trades[sequence].trade_time_ms)
            expected = ready(TapeDisplayProjection(), **selected)
            after = ready(TapeDisplayProjection(), **later)
            projection = TapeDisplayProjection(page_rows=64, pages_per_call=2)
            ready(projection, **earlier)
            seen.clear()
            assert ready(projection, published=published, **selected) == expected
            assert not seen
            assert ready(projection, published=published, **later) == after
            assert sum(seen[-1:]) == 1
            assert ready(projection, **selected) == expected

            # Any disagreement with the folded prefix keeps the trade fold.
            for rejected in (
                dict(published, last_agg_trade_id=published["last_agg_trade_id"] + 1),
                dict(published, replay_events_applied=sequence + 1),
                dict(published, forming=None),
            ):
                projection = TapeDisplayProjection(page_rows=64, pages_per_call=8)
                ready(projection, **earlier)
                seen.clear()
                assert ready(projection, published=rejected, **selected) == expected
                assert sum(seen) == sequence - start
            # Missing closed minutes are folded from trades until the window
            # reaches the published forming minute.
            projection = TapeDisplayProjection(page_rows=64, pages_per_call=8)
            ready(projection, **earlier)
            seen.clear()
            without_closed = dict(published, bar_builder=dict(published["bar_builder"], closed_bars=[]))
            assert ready(projection, published=without_closed, **selected) == expected
            forming_start = next(index for index, trade in enumerate(trades)
                                 if trade.trade_time_ms >= published["next_base_open_ms"])
            assert forming_start - start <= sum(seen) < sequence - start
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=3)


@pytest.mark.parametrize("blind", [False, True])
async def test_actor_published_minutes_seed_new_and_forked_tape_windows(tmp_path, monkeypatch, blind):
    """The state a real actor publishes, blind trade ids included, replaces the trade fold."""
    service, session, snapshot, _, _, trades, common = await dense_source(tmp_path, monkeypatch, blind=blind)
    try:
        original = TapeChartBuilder.apply_trades_final_state
        seen = []

        def observe(builder, selected):
            seen.append(len(selected))
            return original(builder, selected)

        monkeypatch.setattr(TapeChartBuilder, "apply_trades_final_state", observe)
        published = snapshot["components"]["bar_builder"]
        sequence = snapshot["cursor"]["source_sequence"]
        assert published["last_agg_trade_id"] == (sequence if blind else trades[sequence - 1].agg_trade_id)
        for interval, limit in (("1m", 500), ("5m", 128)):
            selected = dict(**common, display_interval=interval, limit=limit, source_sequence=sequence,
                            revealed_boundary_ms=snapshot["cursor"]["virtual_time_ms"])
            expected = ready(TapeDisplayProjection(), **selected)
            seen.clear()
            assert ready(TapeDisplayProjection(page_rows=64, pages_per_call=2), published=published,
                         **selected) == expected
            assert not seen
            projection = TapeDisplayProjection(page_rows=64, pages_per_call=2)
            ready(projection, **dict(selected, source_sequence=70, revealed_boundary_ms=trades[69].trade_time_ms))
            seen.clear()
            assert ready(projection, published=published, **selected) == expected
            assert not seen
    finally:
        await service.shutdown(step_timeout=3)


def _sparse_tape(seed, *, minutes=95, start_ms=1_700_000_100_000 - 1_700_000_100_000 % 60_000 + 120_000):
    import random

    from app.replay.sources.trade_reader import ReplayTrade

    rng = random.Random(seed)
    trades, price, ident = [], Decimal("30000.5"), 1_000
    for minute in range(minutes):
        if minute and rng.random() < 0.3:
            continue
        times = sorted(start_ms + minute * 60_000 + rng.randrange(60_000) for _ in range(rng.randint(1, 6)))
        if rng.random() < 0.3:
            times[-1] = times[0]
            times.sort()
        for at in times:
            price += Decimal(rng.randint(-40, 40)) / Decimal(10 ** rng.randint(1, 3))
            quantity = Decimal(rng.randint(1, 15000)) / Decimal(1000)
            first = ident * 3
            trades.append(ReplayTrade(
                exchange="binance", market_type="futures", symbol="BTCUSDT",
                agg_trade_id=ident, first_trade_id=first, last_trade_id=first + rng.randint(0, 2),
                price=str(price), quantity=str(quantity), quote_quantity=str(price * quantity),
                trade_time_ms=at, is_buyer_maker=rng.random() < 0.5,
            ))
            ident += 1
    return start_ms, start_ms + minutes * 60_000 - 1, trades


def _published_head(execution):
    """The published state as a tape viewer gets it: since the closed-bar
    tail (#942), older rows of the live window go before the published tail."""
    from types import SimpleNamespace

    from app.replay.service import ReplayService

    epoch = "sha256:" + "1" * 64
    handle = SimpleNamespace(actor=SimpleNamespace(
        _data_epoch=epoch, _reducer=SimpleNamespace(_bar_builder=execution)))
    return ReplayService._with_published_head(handle, epoch, execution.snapshot())


def _chart_state(builder):
    forming = None if builder.forming is None else builder.forming.to_replay_bar()
    return (list(builder.buckets.items()), forming, builder.previous_close,
            builder.next_base, builder.last_trade, builder.replace_projection())


@pytest.mark.parametrize("seed", [3, 11])
def test_published_minutes_continue_a_folded_chart_exactly_like_its_trades(seed):
    from app.replay.bars.trade_builder import TradeReplayBarBuilder
    from app.replay.dataset import ReplayBar

    start, terminal, trades = _sparse_tape(seed)
    warmup = ReplayBar(open_time_ms=start - 60_000, close_time_ms=start - 1, open="30000", high="30001",
                       low="29999", close="30000.5", volume="1", quote_volume="30000.5", trades=1,
                       taker_buy_base="0", taker_buy_quote="0", source="replay_context")

    def chart(interval, capacity):
        builder = TapeChartBuilder(base_interval="1m", display_interval=interval, replay_start_ms=start,
                                   replay_end_time_ms=terminal, max_closed_bars=capacity)
        builder.previous_close = warmup.close
        return builder

    count = len(trades)
    splits = [(0, count // 3), (1, 2), (count // 5, count // 5 + 1), (count // 4, count - 3), (count // 2, count)]
    for interval, capacity in (("1m", 501), ("5m", 501), ("15m", 4), ("1h", 501)):
        for folded, sequence in splits:
            execution = TradeReplayBarBuilder(
                base_interval="1m", display_interval="1m", replay_start_ms=start, replay_end_time_ms=terminal,
                warmup_bars=(warmup,), max_closed_bars=10_000,
            )
            for trade in trades[:sequence]:
                execution.apply_trade(trade)
            published = _published_head(execution)
            reference = chart(interval, capacity)
            reference.apply_trades_final_state(trades[:sequence])
            seeded = chart(interval, capacity)
            seeded.apply_trades_final_state(trades[:folded])
            candidate = seeded.fork()
            assert candidate.seed_published(published, trades[sequence - 1], max_rows=10_000)
            assert _chart_state(candidate) == _chart_state(reference)
            # The fork does not touch the cached builder it came from.
            assert seeded.last_trade is (trades[folded - 1] if folded else None)
            for builder in (candidate, reference):
                builder.apply_trades_final_state(trades[sequence:])
                builder.finalize_bars(virtual_time_ms=terminal)
            assert _chart_state(candidate) == _chart_state(reference)

    folded, sequence = count // 4, count - 3
    execution = TradeReplayBarBuilder(
        base_interval="1m", display_interval="1m", replay_start_ms=start, replay_end_time_ms=terminal,
        warmup_bars=(warmup,), max_closed_bars=10_000,
    )
    for trade in trades[:sequence]:
        execution.apply_trade(trade)
    published = _published_head(execution)
    base = chart("5m", 501)
    base.apply_trades_final_state(trades[:folded])
    minutes = (published["next_base_open_ms"] - base.forming.open_time_ms) // 60_000
    closed = published["bar_builder"]["closed_bars"]
    for state, last, max_rows in (
        (published, trades[sequence - 1], minutes),  # one row over the budget
        (published, trades[sequence - 2], 10_000),  # another selected trade
        (dict(published, bar_builder=dict(published["bar_builder"], closed_bars=closed[len(closed) - minutes + 1:])), trades[sequence - 1], 10_000),
        (dict(published, bar_builder=dict(published["bar_builder"], closed_bars=closed[:-2] + closed[-1:])), trades[sequence - 1], 10_000),
        (dict(published, finalized=True), trades[sequence - 1], 10_000),
        (dict(published, display_interval="5m"), trades[sequence - 1], 10_000),
    ):
        candidate = base.fork()
        assert not candidate.seed_published(state, last, max_rows=max_rows)
        assert _chart_state(candidate) == _chart_state(base)
    assert base.fork().seed_published(published, trades[sequence - 1], max_rows=minutes + 1)
    ahead = chart("5m", 501)
    ahead.apply_trades_final_state(trades[:sequence])
    assert not ahead.fork().seed_published(published, trades[sequence - 1], max_rows=10_000)


async def test_committed_tape_view_honors_sequence_time_and_data_epoch(tmp_path, monkeypatch):
    service, session, snapshot, _, _, _, _ = await dense_source(tmp_path, monkeypatch)
    try:
        from app.replay.constants import ReplayEventType
        from app.replay.events import ReplayEventBuffer
        from app.replay.models import ReplayEvent

        # A short scalar advance does not require a terminal reset. Install a
        # separate ring so publishing this real snapshot cannot alter the actor.
        actor = service._sessions[session].actor
        ring = ReplayEventBuffer(max_events=16, initial_sequence=snapshot["sequence"] - 1)
        monkeypatch.setattr(actor, "_events", ring)
        sequence = snapshot["cursor"]["source_sequence"]
        epoch, boundary = snapshot["data_epoch"], snapshot["cursor"]["virtual_time_ms"]
        event = ReplayEvent(
            type=ReplayEventType.SNAPSHOT, protocol=snapshot["protocol"], session_id=session,
            revision=snapshot["revision"], sequence=snapshot["sequence"],
            data_epoch=epoch, virtual_time_ms=boundary, state_hash=snapshot["state_hash"],
            data={"reset": True, "snapshot": snapshot},
        )
        assert service.published_tape_builder(session, epoch, sequence, boundary) is None
        ring.append(event)
        builder = service.published_tape_builder(session, epoch, sequence, boundary)
        assert builder is event.data["snapshot"]["components"]["bar_builder"]
        assert service.published_tape_builder(session, epoch, sequence - 1, boundary) is None
        assert service.published_tape_builder(session, epoch, sequence, boundary - 1) is None
        assert service.published_tape_builder(session, "sha256:" + "0"*64, sequence, boundary) is None
        assert service.published_tape_builder("absent", epoch, sequence, boundary) is None

        # An observer one batch behind still finds its own committed frame,
        # never the newer one, until that frame leaves the bounded tail.
        def later_frame(offset, traded):
            later = dict(snapshot, sequence=snapshot["sequence"] + offset,
                         cursor=dict(snapshot["cursor"], source_sequence=sequence + traded,
                                     virtual_time_ms=boundary + offset))
            event = ReplayEvent(
                type=ReplayEventType.SNAPSHOT, protocol=snapshot["protocol"], session_id=session,
                revision=snapshot["revision"] + offset, sequence=later["sequence"],
                data_epoch=epoch, virtual_time_ms=boundary + offset, state_hash=snapshot["state_hash"],
                data={"reset": True, "snapshot": later},
            )
            ring.append(event)
            return event.data["snapshot"]["components"]["bar_builder"]

        # A quiet track publishes the same sequence again at a later time. The
        # later frame does not hide the earlier one from an earlier request.
        clock_only = later_frame(1, traded=0)
        assert service.published_tape_builder(session, epoch, sequence, boundary) is builder
        assert service.published_tape_builder(session, epoch, sequence, boundary + 1) is clock_only
        traded = later_frame(2, traded=1)
        assert service.published_tape_builder(session, epoch, sequence, boundary) is builder
        assert service.published_tape_builder(session, epoch, sequence + 1, boundary + 1) is None
        assert service.published_tape_builder(session, epoch, sequence + 1, boundary + 2) is traded
        for offset in range(3, 9):
            later_frame(offset, traded=offset)
        assert service.published_tape_builder(session, epoch, sequence, boundary) is None
        assert service.published_tape_builder(session, epoch, sequence, boundary + 1) is clock_only
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=3)


async def test_committed_tape_view_puts_live_rows_before_a_closed_tail(tmp_path, monkeypatch):
    from app.replay.bars import builder as builder_module
    from app.replay.constants import ReplayEventType
    from app.replay.events import ReplayEventBuffer
    from app.replay.models import ReplayEvent

    # A one-bar serialized tail stands for 64 bars on this short tape.
    monkeypatch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 1)
    service, session, snapshot, _, _, _, _ = await dense_source(tmp_path, monkeypatch)
    try:
        actor = service._sessions[session].actor
        ring = ReplayEventBuffer(max_events=16, initial_sequence=snapshot["sequence"] - 1)
        monkeypatch.setattr(actor, "_events", ring)
        sequence = snapshot["cursor"]["source_sequence"]
        epoch, boundary = snapshot["data_epoch"], snapshot["cursor"]["virtual_time_ms"]
        event = ReplayEvent(
            type=ReplayEventType.SNAPSHOT, protocol=snapshot["protocol"], session_id=session,
            revision=snapshot["revision"], sequence=snapshot["sequence"],
            data_epoch=epoch, virtual_time_ms=boundary, state_hash=snapshot["state_hash"],
            data={"reset": True, "snapshot": snapshot},
        )
        ring.append(event)
        published = event.data["snapshot"]["components"]["bar_builder"]
        nested = published["bar_builder"]
        assert nested["schema_version"] == "replay-bar-builder-state.v2"
        window = actor._reducer.bar_builder.closed_bars
        assert len(nested["closed_bars"]) == 1 < len(window)
        builder = service.published_tape_builder(session, epoch, sequence, boundary)
        assert [dict(row) for row in builder["bar_builder"]["closed_bars"][:]] == [
            bar.to_dict() for bar in window]
        assert all(builder[key] is published[key] for key in published if key != "bar_builder")
        assert all(builder["bar_builder"][key] is nested[key] for key in nested if key != "closed_bars")
        assert service.published_tape_builder(session, "sha256:" + "0"*64, sequence, boundary) is None
        assert (await service.get_session(session))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=3)
