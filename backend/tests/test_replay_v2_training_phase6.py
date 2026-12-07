from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

import pytest

from app.replay.bars.builder import ReplayBarBuilder
from app.replay.bars.trade_builder import TradeReplayBarBuilder
from app.replay.broker.execution import ConservativeBarBroker
from app.replay.broker.models import (
    AGG_TRADE_TOUCH_OR_TAPE_MODEL_VERSION,
    BAR_TOUCH_OR_TAPE_MODEL_VERSION,
    TOUCH_OR_TAPE_EXECUTION_MODE,
    FillReason,
    LiquidityRole,
    OrderSide,
    OrderStatus,
    OrderType,
    WarningCode,
    decimal_to_string,
)
from app.replay.service import ReplayService
from app.replay.sources.trade_reader import ReplayTrade
from app.replay.storage import ReplaySQLiteStore
from app.replay.training.account import (
    InstrumentRule,
    MaintenanceTier,
    fee_for_notional,
    ledger_chain_hash,
    round_to_step,
)
from app.replay.training import order_rules, review
from app.replay.training.errors import TrainingRunError
from app.replay.training.models import (
    POLICY_MUTATION_VALUES,
    ReplayV2CommandType,
    TrainingRunCreateRequest,
)
from tests.fixtures.replay.bar_builder_fakes import (
    INTERVAL_MS as BROKER_INTERVAL_MS,
    REPLAY_START_MS,
)
from tests.fixtures.replay.broker_fakes import CONFIG, bar, request
from tests.fixtures.replay.fakes import FixtureIdentity, make_bar
from tests.fixtures.replay.hedge_input_fakes import prepare_hedge_request
from tests.fixtures.replay.service_fakes import (
    INTERVAL_MS,
    NOW_MS,
    START_MS,
    ImmutableReplayHistoryFake,
    SessionIdFactory,
    replay_settings,
)
from tests.test_replay_v2_training_phase5 import (
    _acquire,
    _add_track,
    _command,
    _cursor,
    _request,
    _service,
)


pytestmark = pytest.mark.anyio


def _bar_broker(*, v2: bool) -> ConservativeBarBroker:
    return ConservativeBarBroker(
        config=CONFIG,
        bar_builder=ReplayBarBuilder(
            base_interval="1m",
            display_interval="1m",
            replay_start_ms=REPLAY_START_MS,
            warmup_bars=(),
            max_closed_bars=32,
        ),
        execution_mode=(TOUCH_OR_TAPE_EXECUTION_MODE if v2 else "paper_linear_v1"),
    )


def _trade(index: int, *, price: str, quantity: str) -> ReplayTrade:
    return ReplayTrade(
        exchange="binance",
        market_type="futures",
        symbol="BTCUSDT",
        agg_trade_id=10_000 + index,
        first_trade_id=20_000 + index,
        last_trade_id=20_000 + index,
        price=price,
        quantity=quantity,
        quote_quantity=str(Decimal(price) * Decimal(quantity)),
        trade_time_ms=REPLAY_START_MS + index * 1_000,
        is_buyer_maker=False,
    )


def _trade_broker() -> ConservativeBarBroker:
    return ConservativeBarBroker(
        config=CONFIG,
        bar_builder=TradeReplayBarBuilder(
            base_interval="1m",
            display_interval="1m",
            replay_start_ms=REPLAY_START_MS,
            replay_end_time_ms=REPLAY_START_MS + 5 * BROKER_INTERVAL_MS - 1,
        ),
        execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE,
    )


def _sandbox_request(
    base: TrainingRunCreateRequest,
    *,
    margin_mode: str = "CROSS",
    funding_mode: str = "OFF",
    fixed_funding_rate: str | None = None,
    funding_interval_ms: int | None = None,
    initial_equity: str | None = None,
) -> TrainingRunCreateRequest:
    payload = base.to_dict()
    payload.update(
        {
            "integrity_mode": "SANDBOX",
            "margin_mode": margin_mode,
            "funding_mode": funding_mode,
            "fixed_funding_rate": fixed_funding_rate,
            "funding_interval_ms": funding_interval_ms,
            "allow_rule_changes": True,
            "allowed_mutations": list(POLICY_MUTATION_VALUES),
        }
    )
    if initial_equity is not None:
        payload["initial_equity"] = initial_equity
    return TrainingRunCreateRequest.from_dict(payload)


async def _send(
    service: ReplayService,
    *,
    run_id: str,
    session_id: str,
    command_id: str,
    command_type: ReplayV2CommandType,
    payload: dict[str, object],
) -> dict[str, object]:
    session = await service.get_session(session_id)
    return await service.training.command(  # type: ignore[union-attr]
        run_id,
        _command(run_id, command_id, command_type, session, payload),
    )


