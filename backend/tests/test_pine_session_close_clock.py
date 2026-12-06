"""Pine clocks close a session-cut bar at the session close (ADR-DATA-002 §7.6).

On XNYS the last intraday bar of each day ends at the close: the 4h bar opening
at 13:30 New York ends at 16:00, or at 13:00 on an early close. Pine's execution
times and the host's BAR clocks follow the frozen close, not open + width.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.backtest.errors import BacktestError
from app.backtest.external import visible_contexts
from app.backtest.native import PROTOCOL, timeframe
from app.backtest.native_replay import NativeReplay
from app.backtest.pine_request_updates import CONTRACT as REQUEST_UPDATES, from_wire
from app.backtest.pine_workbench import bar_event, chart_close_ms
from app.backtest.runtime import BacktestRuntime
from app.core.config import load_backtest_settings
from app.data_engine.history.expected_bars import calendar_by_id
from app.data_engine.history.us_equity_calendar import NEW_YORK
from app.exchanges.plugins.alpaca.timeline import ALPACA_CALENDAR_ID
from app.exchanges.plugins.twelvedata.adapter import WEEKDAY_CALENDAR_ID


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
    """The wire a native Pine run hands its runtime."""
    captured, wires = threading.Event(), []

    def runner(plugin, wire, **kwargs):
        if wire.get("operation") == "describe":
            return {"identity": {"protocol": PROTOCOL}}
        wires.append(wire)
        captured.set()
        raise BacktestError("NATIVE_EXECUTION_FAILED", "wire captured")

    runtime.native.resolver = lambda language: {"command": ["python", "-m", "fake.native_strategy"], "installation": None}
    runtime.native.runner = runner
    payload = {"language": "pine", "source": '//@version=6\nstrategy("t")\n',
               **{key: chart[key] for key in ("dataset_id", "data_epoch", "snapshot_hash", "start_time_ms",
                                              "end_time_ms", "interval", "exchange", "market_type")},
               "context": {"symbol": chart["symbol"], "timeframe": chart["timeframe"]}, **extra}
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
    # Seven 1h bars a whole day (15:30 is cut to 30 minutes), four on the early close.
    hourly_closes = [_ny(value) for value in wire["context_closes"][0]]
    assert len(hourly_closes) == 25
    assert hourly_closes[6:21:7] + hourly_closes[-1:] == SESSION_CLOSES

    # The host's BAR events, requested-data cutoffs and replay prefixes use the same closes.
    event = bar_event(wire, 1, 2)
    assert _ny(event.event_time_ms) == _ny(event.payload["close_time_ms"]) == SESSION_CLOSES[0]
    external = {**wire, "context_intervals": ["1h"]}
    seen = visible_contexts(external, chart_close_ms(wire, 1) + 1)[0]["bars"]
    assert _ny(seen[-1]["time"] * 1000) == "11-24 15:30:00.000"
    feed = from_wire({**external, "request_update_contract": REQUEST_UPDATES,
                      "identity": {**wire["identity"], "request_update_contract": REQUEST_UPDATES}})
    updates = feed.advance(chart_close_ms(wire, 1))
    assert _ny(updates[-1]["available_at_ms"]) == SESSION_CLOSES[0] and len(updates) == 7
    config = {"interval": "4h", "contexts": [{"interval": "1h"}]}
    prefix = NativeReplay._prefix(None, wire, config, 2)
    assert len(prefix["contexts"][0]["bars"]) == len(prefix["context_closes"][0]) == 7
    assert prefix["execution_times"] == wire["execution_times"][:2]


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
    assert "context_closes" not in wire


def test_a_forex_day_end_is_not_a_session_close(runtime) -> None:
    # The 24x5 calendar ends each day at 23:59:59, so the frozen 20:00 4h bar closes a second early.
    weekdays = calendar_by_id(WEEKDAY_CALENDAR_ID)
    chart = _range(runtime, "4h", exchange="twelvedata", market_type="forex", symbol="EURUSD", calendar=weekdays)
    wire = _native_wire(runtime, chart)
    assert len(wire["bars"]) == 30  # forex trades Thursday too
    assert wire["execution_times"] == [bar["time"] * 1000 + 4 * 3_600_000 - 1 for bar in wire["bars"]]
