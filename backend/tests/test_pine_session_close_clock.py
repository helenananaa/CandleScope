"""Pine clocks close a session-cut bar at the session close (ADR-DATA-002 §7.6).

On XNYS the last intraday bar of each day ends at the close: the 4h bar opening
at 13:30 New York ends at 16:00, or at 13:00 on an early close. Pine's execution
times and the host's BAR clocks follow the frozen close, not open + width.
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest

from app.backtest.errors import BacktestError
from app.backtest.external_market import run_print_clock, validate_execution
from app.backtest.native import PROTOCOL, timeframe
from app.backtest.native_replay import NativeReplay
from app.backtest.pine_workbench import bar_event
from app.backtest.runtime import BacktestRuntime
from app.core.config import load_backtest_settings
from app.data_engine.history.expected_bars import calendar_by_id
from app.data_engine.history.us_equity_calendar import NEW_YORK
from app.exchanges.plugins.alpaca.timeline import ALPACA_CALENDAR_ID
from app.exchanges.plugins.twelvedata.adapter import WEEKDAY_CALENDAR_ID
from app.market_dataset.snapshot import MarketEvent
from app.simulation.trade_kernel import TradeSimulationKernel


def _utc(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _ny(value_ms: int) -> str:
    return datetime.fromtimestamp(value_ms / 1000, NEW_YORK).strftime("%m-%d %H:%M:%S.%f")[:-3]


# Monday to Friday of Thanksgiving week 2025: Thursday closed, Friday closes at 13:00.
START, END = _utc("2025-11-24"), _utc("2025-11-29") - 1
SESSION_CLOSES = ["11-24 15:59:59.999", "11-25 15:59:59.999", "11-26 15:59:59.999", "11-28 12:59:59.999"]


@pytest.fixture
def runtime(tmp_path: Path):
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"}, data_dir=tmp_path,
        klines_db_path=tmp_path / "candlescope.db", replay_db_path=tmp_path / "replay.db")
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    yield runtime
    runtime.shutdown()


def _range(runtime, interval: str, *, exchange: str = "alpaca", market_type: str = "stock",
           symbol: str = "AAPL", calendar=None) -> dict:
    """Freeze ``interval`` bars of one symbol over the week and return their native range."""
    opens = (list(calendar.expected_opens(START, END, interval)) if calendar is not None
             else list(range(START, START + 20 * 3_600_000, 3_600_000)))
    rows = [{"open_time_ms": opened, "open": 100 + index, "high": 101 + index, "low": 99 + index,
             "close": 100.5 + index, "volume": 10, "is_closed": True} for index, opened in enumerate(opens)]
    digest = f"{len(runtime.local_data.list_datasets()) + 1:032x}"
    manifest = runtime.local_data.freeze_host_bars(
        rows, dataset_id="local-" + digest, name=symbol, exchange=exchange, market_type=market_type,
        symbol=symbol, interval=interval, chart_context_hash="sha256:" + digest * 2, calendar=calendar)
    item = {"dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"], "start_time_ms": START,
            "end_time_ms": END, "interval": interval, "exchange": exchange, "market_type": market_type}
    snapshot = runtime.preview_snapshot(**item)
    return {**item, "snapshot_hash": snapshot["snapshot_hash"], "symbol": symbol, "timeframe": timeframe(interval)}


def _native_wire(runtime, chart: dict, **extra) -> dict:
    """The wire a native Pine run hands its runtime, or a host-matched run its host."""
    captured, wires = threading.Event(), []

    def capture(wire):
        wires.append(wire)
        captured.set()
        raise BacktestError("NATIVE_EXECUTION_FAILED", "wire captured")

    def runner(plugin, wire, **kwargs):
        if wire.get("operation") == "describe":
            return {"identity": {"protocol": PROTOCOL}}
        capture(wire)

    runtime.native.resolver = lambda language: {"command": ["python", "-m", "fake.native_strategy"], "installation": None}
    runtime.native.runner = runner
    payload = {"language": "pine", "source": '//@version=6\nstrategy("t")\n',
               **{key: chart[key] for key in ("dataset_id", "data_epoch", "snapshot_hash", "start_time_ms",
                                              "end_time_ms", "interval", "exchange", "market_type")},
               "context": {"symbol": chart["symbol"], "timeframe": chart["timeframe"]}, **extra}
    with mock.patch("app.backtest.external.run_external_host", lambda plugin, wire, *args: capture(wire)):
        runtime.native.create(payload, f"run-{chart['interval']}-{len(extra)}")
        assert captured.wait(5)
    return wires[0]


def test_the_last_bar_of_each_session_executes_at_the_close(runtime) -> None:
    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    chart = _range(runtime, "4h", calendar=sessions)
    hourly = _range(runtime, "1h", calendar=sessions)
    wire = _native_wire(runtime, chart, contexts=[hourly])

    opens = [_ny(bar["time"] * 1000) for bar in wire["bars"]]
    assert opens == ["11-24 09:30:00.000", "11-24 13:30:00.000", "11-25 09:30:00.000", "11-25 13:30:00.000",
                     "11-26 09:30:00.000", "11-26 13:30:00.000", "11-28 09:30:00.000"]
    closes = [_ny(value) for value in wire["execution_times"]]
    # A whole 4h bar keeps its grid close; the bar a session cuts closes with the session.
    assert closes == ["11-24 13:29:59.999", SESSION_CLOSES[0], "11-25 13:29:59.999", SESSION_CLOSES[1],
                      "11-26 13:29:59.999", SESSION_CLOSES[2], SESSION_CLOSES[3]]
    assert wire["host_inputs"]["executionTimes"] == wire["execution_times"]
    assert wire["clock_policy"] == "historical-bar-close"

    # Native replay hands the runtime the same clock and the requested bars up to the nominal close.
    prefix = NativeReplay._prefix(None, wire, {"interval": "4h", "contexts": [{"interval": "1h"}]}, 2)
    assert len(prefix["contexts"][0]["bars"]) == 7
    assert prefix["execution_times"] == wire["execution_times"][:2]


HOST = {"execution_mode": "CANDLESCOPE",
        "host_settings": {"initial_balance": 10000, "slippage_bps": 0, "taker_fee_bps": 0}}


def test_host_matching_follows_the_session_close_unless_the_run_requests_data(runtime) -> None:
    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    chart, hourly = _range(runtime, "4h", calendar=sessions), _range(runtime, "1h", calendar=sessions)
    alone = _native_wire(runtime, chart, **HOST)
    assert [_ny(alone["execution_times"][index]) for index in (1, 3, 5, 6)] == SESSION_CLOSES
    event = bar_event(alone, 1, 2)
    assert _ny(event.event_time_ms) == _ny(event.payload["close_time_ms"]) == SESSION_CLOSES[0]
    # The runtime takes requested bars with each host event only at the nominal close, so a
    # run that requests data keeps the grid clock, as before.
    requesting = _native_wire(runtime, chart, contexts=[hourly], **HOST)
    assert requesting["execution_times"] == [bar["time"] * 1000 + 4 * 3_600_000 - 1 for bar in requesting["bars"]]
    assert _ny(bar_event(requesting, 1, 2).event_time_ms) == "11-24 17:29:59.999"


def test_a_magnifier_covers_a_session_cut_bar_to_its_close(runtime) -> None:
    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    chart = _range(runtime, "1h", calendar=sessions)
    lower = _range(runtime, "30m", calendar=sessions)
    wire = _native_wire(runtime, chart, magnifier={key: value for key, value in lower.items()
                                                    if key not in {"symbol", "timeframe"}})
    covered = {_ny(wire["bars"][row["chartBarIndex"]]["time"] * 1000): [_ny(bar["time"] * 1000) for bar in row["bars"]]
               for row in wire["magnifier"]["chartBars"]}
    assert covered["11-24 14:30:00.000"] == ["11-24 14:30:00.000", "11-24 15:00:00.000"]
    assert covered["11-24 15:30:00.000"] == ["11-24 15:30:00.000"]
    assert covered["11-28 12:30:00.000"] == ["11-28 12:30:00.000"]


def test_a_utc_series_keeps_its_grid_clock(runtime) -> None:
    chart = _range(runtime, "1h", exchange="binance", market_type="spot", symbol="BTCUSDT")
    hourly = _range(runtime, "1h", exchange="binance", market_type="spot", symbol="ETHUSDT")
    wire = _native_wire(runtime, chart, contexts=[hourly])
    assert wire["execution_times"] == [bar["time"] * 1000 + 3_599_999 for bar in wire["bars"]]


def test_a_forex_day_end_is_not_a_session_close(runtime) -> None:
    # The 24x5 calendar ends each day at 23:59:59, so the frozen 20:00 4h bar closes a second early.
    weekdays = calendar_by_id(WEEKDAY_CALENDAR_ID)
    chart = _range(runtime, "4h", exchange="twelvedata", market_type="forex", symbol="EURUSD", calendar=weekdays)
    wire = _native_wire(runtime, chart)
    assert len(wire["bars"]) == 30  # forex trades Thursday too
    assert wire["execution_times"] == [bar["time"] * 1000 + 4 * 3_600_000 - 1 for bar in wire["bars"]]


def test_a_script_clock_is_sent_once(runtime) -> None:
    chart = _range(runtime, "4h", calendar=calendar_by_id(ALPACA_CALENDAR_ID))
    clocks = [chart["start_time_ms"] + index for index in range(7)]
    wire = _native_wire(runtime, chart, host_inputs={"executionTimes": clocks})
    assert wire["clock_policy"] == "host-supplied"
    assert wire["execution_times"] == wire["host_inputs"]["executionTimes"] == clocks


def test_a_print_clock_decides_a_cut_bar_at_the_session_close() -> None:
    # AAPL 1h on Monday 24 November: the 15:30 bar ends at 16:00, then Tuesday 9:30.
    last, next_open = _utc("2025-11-24T20:30:00"), _utc("2025-11-25T14:30:00")
    closes = [_utc("2025-11-24T21:00:00") - 1, _utc("2025-11-25T15:30:00") - 1]
    prints = [(last + 60_000, 10), (last + 1_740_000, 11), (next_open + 60_000, 12), (next_open + 3_540_000, 13)]
    bars = [{"time": last // 1000, "open": 10., "high": 11., "low": 10., "close": 11., "volume": 2.},
            {"time": next_open // 1000, "open": 12., "high": 13., "low": 12., "close": 13., "volume": 2.}]
    events = [MarketEvent(index + 1, stamp, "TRADES", {"price": str(price), "qty": "1", "source_event_kind": "RAW_TRADE"})
              for index, (stamp, price) in enumerate(prints)]
    validate_execution(events, bars, "1h", "TRADE_TAPE", closes=closes)
    # A print after the close and before the next open belongs to no bar.
    late = MarketEvent(3, last + 2_100_000, "TRADES", {"price": "12", "qty": "1", "source_event_kind": "RAW_TRADE"})
    shifted = [*events[:2], late, *(MarketEvent(e.sequence + 1, e.event_time_ms, e.role, e.payload) for e in events[2:])]
    with pytest.raises(BacktestError, match="between chart bars"):
        validate_execution(shifted, bars, "1h", "TRADE_TAPE", closes=closes)
    wire = {"interval": "1h", "bars": bars, "execution_times": closes,
            "execution_events": [{"sequence": e.sequence, "event_time_ms": e.event_time_ms, "role": e.role,
                                  "payload": dict(e.payload)} for e in events]}
    kernel = TradeSimulationKernel(account_model="SPOT_CASH_V1", initial_balance=Decimal(1000),
                                   slippage_bps=Decimal(0), taker_fee_bps=Decimal(0))
    decided = []
    run_print_clock(kernel, wire, lambda _window, event: decided.append(_ny(event.event_time_ms)) or [],
                    threading.Event())
    assert decided == ["11-24 15:59:59.999", "11-25 10:29:59.999"]


@pytest.mark.skipif(not os.environ.get("NATIVE_TEST_PYTHON"), reason="requires the installed Pine runtime")
@pytest.mark.parametrize("mode", ["NATIVE", "CANDLESCOPE"])
def test_the_pine_runtime_runs_a_session_cut_series_with_requested_data(runtime, mode) -> None:
    from tests.test_native_backtests import terminal
    from tests.test_native_strategy_plugins import plugin

    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    chart, hourly = _range(runtime, "4h", calendar=sessions), _range(runtime, "1h", calendar=sessions)
    runtime.native.resolver = plugin
    # The 13:30 4h bar sees the 1h bar that ends with it at 16:00 (close 100.5 + 6).
    source = ('//@version=6\nstrategy("cut", process_orders_on_close=true)\n'
              'h = request.security("AAPL", "60", close)\n'
              'if bar_index == 1 and h == 106.5\n    strategy.entry("L", strategy.long, qty=1)\n')
    payload = {"language": "pine", "source": source, "contexts": [hourly],
               **{key: chart[key] for key in ("dataset_id", "data_epoch", "snapshot_hash", "start_time_ms",
                                              "end_time_ms", "interval", "exchange", "market_type")},
               "context": {"symbol": chart["symbol"], "timeframe": chart["timeframe"]},
               **({"execution_mode": "CANDLESCOPE",
                   "host_settings": {"initial_balance": 10000, "slippage_bps": 0, "taker_fee_bps": 0}}
                  if mode == "CANDLESCOPE" else {})}
    record = runtime.native.create(payload, f"runtime-{mode}")
    result = terminal(runtime.native, record["run_id"], timeout=60)
    assert result["state"] == "COMPLETED", result.get("error")
    assert result["result"]["orders"], result["result"]
