from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from app.replay.actor import ReplaySessionActor
from app.replay.bars.trade_builder import TradeReplayBarBuilder
from app.replay.broker.execution import ConservativeBarBroker
from app.replay.constants import REPLAY_PROTOCOL, CommandType, SessionState
from app.replay.models import FeeModel, ReplayCommand, ReplaySessionConfig, SlippageModel
from app.replay.sources.trade_reader import PagedReplayTradeReader
from app.replay.sources.trade_source import TradeReplaySource
from tests.fixtures.replay.broker_fakes import CONFIG
from tests.fixtures.replay.trade_fakes import (
    START_MS,
    FakeRawAggTradeArchive,
    make_trade_dataset,
    make_trade_row,
)


pytestmark = pytest.mark.anyio

BASE_START_MS = START_MS - START_MS % 60_000
TERMINAL_MS = BASE_START_MS + 60_000 - 1
ROWS = [
    make_trade_row(index, trade_time_ms=START_MS + index * 1_000)
    for index in range(6)
]
DATASET = replace(
    make_trade_dataset(len(ROWS)),
    start_time_ms=BASE_START_MS,
    end_time_ms=TERMINAL_MS,
)


def _config() -> ReplaySessionConfig:
    return ReplaySessionConfig(
        protocol=REPLAY_PROTOCOL,
        source_kind="agg_trade",  # type: ignore[arg-type]
        exchange="binance",
        market_type="futures",
        symbol="BTCUSDT",
        base_interval="1m",
        display_interval="1m",
        start_policy="manual",  # type: ignore[arg-type]
        requested_start_ms=BASE_START_MS,
        warmup_bars=0,
        horizon_ms=60_000,
        random_seed=1,
        quality_mode="exact",  # type: ignore[arg-type]
        blind_mode=False,
        initial_equity="10000",
        quote_asset="USDT",
        execution_model="paper_linear_v1",  # type: ignore[arg-type]
        fee_model=FeeModel("2", "4"),
        slippage_model=SlippageModel("fixed_bps", "1"),  # type: ignore[arg-type]
        max_leverage="5",
        pause_on_controller_loss=True,
    )


def _actor(
    *,
    restore_checkpoint: bytes | None = None,
) -> tuple[ReplaySessionActor, ConservativeBarBroker]:
    def source_factory() -> TradeReplaySource:
        return TradeReplaySource(
            PagedReplayTradeReader(
                FakeRawAggTradeArchive(ROWS),  # type: ignore[arg-type]
                DATASET,
                page_rows=2,
                validate_generation=False,
            )
        )

    reducer = ConservativeBarBroker(
        config=CONFIG,
        bar_builder=TradeReplayBarBuilder(
            base_interval="1m",
            display_interval="1m",
            replay_start_ms=BASE_START_MS,
            replay_end_time_ms=TERMINAL_MS,
        ),
    )
    actor = ReplaySessionActor(
        session_id="trade-determinism",
        config=_config(),
        source_factory=source_factory,
        initial_virtual_time_ms=BASE_START_MS,
        command_queue_size=16,
        event_buffer_size=128,
        max_emit_fps=30,
        controller_ttl_seconds=10,
        checkpoint_event_interval=1,
        checkpoint_virtual_ms=1_000,
        reducer=reducer,
        restore_checkpoint=restore_checkpoint,
    )
    return actor, reducer


def _command(
    command_id: str,
    command_type: CommandType,
    revision: int,
    payload: dict[str, object] | None = None,
) -> ReplayCommand:
    return ReplayCommand(
        protocol=REPLAY_PROTOCOL,
        command_id=command_id,
        client_instance_id="trade-determinism-client",
        expected_revision=revision,
        type=command_type,
        payload=payload or {},
    )


def _market_payload() -> dict[str, object]:
    return {
        "client_order_id": "deterministic-market",
        "side": "BUY",
        "order_type": "MARKET",
        "quantity": "2",
        "reduce_only": False,
        "limit_price": None,
        "stop_price": None,
    }


async def _wait_ended(actor: ReplaySessionActor) -> None:
    async def wait() -> None:
        while (await actor.snapshot()).state is not SessionState.ENDED:
            await asyncio.sleep(0.001)

    await asyncio.wait_for(wait(), timeout=1)


async def _result(
    actor: ReplaySessionActor,
    broker: ConservativeBarBroker,
) -> dict[str, object]:
    snapshot = await actor.snapshot()
    return {
        "actor_hash": snapshot.state_hash,
        "cursor": snapshot.cursor,
        "broker_hash": broker.state_hash,
        "fills": [fill.to_dict() for fill in broker.fills],
        "ledger": [entry.to_dict() for entry in broker.ledger_entries],
        "bars": broker.bar_builder.replace_projection(),
        "report_hash": broker.build_report().report_hash,
    }


