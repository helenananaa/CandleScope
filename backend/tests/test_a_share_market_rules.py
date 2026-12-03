"""ADR-DATA-002 D2h: A-share lots, costs and T+1 on spot cash bar runs."""
from __future__ import annotations

import time
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from app.backtest.errors import BacktestError
from app.backtest.quick_presets import quick_preset_for_dataset
from app.data_engine.history.exchange_date_calendar import CN_A_SHARE_DAILY_CALENDAR_ID
from app.local_data.service import LocalDatasetService
from app.market_dataset.snapshot import MarketDatasetError, MarketEvent
from app.simulation.a_share_rules import AShareCashAccount, listing_board, session_day, stamp_duty_bps
from app.simulation.execution_realism import BAR_PATH_SCENARIO, EXECUTION_REALISM_V2
from app.simulation.kernel import SimulationKernel
from tests.test_imported_trading_calendar import DAY_MS, _import, _start_runtime, _trading_days, _write_csv


def _day(value: str) -> int:
    return (date.fromisoformat(value) - date(1970, 1, 1)).days


def _kernel(**overrides) -> SimulationKernel:
    values = dict(account_model="SPOT_CASH_V1", market_rules="CN_A_SHARE_V1", initial_balance=D("1000000"),
                  slippage_bps=D("0"), taker_fee_bps=D("2.5"), maker_fee_bps=D("2.5"),
                  execution_model_revision=EXECUTION_REALISM_V2, participation_rate=D("1"),
                  bar_path_scenario=BAR_PATH_SCENARIO)
    return SimulationKernel(**{**values, **overrides})


def _bar(sequence: int, day: str, price: str = "10", *, hour: int = 0) -> MarketEvent:
    return MarketEvent(sequence=sequence, event_time_ms=_day(day) * DAY_MS + hour * 3_600_000, role="BARS",
                       payload={"open": price, "close": price, "high": price, "low": price, "volume": "1000000"})


def _market(side: str, qty: str) -> dict:
    return {"side": side, "type": "MARKET", "qty": qty}


def test_commission_has_a_minimum_and_stamp_duty_follows_the_trade_date() -> None:
    account = AShareCashAccount(quote_balance=D("1000000"))
    small = account.fill_fee(side="BUY", price=D("10"), qty=D("100"), commission_bps=D("2.5"), day=_day("2024-03-01"))
    assert small == D("5")
    assert account.fill_fee(side="BUY", price=D("10"), qty=D("100"), commission_bps=D("0"), day=_day("2024-03-01")) == 0
    # 2007-06: 0.3% on buys and sells; 2015: sells only at 0.1%; 2024: sells at 0.05%.
    assert stamp_duty_bps(_day("2007-06-01"), "BUY") == D("30")
    assert stamp_duty_bps(_day("2015-06-01"), "BUY") == 0
    assert stamp_duty_bps(_day("2015-06-01"), "SELL") == D("10")
    assert stamp_duty_bps(_day("2023-08-25"), "SELL") == D("10")
    assert stamp_duty_bps(_day("2023-08-28"), "SELL") == D("5")
    big_sell = account.fill_fee(side="SELL", price=D("100"), qty=D("10000"), commission_bps=D("2.5"),
                                day=_day("2024-03-01"))
    assert big_sell == D("250") + D("500")


def test_orders_and_holdings_are_whole_lots() -> None:
    engine = _kernel()
    assert engine.account.step == 100  # host sizing floors to whole lots
    events = (_bar(1, "2024-03-01"), _bar(2, "2024-03-04"), _bar(3, "2024-03-05"), _bar(4, "2024-03-06"))
    intents = {1: [_market("BUY", "150"), _market("BUY", "300")], 3: [_market("SELL", "50")]}
    engine.run(events, lambda _, event: intents.get(event.sequence, []))
    assert [row["reason"] for row in engine.rejected] == ["QTY_STEP_MISMATCH", "QTY_STEP_MISMATCH"]
    assert engine.account.position_qty == 300


