from __future__ import annotations

import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from app.replay.training.models import (
    ReplayV2CommandType,
    TrainingCursor,
)
from tests.fixtures.replay.hedge_input_fakes import prepare_hedge_request
from tests.test_replay_v2_training_phase5 import _acquire, _add_track, _command, _request, _service
from tests.test_replay_v2_training_phase6 import _risk_service, _sandbox_request, _send


pytestmark = pytest.mark.anyio


async def test_training_results_summary_does_not_follow_the_selected_market(tmp_path):
    service = await _service(tmp_path / "multi-results.db")
    try:
        created = await service.training.create_run(await _request(service))
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")
        await _add_track(service, run_id=run, selected_session_id=session,
                         symbol="ETHUSDT", tier="FULL", command_id="add-eth")

        async def send(cid, kind, payload):
            return await _send(service, run_id=run, session_id=session, command_id=cid,
                               command_type=kind, payload=payload)

        for j, side in enumerate(("BUY", "SELL")):
            if j:
                selected = await send("select-eth", mode.SELECT_TRACK,
                                      {"track_id": "track-2", "expected_viewer_revision": 0})
                session = selected["session_id"]
            await send(f"open-{j}", mode.EXECUTE_POSITION_INTENT,
                       {"intent": "OPEN", "side": side, "quantity": "1", "leverage": "3"})
            await send(f"step-{j}", mode.STEP_BASE, {"count": 2})
            await send(f"close-{j}", mode.CLOSE_POSITION, {"quantity": None})
        eth = await service.training.training_results(run, limit=2)
        await send("select-btc", mode.SELECT_TRACK,
                   {"track_id": "track-1", "expected_viewer_revision": 1})
        btc = await service.training.training_results(run, limit=1)

        summary = eth["summary"]
        assert btc["summary"] == summary
        assert btc["truncated"] is True
        assert summary["max_drawdown"] is None
        assert summary["trade_count"] == 2
        assert summary["win_rate"] == "0.5"
        pnls = sorted(Decimal(item["gross_realized_pnl"]) for item in eth["items"])
        assert pnls[0] < 0 < pnls[1]
        assert Decimal(summary["average_win"]) == pnls[1]
        assert Decimal(summary["average_loss"]) == pnls[0]
        assert Decimal(summary["profit_factor"]).quantize(Decimal("0.000001")) == (
            pnls[1] / -pnls[0]
        ).quantize(Decimal("0.000001"))
        portfolio = (await service.training.get_market_tracks(run))["portfolio"]
        assert summary["fees_paid"] == portfolio["fees_paid"]
        assert Decimal(summary["gross_realized_pnl"]) == sum(pnls)
        assert Decimal(summary["net_realized_pnl"]) == sum(pnls) - Decimal(summary["fees_paid"])
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("change_fee", [False, True])
async def test_single_market_training_results_use_configured_fees(tmp_path, change_fee):
    service = await _service(tmp_path / "results-fees.db")
    try:
        created = await service.training.create_run(_sandbox_request(await _request(service)))
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")

        async def send(cid, kind, payload):
            return await _send(service, run_id=run, session_id=session, command_id=cid,
                               command_type=kind, payload=payload)

        if change_fee:
            await send("fees", mode.CHANGE_FEE_POLICY, {
                "maker_fee_bps": "4", "taker_fee_bps": "10", "reason": "new fee schedule",
            })
        for cid in ("open", "still-open"):
            await send(cid, mode.EXECUTE_POSITION_INTENT,
                       {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"})
            if cid == "open":
                await send("step", mode.STEP_BASE, {"count": 2})
                await send("close", mode.CLOSE_POSITION, {"quantity": None})

        report = (await service.report(session))["report"]
        summary = (await service.training.training_results(run, limit=100))["summary"]
        portfolio = (await service.training.get_market_tracks(run))["portfolio"]
        assert len(report["fills"]) == 3
        assert summary["trade_count"] == 1
        assert summary["max_drawdown"] == report["max_drawdown"]
        assert summary["gross_realized_pnl"] == report["realized_pnl"]
        assert Decimal(summary["fees_paid"]) == Decimal(portfolio["fees_paid"])
        assert Decimal(summary["net_realized_pnl"]) == (
            Decimal(report["realized_pnl"]) - Decimal(portfolio["fees_paid"])
        )
        if change_fee:
            assert Decimal(summary["fees_paid"]) > Decimal(report["fees_paid"])
        else:
            assert summary["fees_paid"] == report["fees_paid"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_training_results_read_fees_from_the_same_snapshot_as_trades(tmp_path, monkeypatch):
    database = tmp_path / "results-snapshot.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(await _request(service))
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        await _send(
            service, run_id=run, session_id=session, command_id="open",
            command_type=ReplayV2CommandType.EXECUTE_POSITION_INTENT,
            payload={"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"},
        )
        initial = (await service.training.training_results(run, limit=1))["summary"]["fees_paid"]
        original = service.store.run_extension_read
        changed = False

        def update_after_rows(statement):
            nonlocal changed
            if "SELECT configured_fee FROM replay_training_contract_fill" in statement:
                with sqlite3.connect(database) as writer:
                    writer.execute(
                        "UPDATE replay_training_contract_fill SET configured_fee='1' WHERE run_id=?",
                        (run,),
                    )
                changed = True

        async def observe(operation):
            def read(connection):
                connection.set_trace_callback(update_after_rows)
                try:
                    return operation(connection)
                finally:
                    connection.set_trace_callback(None)

            return await original(read)

        with monkeypatch.context() as patch:
            patch.setattr(service.store, "run_extension_read", observe)
            result = await service.training.training_results(run, limit=1)
        assert changed
        assert result["summary"]["fees_paid"] == initial
        assert (await service.training.training_results(run, limit=1))["summary"]["fees_paid"] == "1"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_hedge_legs_are_projected_as_two_independent_trade_results(
    tmp_path: Path,
) -> None:
    service = await _risk_service(tmp_path / "p2-hedge-training-results.db")
    try:
        request = await prepare_hedge_request(
            service,
            replace(await _request(service), market_type="futures"),
            root=tmp_path,
            prefix="p2-training-results",
        )
        created = await service.training.create_run(request)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])

        for command_id, side, position_side in (
            ("open-long", "BUY", "LONG"),
            ("open-short", "SELL", "SHORT"),
        ):
            session = await service.get_session(session_id)
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    command_id,
                    ReplayV2CommandType.PLACE_ORDER,
                    session,
                    {
                        "client_order_id": command_id,
                        "side": side,
                        "position_side": position_side,
                        "order_type": "MARKET",
                        "quantity": "1",
                        "reduce_only": False,
                        "limit_price": None,
                        "stop_price": None,
                        "leverage": "2",
                    },
                ),
            )

        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "advance-hedge-entries",
                ReplayV2CommandType.STEP_BASE,
                session,
                {"count": 2},
            ),
        )
        session = await service.get_session(session_id)
        position = session["snapshot"]["components"]["position"]
        assert position["position_mode"] == "HEDGE"
        assert Decimal(str(position["long"]["quantity"])) > 0
        assert Decimal(str(position["short"]["quantity"])) < 0

        for command_id, position_side in (
            ("close-long", "LONG"),
            ("close-short", "SHORT"),
        ):
            session = await service.get_session(session_id)
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    command_id,
                    ReplayV2CommandType.CLOSE_POSITION,
                    session,
                    {"quantity": None, "position_side": position_side},
                ),
            )

        results = await service.training.training_results(run_id, limit=100)  # type: ignore[union-attr]
        assert results["summary"]["trade_count"] == 2
        assert {item["position_side"] for item in results["items"]} == {"BUY", "SELL"}
        with sqlite3.connect(tmp_path / "p2-hedge-training-results.db") as connection:
            projected_track_ids = {
                str(row[0])
                for row in connection.execute(
                    """
                    SELECT track_id FROM replay_training_trade_projection
                    WHERE run_id = ?
                    """,
                    (run_id,),
                )
            }
        assert projected_track_ids == {"track-1#LONG", "track-1#SHORT"}
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_trade_plan_is_sized_logged_and_projected_into_training_results(
    tmp_path: Path,
) -> None:
    database = tmp_path / "p2-training-results.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        snapshot = session["snapshot"]
        cursor = snapshot["cursor"]
        mark = Decimal(str(snapshot["components"]["position"]["mark_price"]))
        draft = {
            "sizing_mode": "RISK_AMOUNT",
            "risk_amount": "10",
            "risk_percent": None,
            "invalidation_price": format(mark - Decimal("10"), "f"),
            "target_price": format(mark + Decimal("20"), "f"),
            "reason": "breakout retest with a fixed invalidation",
        }
        order = {
            "client_order_id": "planned-entry",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
            "leverage": "3",
        }
        preview = await service.training.preview_order(  # type: ignore[union-attr]
            run_id,
            expected_revision=int(snapshot["revision"]),
            expected_cursor=TrainingCursor(
                virtual_time_ms=int(cursor["virtual_time_ms"]),
                source_sequence=int(cursor["source_sequence"]),
                revision=int(snapshot["revision"]),
            ),
            position_intent="OPEN",
            order=order,
            trade_plan=draft,
        )
        assert preview["schema_version"] == "replay.order-preview.v2"
        plan = preview["trade_plan"]
        assert isinstance(plan, dict)
        assert Decimal(str(plan["quantity"])) > 0
        assert plan["risk_amount"] == "10"

        placed = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "planned-place",
                ReplayV2CommandType.PLACE_ORDER,
                session,
                {
                    **order,
                    "quantity": plan["quantity"],
                    "trade_plan": draft,
                },
            ),
        )
        assert placed["data"]["orders"][0]["client_order_id"] == "planned-entry"

        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "advance-planned-position",
                ReplayV2CommandType.STEP_BASE,
                session,
                {"count": 2},
            ),
        )
        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "close-planned-position",
                ReplayV2CommandType.CLOSE_POSITION,
                session,
                {"quantity": None},
            ),
        )

        results = await service.training.training_results(run_id, limit=100)  # type: ignore[union-attr]
        assert results["summary"]["trade_count"] == 1
        assert results["summary"]["planned_trade_count"] == 1
        item = results["items"][0]
        assert Decimal(str(item["initial_risk_amount"])) == (
            Decimal(str(plan["risk_per_unit"])) * Decimal(str(plan["quantity"]))
        )
        assert Decimal(str(item["initial_risk_amount"])) <= Decimal("10")
        assert item["r_multiple"] is not None
        assert Decimal(str(item["mae"])) <= 0
        assert Decimal(str(item["mfe"])) >= 0
        assert int(item["holding_duration_ms"]) > 0
        assert item["review_event_id"] is not None
        assert item["settlement_asset"] == "USDT"
        assert item["plans"][0]["reason"] == draft["reason"]
        assert Decimal(str(results["summary"]["fees_paid"])) > 0
        assert Decimal(str(results["summary"]["net_realized_pnl"])) == (
            Decimal(str(results["summary"]["gross_realized_pnl"]))
            - Decimal(str(results["summary"]["fees_paid"]))
        )

        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                """
                SELECT plan_hash, previous_plan_hash, plan_json
                FROM replay_training_trade_plan WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            assert row is not None
            assert str(row["plan_hash"]).startswith("sha256:")
            assert str(row["previous_plan_hash"]) == "sha256:" + ("0" * 64)
            assert "breakout retest" in str(row["plan_json"])
            connection.execute(
                """
                UPDATE replay_training_trade_plan SET reason = 'tampered'
                WHERE run_id = ?
                """,
                (run_id,),
            )
            connection.commit()
        with pytest.raises(Exception, match="hash chain verification failed"):
            await service.training.training_results(run_id, limit=100)  # type: ignore[union-attr]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_account_risk_percent_preview_rejects_wrong_price_side(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "p2-plan-validation.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        snapshot = session["snapshot"]
        cursor = snapshot["cursor"]
        mark = Decimal(str(snapshot["components"]["position"]["mark_price"]))
        with pytest.raises(Exception, match="bracket entry"):
            await service.training.preview_order(  # type: ignore[union-attr]
                run_id,
                expected_revision=int(snapshot["revision"]),
                expected_cursor=TrainingCursor(
                    virtual_time_ms=int(cursor["virtual_time_ms"]),
                    source_sequence=int(cursor["source_sequence"]),
                    revision=int(snapshot["revision"]),
                ),
                position_intent="OPEN",
                order={
                    "client_order_id": "bad-plan",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
                trade_plan={
                    "sizing_mode": "ACCOUNT_RISK_PERCENT",
                    "risk_amount": None,
                    "risk_percent": "1",
                    "invalidation_price": format(mark + Decimal("1"), "f"),
                    "target_price": format(mark + Decimal("2"), "f"),
                    "reason": "invalid long stop",
                },
            )
    finally:
        await service.shutdown(step_timeout=1.0)