async def _run(path: str) -> dict[str, object]:
    actor, broker = _actor()
    await actor.start()
    await actor.submit(
        _command(f"{path}-acquire", CommandType.ACQUIRE_CONTROLLER, 0)
    )
    await actor.submit(
        _command(f"{path}-order", CommandType.PLACE_ORDER, 1, _market_payload())
    )
    if path == "step":
        await actor.submit(
            _command("step-all", CommandType.STEP, 2, {"count": len(ROWS)})
        )
    elif path == "advance":
        await actor.submit(
            _command(
                "advance-all",
                CommandType.ADVANCE_BY,
                2,
                {"ms": TERMINAL_MS - BASE_START_MS},
            )
        )
    elif path in {"play", "MAX"}:
        speed: int | str = "MAX" if path == "MAX" else 60
        await actor.submit(
            _command(f"{path}-speed", CommandType.SET_SPEED, 2, {"speed": speed})
        )
        await actor.submit(_command(f"{path}-play", CommandType.PLAY, 3))
        await _wait_ended(actor)
    else:
        raise AssertionError(path)
    result = await _result(actor, broker)
    await actor.shutdown()
    return result


@pytest.mark.parametrize("count,disposition", [(0, "keep"), (2, "keep"), (2, "mark_close")])
async def test_end_trade_session_at_revealed_cursor_and_restore(count, disposition) -> None:
    actor, broker = _actor()
    await actor.start()
    try:
        await actor.submit(_command("acquire", CommandType.ACQUIRE_CONTROLLER, 0))
        if count:
            await actor.submit(_command("buy", CommandType.PLACE_ORDER, 1, _market_payload()))
            await actor.submit(_command("step", CommandType.STEP, 2, {"count": count}))
        before = await actor.snapshot()
        bars = broker.bar_builder.replace_projection()
        before_fills = broker.fills
        before_quantity = broker.position.quantity
        end = _command("manual", CommandType.END_SESSION, before.revision, {
            "open_order_disposition": "expire", "position_disposition": disposition,
        })
        result = await actor.submit(end)
        assert result.state is SessionState.ENDED
        assert result.cursor == before.cursor
        assert result.cursor.source_sequence == count
        assert broker.bar_builder.replace_projection() == bars
        if count:
            assert len(bars["bars"]) == 1
            assert not bars["bars"][0]["is_closed"]
            assert before_fills and before_quantity not in {"0", "2"}
            assert broker.fills[:len(before_fills)] == before_fills
            assert not broker.open_orders
            if disposition == "mark_close":
                assert len(broker.fills) == len(before_fills) + 1
                assert broker.fills[-1].quantity == before_quantity
                assert broker.fills[-1].reason.value == "SESSION_END_MARK_CLOSE"
                assert broker.fills[-1].event_time_ms == before.cursor.virtual_time_ms
                assert broker.position.quantity == "0"
            else:
                assert broker.fills == before_fills
                assert broker.position.quantity == before_quantity
        else:
            assert not bars["bars"] and not broker.fills
        assert (await actor.submit(end)).revision == result.revision
        expected = await _result(actor, broker)
        checkpoint = await actor.checkpoint()
    finally:
        await actor.shutdown()

    reopened, restored = _actor(restore_checkpoint=checkpoint)
    await reopened.start()
    try:
        assert (await reopened.snapshot()).state is SessionState.ENDED
        assert await _result(reopened, restored) == expected
    finally:
        await reopened.shutdown()


async def test_trade_step_play_advance_max_and_restore_are_identical(monkeypatch) -> None:
    import threading

    main_thread = threading.get_ident()
    original = PagedReplayTradeReader.read_page
    page_threads = []

    def observe_page(*args, **kwargs):
        page_threads.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(PagedReplayTradeReader, "read_page", observe_page)
    results = {
        path: await _run(path)
        for path in ("step", "advance", "play", "MAX")
    }

    prefix, _ = _actor()
    await prefix.start()
    await prefix.submit(
        _command("restore-acquire-prefix", CommandType.ACQUIRE_CONTROLLER, 0)
    )
    await prefix.submit(
        _command("restore-order-prefix", CommandType.PLACE_ORDER, 1, _market_payload())
    )
    await prefix.submit(
        _command("restore-step-prefix", CommandType.STEP, 2, {"count": 3})
    )
    checkpoint = prefix.latest_checkpoint_blob()
    assert checkpoint is not None
    await prefix.shutdown()

    restored, restored_broker = _actor(restore_checkpoint=checkpoint)
    await restored.start()
    revision = (await restored.snapshot()).revision
    await restored.submit(
        _command("restore-acquire", CommandType.ACQUIRE_CONTROLLER, revision)
    )
    await restored.submit(
        _command(
            "restore-speed",
            CommandType.SET_SPEED,
            revision + 1,
            {"speed": "MAX"},
        )
    )
    await restored.submit(
        _command("restore-play", CommandType.PLAY, revision + 2)
    )
    await _wait_ended(restored)
    results["restore"] = await _result(restored, restored_broker)
    await restored.shutdown()

    baseline = results["step"]
    assert all(value == baseline for value in results.values()), results
    cursor = baseline["cursor"]
    assert cursor.last_agg_trade_id == 105
    assert cursor.last_trade_time_ms == START_MS + 5_000
    assert cursor.at_end
    assert page_threads and main_thread not in page_threads