def test_a_partial_fill_rounds_down_to_whole_lots() -> None:
    engine = _kernel(participation_rate=D("0.00025"))  # 250 shares of the 1,000,000 volume
    events = (_bar(1, "2024-03-01"), _bar(2, "2024-03-04"), _bar(3, "2024-03-05"))
    engine.run(events, lambda _, event: [_market("BUY", "300")] if event.sequence == 1 else [])
    assert [fill.qty for fill in engine.fills] == [200, 100]
    # The order's fills share one ¥5 minimum: ¥3,000 at 2.5 bps is ¥0.75.
    assert [fill.fee for fill in engine.fills] == [D("5"), D("0")]
    assert engine.account.order_commission == {}  # the filled order leaves no commission state


def test_an_order_that_ends_part_filled_leaves_no_commission_state() -> None:
    engine = _kernel(participation_rate=D("0.00025"))  # fills 200 of 300; the rest is cancelled at the end
    engine.run((_bar(1, "2024-03-01"), _bar(2, "2024-03-04")),
               lambda _, event: [_market("BUY", "300")] if event.sequence == 1 else [])
    assert [fill.qty for fill in engine.fills] == [200]
    assert len(engine.account.order_commission) == 1  # the partly filled order is still live
    engine.finalize_orders()
    # The report and a checkpoint read the same account, with or without a checkpoint before them.
    assert engine.account.order_commission == {}
    assert engine.snapshot()["account"]["order_commission"] == {}


def test_the_planner_refuses_orders_below_the_board_minimum_before_risk_counts_them() -> None:
    from app.backtest.host_bar import _planning_context
    from app.backtest.strategy.host_planner import HostOrderPlanner
    context = _planning_context(_kernel(market_board="STAR"), _bar(1, "2024-03-01"))
    planner = HostOrderPlanner({"sizing_policy": "FIXED_QTY_V1", "fixed_qty": "200", "max_active_orders": "1"})
    plan = planner.plan({"kind": "ORDER_INTENT", "payload": {"intents": [
        {"side": "BUY", "type": "MARKET", "qty": "100"}, {"side": "BUY", "type": "MARKET", "qty": "200"}]}},
        current_position=D("0"), context=context)
    # The 100-share STAR buy is refused as a rule; the 200-share buy still fits the one active order.
    assert [intent["qty"] for intent in plan] == ["200"]
    assert [(row["reason_code"], row["rule_revision"]) for row in planner.rejections] == [("MIN_QTY", "CN_A_SHARE_V1")]


def test_shares_bought_today_sell_from_the_next_trading_day() -> None:
    engine = _kernel()
    # Two bars on 2024-03-04: the buy fills on the first, the sell is eligible on the second.
    events = (_bar(1, "2024-03-01"), _bar(2, "2024-03-04"), _bar(3, "2024-03-04", hour=4),
              _bar(4, "2024-03-05"))
    intents = {1: [_market("BUY", "100")], 2: [_market("SELL", "100")]}
    engine.run(events, lambda _, event: intents.get(event.sequence, []))
    assert [(fill.side, fill.sequence) for fill in engine.fills] == [("BUY", 2), ("SELL", 4)]
    assert not engine.rejected


def test_a_share_bracket_with_pending_buy_still_observes_lots_and_t_plus_one():
    from dataclasses import replace

    engine = _kernel()
    events = (_bar(1, "2024-03-01"), _bar(2, "2024-03-04"),
              _bar(3, "2024-03-04", "9", hour=4), _bar(4, "2024-03-05", "9"), _bar(5, "2024-03-06", "9"))
    events = (*events[:3], replace(events[3], payload={**events[3].payload, "volume": "99"}), events[4])
    bracket = [_market("BUY", "100"),
               {"side": "SELL", "qty": "100", "type": "STOP", "stop_price": "9", "reduce_only": True}]
    engine.run(events, lambda _, event: bracket if event.sequence == 1 else [])
    assert not engine.rejected
    assert [(fill.side, fill.sequence, fill.qty) for fill in engine.fills] == [
        ("BUY", 2, D(100)), ("SELL", 5, D(100)),
    ]


