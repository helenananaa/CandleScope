from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from app.replay.broker.models import (
    FillReason,
    LiquidityRole,
    OrderSide,
    OrderStatus,
    OrderType,
    TOUCH_OR_TAPE_EXECUTION_MODE,
    WarningCode,
)
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from tests.fixtures.replay.bar_builder_fakes import INTERVAL_MS, REPLAY_START_MS
from tests.fixtures.replay.broker_fakes import bar, make_broker, request


def test_market_fills_at_next_base_open_with_adverse_tick_slippage_and_fee() -> None:
    broker = make_broker()
    broker.place_order(
        request(client_order_id="market", quantity="1"),
        command_id="cmd-market",
    )
    result = broker.apply_bar(bar(0, 100))

    fill = result.fills[0]
    assert fill.reason is FillReason.MARKET_NEXT_OPEN
    assert fill.liquidity is LiquidityRole.TAKER
    assert fill.price == "100.1"
    assert fill.fee == "0.04004"
    assert broker.position.quantity == "1"
    assert broker.position.entry_price == "100.1"
    assert broker.account.cash_balance == "9999.95996"


def test_limit_touch_and_open_gap_use_distinct_fee_roles_but_never_improve_price() -> (
    None
):
    touched = make_broker()
    touched.place_order(
        request(
            client_order_id="touch",
            order_type=OrderType.LIMIT,
            limit_price="99",
        ),
        command_id="cmd-touch",
    )
    touch_fill = touched.apply_bar(bar(0, 100)).fills[0]
    assert touch_fill.price == "99"
    assert touch_fill.reason is FillReason.LIMIT_TOUCH
    assert touch_fill.liquidity is LiquidityRole.MAKER

    gapped = make_broker()
    gapped.place_order(
        request(
            client_order_id="gap",
            order_type=OrderType.LIMIT,
            limit_price="101",
        ),
        command_id="cmd-gap",
    )
    gap_fill = gapped.apply_bar(bar(0, 100)).fills[0]
    assert gap_fill.price == "101"
    assert gap_fill.reason is FillReason.LIMIT_GAP
    assert gap_fill.liquidity is LiquidityRole.TAKER


@pytest.mark.parametrize("execution_mode", ("paper_linear_v1", TOUCH_OR_TAPE_EXECUTION_MODE))
@pytest.mark.parametrize(
    ("side", "exit_side", "stop_price", "take_profit_price", "exit_bar", "fill_price"),
    (
        (OrderSide.BUY, OrderSide.SELL, "101", "104", bar(1, 102), "100.9"),
        (OrderSide.SELL, OrderSide.BUY, "103", "100",
         replace(bar(1, 101), low="99"), "103.1"),
    ),
    ids=("long", "short"),
)
def test_stop_and_take_profit_same_bar_choose_adverse_exit_and_warn(
    execution_mode, side, exit_side, stop_price, take_profit_price, exit_bar, fill_price,
) -> None:
    broker = make_broker(execution_mode=execution_mode)
    broker.place_order(request(client_order_id="entry", side=side), command_id="cmd-entry")
    broker.apply_bar(bar(0, 101))
    stop = broker.place_order(
        request(
            client_order_id="stop",
            side=exit_side,
            order_type=OrderType.STOP_MARKET,
            quantity="1",
            reduce_only=True,
            stop_price=stop_price,
        ),
        command_id="cmd-stop",
    )
    take_profit = broker.place_order(
        request(
            client_order_id="tp",
            side=exit_side,
            order_type=OrderType.TAKE_PROFIT_MARKET,
            quantity="1",
            reduce_only=True,
            stop_price=take_profit_price,
        ),
        command_id="cmd-tp",
    )

    result = broker.apply_bar(exit_bar)
    assert result.fills[0].order_id == stop.order_id
    assert result.fills[0].price == fill_price
    assert result.fills[0].reason is FillReason.STOP_TRIGGER
    assert broker.position.quantity == "0"
    assert broker.order(take_profit.order_id).status is OrderStatus.CANCELED
    assert WarningCode.AMBIGUOUS_INTRABAR_WORST_CASE in {
        warning.code for warning in result.warnings
    }


