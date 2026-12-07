from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from app.replay.broker.execution import BROKER_STATE_HASH_SCHEMA_VERSION
from app.replay.broker.models import (
    FillReason,
    OrderCapacityRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionBook,
    PositionMode,
    PositionSide,
    TOUCH_OR_TAPE_EXECUTION_MODE,
)
from app.replay.canonical import canonical_sha256
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.replay.internal_commands import InternalCommandType, REVEALED_REFERENCE_CLOSE_FIDELITY
from app.replay.training.historical_book import HISTORICAL_L2_LIQUIDATION_FIDELITY
from app.replay.training.models import ReplayV2CommandType
from tests.fixtures.replay.broker_fakes import CONFIG, bar, make_broker, request
from tests.test_replay_v2_training_phase5 import _acquire, _command, _request, _service


def _long_broker(*, touch: bool = False):
    broker = make_broker(
        execution_mode=(
            TOUCH_OR_TAPE_EXECUTION_MODE if touch else "paper_linear_v1"
        )
    )
    broker.place_order(request(client_order_id="entry"), command_id="entry")
    broker.apply_bar(bar(0, 100))
    assert broker.position.quantity == "1"
    return broker


def test_order_preview_reuses_risk_math_without_mutating_broker() -> None:
    broker = make_broker()
    before = broker.state_hash

    preview = broker.preview_order(
        request(client_order_id="preview", quantity="1")
    )

    assert broker.state_hash == before
    assert preview == {
        "schema_version": "replay.order-preview.v1",
        "order": {
            "client_order_id": "preview",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
        },
        "reference_price": "100",
        "estimated_fill_price": "100.1",
        "estimated_notional": "100.1",
        "reserved_margin": "20.16004",
        "estimated_fee": "0.04004",
        "fee_basis": "TAKER_WORST_CASE",
        "available_equity_after": "9979.83996",
        "max_quantity": "10",
        "quote_asset": "USDT",
        "max_leverage": "5",
    }


def test_order_capacity_survives_an_oversized_draft_rejection() -> None:
    broker = make_broker()
    before = broker.state_hash
    context = OrderCapacityRequest(
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        reduce_only=False,
    )

    first = broker.order_capacity(context)
    with pytest.raises(ReplayDomainError) as rejected:
        broker.preview_order(request(client_order_id="oversized", quantity="999999999"))
    second = broker.order_capacity(context)

    assert rejected.value.code is ReplayErrorCode.ORDER_REJECTED
    assert first == second
    assert first["schema_version"] == "replay.order-capacity.v1"
    assert first["max_quantity"] == "10"
    assert broker.state_hash == before


def test_position_protection_replace_clear_and_failure_are_atomic() -> None:
    broker = _long_broker()
    created = broker.set_position_protection(
        quantity=None,
        stop_loss_price="100",
        take_profit_price="102",
        command_id="protect-create",
    )
    assert [order.order_type for order in created] == [
        OrderType.STOP_MARKET,
        OrderType.TAKE_PROFIT_MARKET,
    ]
    assert all(order.status is OrderStatus.OPEN for order in created)

    before_failure = broker.state_hash
    with pytest.raises(ReplayDomainError) as failure:
        broker.set_position_protection(
            quantity=None,
            stop_loss_price="102",
            take_profit_price="103",
            command_id="protect-invalid",
        )
    assert failure.value.code is ReplayErrorCode.ORDER_REJECTED
    assert broker.state_hash == before_failure

    replaced = broker.set_position_protection(
        quantity="0.5",
        stop_loss_price="99",
        take_profit_price=None,
        command_id="protect-replace",
    )
    assert [order.status for order in replaced[:2]] == [
        OrderStatus.CANCELED,
        OrderStatus.CANCELED,
    ]
    assert replaced[-1].order_type is OrderType.STOP_MARKET
    assert replaced[-1].quantity == "0.5"
    assert [order.client_order_id for order in broker.open_orders] == [
        replaced[-1].client_order_id
    ]

    cleared = broker.set_position_protection(
        quantity=None,
        stop_loss_price=None,
        take_profit_price=None,
        command_id="protect-clear",
    )
    assert len(cleared) == 1
    assert cleared[0].status is OrderStatus.CANCELED
    assert broker.open_orders == ()