async def test_short_first_page_and_idle_read_keep_every_result(monkeypatch) -> None:
    from app.replay.actor import session
    from app.replay.sources import trade_source

    baseline = {path: await _run(path) for path in ("step", "advance", "play", "MAX")}
    original = PagedReplayTradeReader.read_page
    limits = []

    def observe_page(*args, **kwargs):
        limits.append((kwargs.get("limit"), kwargs.get("read_ahead", False)))
        return original(*args, **kwargs)

    monkeypatch.setattr(PagedReplayTradeReader, "read_page", observe_page)
    monkeypatch.setattr(trade_source, "FIRST_PAGE_ROWS", 1)
    for delay in (0.0, 60.0):
        monkeypatch.setattr(session, "IDLE_PAGE_READ_DELAY_SECONDS", delay)
        read_ahead = []
        for path, expected in baseline.items():
            limits.clear()
            assert await _run(path) == expected, (delay, path)
            assert limits[0] == (1, False)
            read_ahead.extend(limit for limit, ahead in limits if ahead)
        # A quiet mailbox reads the next full page ahead. Before that, the
        # cursor reads it on demand.
        assert read_ahead == ([] if delay else [None] * len(baseline))


async def test_idle_page_read_waits_for_a_quiet_mailbox_and_ends_before_the_actor(monkeypatch) -> None:
    import threading

    from app.replay.actor import session
    from app.replay.sources import trade_source

    monkeypatch.setattr(trade_source, "FIRST_PAGE_ROWS", 1)
    monkeypatch.setattr(session, "IDLE_PAGE_READ_DELAY_SECONDS", 0.05)
    original = PagedReplayTradeReader.read_page
    release = threading.Event()
    started = threading.Event()
    limits = []

    def blocked_read_ahead(*args, **kwargs):
        limits.append(kwargs.get("limit"))
        if kwargs.get("read_ahead"):
            started.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(PagedReplayTradeReader, "read_page", blocked_read_ahead)
    actor, _broker = _actor()
    await actor.start()
    scheduled = actor._idle_page_at
    assert scheduled is not None and actor._background_page is None
    # Both requests can land on one Windows clock tick. A different delay
    # makes rescheduling observable without sleeping through the first read.
    monkeypatch.setattr(session, "IDLE_PAGE_READ_DELAY_SECONDS", 0.1)
    await actor.submit(_command("idle-acquire", CommandType.ACQUIRE_CONTROLLER, 0))
    # Every request moves the start; nothing was read ahead yet.
    assert actor._idle_page_at is not None and actor._idle_page_at > scheduled
    assert limits == [1]
    assert await asyncio.to_thread(started.wait, 2)
    assert actor._idle_page_at is None and limits == [1, None]
    background = actor._background_page
    assert background is not None and not background.done()
    shutdown = asyncio.create_task(actor.shutdown())
    await asyncio.sleep(0.05)
    # The service releases the dataset pin after shutdown returns.
    assert not shutdown.done()
    release.set()
    await shutdown
    assert background.done()


async def test_restored_actor_keeps_full_pages(monkeypatch) -> None:
    from app.replay.sources import trade_source

    prefix, _ = _actor()
    await prefix.start()
    await prefix.submit(_command("full-acquire", CommandType.ACQUIRE_CONTROLLER, 0))
    await prefix.submit(_command("full-step", CommandType.STEP, 1, {"count": 1}))
    checkpoint = prefix.latest_checkpoint_blob()
    await prefix.shutdown()
    monkeypatch.setattr(trade_source, "FIRST_PAGE_ROWS", 1)
    original = PagedReplayTradeReader.read_page
    limits = []

    def observe_page(*args, **kwargs):
        limits.append(kwargs.get("limit"))
        return original(*args, **kwargs)

    monkeypatch.setattr(PagedReplayTradeReader, "read_page", observe_page)
    restored, _ = _actor(restore_checkpoint=checkpoint)
    await restored.start()
    assert limits and 1 not in limits
    assert restored._idle_page_at is None
    await restored.shutdown()