@pytest.mark.parametrize(
    ("entry_side", "exit_side", "trigger", "open_price", "high", "low", "close", "price"),
    (
        ("BUY", "SELL", "111", "101", "113", "100", "102", "110.9"),
        ("BUY", "SELL", "111", "115", "117", "114", "116", "110.9"),
        ("SELL", "BUY", "90", "101", "103", "88", "102", "90.1"),
        ("SELL", "BUY", "90", "85", "87", "84", "86", "90.1"),
    ),
    ids=("long-touch", "long-gap", "short-touch", "short-gap"),
)
def test_bar_take_profit_fills_at_trigger_with_adverse_slippage(
    entry_side, exit_side, trigger, open_price, high, low, close, price
) -> None:
    broker = make_broker(execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE)
    broker.place_order(request(client_order_id="entry", side=entry_side), command_id="entry")
    broker.place_order(
        request(
            client_order_id="tp",
            side=exit_side,
            order_type=OrderType.TAKE_PROFIT_MARKET,
            reduce_only=True,
            stop_price=trigger,
        ),
        command_id="tp",
    )

    fill, = broker.apply_bar(
        replace(bar(0, open_price), high=high, low=low, close=close)
    ).fills
    assert fill.reason is FillReason.TAKE_PROFIT_TRIGGER
    assert fill.price == price


def test_entry_then_adverse_exit_same_bar_is_explicitly_marked() -> None:
    broker = make_broker()
    broker.place_order(request(client_order_id="base"), command_id="cmd-base")
    broker.apply_bar(bar(0, 100))
    broker.place_order(
        request(
            client_order_id="add",
            order_type=OrderType.LIMIT,
            quantity="1",
            limit_price="103",
        ),
        command_id="cmd-add",
    )
    broker.place_order(
        request(
            client_order_id="exit",
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            quantity="1",
            reduce_only=True,
            stop_price="101",
        ),
        command_id="cmd-exit",
    )

    result = broker.apply_bar(bar(1, 102))
    assert [fill.reason for fill in result.fills] == [
        FillReason.LIMIT_GAP,
        FillReason.STOP_TRIGGER,
    ]
    assert WarningCode.ENTRY_EXIT_SAME_BAR_WORST_CASE in {
        warning.code for warning in result.warnings
    }
    assert broker.position.quantity == "1"


def test_same_bar_add_does_not_suppress_existing_position_take_profit() -> None:
    broker = make_broker()
    broker.place_order(request(client_order_id="base"), command_id="cmd-base")
    broker.apply_bar(bar(0, 100))
    broker.place_order(
        request(client_order_id="add", order_type=OrderType.LIMIT, limit_price="90"),
        command_id="cmd-add",
    )
    take_profit = broker.place_order(
        request(
            client_order_id="tp",
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            limit_price="110",
            quantity="1",
            reduce_only=True,
        ),
        command_id="cmd-tp",
    )
    result = broker.apply_bar(replace(bar(1, 100), low="89", high="111"))
    assert len(result.fills) == 2
    assert broker.order(take_profit.order_id).status is OrderStatus.FILLED
    assert broker.position.quantity == "1"
    assert not result.warnings


@pytest.mark.parametrize("legacy", (False, True), ids=("new-run", "old-checkpoint"))
def test_plain_bar_limit_close_does_not_leave_protection_for_next_position(
    legacy: bool,
) -> None:
    from app.replay.broker.execution import BROKER_STATE_HASH_SCHEMA_VERSION
    from app.replay.canonical import canonical_sha256

    broker = make_broker(execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE)
    if legacy:
        checkpoint = broker.snapshot()
        checkpoint["model_version"] = "BAR_TOUCH_OR_TAPE_V3"
        del checkpoint["state_hash"]
        checkpoint["state_hash"] = canonical_sha256(
            {"schema_version": BROKER_STATE_HASH_SCHEMA_VERSION, "state": checkpoint}
        )
        broker.restore(checkpoint)

    broker.place_order(request(client_order_id="entry"), command_id="entry")
    broker.apply_bar(bar(0, 100))
    stop, = broker.set_position_protection(
        quantity="1", stop_loss_price="90", take_profit_price=None, command_id="protect",
    )
    broker.place_order(
        request(client_order_id="exit", side="SELL", order_type="LIMIT", limit_price="110"),
        command_id="exit",
    )

    restored = make_broker(execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE)
    restored.restore(broker.snapshot())
    for candidate in (broker, restored):
        candidate.apply_bar(bar(1, 110))
        assert candidate.position.quantity == "0"
        assert candidate.order(stop.order_id).status is (
            OrderStatus.OPEN if legacy else OrderStatus.CANCELED
        )
        candidate.place_order(request(client_order_id="new-entry"), command_id="new-entry")
        candidate.apply_bar(bar(2, 85))
        assert candidate.position.quantity == ("0" if legacy else "1")
    assert restored.state_hash == broker.state_hash