def test_market_position_intents_reject_ambiguous_open_and_reverse_atomically() -> None:
    broker = _long_broker(touch=True)
    before_open = broker.state_hash
    with pytest.raises(ReplayDomainError, match="cannot reduce or reverse"):
        broker.execute_position_intent(
            intent="OPEN",
            side="SELL",
            quantity="1",
            command_id="ambiguous-open",
        )
    assert broker.state_hash == before_open

    before_failed_reverse = broker.state_hash
    with pytest.raises(ReplayDomainError):
        broker.execute_position_intent(
            intent="REVERSE",
            side="SELL",
            quantity="11",
            command_id="failed-reverse",
        )
    assert broker.state_hash == before_failed_reverse
    assert broker.position.quantity == "1"

    reversed_orders = broker.execute_position_intent(
        intent="REVERSE",
        side="SELL",
        quantity="2",
        command_id="reverse",
    )
    assert len(reversed_orders) == 2
    assert all(order.status is OrderStatus.FILLED for order in reversed_orders)
    assert broker.position.quantity == "-2"
    assert reversed_orders[0].side is OrderSide.SELL
    assert reversed_orders[0].reduce_only is True
    assert reversed_orders[1].side is OrderSide.SELL
    assert reversed_orders[1].reduce_only is False


def test_hedge_mode_keeps_long_and_short_legs_independent_across_restore() -> None:
    config = replace(CONFIG, position_mode=PositionMode.HEDGE)
    broker = make_broker(
        config=config,
        execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE,
    )

    long_order = broker.execute_position_intent(
        intent="OPEN",
        side="BUY",
        quantity="1",
        position_side=PositionSide.LONG,
        command_id="open-long",
    )[0]
    broker.apply_bar(bar(0, 100))
    short_order = broker.execute_position_intent(
        intent="OPEN",
        side="SELL",
        quantity="2",
        position_side=PositionSide.SHORT,
        command_id="open-short",
    )[0]

    assert long_order.position_side is PositionSide.LONG
    assert short_order.position_side is PositionSide.SHORT
    assert isinstance(broker.position, PositionBook)
    assert broker.position.long.quantity == "1"
    assert broker.position.short.quantity == "-2"
    assert broker.position.quantity == "-1"
    assert broker.position.mark_price == "101"
    assert broker.position.notional == "303"
    assert broker.account.margin_used == "60.6"

    broker.set_position_protection(
        quantity=None,
        stop_loss_price="90",
        take_profit_price=None,
        position_side=PositionSide.LONG,
        command_id="protect-long",
    )
    broker.set_position_protection(
        quantity=None,
        stop_loss_price="120",
        take_profit_price=None,
        position_side=PositionSide.SHORT,
        command_id="protect-short",
    )
    assert {order.position_side for order in broker.open_orders} == {
        PositionSide.LONG,
        PositionSide.SHORT,
    }

    checkpoint = broker.snapshot()
    restored = make_broker(
        config=config,
        execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE,
    )
    restored.restore(checkpoint)
    assert restored.state_hash == broker.state_hash

    closed = restored.close_position(
        command_id="close-long",
        position_side=PositionSide.LONG,
    )
    assert closed.position_side is PositionSide.LONG
    assert isinstance(restored.position, PositionBook)
    assert restored.position.long.quantity == "0"
    assert restored.position.short.quantity == "-2"
    assert {order.position_side for order in restored.open_orders} == {
        PositionSide.SHORT,
    }

    with pytest.raises(ReplayDomainError, match="position_side is required"):
        restored.execute_position_intent(
            intent="CLOSE",
            side=None,
            quantity=None,
            command_id="ambiguous-close",
        )