async def test_one_way_order_leverage_follows_a_lowered_leverage_cap(
    tmp_path: Path,
) -> None:
    """After change_leverage_cap, ONE_WAY orders must match the new cap.

    The account projection books ONE_WAY positions at the latest leverage
    policy, not at the creation-time adapter config.
    """

    service = await _service(tmp_path / "one-way-lowered-cap.db")
    try:
        created = await service.training.create_run(  # type: ignore[union-attr]
            _sandbox_request(await _request(service))
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="lower-cap",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "2", "reason": "practise at 2x"},
        )
        order = {
            "client_order_id": "cap-order",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
        }

        with pytest.raises(TrainingRunError) as refused:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="creation-cap-order",
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={**order, "client_order_id": "creation-cap", "leverage": "3"},
            )
        assert refused.value.code == "ORDER_REJECTED"
        assert refused.value.details["run_leverage"] == "2"

        # An omitted leverage is filled in, so capacity and reservation use 2x too.
        session = await service.get_session(session_id)
        preview = await service.training.preview_order(  # type: ignore[union-attr]
            run_id,
            expected_revision=_cursor(session).revision,
            expected_cursor=_cursor(session),
            position_intent="OPEN",
            order={**order, "client_order_id": "omitted-preview"},
        )
        assert preview["order"]["leverage"] == "2"
        fill_price = Decimal(str(preview["estimated_fill_price"]))
        assert Decimal(str(preview["reserved_margin"])) >= fill_price / 2
        capacity = await service.training.order_capacity(  # type: ignore[union-attr]
            run_id,
            expected_revision=_cursor(session).revision,
            expected_cursor=_cursor(session),
            position_intent="OPEN",
            context={
                key: order[key]
                for key in ("side", "order_type", "reduce_only", "limit_price", "stop_price")
            },
        )
        assert capacity["context"]["leverage"] == "2"
        assert Decimal(str(capacity["max_quantity"])) * fill_price <= Decimal("10000") * 2

        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="open-omitted",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={**order, "client_order_id": "open-omitted"},
        )
        for command_id in ("add-at-cap", "add-again-at-cap"):
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id=command_id,
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={**order, "client_order_id": command_id, "leverage": "2"},
            )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        portfolio = projection["portfolio"]
        selected = projection["viewer_state"]["selected_track_id"]
        position = next(
            item for item in portfolio["positions"] if item["track_id"] == selected
        )
        assert portfolio["leverage_cap"] == "2"
        assert position["position"]["quantity"] == "3"
        assert position["leverage"] == "2"
        notional = Decimal(str(position["position"]["notional"]))
        assert Decimal(str(position["initial_margin"])) == notional / 2

        # A resting ONE_WAY order keeps no leverage of its own; replacing it
        # must still reserve at the run leverage, not at the creation cap.
        mark = Decimal(str(position["position"]["mark_price"]))
        limit_price = format((mark - 10).quantize(Decimal("1")), "f")
        resting = {
            **order,
            "client_order_id": "resting",
            "order_type": "LIMIT",
            "limit_price": limit_price,
        }
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="resting",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload=resting,
        )

        def open_order(tracks: dict[str, object]) -> dict[str, object]:
            return next(
                item
                for item in tracks["portfolio"]["orders"]  # type: ignore[index]
                if item["status"] in {"OPEN", "PARTIALLY_FILLED"}
            )

        placed = open_order(await service.training.get_market_tracks(run_id))  # type: ignore[union-attr]
        at_run_leverage = Decimal(str(placed["reserved_margin"]))
        assert at_run_leverage >= Decimal(limit_price) / 2
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="replace-resting",
            command_type=ReplayV2CommandType.REPLACE_ORDER,
            payload={
                "order_id": placed["order_id"],
                "client_order_id": "resting-replaced",
                "quantity": "1",
                "limit_price": limit_price,
                "stop_price": None,
            },
        )
        replaced = open_order(await service.training.get_market_tracks(run_id))  # type: ignore[union-attr]
        assert Decimal(str(replaced["reserved_margin"])) == at_run_leverage
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_leverage_cap_stays_between_1x_and_the_creation_leverage(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "raised-cap.db")
    try:
        created = await service.training.create_run(  # type: ignore[union-attr]
            _sandbox_request(await _request(service))
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        for command_id, cap in (("raise-cap", "5"), ("below-one", "0.5")):
            with pytest.raises(TrainingRunError) as refused:
                await _send(
                    service,
                    run_id=run_id,
                    session_id=session_id,
                    command_id=command_id,
                    command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
                    payload={"max_leverage": cap, "reason": "outside the run's range"},
                )
            assert refused.value.code == "REPLAY_CONTROL_INVALID"
            assert refused.value.details["creation_leverage"] == "3"
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="restore-cap",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "3", "reason": "back to the creation cap"},
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_one_way_reversal_releases_the_margin_booked_at_a_lowered_cap(
    tmp_path: Path,
) -> None:
    """A reversal is credited with the margin the account books for the closed
    position. At a lowered cap that is more than the broker's creation-cap margin."""

    service = await _service(tmp_path / "one-way-reverse-lowered-cap.db")
    try:
        created = await service.training.create_run(  # type: ignore[union-attr]
            _sandbox_request(await _request(service))
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="lower-cap",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "2", "reason": "practise at 2x"},
        )
        session = await service.get_session(session_id)
        capacity = await service.training.order_capacity(  # type: ignore[union-attr]
            run_id,
            expected_revision=_cursor(session).revision,
            expected_cursor=_cursor(session),
            position_intent="OPEN",
            context={
                "side": "BUY",
                "order_type": "MARKET",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        selected = projection["viewer_state"]["selected_track_id"]
        rule = next(
            item["rule"]
            for item in projection["portfolio"]["instrument_rules"]
            if item["track_id"] == selected
        )
        step = Decimal(str(rule["quantity_step"]))
        quantity = (
            Decimal(str(capacity["max_quantity"])) * Decimal("0.9") / step
        ).to_integral_value(ROUND_FLOOR) * step
        size = decimal_to_string(quantity, field_name="quantity")
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": size,
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        portfolio = (await service.training.get_market_tracks(run_id))["portfolio"]  # type: ignore[union-attr]
        position = next(
            item for item in portfolio["positions"] if item["track_id"] == selected
        )
        notional = Decimal(str(position["position"]["notional"]))
        assert Decimal(str(position["initial_margin"])) == notional / 2
        # Credited only the creation-cap margin, the reversal would not fit.
        available = Decimal(str(portfolio["available_equity"]))
        assert available + notional / 3 < notional / 2

        reversed_result = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="reverse",
            command_type=ReplayV2CommandType.EXECUTE_POSITION_INTENT,
            payload={"intent": "REVERSE", "side": "SELL", "quantity": size},
        )
        assert reversed_result["data"]["position"]["quantity"] == f"-{size}"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_leverage_cap_change_waits_for_resting_one_way_openings(
    tmp_path: Path,
) -> None:
    """A resting opening reserved margin at the current run leverage, so a cap
    change that would book its fill at another leverage is refused."""

    service = await _service(tmp_path / "one-way-cap-resting.db")
    try:
        created = await service.training.create_run(  # type: ignore[union-attr]
            _sandbox_request(await _request(service))
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        order = {
            "client_order_id": "probe",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
        }
        session = await service.get_session(session_id)
        preview = await service.training.preview_order(  # type: ignore[union-attr]
            run_id,
            expected_revision=_cursor(session).revision,
            expected_cursor=_cursor(session),
            position_intent="OPEN",
            order=order,
        )
        price = Decimal(str(preview["estimated_fill_price"]))
        limit_price = format((price - 10).quantize(Decimal("1")), "f")
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="resting",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                **order,
                "client_order_id": "resting",
                "order_type": "LIMIT",
                "limit_price": limit_price,
            },
        )
        portfolio = (await service.training.get_market_tracks(run_id))["portfolio"]  # type: ignore[union-attr]
        resting_id = next(
            item["order_id"]
            for item in portfolio["orders"]
            if item["status"] in {"OPEN", "PARTIALLY_FILLED"}
        )
        # The same cap leaves the order's booking unchanged.
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="same-cap",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "3", "reason": "unchanged"},
        )
        with pytest.raises(TrainingRunError) as refused:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="lower-cap",
                command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
                payload={"max_leverage": "2", "reason": "practise at 2x"},
            )
        assert refused.value.code == "REPLAY_CONTROL_INVALID"
        assert refused.value.details["order_ids"] == [resting_id]
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="cancel",
            command_type=ReplayV2CommandType.CANCEL_ORDER,
            payload={"order_id": resting_id},
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="lower-cap-after-cancel",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "2", "reason": "practise at 2x"},
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_a_run_with_an_older_sub_1x_cap_can_still_change_it(
    tmp_path: Path,
) -> None:
    """Older versions accepted caps below 1x. With an open position the account
    cannot be valued at such a cap, and a corrective cap change must not need it."""

    database = tmp_path / "sub-one-cap.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(  # type: ignore[union-attr]
            _sandbox_request(await _request(service))
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="old-cap",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "2", "reason": "stored as 0.5 by an older version"},
        )
        # Resting orders do not block the repair: a protective order, and an
        # opening that cannot be canceled while the account cannot be valued.
        held = (await service.training.get_market_tracks(run_id))["portfolio"]  # type: ignore[union-attr]
        mark = Decimal(str(held["positions"][0]["position"]["mark_price"]))
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="resting-add",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "resting-add",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": format((mark - 10).quantize(Decimal("1")), "f"),
                "stop_price": None,
            },
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="take-profit",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "take-profit",
                "side": "SELL",
                "order_type": "LIMIT",
                "quantity": "1",
                "reduce_only": True,
                "limit_price": format((mark + 10).quantize(Decimal("1")), "f"),
                "stop_price": None,
            },
        )
        with sqlite3.connect(database) as connection:
            connection.execute(
                """
                UPDATE replay_training_leverage_policy SET max_leverage = '0.5'
                WHERE run_id = ? AND command_id = ?
                """,
                (run_id, "old-cap"),
            )
        with pytest.raises(TrainingRunError):
            await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]

        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="repair-cap",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "2", "reason": "back to a valid cap"},
        )
        portfolio = (await service.training.get_market_tracks(run_id))["portfolio"]  # type: ignore[union-attr]
        assert portfolio["leverage_cap"] == "2"
        assert [item["leverage"] for item in portfolio["positions"]] == ["2"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_isolated_one_way_capacity_uses_the_margin_booked_at_a_lowered_cap(
    tmp_path: Path,
) -> None:
    """The isolated allocation's free margin counts the position at its booked
    margin, which is larger at a lowered cap than the broker's creation-cap margin."""

    service = await _service(tmp_path / "isolated-lowered-cap.db")
    try:
        created = await service.training.create_run(  # type: ignore[union-attr]
            _sandbox_request(await _request(service), margin_mode="ISOLATED")
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="isolated-cap-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="lower-cap",
            command_type=ReplayV2CommandType.CHANGE_LEVERAGE_CAP,
            payload={"max_leverage": "2", "reason": "practise at 2x"},
        )
        order = {
            "client_order_id": "probe",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
        }
        tracks = (await service.training.get_market_tracks(run_id))["tracks"]  # type: ignore[union-attr]
        price = Decimal(str(tracks[0]["public_price"]))
        allocation = price.quantize(Decimal("1"), rounding=ROUND_CEILING)
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="allocate",
            command_type=ReplayV2CommandType.ALLOCATE_ISOLATED_MARGIN,
            payload={
                "track_id": "track-1",
                "position_side": None,
                "amount": decimal_to_string(allocation, field_name="amount"),
            },
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={**order, "client_order_id": "open"},
        )
        portfolio = (await service.training.get_market_tracks(run_id))["portfolio"]  # type: ignore[union-attr]
        position = portfolio["positions"][0]
        booked_free = allocation - Decimal(str(position["initial_margin"]))
        notional = Decimal(str(position["position"]["notional"]))
        # The broker holds a third of the notional, the account books half.
        assert booked_free < allocation - notional / 3

        session = await service.get_session(session_id)
        capacity = await service.training.order_capacity(  # type: ignore[union-attr]
            run_id,
            expected_revision=_cursor(session).revision,
            expected_cursor=_cursor(session),
            position_intent="OPEN",
            context={
                key: order[key]
                for key in ("side", "order_type", "reduce_only", "limit_price", "stop_price")
            },
        )
        assert Decimal(str(capacity["max_quantity"])) * price <= booked_free * 2

        # 1.2 more needs 0.6 of the price: above the booked free margin, below
        # what the broker's margin would leave.
        with pytest.raises(TrainingRunError) as refused:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="add",
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={**order, "client_order_id": "add", "quantity": "1.2"},
            )
        assert refused.value.code == "RUN_ACCOUNT_MARGIN_EXCEEDED"
    finally:
        await service.shutdown(step_timeout=1.0)