def test_failed_source_event_rolls_back_broker_builder_and_ledger() -> None:
    broker = make_broker()
    broker.place_order(request(client_order_id="market"), command_id="cmd-market")
    malformed = replace(
        bar(0, 100),
        close_time_ms=REPLAY_START_MS + INTERVAL_MS - 2,
    )
    before = broker.state_hash
    with pytest.raises(ReplayDomainError) as failure:
        broker.apply_bar(malformed)
    assert failure.value.code is ReplayErrorCode.DATASET_INCOMPLETE
    assert broker.state_hash == before
    assert broker.fills == ()


@pytest.mark.parametrize(
    ("display_interval", "count"),
    (("1m", 1_440), ("15m", 90)),
)
def test_empty_account_final_state_bar_batch_matches_per_bar_state(
    display_interval: str,
    count: int,
) -> None:
    bars = tuple(bar(index, 100 + (index % 17)) for index in range(count))
    batched = make_broker(
        display_interval=display_interval,
        max_closed_bars=count,
    )
    reference = make_broker(
        display_interval=display_interval,
        max_closed_bars=count,
    )

    assert batched.apply_source_events_final_state(bars) == {}
    for source_bar in bars:
        reference.apply_bar(source_bar)

    assert batched.snapshot() == reference.snapshot()


def test_final_state_transport_projection_keeps_one_day_under_128_kib() -> None:
    source_bars = []
    for index in range(2_048):
        price = Decimal("60000.00000000") + Decimal(index % 997) / Decimal("100")
        open_price = f"{price:.8f}"
        close_price = f"{price + Decimal((index % 11) - 5) / Decimal('100'):.8f}"
        volume = f"{Decimal('12.34567890') + Decimal(index % 31) / Decimal('100000000'):.8f}"
        quote_volume = f"{Decimal(volume) * Decimal(close_price):.8f}"
        source_bars.append(
            replace(
                bar(index, open_price),
                open=open_price,
                high=f"{price + Decimal('12.34000000'):.8f}",
                low=f"{price - Decimal('8.76000000'):.8f}",
                close=close_price,
                volume=volume,
                quote_volume=quote_volume,
                trades=100 + (index % 300),
                taker_buy_base=f"{Decimal(volume) / Decimal(2):.8f}",
                taker_buy_quote=f"{Decimal(quote_volume) / Decimal(2):.8f}",
            )
        )

    broker = make_broker(max_closed_bars=2_048)
    broker.apply_source_events_final_state(tuple(source_bars[:608]))
    anchor = broker.final_state_transport_anchor()
    broker.apply_source_events_final_state(tuple(source_bars[608:]))
    projection = broker.final_state_transport_projection(anchor)
    encoded = json.dumps(projection, separators=(",", ":")).encode()
    rich = json.dumps(
        [value.to_dict() for value in broker.bar_builder.closed_bars[-1_441:]],
        separators=(",", ":"),
    ).encode()

    series = projection["series"]
    assert isinstance(series, dict)
    assert series["bar_count"] == 1_441
    # The suffix starts before the 64-bar serialized tail, so the retained
    # range starts at the suffix. Older rows stay with the client.
    assert series["retained_count"] == 1_441
    assert series["retained_start_open_ms"] == source_bars[607].open_time_ms
    assert series["replace_from_open_ms"] == source_bars[607].open_time_ms
    assert len(encoded) < 128 * 1_024
    assert len(encoded) * 6 < len(rich)


@pytest.mark.parametrize("legacy", [False, True])
def test_short_final_state_step_retains_the_serialized_tail(legacy) -> None:
    broker = make_broker(max_closed_bars=500)
    if legacy:
        # As restored from a v1 state: the whole window is serialized.
        broker.bar_builder._legacy_window = True
    source_bars = tuple(bar(index, str(100 + index % 9)) for index in range(306))
    broker.apply_source_events_final_state(source_bars[:300])
    anchor = broker.final_state_transport_anchor()
    assert anchor == source_bars[299].open_time_ms
    broker.apply_source_events_final_state(source_bars[300:])
    series = broker.final_state_transport_projection(anchor)["series"]
    window = broker.bar_builder.closed_bars
    retained = len(window) if legacy else 64
    assert series["bar_count"] == 7
    assert series["replace_from_open_ms"] == anchor
    assert series["retained_count"] == retained
    assert series["retained_start_open_ms"] == window[-retained].open_time_ms
    assert series["retained_end_open_ms"] == source_bars[-1].open_time_ms
    state = broker.snapshot()["bar_builder"]
    assert state["closed_bars"][0]["open_time_ms"] == window[-retained].open_time_ms
    assert len(state["closed_bars"]) == retained