def test_earlier_shares_stay_sellable_on_a_day_with_a_new_buy() -> None:
    engine = _kernel()
    events = (_bar(1, "2024-03-01"), _bar(2, "2024-03-04"), _bar(3, "2024-03-05"),
              _bar(4, "2024-03-05", hour=4), _bar(5, "2024-03-06"))
    intents = {1: [_market("BUY", "100")], 2: [_market("BUY", "100")], 3: [_market("SELL", "100"), _market("SELL", "100")]}
    engine.run(events, lambda _, event: intents.get(event.sequence, []))
    # One sell uses the 03-04 shares on 03-05; the other waits for 03-06.
    assert [(fill.side, fill.sequence) for fill in engine.fills] == [
        ("BUY", 2), ("BUY", 3), ("SELL", 4), ("SELL", 5)]


def test_checkpoints_keep_the_t_plus_one_state() -> None:
    engine = _kernel()
    engine.run((_bar(1, "2024-03-01"), _bar(2, "2024-03-04")),
               lambda _, event: [_market("BUY", "100")] if event.sequence == 1 else [])
    snapshot = engine.snapshot()
    restored = _kernel()
    restored.restore(snapshot)
    assert restored.account.sellable(_day("2024-03-04")) == 0
    assert restored.account.sellable(_day("2024-03-05")) == 100
    plain = _kernel(market_rules=None)
    with pytest.raises(MarketDatasetError) as error:
        plain.restore(snapshot)
    assert error.value.code == "CHECKPOINT_CORRUPT"


@pytest.mark.parametrize("account_model", ["LINEAR_PERP_ONE_WAY_V1", "LINEAR_PERP_ONE_WAY_V2"])
def test_market_rules_need_a_spot_cash_account(account_model) -> None:
    with pytest.raises(MarketDatasetError) as error:
        _kernel(account_model=account_model)
    assert error.value.code == "FIDELITY_UNSUPPORTED"


def test_the_preset_follows_the_dataset_calendar() -> None:
    preset = quick_preset_for_dataset("spot", CN_A_SHARE_DAILY_CALENDAR_ID, None, "SH600519")
    assert (preset["id"], preset["market_rules"], preset["fee_bps"]) == ("CN_A_SHARE_STANDARD_V1", "CN_A_SHARE_V1", "2.5")
    assert quick_preset_for_dataset("spot", CN_A_SHARE_DAILY_CALENDAR_ID, "CNY", "SH600519")["id"] == "CN_A_SHARE_STANDARD_V1"
    assert quick_preset_for_dataset("spot", CN_A_SHARE_DAILY_CALENDAR_ID, "CNY", "SZ302132")["id"] == "CN_A_SHARE_STANDARD_V1"
    # Data priced in another currency, and funds, bonds or indices on the calendar, keep the market type's preset.
    for quote, symbol in (("USD", "SH600519"), (None, "SH510300"), (None, "sh000001"), (None, "Moutai")):
        assert quick_preset_for_dataset("spot", CN_A_SHARE_DAILY_CALENDAR_ID, quote, symbol)["id"] == "CRYPTO_SPOT_STANDARD_V1"
    assert quick_preset_for_dataset("spot", None)["id"] == "CRYPTO_SPOT_STANDARD_V1"
    assert quick_preset_for_dataset("usdm", None)["id"] == "CRYPTO_PERP_STANDARD_V1"


def _imported(tmp_path: Path):
    service = LocalDatasetService(tmp_path / "local")
    dates = _trading_days("2024-01-02", 60)
    path = _write_csv(tmp_path / "bars.csv", dates)
    manifest = _import(service, path, calendar_id=CN_A_SHARE_DAILY_CALENDAR_ID)
    return manifest, int(manifest["first_open_ms"]), int(manifest["last_open_ms"]) + DAY_MS - 1