def test_one_way_openings_wait_while_an_older_cap_books_above_the_creation_leverage() -> None:
    """Runs that raised the cap before it was bounded book above what the broker
    reserves; their openings are refused until the cap is lowered."""

    binding = {"position_mode": "ONE_WAY", "adapter_config": {"max_leverage": "3"}}
    order = {"side": "BUY", "quantity": "1", "reduce_only": False}

    def portfolio(rule_max: str) -> dict[str, object]:
        return {
            "leverage_cap": "5",
            "instrument_rules": [{"track_id": "t1", "rule": {"max_leverage": rule_max}}],
        }

    with pytest.raises(TrainingRunError) as refused:
        order_rules.one_way_order_payload(
            payload=order, binding=binding, portfolio=portfolio("5"), track_id="t1"
        )
    assert refused.value.code == "ORDER_REJECTED"
    assert refused.value.details == {
        "position_mode": "ONE_WAY",
        "booked_leverage": "5",
        "creation_leverage": "3",
    }
    # A rule at or below the creation leverage books there, so openings go on.
    accepted = order_rules.one_way_order_payload(
        payload=order, binding=binding, portfolio=portfolio("3"), track_id="t1"
    )
    assert accepted["leverage"] == "3"
    # Closing orders never depend on the cap.
    closing = {**order, "reduce_only": True}
    assert order_rules.one_way_order_payload(
        payload=closing, binding=binding, portfolio=portfolio("5"), track_id="t1"
    ) == closing


