"""A commission is shown once, never re-applied to broker P&L."""
from decimal import Decimal as D

import pytest

from app.backtest.external_report import closed_trades
from app.backtest.native_fees import fee_breakdown
from app.backtest.run_result import from_native_record


def _host(*rows):
    fills = [dict(side=side, qty=qty, price=price, fee=fee, event_time_ms=60_000 * index)
             for index, (side, qty, price, fee) in enumerate(rows, 1)]
    return {"state": "COMPLETED", "config": {"interval": "1m"}, "execution_mode": "CANDLESCOPE",
            "result": {"trades": fills, "closed_trades": closed_trades(fills)}}


def test_external_partial_closes_and_reversal_allocate_real_fill_fees():
    record = _host(("BUY", "2", "100", ".2"), ("BUY", "1", "100", ".1"), ("SELL", "1", "110", ".11"),
                   ("SELL", "5", "120", ".6"), ("BUY", "3", "115", ".345"), ("BUY", "1", "90", ".09"))
    breakdown = fee_breakdown(record)
    assert breakdown["total"] == "1.445"
    assert breakdown["closed_total"] == "1.355"
    projected = from_native_record(record)
    assert [(row["entry_fee"], row["exit_fee"], row["fees"], row["net_pnl"]) for row in projected["trades"]] == [
        ("0.3", "0.35", "0.65", "49.35"), ("0.36", "0.345", "0.705", "14.295")]
    assert sum(D(row["fee"]) for row in projected["fills"]) == D("1.445")
    assert "fees" not in record["result"]["closed_trades"][0]  # unchanged replay payload


def test_external_legacy_or_mismatched_records_do_not_borrow_unrelated_fees():
    record = _host(("BUY", "2", "100", ".07"), ("SELL", "2", "110", ".077"))
    trade = from_native_record(record)["trades"][0]
    assert (trade["fees"], trade["net_pnl"]) == ("0.147", "19.853")
    record["result"]["closed_trades"][0]["entryTime"] += 1
    assert from_native_record(record)["trades"][0]["fees"] is None


def _pine(args, profit="-30.0175"):
    return {"state": "COMPLETED", "execution_mode": "NATIVE",
            "config": {"interval": "1m", "source": '// strategy("fake", commission_value=88)\n'
                       'strategy("title, (commission_value=8)", overlay=true,\n' + args + ')\n'},
            "result": {"orders": [
                {"id": "L", "direction": "strategy.long", "barIndex": 1, "time": 60, "price": 20, "qty": 2},
                {"id": "X", "direction": "strategy.exit", "barIndex": 2, "time": 120, "price": 5, "qty": 2}],
                "trades": [{"id": "L", "entryPrice": 20, "exitPrice": 5, "qty": 2, "entryTime": 60,
                            "exitTime": 120, "entryBarIndex": 1, "exitBarIndex": 2, "profit": profit}]}}


def test_native_percent_uses_actual_execution_prices_and_frozen_multiplier():
    record = _pine("commission_type=strategy.commission.percent, // single side\ncommission_value=0.035")
    projected = from_native_record(record)
    assert [fill["fee"] for fill in projected["fills"]] == ["0.014", "0.0035"]
    assert [fill["side"] for fill in projected["fills"]] == ["BUY", "SELL"]
    assert projected["trades"][0]["fees"] == "0.0175"
    assert projected["trades"][0]["net_pnl"] == "-30.0175"
    record["config"]["context"] = {"metadata": {"pointValue": 10}}
    record["result"]["trades"][0]["profit"] = "-300.175"
    assert from_native_record(record)["trades"][0]["fees"] == "0.175"


@pytest.mark.parametrize("declaration", [
    "commission_value=my_rate", "commission_value=1", "commission_type=unknown, commission_value=.035",
    "currency=currency.EUR, commission_value=.035",
])
def test_no_invented_costs_for_ambiguous_or_inconsistent_native_inputs(declaration):
    result = from_native_record(_pine(declaration))
    assert result["trades"][0]["fees"] is None
    assert result["trades"][0]["net_pnl"] == "-30.0175"


def test_native_positional_commission_rate_and_decimal_bps_conversion():
    record = _pine("commission_value=3.5 / 100")
    assert fee_breakdown(record)["rate"] == "0.035"
    record["config"]["source"] = ('strategy("T", "A", true, 1000, 10000, strategy.fixed, 1, '
                                  'strategy.commission.percent, 0.035)')
    assert fee_breakdown(record)["closed_total"] == "0.0175"
    record["config"]["source"] = 'strategy("T", commission_value=0.5/0)'
    assert fee_breakdown(record) is None


def test_known_zero_is_distinct_from_missing():
    assert from_native_record(_pine("commission_value=0", "-30"))["trades"][0]["fees"] == "0"
    assert from_native_record(_pine("commission_value=0.035", "-30"))["trades"][0]["fees"] is None


def test_per_order_reversal_has_one_charge_and_partial_exits_share_the_entry():
    record = _pine("commission_type=strategy.commission.cash_per_order, commission_value=1")
    record["result"] = {
        "orders": [{"barIndex": i, "direction": direction, "qty": qty, "price": 100, "id": tag, "time": i * 60}
                   for i, (direction, qty, tag) in enumerate([
                       ("strategy.long", 4, "A"), ("strategy.close", 1, "X"),
                       ("strategy.short", 5, "B"), ("strategy.close", 2, "C")])],
        "trades": [dict(id=tag, entryBarIndex=start, exitBarIndex=end, entryPrice=100, exitPrice=100, qty=qty,
                        entryTime=start * 60, exitTime=end * 60, profit=profit)
                   for tag, start, end, qty, profit in [("A", 0, 1, 1, "-1.25"), ("A", 0, 2, 3, "-1.35"),
                                                         ("B", 2, 3, -2, "-1.4")]],
    }
    trades = from_native_record(record)["trades"]
    assert [(t["entry_fee"], t["exit_fee"]) for t in trades] == [("0.25", "1"), ("0.75", "0.6"), ("0.4", "1")]
    assert sum(D(t["fees"]) for t in trades) == 4