def _run_payload(manifest, preview, start_ms, end_ms, **overrides):
    return {
        # A SIGNAL strategy, so EQUITY_PERCENT sizing picks the quantity.
        "strategy_revision_id": "builtin-rsi-wilder-long-short-v1",
        "output_mode": "SIGNAL",
        "dataset_id": manifest["dataset_id"],
        "data_epoch": manifest["data_epoch"],
        "snapshot_hash": preview["snapshot_hash"],
        "symbol": manifest["symbol"],
        "fidelity_mode": "BAR_APPROX",
        "start_time_ms": start_ms,
        "end_time_ms": end_ms,
        "interval": "1d",
        "parameters": {"length": 3, "oversold": 40, "overbought": 60},
        "exchange": "local",
        "market_type": "spot",
        "account_model": "SPOT_CASH_V1",
        "market_rules": "CN_A_SHARE_V1",
        "sizing_policy": "EQUITY_PERCENT_V1",
        "equity_percent": "50",
        "initial_balance": "1000000",
        "taker_fee_bps": "2.5",
        "maker_fee_bps": "2.5",
        "slippage_bps": "1",
        **overrides,
    }


@pytest.mark.parametrize("overrides,code", [
    ({"market_rules": "US_EQUITY_V1"}, "SCHEMA_UNKNOWN_FIELD"),
    ({"account_model": "LINEAR_PERP_ONE_WAY_V1", "market_type": "usdm"}, "FIDELITY_UNSUPPORTED"),
    ({"account_rules": "PRACTICE_V1"}, "FIDELITY_UNSUPPORTED"),
])
def test_runs_refuse_market_rules_outside_spot_cash_bars(tmp_path: Path, overrides, code) -> None:
    manifest, start_ms, end_ms = _imported(tmp_path)
    runtime = _start_runtime(tmp_path)
    try:
        preview = runtime.preview_snapshot(dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"],
                                           start_time_ms=start_ms, end_time_ms=end_ms, interval="1d")
        with pytest.raises(BacktestError) as error:
            runtime.service.create_run(_run_payload(manifest, preview, start_ms, end_ms, **overrides),
                                       idempotency_key=f"d2h-refuse-{code}-{len(overrides)}")
        assert error.value.code == code
    finally:
        runtime.shutdown()


def test_an_imported_a_share_run_trades_lots_and_pays_a_share_costs(tmp_path: Path) -> None:
    manifest, start_ms, end_ms = _imported(tmp_path)
    runtime = _start_runtime(tmp_path)
    try:
        preview = runtime.preview_snapshot(dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"],
                                           start_time_ms=start_ms, end_time_ms=end_ms, interval="1d")
        created = runtime.service.create_run(_run_payload(manifest, preview, start_ms, end_ms),
                                             idempotency_key="d2h-run")
        run_id = str(created["run_id"])
        deadline = time.monotonic() + 30
        record = created
        while time.monotonic() < deadline:
            record = runtime.service.get_run(run_id)
            if record["state"] in {"COMPLETED", "FAILED"}:
                break
            time.sleep(0.05)
        assert record["state"] == "COMPLETED", record.get("error_code")
        report = runtime.service.get_report(run_id)
    finally:
        runtime.shutdown()
    assert report["data_quality"]["quote_asset"] == "CNY"
    fills = report["fills"]
    assert fills
    for fill in fills:
        qty, price, fee = D(fill["qty"]), D(fill["price"]), D(fill["fee"])
        day = session_day(int(fill["event_time_ms"]))
        commission = max(price * qty * D("2.5") / 10000, D("5"))
        assert fee == commission + price * qty * stamp_duty_bps(day, fill["side"]) / 10000
        assert qty % 100 == 0
    assert any(D(fill["fee"]) == D("5") for fill in fills)  # a small buy pays the minimum
    assert any(fill["side"] == "SELL" for fill in fills)


# --- review fixes ---------------------------------------------------------------