def test_decimal_rule_fee_and_contract_rounding_golden() -> None:
    assert round_to_step(Decimal("1.234"), Decimal("0.01"), upward=False) == Decimal(
        "1.23"
    )
    assert round_to_step(Decimal("1.234"), Decimal("0.01"), upward=True) == Decimal(
        "1.24"
    )
    assert fee_for_notional(
        notional=Decimal("123.456"),
        liquidity="MAKER",
        maker_bps="2",
        taker_bps="5",
        quote_step="0.01",
    ) == Decimal("0.03")
    assert fee_for_notional(
        notional=Decimal("123.456"),
        liquidity="TAKER",
        maker_bps="2",
        taker_bps="5",
        quote_step="0.01",
    ) == Decimal("0.07")
    rule = InstrumentRule(
        track_id="track-1",
        rule_version="CANDLESCOPE_LINEAR_CONTRACT_V1",
        source_kind="BAR",
        price_tick="0.1",
        quantity_step="0.001",
        min_quantity="0.001",
        max_quantity="100",
        min_notional="5",
        max_notional="10000",
        quote_step="0.01",
        contract_size="1",
        max_leverage="5",
        liquidation_fee_bps="50",
        maintenance_tiers=(
            MaintenanceTier("1000", "0.005", "0"),
            MaintenanceTier("10000", "0.01", "5"),
        ),
        mark_fidelity="REVEALED_BAR_CLOSE_PROXY",
        rule_fidelity="AVAILABLE_APPROX_SIMULATION_RULES",
        effective_virtual_time_ms=REPLAY_START_MS,
    )
    assert rule.maintenance_margin(Decimal("1000")) == Decimal("5")
    assert rule.maintenance_margin(Decimal("2000")) == Decimal("15")
    assert rule.liquidation_fee(Decimal("123.45")) == Decimal("0.62")
    assert rule.to_dict()["contract_size"] == "1"


def test_touch_or_tape_market_uses_current_reference_and_v1_stays_deferred() -> None:
    broker = _bar_broker(v2=True)
    accepted_sequence = 0
    result = broker.apply_command(
        "place_order",
        request(client_order_id="v2-market").to_dict(),
        command_id="cmd-v2-market",
        source_sequence=int(accepted_sequence),
        virtual_time_ms=REPLAY_START_MS,
    )
    assert broker.model_version == BAR_TOUCH_OR_TAPE_MODEL_VERSION
    assert len(result["fills"]) == 1
    fill = result["fills"][0]
    assert fill["reason"] == FillReason.MARKET_REVEALED_REFERENCE.value
    assert fill["source_sequence"] == accepted_sequence
    current_fill_price = fill["price"]
    broker.apply_bar(bar(0, 150))
    assert broker.fills[0].price == current_fill_price

    legacy = _bar_broker(v2=False)
    legacy_result = legacy.apply_command(
        "place_order",
        request(client_order_id="v1-market").to_dict(),
        command_id="cmd-v1-market",
        source_sequence=0,
        virtual_time_ms=REPLAY_START_MS,
    )
    assert legacy_result["fills"] == []
    assert legacy.position.quantity == "0"
    assert legacy.apply_bar(bar(0, 150)).fills[0].source_sequence == 1


def test_limit_never_backfills_before_acceptance_and_fee_role_is_stable() -> None:
    broker = _bar_broker(v2=True)
    broker.apply_bar(bar(0, 90))
    broker.apply_bar(bar(1, 100))
    resting = broker.place_order(
        request(
            client_order_id="resting",
            order_type=OrderType.LIMIT,
            limit_price="95",
        ),
        command_id="cmd-resting",
    )
    assert resting.status is OrderStatus.OPEN
    assert broker.apply_bar(bar(2, 100)).fills == ()
    touched = broker.apply_bar(bar(3, 94))
    assert touched.fills[0].liquidity is LiquidityRole.MAKER
    assert touched.fills[0].source_sequence > resting.accepted_source_sequence

    marketable = broker.place_order(
        request(
            client_order_id="marketable",
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            limit_price="93",
        ),
        command_id="cmd-marketable",
    )
    marketable_fill = next(fill for fill in broker.fills if fill.order_id == marketable.order_id)
    assert marketable_fill.liquidity is LiquidityRole.TAKER
    assert marketable_fill.reason is FillReason.LIMIT_MARKETABLE_REVEALED
    assert marketable_fill.source_sequence == marketable.accepted_source_sequence


def test_agg_resting_order_keeps_tape_volume_constraint() -> None:
    broker = _trade_broker()
    broker.apply_trade(_trade(0, price="100", quantity="1"))
    order = broker.place_order(
        request(
            client_order_id="agg-resting",
            order_type=OrderType.LIMIT,
            quantity="1",
            limit_price="99",
        ),
        command_id="cmd-agg-resting",
    )
    result = broker.apply_trade(_trade(1, price="98", quantity="0.4"))
    assert broker.model_version == AGG_TRADE_TOUCH_OR_TAPE_MODEL_VERSION
    assert result.fills[0].quantity == "0.4"
    assert result.fills[0].liquidity is LiquidityRole.MAKER
    assert broker.order(order.order_id).status is OrderStatus.PARTIALLY_FILLED


def test_v2_bar_same_root_tp_sl_keeps_adverse_conservative_order() -> None:
    broker = _bar_broker(v2=True)
    broker.place_order(request(client_order_id="entry"), command_id="cmd-entry")
    stop = broker.place_order(
        request(
            client_order_id="stop",
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            quantity="1",
            reduce_only=True,
            stop_price="99",
        ),
        command_id="cmd-stop",
    )
    take_profit = broker.place_order(
        request(
            client_order_id="take-profit",
            side=OrderSide.SELL,
            order_type=OrderType.TAKE_PROFIT_MARKET,
            quantity="1",
            reduce_only=True,
            stop_price="101",
        ),
        command_id="cmd-take-profit",
    )
    result = broker.apply_bar(bar(0, 100))
    assert result.fills[0].order_id == stop.order_id
    assert broker.order(take_profit.order_id).status is OrderStatus.CANCELED
    assert WarningCode.AMBIGUOUS_INTRABAR_WORST_CASE in {
        warning.code for warning in result.warnings
    }