@pytest.mark.parametrize(
    ("position_mode", "position_side", "old_model", "checkpoint_hash", "filled_hash"),
    (
        (
            PositionMode.ONE_WAY, None, "BAR_TOUCH_OR_TAPE_V2",
            "sha256:02bb9d4b4b7ad344c6b2fc08263dffc539ac16c3e30a585addd33f4d76e39cde",
            "sha256:72d7f5c6ffe4aef7fd5310872a8d861ce083796beb84f6cc321f09cc5ab283e3",
        ),
        (
            PositionMode.HEDGE, PositionSide.LONG, "BAR_TOUCH_OR_TAPE_HEDGE_MARGIN_V4",
            "sha256:a61388db3a10b5559a3c352b43e83140cd1dbe0c4a5fc5b4ec2624a29bc5bdd0",
            "sha256:242ad3d034cdd4e2aa71181887106a446fb025e6da79fa47d3037ee1b6060ab9",
        ),
    ),
    ids=("one-way", "hedge"),
)
def test_old_bar_take_profit_checkpoint_replays_with_original_hash(
    position_mode, position_side, old_model, checkpoint_hash, filled_hash
) -> None:
    config = replace(CONFIG, position_mode=position_mode)
    old = make_broker(config=config, execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE)
    empty = old.snapshot()
    empty.pop("state_hash")
    empty["model_version"] = old_model
    old.restore({
        **empty,
        "state_hash": canonical_sha256({
            "schema_version": BROKER_STATE_HASH_SCHEMA_VERSION,
            "state": empty,
        }),
    })
    old.execute_position_intent(
        intent="OPEN", side="BUY", quantity="1",
        position_side=position_side, command_id="open",
    )
    old.set_position_protection(
        quantity=None, stop_loss_price=None, take_profit_price="111",
        position_side=position_side, command_id="protect",
    )
    checkpoint = old.snapshot()
    assert checkpoint["state_hash"] == checkpoint_hash
    trigger_bar = replace(bar(0, 101), high="113")
    historical_fill, = old.apply_bar(trigger_bar).fills
    assert historical_fill.price == "100.9"
    assert historical_fill.model_version == old_model

    restored = make_broker(config=config, execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE)
    assert restored.model_version != old_model
    restored.restore(checkpoint)
    assert restored.state_hash == checkpoint_hash
    assert restored.apply_bar(trigger_bar).fills == (historical_fill,)
    assert restored.state_hash == filled_hash
    restored.restore(old.snapshot())
    assert restored.state_hash == filled_hash


def test_bar_take_profit_closes_only_the_protected_hedge_leg() -> None:
    broker = make_broker(
        config=replace(CONFIG, position_mode=PositionMode.HEDGE),
        execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE,
    )
    for side, leg in (("BUY", PositionSide.LONG), ("SELL", PositionSide.SHORT)):
        broker.execute_position_intent(
            intent="OPEN", side=side, quantity="1", position_side=leg, command_id=side,
        )
    broker.set_position_protection(
        quantity=None, stop_loss_price=None, take_profit_price="111",
        position_side=PositionSide.LONG, command_id="protect-long",
    )

    fill, = broker.apply_bar(replace(bar(0, 101), high="113")).fills
    assert fill.reason is FillReason.TAKE_PROFIT_TRIGGER
    assert fill.price == "110.9"
    assert fill.position_side is PositionSide.LONG
    assert broker.position.short.quantity == "-1"


@pytest.mark.parametrize("historical_book", [False, True], ids=["revealed-mark", "book"])
def test_hedge_liquidation_delta_includes_committed_protection_cancellations(historical_book):
    broker = make_broker(
        config=replace(CONFIG, position_mode=PositionMode.HEDGE),
        execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE,
    )
    protections = {}
    for side, leg, stop, take_profit in (
        ("BUY", PositionSide.LONG, "90", "110"),
        ("SELL", PositionSide.SHORT, "120", "80"),
    ):
        broker.execute_position_intent(
            intent="OPEN", side=side, quantity="1", position_side=leg, command_id=side,
        )
        protections[leg] = broker.set_position_protection(
            quantity=None, stop_loss_price=stop, take_profit_price=take_profit,
            position_side=leg, command_id=f"protect-{side}",
        )
    if historical_book:
        kind = InternalCommandType.EXECUTE_HISTORICAL_BOOK_CLOSE
        payload = {
            "side": "SELL",
            "levels": [
                {"book_level": 1, "price": "99", "quantity": "0.5"},
                {"book_level": 2, "price": "98", "quantity": "0.5"},
            ],
            "book_hash": "sha256:" + "0" * 64,
            "last_update_id": 1,
            "execution_fidelity": HISTORICAL_L2_LIQUIDATION_FIDELITY,
            "queue_exact": False,
        }
    else:
        kind = InternalCommandType.EXECUTE_REVEALED_REFERENCE_CLOSE
        payload = {
            "reference_mark": "100", "market_slippage_bps": "1", "price_tick": "0.1",
            "execution_price": "99.9", "execution_fidelity": REVEALED_REFERENCE_CLOSE_FIDELITY,
        }
    result = broker.apply_command(
        kind, {**payload, "position_side": "LONG", "quantity": "1"},
        command_id="liquidate", source_sequence=0, virtual_time_ms=0,
    )

    assert result["orders"][0]["order_id"] == result["fills"][0]["order_id"]
    assert result["orders"][0]["status"] == "FILLED"
    canceled = [broker.order(order.order_id) for order in protections[PositionSide.LONG]]
    assert [order.status for order in canceled] == [OrderStatus.CANCELED] * 2
    assert result["orders"][1:] == [order.to_dict() for order in canceled]
    assert broker.open_orders == protections[PositionSide.SHORT]