def test_market_rules_refuse_pine_and_dates_before_1991_10_10() -> None:
    from app.backtest.service import _market_rules
    payload = {"market_rules": "CN_A_SHARE_V1", "start_time_ms": _day("2024-01-02") * DAY_MS, "symbol": "SH600000"}
    assert _market_rules(payload, fidelity="BAR_APPROX", account_model="SPOT_CASH_V1", pine=False) == {
        "market_rules": "CN_A_SHARE_V1", "market_board": "MAIN"}
    with pytest.raises(BacktestError) as pine:
        _market_rules(payload, fidelity="BAR_APPROX", account_model="SPOT_CASH_V1", pine=True)
    assert pine.value.code == "FIDELITY_UNSUPPORTED"
    early = {**payload, "start_time_ms": _day("1991-10-09") * DAY_MS}
    with pytest.raises(BacktestError, match="1991-10-10"):
        _market_rules(early, fidelity="BAR_APPROX", account_model="SPOT_CASH_V1", pine=False)
    with pytest.raises(BacktestError, match="quantity step"):
        _market_rules({**payload, "qty_step": "1000"}, fidelity="BAR_APPROX", account_model="SPOT_CASH_V1", pine=False)
    # The board comes from the run's symbol, which must name an A-share stock.
    for symbol in (None, "SH510300"):
        with pytest.raises(BacktestError, match="stock symbol"):
            _market_rules({**payload, "symbol": symbol}, fidelity="BAR_APPROX", account_model="SPOT_CASH_V1", pine=False)


def test_buy_reservations_include_the_minimum_commission() -> None:
    engine = _kernel(initial_balance=D("1003"))
    engine.run((_bar(1, "2024-03-01"), _bar(2, "2024-03-04")),
               lambda _, event: [_market("BUY", "100")] if event.sequence == 1 else [])
    # ¥1,000 of shares plus the ¥5 minimum does not fit in ¥1,003, so admission refuses it.
    assert [row["reason"] for row in engine.rejected] == ["SPOT_INSUFFICIENT_CASH"]
    assert "sequence" in engine.rejected[0] and "order_id" not in engine.rejected[0]


@pytest.mark.parametrize("dataset,overrides", [
    ({"calendar_id": None}, {}),
    ({"base_asset": "600000", "quote_asset": "USD"}, {}),
    ({"base_asset": "600000", "quote_asset": "USD"}, {"exchange": "binance"}),
    ({"symbol": "SH688981"}, {"symbol": "SH600000"}),  # the run names a main-board stock
])
def test_runs_need_a_cny_dataset_on_the_a_share_calendar(tmp_path: Path, dataset, overrides) -> None:
    service = LocalDatasetService(tmp_path / "local")
    manifest = _import(service, _write_csv(tmp_path / "bars.csv", _trading_days("2024-01-02", 30)), **dataset)
    start_ms, end_ms = int(manifest["first_open_ms"]), int(manifest["last_open_ms"]) + DAY_MS - 1
    runtime = _start_runtime(tmp_path)
    try:
        preview = runtime.preview_snapshot(dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"],
                                           start_time_ms=start_ms, end_time_ms=end_ms, interval="1d")
        created = runtime.service.create_run(_run_payload(manifest, preview, start_ms, end_ms, gap_policy="SKIP_WITH_WARNING",
                                                          **overrides),
                                             idempotency_key="d2h-no-calendar")
        run_id = str(created["run_id"])
        deadline = time.monotonic() + 30
        record = created
        while time.monotonic() < deadline:
            record = runtime.service.get_run(run_id)
            if record["state"] in {"COMPLETED", "FAILED"}:
                break
            time.sleep(0.05)
    finally:
        runtime.shutdown()
    assert record["state"] == "FAILED"
    assert record["failure_code"] == "FIDELITY_UNSUPPORTED"