async def test_contract_account_fee_revision_and_ledger_recompute_to_zero(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "contract-ledger.db")
    try:
        request_value = _sandbox_request(await _request(service))
        created = await service.training.create_run(request_value)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="phase6-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="fee-revision",
            command_type=ReplayV2CommandType.CHANGE_FEE_POLICY,
            payload={
                "maker_fee_bps": "1",
                "taker_fee_bps": "10",
                "reason": "phase6 fee golden",
            },
        )
        result = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="immediate-market",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "phase6-immediate-market",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        portfolio = result["data"]["portfolio"]
        assert portfolio["schema_version"] == "replay.training.portfolio.v2"
        assert portfolio["execution_model"] == "TOUCH_OR_TAPE_V2"
        assert portfolio["active_fee_policy"]["revision"] == 2
        assert portfolio["fills"] == []
        assert portfolio["history"]["fills_total"] == 1
        fill_page = await service.training.account_record_page(  # type: ignore[union-attr]
            run_id,
            record_type="FILLS",
            order_scope="ALL",
            track_id=None,
            cursor=None,
            limit=50,
        )
        assert fill_page["items"][-1]["fee_policy_revision"] == 2
        assert fill_page["items"][-1]["liquidity"] == "TAKER"
        assert portfolio["ledger"]["reconciliation_delta"] == "0"

        with sqlite3.connect(tmp_path / "contract-ledger.db") as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT * FROM replay_training_contract_ledger
                WHERE run_id = ? ORDER BY ledger_sequence
                """,
                (run_id,),
            ).fetchall()
            account = connection.execute(
                "SELECT ledger_tail_hash FROM replay_training_contract_account WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        previous = str(rows[0]["previous_hash"])
        cash_total = Decimal(0)
        for row in rows:
            posting = {
                "posting_id": row["posting_id"],
                "track_id": row["track_id"],
                "kind": row["kind"],
                "cash_delta": row["cash_delta"],
                "asset": row["asset"],
                "virtual_time_ms": row["virtual_time_ms"],
                "source_sequence": row["source_sequence"],
                "fidelity": row["fidelity"],
                "rule_revision": row["rule_revision"],
                "reference_type": row["reference_type"],
                "reference_id": row["reference_id"],
                "metadata": json.loads(row["metadata_json"]),
            }
            assert row["previous_hash"] == previous
            assert row["entry_hash"] == ledger_chain_hash(
                previous_hash=previous,
                ledger_sequence=int(row["ledger_sequence"]),
                posting=posting,
            )
            previous = str(row["entry_hash"])
            cash_total += Decimal(str(row["cash_delta"]))
        assert previous == account["ledger_tail_hash"]
        assert cash_total == Decimal(str(portfolio["cash_balance"]))
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_training_run_replace_batch_cancel_and_record_pages_are_strict(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "order-management-pages.db")
    try:
        created = await service.training.create_run(  # type: ignore[union-attr]
            _sandbox_request(await _request(service))
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="order-management-acquire",
        )
        placed = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="order-management-place",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "order-management-original",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": "50",
                "stop_price": None,
            },
        )
        original = placed["data"]["portfolio"]["orders"][0]
        replaced = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="order-management-replace",
            command_type=ReplayV2CommandType.REPLACE_ORDER,
            payload={
                "order_id": original["order_id"],
                "client_order_id": "order-management-replacement",
                "quantity": "2",
                "limit_price": "51",
                "stop_price": None,
            },
        )
        active = replaced["data"]["portfolio"]["orders"]
        assert len(active) == 1
        assert active[0]["client_order_id"] == "order-management-replacement"
        assert active[0]["quantity"] == "2"
        history = replaced["data"]["portfolio"]["history"]
        assert history["orders_total"] == 2
        assert history["active_orders"] == 1
        assert history["historical_orders"] == 1
        assert history["fills_total"] == 0
        assert history["ledger_entries_total"] >= 1
        assert history["page_limit_max"] == 200

        second = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="order-management-second",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "order-management-second",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": "49",
                "stop_price": None,
            },
        )
        active_ids = [
            order["order_id"] for order in second["data"]["portfolio"]["orders"]
        ]
        canceled = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="order-management-batch-cancel",
            command_type=ReplayV2CommandType.CANCEL_ORDERS,
            payload={"scope": "ORDER_IDS", "order_ids": active_ids},
        )
        assert canceled["data"]["portfolio"]["orders"] == []
        assert canceled["data"]["portfolio"]["history"]["historical_orders"] == 3

        first_page = await service.training.account_record_page(  # type: ignore[union-attr]
            run_id,
            record_type="ORDERS",
            order_scope="HISTORY",
            track_id=None,
            cursor=None,
            limit=1,
        )
        assert len(first_page["items"]) == 1
        assert first_page["total_count"] == 3
        assert isinstance(first_page["next_cursor"], str)
        second_page = await service.training.account_record_page(  # type: ignore[union-attr]
            run_id,
            record_type="ORDERS",
            order_scope="HISTORY",
            track_id=None,
            cursor=first_page["next_cursor"],
            limit=1,
        )
        assert second_page["items"][0]["order_id"] != first_page["items"][0]["order_id"]
        with pytest.raises(TrainingRunError) as mismatch:
            await service.training.account_record_page(  # type: ignore[union-attr]
                run_id,
                record_type="FILLS",
                order_scope="ALL",
                track_id=None,
                cursor=first_page["next_cursor"],
                limit=1,
            )
        assert mismatch.value.code == "REPLAY_ACCOUNT_RECORD_CURSOR_INVALID"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_historical_exact_funding_fails_closed_without_fallback(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "historical-funding-rejected.db")
    try:
        base = await _request(service)
        payload = base.to_dict()
        payload["funding_mode"] = "HISTORICAL_EXACT"
        request_value = TrainingRunCreateRequest.from_dict(payload)
        with pytest.raises(TrainingRunError) as rejected:
            await service.training.create_run(request_value)  # type: ignore[union-attr]
        assert rejected.value.code == "HISTORICAL_FUNDING_UNAVAILABLE"
        assert rejected.value.details["fallback_applied"] is False
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_sandbox_funding_boundary_and_restart_are_idempotent(tmp_path: Path) -> None:
    database = tmp_path / "funding-restart.db"
    service = await _service(database)
    run_id = ""
    try:
        request_value = _sandbox_request(
            await _request(service),
            funding_mode="SANDBOX_FIXED",
            fixed_funding_rate="0.001",
            funding_interval_ms=60_000,
        )
        created = await service.training.create_run(request_value)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="funding-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="funding-position",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "funding-position",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        before = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert before["portfolio"]["funding_cashflow"] == "0"
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="funding-before-boundary",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 1},
        )
        before_boundary = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert before_boundary["portfolio"]["funding_cashflow"] == "0"
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="funding-at-boundary",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 1},
        )
        at_boundary = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert Decimal(str(at_boundary["portfolio"]["funding_cashflow"])) < 0
        with sqlite3.connect(database) as connection:
            count_before_restart = connection.execute(
                "SELECT COUNT(*) FROM replay_training_funding_settlement WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
        assert count_before_restart == 1
    finally:
        await service.shutdown(step_timeout=1.0)

    restored = await _service(database)
    try:
        restored_session = await restored.get_session(session_id)
        assert (
            restored_session["snapshot"]["components"]["model_version"]
            == BAR_TOUCH_OR_TAPE_MODEL_VERSION
        )
        projection = await restored.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert projection["portfolio"]["ledger"]["reconciliation_delta"] == "0"
        with sqlite3.connect(database) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM replay_training_funding_settlement WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0] == count_before_restart
    finally:
        await restored.shutdown(step_timeout=1.0)


async def test_multi_market_funding_settles_once_per_track_at_global_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "multi-funding.db"
    service = await _service(database, symbols=("ETHUSDT",))
    try:
        request_value = _sandbox_request(
            await _request(service),
            funding_mode="SANDBOX_FIXED",
            fixed_funding_rate="0.001",
            funding_interval_ms=60_000,
        )
        created = await service.training.create_run(request_value)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_id = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            symbol="ETHUSDT",
            tier="FULL",
            command_id="funding-add-eth",
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            command_id="multi-funding-acquire",
        )
        market_payload = {
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
        }
        await _send(
            service,
            run_id=run_id,
            session_id=primary_id,
            command_id="funding-btc-position",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "funding-btc-position", **market_payload},
        )
        selected = await _send(
            service,
            run_id=run_id,
            session_id=primary_id,
            command_id="funding-select-eth",
            command_type=ReplayV2CommandType.SELECT_TRACK,
            payload={"track_id": "track-2", "expected_viewer_revision": 0},
        )
        secondary_id = str(selected["session_id"])
        await _send(
            service,
            run_id=run_id,
            session_id=secondary_id,
            command_id="funding-eth-position",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "funding-eth-position", **market_payload},
        )
        heartbeat_sessions: list[str] = []
        original_heartbeat = service.heartbeat

        async def observed_heartbeat(
            session_id: str,
            client_instance_id: str,
            **kwargs,
        ) -> None:
            heartbeat_sessions.append(session_id)
            await original_heartbeat(session_id, client_instance_id, **kwargs)

        monkeypatch.setattr(service, "heartbeat", observed_heartbeat)
        assert service.training is not None
        original_multi_track_control = service.training._ordered_playback._execute_multi_track_control
        expire_before_step = True

        async def expire_after_cursor_validation(**kwargs):
            nonlocal expire_before_step
            command = kwargs["command"]
            if expire_before_step and command.type is ReplayV2CommandType.STEP_BASE:
                expire_before_step = False
                for adapter_session_id in (primary_id, secondary_id):
                    actor = service._sessions[adapter_session_id].actor
                    actor._controller_deadline_wall = actor._read_wall() - 1
            return await original_multi_track_control(**kwargs)

        monkeypatch.setattr(
            service.training._ordered_playback,
            "_execute_multi_track_control",
            expire_after_cursor_validation,
        )
        for index in range(2):
            await _send(
                service,
                run_id=run_id,
                session_id=secondary_id,
                command_id=f"multi-funding-step-{index}",
                command_type=ReplayV2CommandType.STEP_BASE,
                payload={"count": 1},
            )
        assert set(heartbeat_sessions) == {primary_id, secondary_id}
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert Decimal(str(projection["portfolio"]["funding_cashflow"])) < 0
        with sqlite3.connect(database) as connection:
            settlements = connection.execute(
                """
                SELECT track_id, settlement_time_ms
                FROM replay_training_funding_settlement
                WHERE run_id = ? ORDER BY track_id
                """,
                (run_id,),
            ).fetchall()
        assert [row[0] for row in settlements] == ["track-1", "track-2"]
        assert settlements[0][1] == settlements[1][1]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_isolated_margin_requires_allocation_and_releases_when_flat(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "isolated.db")
    try:
        request_value = _sandbox_request(
            await _request(service),
            margin_mode="ISOLATED",
        )
        created = await service.training.create_run(request_value)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="isolated-acquire",
        )
        with pytest.raises(TrainingRunError) as missing:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="isolated-without-allocation",
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={
                    "client_order_id": "isolated-without-allocation",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
            )
        assert missing.value.code == "ISOLATED_MARGIN_REQUIRED"
        allocated = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="isolated-allocation",
            command_type=ReplayV2CommandType.ALLOCATE_ISOLATED_MARGIN,
            payload={
                "track_id": "track-1",
                "position_side": None,
                "amount": "1000",
            },
        )
        assert allocated["data"]["portfolio"]["isolated_allocations"] == {
            "track-1": "1000"
        }
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="isolated-entry",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "isolated-entry",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        closed = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="isolated-close",
            command_type=ReplayV2CommandType.CLOSE_POSITION,
            payload={"quantity": None},
        )
        assert closed["data"]["portfolio"]["isolated_allocations"] == {}
        assert closed["data"]["portfolio"]["ledger"]["entries"] == []
        ledger_page = await service.training.account_record_page(  # type: ignore[union-attr]
            run_id,
            record_type="LEDGER",
            order_scope="ALL",
            track_id=None,
            cursor=None,
            limit=200,
        )
        kinds = [item["kind"] for item in ledger_page["items"]]
        assert "MARGIN_ALLOCATION" in kinds
        assert "MARGIN_RELEASE" in kinds
    finally:
        await service.shutdown(step_timeout=1.0)


async def _risk_service(
    path: Path,
    *,
    symbols: tuple[str, ...] = ("BTCUSDT",),
    bar_prices: list[str] | None = None,
    leading_bars: int = 0,
    now_ms: int = NOW_MS,
    event_buffer_size: int | None = None,
    settings_overrides: dict | None = None,
) -> ReplayService:
    repository = ImmutableReplayHistoryFake()
    prices = bar_prices or (
        ["100", "101", "102", "103", "104", "50"] + ["50"] * 14
    )
    rows = [
        make_bar(START_MS + (index - leading_bars) * INTERVAL_MS, price=price)
        for index, price in enumerate(prices)
    ]
    for market_type in ("spot", "futures"):
        for symbol in symbols:
            repository.add_rows(
                FixtureIdentity("binance", market_type, symbol),
                "1m",
                rows,
            )
    service = ReplayService(
        settings=replace(
            replay_settings(path),
            replay_historical_book_enabled=True,
            replay_historical_book_max_archive_bytes=64 * 1024 * 1024,
            **(settings_overrides or {}),
            **(
                {}
                if event_buffer_size is None
                else {"event_buffer_size": event_buffer_size}
            ),
        ),
        store=ReplaySQLiteStore(path, now_ms=lambda: now_ms),
        repository=repository,
        now_ms=lambda: now_ms,
        session_id_factory=SessionIdFactory("risk-adapter"),
        training_run_id_factory=SessionIdFactory("risk-run"),
        native_intervals=lambda _identity: ("1m",),
    )
    await service.start()
    assert service.training is not None
    return service


@pytest.mark.parametrize(
    ("secondary_side", "crash_price", "breached"),
    [("BUY", "23", False), ("SELL", "53", True)],
    ids=("warm-profit", "warm-loss"),
)
async def test_cross_liquidation_counts_closed_warm_track_cash(
    tmp_path, monkeypatch, secondary_side, crash_price, breached
) -> None:
    from app.replay.training.persistence.liquidation import liquidation_risk_state
    from app.replay.training.tape_phases import TapeRiskBoundary, require_safe_prices

    prices = ["100", "101", "102", "103", "104", "125", crash_price] + [crash_price] * 13
    service = await _risk_service(
        tmp_path / "warm-cash.db", symbols=("BTCUSDT", "ETHUSDT"), bar_prices=prices,
    )
    try:
        created = await service.training.create_run(
            _sandbox_request(await _request(service), initial_equity="100")
        )
        run = created["run"]["run_id"]
        primary = session = created["run"]["adapter_session_id"]

        async def send(cid, kind, payload):
            return await _send(
                service, run_id=run, session_id=session, command_id=cid,
                command_type=kind, payload=payload,
            )

        await _acquire(service, run_id=run, selected_session_id=primary, command_id="acquire")
        await _add_track(service, run_id=run, selected_session_id=primary,
                         symbol="ETHUSDT", tier="WARM", command_id="add-eth")
        selected = await send(
            "select-eth", ReplayV2CommandType.SELECT_TRACK,
            {"track_id": "track-2", "expected_viewer_revision": 0},
        )
        session = selected["session_id"]
        await send(
            "open-eth", ReplayV2CommandType.EXECUTE_POSITION_INTENT,
            {"intent": "OPEN", "side": secondary_side, "quantity": "2", "leverage": "3"},
        )
        await send("move-eth", ReplayV2CommandType.STEP_BASE, {"count": 2})
        await send("close-eth", ReplayV2CommandType.CLOSE_POSITION, {"quantity": None})
        await send(
            "select-btc", ReplayV2CommandType.SELECT_TRACK,
            {"track_id": "track-1", "expected_viewer_revision": 1},
        )
        session = primary
        await send(
            "open-btc", ReplayV2CommandType.EXECUTE_POSITION_INTENT,
            {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"},
        )
        projection = await service.training.get_market_tracks(run)
        assert projection["tracks"][1]["subscription_tier"] == "WARM"

        def envelope(connection):
            try:
                require_safe_prices(
                    service.training.store, connection, run,
                    {"track-1": [str(Decimal(crash_price) + Decimal("0.5"))]},
                )
            except TapeRiskBoundary:
                return False
            return True

        fast_safe = await service.store.run_extension_read(envelope)
        assert fast_safe is not breached

        async def defer(*args, **kwargs):
            pass

        with monkeypatch.context() as deferred:
            deferred.setattr(service.training._ordered_playback, "_reconcile_liquidations", defer)
            await send("drop-btc", ReplayV2CommandType.STEP_BASE, {"count": 1})
        portfolio = (await service.training.get_market_tracks(run))["portfolio"]
        cases = await service.training.store.pending_liquidations(run)
        assert bool(cases) is not fast_safe
        equity = await service.store.run_extension_read(
            lambda c: c.execute(
                "SELECT current_equity FROM replay_training_run WHERE run_id=?", (run,)
            ).fetchone()[0]
        )
        assert equity == portfolio["equity"]
        risk = await service.store.run_extension_read(
            lambda c: liquidation_risk_state(c, run_id=run)
        )
        assert risk["equity"] == Decimal(equity)
        assert risk["breached"] is breached
        if breached:
            assert cases[0]["account_equity_before"] == equity
            await service.training._ordered_playback._reconcile_liquidations(
                run_id=run, client_instance_id="phase5-browser", command_id="settle-drop",
            )
            final = (await service.training.get_market_tracks(run))["portfolio"]
            assert final["liquidations"][0]["state"] == "COMPLETED"
            assert final["positions"] == []
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("completion_fits", [True, False])
async def test_simulated_liquidation_closes_normally_and_stays_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completion_fits: bool,
) -> None:
    database = tmp_path / "liquidation.db"
    service = await _risk_service(database)
    try:
        request_value = _sandbox_request(
            await _request(service),
            initial_equity="100",
        )
        created = await service.training.create_run(request_value)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="risk-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="risk-entry",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "risk-entry",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "2.5",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="risk-before-crash",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 1},
        )
        async def crash():
            return await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="risk-crash",
                command_type=ReplayV2CommandType.STEP_BASE,
                payload={"count": 1},
            )

        if not completion_fits:
            complete = service.training.store.commit_liquidation_complete

            async def complete_at_capacity(**kwargs):
                # Leave room for the close but not for its completion frame.
                with sqlite3.connect(database) as connection:
                    event_count = connection.execute(
                        "SELECT COUNT(*) FROM replay_review_timeline_event WHERE run_id = ?", (run_id,),
                    ).fetchone()[0]
                with monkeypatch.context() as patch:
                    patch.setattr(review, "REVIEW_CRITICAL_EVENT_LIMIT", event_count)
                    await complete(**kwargs)

            monkeypatch.setattr(service.training.store, "commit_liquidation_complete", complete_at_capacity)
            with pytest.raises(TrainingRunError) as failed:
                await crash()
            assert failed.value.code == "LIQUIDATION_EXECUTION_FAILED"
            assert failed.value.details["reason"] == "REVIEW_TIMELINE_BUDGET_EXCEEDED"
        else:
            crashed = await crash()
            assert crashed["data"]["simulated_account_liquidations"] == 1

        results = await service.training.training_results(run_id, limit=10)
        (trade,) = results["items"]
        assert trade["review_event_id"] is not None
        frame = await service.training.start_review(run_id, event_id=trade["review_event_id"])
        selected = next(item for item in frame["events"] if item["event_id"] == trade["review_event_id"])
        assert selected["category"] == ("LIQUIDATION" if completion_fits else "FILL")
        assert frame["projection"]["fills"][-1]["fill_id"] == trade["fill_id"]
        if not completion_fits:
            return
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        portfolio = projection["portfolio"]
        assert portfolio["status"] == "BANKRUPT"
        assert portfolio["positions"] == []
        assert portfolio["ledger"]["reconciliation_delta"] == "0"
        assert len(portfolio["liquidations"]) == 1
        event = portfolio["liquidations"][0]
        assert event["state"] == "COMPLETED"
        assert len(event["legs"]) == 1
        assert any(
            step["step_type"] == "FULL_LIQUIDATION" and step["orders"]
            for step in event["steps"]
        )
        assert event["reason"] == "MAINTENANCE_MARGIN_BREACH"
        assert event["fidelity"] == "REVEALED_BAR_CLOSE_PROXY"
        assert portfolio["equity"] == portfolio["cash_balance"]
        assert portfolio["fidelity"]["liquidation"] == (
            "AVAILABLE_APPROX_SIMULATED_ACCOUNT"
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_cross_hedge_liquidation_closes_and_records_each_leg(
    tmp_path: Path,
) -> None:
    service = await _risk_service(tmp_path / "hedge-liquidation.db")
    try:
        request_value = replace(
            _sandbox_request(
                await _request(service),
                initial_equity="100",
            ),
            market_type="futures",
        )
        request_value = await prepare_hedge_request(
            service,
            request_value,
            root=tmp_path,
            prefix="phase3-hedge-risk",
            mark_prices=["104", "50"] + ["50"] * 11,
        )
        created = await service.training.create_run(  # type: ignore[union-attr]
            request_value
        )
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="hedge-risk-acquire",
        )
        for side, position_side, quantity in (
            ("BUY", "LONG", "2.4"),
            ("SELL", "SHORT", "0.4"),
        ):
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id=f"hedge-risk-entry-{position_side.lower()}",
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={
                    "client_order_id": f"hedge-risk-entry-{position_side.lower()}",
                    "side": side,
                    "position_side": position_side,
                    "order_type": "MARKET",
                    "quantity": quantity,
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
            )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="hedge-risk-before-crash",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 1},
        )
        crashed = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="hedge-risk-crash",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 1},
        )
        assert [
            item["event_phase"] for item in crashed["data"]["stable_order"]
        ] == [30, 40, 20]
        portfolio = (
            await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        )["portfolio"]
        assert portfolio["positions"] == []
        events = portfolio["liquidations"]
        assert len(events) == 1
        event = events[0]
        assert event["state"] == "COMPLETED"
        assert {
            (leg["position_side"], leg["trigger_quantity"])
            for leg in event["legs"]
        } == {("LONG", "2.4"), ("SHORT", "0.4")}
        close_orders = [
            order
            for step in event["steps"]
            if step["step_type"] == "FULL_LIQUIDATION"
            for order in step["orders"]
        ]
        assert len(close_orders) == 2
        assert {order["liquidation_leg_id"] for order in close_orders} == {
            leg["liquidation_leg_id"] for leg in event["legs"]
        }
        review = await service.training.start_review(  # type: ignore[union-attr]
            run_id,
            event_id=None,
        )
        forked = await service.training.fork_run(  # type: ignore[union-attr]
            run_id,
            event_id=str(review["selected_event_id"]),
        )
        child_run_id = str(forked["run"]["run_id"])
        child_portfolio = (
            await service.training.get_market_tracks(child_run_id)  # type: ignore[union-attr]
        )["portfolio"]
        assert child_portfolio["positions"] == []
        child_events = child_portfolio["liquidations"]
        assert len(child_events) == 1
        assert child_events[0]["run_id"] == child_run_id
        assert {
            key: child_events[0][key]
            for key in ("case_id", "state", "reason", "component_hash")
        } == {
            key: event[key]
            for key in ("case_id", "state", "reason", "component_hash")
        }
        assert [
            (leg["position_side"], leg["trigger_quantity"], leg["component_hash"])
            for leg in child_events[0]["legs"]
        ] == [
            (leg["position_side"], leg["trigger_quantity"], leg["component_hash"])
            for leg in event["legs"]
        ]
        assert {
            (leg["position_side"], leg["absolute_quantity"])
            for leg in child_portfolio["hedge_state"]["position_legs"]
        } == {("LONG", "0"), ("SHORT", "0")}
        assert child_portfolio["hedge_state"]["state_hash"].startswith("sha256:")
    finally:
        await service.shutdown(step_timeout=1.0)