@pytest.mark.anyio
async def test_bar_take_profit_fill_survives_service_restart(tmp_path) -> None:
    database = tmp_path / "take-profit-restart.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id,
                       command_id="acquire")
        for command_id, kind, payload in (
            ("open", ReplayV2CommandType.EXECUTE_POSITION_INTENT,
             {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"}),
            ("protect", ReplayV2CommandType.SET_POSITION_PROTECTION,
             {"quantity": None, "stop_loss_price": None, "take_profit_price": "105"}),
            ("step", ReplayV2CommandType.STEP_BASE, {"count": 1}),
        ):
            await service.training.command(
                run_id, _command(run_id, command_id, kind,
                                 await service.get_session(session_id), payload),
            )
        fill = (await service.report(session_id))["report"]["fills"][-1]
        assert fill["reason"] == "TAKE_PROFIT_TRIGGER"
        assert fill["price"] == "104.9895"
        before = (await service.get_session(session_id))["snapshot"]
    finally:
        await service.shutdown(step_timeout=1.0)

    # Recover from before the fill so restart must replay and verify it.
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_checkpoint SET active=0 WHERE session_id=? AND source_sequence>=?",
            (session_id, fill["source_sequence"]),
        )

    restarted = await _service(database)
    try:
        after = (await restarted.get_session(session_id))["snapshot"]
        assert after["components"]["state_hash"] == before["components"]["state_hash"]
        assert after["components"]["model_version"] == before["components"]["model_version"]
    finally:
        await restarted.shutdown(step_timeout=1.0)


def test_replace_order_is_atomic_and_preserves_execution_semantics() -> None:
    broker = make_broker()
    original = broker.place_order(
        request(
            client_order_id="replace-original",
            order_type=OrderType.LIMIT,
            quantity="1",
            limit_price="90",
        ),
        command_id="place-original",
    )

    changed = broker.replace_order(
        original.order_id,
        request(
            client_order_id="replace-success",
            order_type=OrderType.LIMIT,
            quantity="2",
            limit_price="89",
        ),
        command_id="replace-success",
    )

    assert changed[0].status is OrderStatus.CANCELED
    assert changed[1].status is OrderStatus.OPEN
    assert changed[1].quantity == "2"
    assert changed[1].limit_price == "89"
    assert changed[1].side is original.side
    assert changed[1].reduce_only is original.reduce_only

    before_failure = broker.state_hash
    with pytest.raises(ReplayDomainError):
        broker.replace_order(
            changed[1].order_id,
            request(
                client_order_id="replace-invalid",
                order_type=OrderType.LIMIT,
                quantity="11",
                limit_price="88",
            ),
            command_id="replace-invalid",
        )
    assert broker.state_hash == before_failure
    assert broker.order(changed[1].order_id).status is OrderStatus.OPEN


def test_batch_cancel_is_atomic_for_selected_ids_and_track_scope() -> None:
    broker = make_broker()
    first = broker.place_order(
        request(
            client_order_id="batch-first",
            order_type=OrderType.LIMIT,
            limit_price="90",
        ),
        command_id="batch-first",
    )
    second = broker.place_order(
        request(
            client_order_id="batch-second",
            order_type=OrderType.LIMIT,
            limit_price="89",
        ),
        command_id="batch-second",
    )

    before_failure = broker.state_hash
    with pytest.raises(ReplayDomainError):
        broker.cancel_orders(
            scope="ORDER_IDS",
            order_ids=(first.order_id, "ord-missing"),
            command_id="batch-invalid",
        )
    assert broker.state_hash == before_failure
    assert {order.order_id for order in broker.open_orders} == {
        first.order_id,
        second.order_id,
    }

    canceled = broker.cancel_orders(
        scope="SELECTED_TRACK",
        order_ids=(),
        command_id="batch-track",
    )
    assert {order.order_id for order in canceled} == {
        first.order_id,
        second.order_id,
    }
    assert all(order.status is OrderStatus.CANCELED for order in canceled)
    assert broker.open_orders == ()