def test_pine_subset_strategies_refuse_market_rules(tmp_path: Path) -> None:
    from app.backtest.strategy.pine_adapter import PINE_LONG_FLAT_SOURCE
    manifest, start_ms, _ = _imported(tmp_path)
    end_ms = start_ms + 5 * DAY_MS - 1  # a smoke window is at most 7 days
    runtime = _start_runtime(tmp_path)
    try:
        revision = runtime.service.create_strategy_revision(
            {"name": "Pine long flat", "language": "PINE_SUBSET", "source_text": PINE_LONG_FLAT_SOURCE})
        preview = runtime.preview_snapshot(dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"],
                                           start_time_ms=start_ms, end_time_ms=end_ms, interval="1d")
        payload = _run_payload(manifest, preview, start_ms, end_ms, strategy_revision_id=revision["revision_id"],
                               parameters={})
        runtime.service.smoke_strategy_revision(str(revision["revision_id"]), payload)
        with pytest.raises(BacktestError, match="A-share market rules") as error:
            runtime.service.create_run(payload, idempotency_key="d2h-pine-subset")
        assert error.value.code == "FIDELITY_UNSUPPORTED"
    finally:
        runtime.shutdown()


def test_the_cumulative_fee_limit_counts_the_minimum_commission() -> None:
    from app.backtest.host_bar import _planning_context
    from app.backtest.strategy.host_policy import HostPolicyConfig, HostRiskPolicy
    context = _planning_context(_kernel(), _bar(1, "2024-03-01"))
    intent = {"side": "BUY", "type": "MARKET", "qty": "100", "estimated_fee_bps": "2.5"}

    def check(limit: str) -> str | None:
        config = HostPolicyConfig.from_mapping({"sizing_policy": "FIXED_QTY_V1", "fixed_qty": "100",
                                                "max_cumulative_fees": limit})
        return HostRiskPolicy(config).validate(intent, context=context, projected_after=D("100"),
                                               opening_quantity=D("100"))

    # 100 shares at ¥10 cost ¥0.25 at 2.5 bps, but the fill pays the ¥5 minimum.
    assert check("2") == "RISK_MAX_CUMULATIVE_FEES"
    assert check("5") is None


def test_run_comparisons_tell_market_rules_apart() -> None:
    from app.backtest.trade_explanation import build_comparison_context
    run = {"fidelity_mode": "BAR_APPROX", "dataset_id": "local-a"}
    plain = build_comparison_context(run=run, config={"account_model": "SPOT_CASH_V1"}, provider_identity=None,
                                     revision=None)
    ruled = build_comparison_context(run=run, config={"account_model": "SPOT_CASH_V1", "market_rules": "CN_A_SHARE_V1"},
                                     provider_identity=None, revision=None)
    assert ruled["contextHash"] != plain["contextHash"]
    assert "marketRules" not in plain["context"]["account"]


def test_the_listing_board_sets_the_buy_quantities() -> None:
    assert [listing_board(symbol) for symbol in ("SH600519", "600519.SH", "sz300750", "sz000001", "002594",
                                                 "sz302132", "SH688981", "sh689009", "bj830799", "920118", "430047")] == [
        "MAIN", "MAIN", "MAIN", "MAIN", "MAIN", "MAIN", "STAR", "STAR", "BEIJING", "BEIJING", "BEIJING"]
    # Funds, bonds, indices and names without a code are not stocks; 000001 alone may be the Shanghai index.
    assert [listing_board(symbol) for symbol in ("SH510300", "159915", "sh000001", "000001", "SZ600519",
                                                 "sh113050", "Moutai")] == [None] * 7
    engine = _kernel(market_board="STAR")
    engine.run((_bar(1, "2024-03-01"), _bar(2, "2024-03-04"), _bar(3, "2024-03-05"), _bar(4, "2024-03-06")),
               lambda _, event: {1: [_market("BUY", "100"), _market("BUY", "201")],
                                 3: [_market("SELL", "1"), _market("SELL", "201")]}.get(event.sequence, []))
    # STAR orders take at least 200 shares, in 1-share steps.
    assert [row["reason"] for row in engine.rejected] == ["MIN_QTY", "MIN_QTY"]
    assert [(fill.side, fill.qty) for fill in engine.fills] == [("BUY", D("201")), ("SELL", D("201"))]
    assert engine.account.snapshot()["board"] == "STAR"
    with pytest.raises(MarketDatasetError):
        _kernel().account.restore(engine.account.snapshot())


def test_a_holding_below_the_board_minimum_sells_in_one_order() -> None:
    account = AShareCashAccount(board="BEIJING", quote_balance=D("10000"), taker_fee_bps=D("2.5"))
    account.position_qty = D("60")
    assert account.quantity_reason("SELL", D("60")) is None
    assert account.quantity_reason("SELL", D("30")) == "MIN_QTY"
    assert account.quantity_reason("BUY", D("60")) == "MIN_QTY"
    assert account.quantity_reason("BUY", D("101")) is None


def test_a_share_runs_without_the_rules_still_report_yuan(tmp_path: Path) -> None:
    manifest, start_ms, end_ms = _imported(tmp_path)
    runtime = _start_runtime(tmp_path)
    try:
        preview = runtime.preview_snapshot(dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"],
                                           start_time_ms=start_ms, end_time_ms=end_ms, interval="1d")
        payload = _run_payload(manifest, preview, start_ms, end_ms)
        payload.pop("market_rules")
        created = runtime.service.create_run(payload, idempotency_key="d2h-plain-yuan")
        run_id = str(created["run_id"])
        deadline = time.monotonic() + 30
        record = created
        while time.monotonic() < deadline:
            record = runtime.service.get_run(run_id)
            if record["state"] in {"COMPLETED", "FAILED"}:
                break
            time.sleep(0.05)
        assert record["state"] == "COMPLETED", record.get("failure_code")
        report = runtime.service.get_report(run_id)
    finally:
        runtime.shutdown()
    assert report["data_quality"]["quote_asset"] == "CNY"


def test_prepared_pine_runs_leave_the_market_rules_off(tmp_path: Path) -> None:
    import json
    from app.api.v1.data_preparation import StrategyLaunchPayload
    from app.backtest.strategy.pine_adapter import PINE_LONG_FLAT_SOURCE
    from app.data_preparation.strategy_launcher import launch
    manifest, start_ms, _ = _imported(tmp_path)
    end_ms = start_ms + 5 * DAY_MS - 1
    runtime = _start_runtime(tmp_path)
    try:
        revision = runtime.service.create_strategy_revision(
            {"name": "Pine long flat", "language": "PINE_SUBSET", "source_text": PINE_LONG_FLAT_SOURCE})
        preview = runtime.preview_snapshot(dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"],
                                           start_time_ms=start_ms, end_time_ms=end_ms, interval="1d")
        runtime.service.smoke_strategy_revision(str(revision["revision_id"]), _run_payload(
            manifest, preview, start_ms, end_ms, strategy_revision_id=revision["revision_id"], parameters={}))
        preset = quick_preset_for_dataset("spot", CN_A_SHARE_DAILY_CALENDAR_ID, None, manifest["symbol"])
        intent = StrategyLaunchPayload(strategy_revision_id=revision["revision_id"], parameters={},
                                       output_mode="SIGNAL").model_dump()
        resolution = {
            "dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
            "snapshot_hash": preview["snapshot_hash"],
            "request": {"exchange": "local", "market_type": "spot", "symbol": manifest["symbol"], "interval": "1d",
                        "range_mode": "CUSTOM"},
            "fidelity": {"mode": "BAR_APPROX"}, "coverage": {"requested_start_ms": start_ms, "requested_end_ms": end_ms},
            "quick_preset_id": preset["id"], "account_execution_preset": preset,
            "cost_preset": {**preset, "preset_revision": preset["revision"]},
        }
        record = launch(runtime, intent, resolution, "d2h-prepared-pine")
        config = json.loads(str(runtime.service.repository.get_run_by_id(str(record["run_id"]))["config_json"]))
    finally:
        runtime.shutdown()
    assert preset["market_rules"] == "CN_A_SHARE_V1"
    assert config.get("market_rules") is None


def test_order_entry_counts_the_stamp_duty_of_the_fill_session() -> None:
    # Buyers paid 0.1% until 2008-09-18; an order placed that day fills on the 19th without it.
    engine = _kernel(initial_balance=D("1005"))
    engine.run((_bar(1, "2008-09-18"), _bar(2, "2008-09-19")),
               lambda _, event: [_market("BUY", "100")] if event.sequence == 1 else [])
    assert engine.rejected == []
    assert [(fill.qty, fill.fee) for fill in engine.fills] == [(D("100"), D("5"))]


def test_an_order_pays_one_minimum_across_fills_at_different_rates() -> None:
    account = AShareCashAccount(quote_balance=D("10000"))
    day = _day("2024-03-01")
    first = account.fill_fee(side="BUY", price=D("10"), qty=D("100"), commission_bps=D("0"), day=day, order_id="o1")
    account.apply_fill(side="BUY", price=D("10"), qty=D("100"), fee=first, day=day, order_id="o1",
                       commission_bps=D("0"), order_done=False)
    second = account.fill_fee(side="BUY", price=D("10"), qty=D("100"), commission_bps=D("2.5"), day=day, order_id="o1")
    # The maker fill paid nothing; once a rate above 0 applies, the order owes the ¥5 minimum.
    assert (first, second) == (D("0"), D("5"))
    restored = AShareCashAccount(quote_balance=D("10000"))
    restored.restore(account.snapshot())
    assert restored.order_commission == {"o1": (D("0"), D("0"), False)}


def test_a_partly_filled_buy_reserves_only_the_commission_it_still_owes() -> None:
    account = AShareCashAccount(quote_balance=D("10000"))
    day = _day("2024-03-01")
    fee = account.fill_fee(side="BUY", price=D("10"), qty=D("100"), commission_bps=D("2.5"), day=day, order_id="o1")
    account.apply_fill(side="BUY", price=D("10"), qty=D("100"), fee=fee, day=day, order_id="o1",
                       commission_bps=D("2.5"), order_done=False)
    remaining = account.order_fee_estimate(side="BUY", price=D("10"), qty=D("100"), commission_bps=D("2.5"), day=day,
                                           order_id="o1")
    fresh = account.order_fee_estimate(side="BUY", price=D("10"), qty=D("100"), commission_bps=D("2.5"), day=day)
    assert (fee, remaining, fresh) == (D("5"), D("0"), D("5"))


def test_a_sell_larger_than_the_holding_is_refused_not_deferred() -> None:
    def bar(sequence, day, *, low="10", high="10", volume="10000000"):
        return MarketEvent(sequence=sequence, event_time_ms=_day(day) * DAY_MS, role="BARS",
                           payload={"open": "10", "close": "10", "high": high, "low": low, "volume": volume})

    engine = _kernel(participation_rate=D("0.0002"))
    sells = [{"side": "SELL", "type": "LIMIT", "qty": "300", "limit_price": "12", "oco_group": "exit"},
             {"side": "SELL", "type": "STOP", "qty": "300", "stop_price": "8", "oco_group": "exit"}]
    engine.run((bar(1, "2024-03-01"), bar(2, "2024-03-04"), bar(3, "2024-03-05"),
                bar(4, "2024-03-06", high="12", volume="1000000"), bar(5, "2024-03-07", low="8")),
               lambda _, event: {1: [_market("BUY", "300")], 3: sells}.get(event.sequence, []))
    # The limit leg sells 200 of the 300 held; the stop leg then asks for 300 against 100 and is refused,
    # instead of waiting as a T+1 sell and holding the shares it reserved.
    assert [(fill.side, fill.qty) for fill in engine.fills][:2] == [("BUY", D("300")), ("SELL", D("200"))]
    assert "SPOT_INSUFFICIENT_BASE" in [row["reason"] for row in engine.rejected]
    assert not any(order.type == "STOP" and order.status in {"OPEN", "PARTIAL"} for order in engine.orders)
