"""Pine clocks close a session-cut bar at the session close (ADR-DATA-002 §7.6).

On XNYS the last intraday bar of each day ends at the close: the 4h bar opening
at 13:30 New York ends at 16:00, or at 13:00 on an early close. Pine's execution
times and the host's BAR clocks follow the frozen close, not open + width. The
runtime learns those closes from the frozen windows, which the plugin hands it as
host bar calendars, so ``time_close`` and requested data agree with the clock.
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest

from app.backtest.errors import BacktestError
from app.backtest.external_market import run_print_clock, validate_execution
from app.backtest.native import PROTOCOL, keeps_nominal_closes, timeframe
from app.backtest.native_replay import NativeReplay
from app.backtest.pine_workbench import bar_event
from app.backtest.runtime import BacktestRuntime
from app.core.config import load_backtest_settings
from app.data_engine.history.expected_bars import calendar_by_id
from app.data_engine.interval_policy import parse_interval_spec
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
           symbol: str = "AAPL", calendar=None, hours: int = 20) -> dict:
    """Freeze ``interval`` bars of one symbol over the week and return their native range.

    Without a calendar the series covers ``hours`` hours from Monday 00:00 UTC.
    """
    width = parse_interval_spec(interval).nominal_ms
    opens = (list(calendar.expected_opens(START, END, interval)) if calendar is not None
             else list(range(START, START + hours * 3_600_000, width)))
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


# A runtime that takes frozen windows, as host bar calendars, for bars a trading session cuts short.
WINDOWS = {"bar_calendars": "host-bar-calendars/1"}


def _native_wire(runtime, chart: dict, *, identity=None, **extra) -> dict:
    """The wire a native Pine run hands its runtime, or a host-matched run its host."""
    captured, wires = threading.Event(), []

    def capture(wire):
        wires.append(wire)
        captured.set()
        raise BacktestError("NATIVE_EXECUTION_FAILED", "wire captured")

    def runner(plugin, wire, **kwargs):
        if wire.get("operation") == "describe":
            return {"identity": {"protocol": PROTOCOL, **(identity or {})}}
        capture(wire)

    runtime.native.resolver = lambda language: {"command": ["python", "-m", "fake.native_strategy"], "installation": None}
    runtime.native.runner = runner
    payload = {"language": "pine", "source": '//@version=6\nstrategy("t")\n',
               **{key: chart[key] for key in ("dataset_id", "data_epoch", "snapshot_hash", "start_time_ms",
                                              "end_time_ms", "interval", "exchange", "market_type")},
               "context": {"symbol": chart["symbol"], "timeframe": chart["timeframe"]}, **extra}
    with mock.patch("app.backtest.external.run_external_host", lambda plugin, wire, *args: capture(wire)):
        runtime.native.create(payload, f"run-{uuid.uuid4().hex}")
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


def test_host_matching_without_session_windows_keeps_the_grid_clock_for_requested_data(runtime) -> None:
    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    chart, hourly = _range(runtime, "4h", calendar=sessions), _range(runtime, "1h", calendar=sessions)
    alone = _native_wire(runtime, chart, **HOST)
    assert [_ny(alone["execution_times"][index]) for index in (1, 3, 5, 6)] == SESSION_CLOSES
    event = bar_event(alone, 1, 2)
    assert _ny(event.event_time_ms) == _ny(event.payload["close_time_ms"]) == SESSION_CLOSES[0]
    # A runtime without windows takes requested bars with each host event only once the
    # nominal close has passed, so a run that requests data keeps the grid clock.
    requesting = _native_wire(runtime, chart, contexts=[hourly], **HOST)
    assert "bar_boundaries" not in requesting
    # The runtime cannot find host-fed bars of a requested series bound to windows, so a run
    # that requests one keeps nominal closes even when its runtime takes windows.
    windowed = _native_wire(runtime, chart, contexts=[hourly], identity=WINDOWS, **HOST)
    assert "bar_boundaries" not in windowed
    assert windowed["execution_times"] == requesting["execution_times"]
    # A request of the chart's own series is read from the chart: the windows stay.
    itself = _native_wire(runtime, chart, contexts=[chart], identity=WINDOWS, **HOST)
    assert set(itself["bar_boundaries"]) == {"AAPL:240"}
    assert [_ny(itself["execution_times"][index]) for index in (1, 3, 5, 6)] == SESSION_CLOSES
    assert requesting["execution_times"] == [bar["time"] * 1000 + 4 * 3_600_000 - 1 for bar in requesting["bars"]]
    assert _ny(bar_event(requesting, 1, 2).event_time_ms) == "11-24 17:29:59.999"


def _week(runtime) -> tuple[dict, dict, dict]:
    """AAPL 4h and 1h on XNYS sessions, and BTCUSDT 1h around the clock."""
    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    return (_range(runtime, "4h", calendar=sessions), _range(runtime, "1h", calendar=sessions),
            _range(runtime, "1h", exchange="binance", market_type="spot", symbol="BTCUSDT", hours=120))


def test_session_windows_close_the_cut_bars_for_the_runtime(runtime) -> None:
    chart, hourly, btc = _week(runtime)
    wire = _native_wire(runtime, chart, contexts=[hourly, btc], identity=WINDOWS)
    # The runtime closes each stock bar where the host's clock does; a 24h market keeps open + width.
    assert set(wire["bar_boundaries"]) == {"AAPL:240", "AAPL:60"}
    windows = wire["bar_boundaries"]["AAPL:240"]["windows"]
    assert [opened for opened, _ in windows] == [bar["time"] * 1000 for bar in wire["bars"]]
    assert [end - 1 for _, end in windows] == wire["execution_times"] == wire["host_inputs"]["executionTimes"]
    assert [_ny(wire["execution_times"][index]) for index in (1, 3, 5, 6)] == SESSION_CLOSES
    hourly_ends = dict(map(tuple, wire["bar_boundaries"]["AAPL:60"]["windows"]))
    assert _ny(hourly_ends[_utc("2025-11-24T20:30:00")] - 1) == SESSION_CLOSES[0]
    assert _ny(hourly_ends[_utc("2025-11-28T17:30:00")] - 1) == SESSION_CLOSES[3]
    # Native replay reveals BTC bars up to the 16:00 close (21 of them), not to 17:30 (22).
    prefix = NativeReplay._prefix(None, wire, {"interval": "4h", "contexts": [{"interval": "1h"}, {"interval": "1h"}]}, 2)
    assert [len(context["bars"]) for context in prefix["contexts"]] == [7, 21]
    assert prefix["bar_boundaries"] == wire["bar_boundaries"]


def test_every_series_of_a_windowed_symbol_gets_windows(runtime) -> None:
    # A symbol with a calendar has no continuous-UTC fallback, so its 30m series, which no
    # session cuts, gets windows too; they end where its grid does.
    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    chart, thirty = _range(runtime, "4h", calendar=sessions), _range(runtime, "30m", calendar=sessions)
    for extra in ({}, HOST):
        wire = _native_wire(runtime, chart, contexts=[thirty], identity=WINDOWS, **extra)
        assert set(wire["bar_boundaries"]) == {"AAPL:240", "AAPL:30"}
        ends = [end for _, end in wire["bar_boundaries"]["AAPL:30"]["windows"]]
        assert ends == [opened + 1_800_000 for opened, _ in wire["bar_boundaries"]["AAPL:30"]["windows"]]
        assert [_ny(wire["execution_times"][index]) for index in (1, 3, 5, 6)] == SESSION_CLOSES
    # A clashing series of the symbol keeps every series of it on nominal closes.
    utc = _range(runtime, "4h", hours=120)
    wire = _native_wire(runtime, chart, contexts=[thirty, {**utc, "symbol": "AAPL", "timeframe": "240"}],
                        identity=WINDOWS)
    assert "bar_boundaries" not in wire


def test_windowed_runs_keep_their_own_run_keys(runtime) -> None:
    # The windows loop once rebound ``create``'s ``key``: every windowed run was stored under a
    # series key ("AAPL:60"), so the second one hit the runs table's unique key.
    chart, hourly, _ = _week(runtime)
    for _ in range(2):
        assert "bar_boundaries" in _native_wire(runtime, chart, contexts=[hourly], identity=WINDOWS)
    keys = [row[0] for row in runtime.native.db.execute("SELECT key FROM runs")]
    assert len(keys) == 2 and all(key.startswith("run-") for key in keys)


def test_host_matching_with_requested_data_follows_the_session_close(runtime) -> None:
    from app.backtest.external import visible_contexts
    from app.backtest.pine_request_updates import CONTRACT, from_wire

    chart, _, btc = _week(runtime)
    wire = _native_wire(runtime, chart, contexts=[btc], identity=WINDOWS, **HOST)
    assert set(wire["bar_boundaries"]) == {"AAPL:240"}
    assert [_ny(wire["execution_times"][index]) for index in (1, 3, 5, 6)] == SESSION_CLOSES
    event = bar_event(wire, 1, 2)
    assert _ny(event.event_time_ms) == SESSION_CLOSES[0]
    # The host decides the cut bar at 16:00 and hands the runtime no BTC bar that closes later.
    feed = from_wire({**wire, "request_update_contract": CONTRACT,
                      "identity": {**wire["identity"], "request_update_contract": CONTRACT}})
    updates = feed.advance(event.event_time_ms)
    assert len(updates) == 21 and _ny(updates[-1]["bar"]["time"] * 1000) == "11-24 15:00:00.000"
    assert _ny(updates[-1]["available_at_ms"]) == SESSION_CLOSES[0]
    assert [len(context["bars"]) for context in visible_contexts(wire, event.event_time_ms + 1)] == [21]


@pytest.mark.parametrize("source,libraries", [
    ('x = time(timeframe.period, "0930-1600")', {}),
    ('x = time_close ("D")', {}),
    ('r = ticker.renko(syminfo.tickerid, "Traditional", 1)\nx = request.security(r, "240", close)', {}),
    ("import user/Days/1 as days\nx = days.fresh()", {"user/Days/1": "//@version=6\nlibrary(\"Days\")\n"
                                                      "export fresh() => timeframe.change(\"W\")\n"}),
])
def test_a_script_that_reads_bar_times_or_synthetic_tickers_keeps_nominal_closes(runtime, source, libraries) -> None:
    chart, hourly, _ = _week(runtime)
    script = {"source": '//@version=6\nstrategy("t")\n' + source + "\n", "libraries": libraries}
    native = _native_wire(runtime, chart, contexts=[hourly], identity=WINDOWS, **script)
    # Windows would make the runtime refuse these calls, in the script or a requested expression.
    assert "bar_boundaries" not in native
    assert [_ny(native["execution_times"][index]) for index in (1, 3, 5, 6)] == SESSION_CLOSES
    host = _native_wire(runtime, chart, contexts=[hourly], identity=WINDOWS, **script, **HOST)
    assert host["execution_times"] == [bar["time"] * 1000 + 4 * 3_600_000 - 1 for bar in host["bars"]]


def test_overlapping_datasets_and_explicit_calendars_keep_nominal_closes(runtime) -> None:
    chart, _, btc = _week(runtime)
    # A UTC-aligned AAPL 4h file under the chart's Pine key overlaps the session bars.
    utc = _range(runtime, "4h", hours=120)
    wire = _native_wire(runtime, chart, contexts=[{**utc, "symbol": "AAPL", "timeframe": "240"}], identity=WINDOWS)
    assert "bar_boundaries" not in wire
    calendars = {"schemaVersion": 1, "symbols": []}
    wire = _native_wire(runtime, chart, contexts=[btc], identity=WINDOWS, host_inputs={"barCalendars": calendars})
    assert "bar_boundaries" not in wire


def test_a_chart_signal_keeps_nominal_closes(runtime) -> None:
    # The synthetic chart (Heikin-Ashi here) has its own symbol, which no window names.
    chart, _, btc = _week(runtime)
    wire = _native_wire(runtime, chart, contexts=[btc], identity={**WINDOWS, "ordered_chart_strategy": "ordered-chart-strategy/1"},
                        signal_chart={"transform": "heikin-ashi"}, **HOST)
    assert "bar_boundaries" not in wire
    assert wire["execution_times"] == [bar["time"] * 1000 + 4 * 3_600_000 - 1 for bar in wire["bars"]]


def test_bar_time_and_synthetic_ticker_calls_are_told_from_variables() -> None:
    def reads(text):
        return keeps_nominal_closes({"source": text})

    assert all(map(reads, ['t = time("D")', 'c = time_close ("60")', 'n = timeframe.change("D")',
                           'n = ta.change(time("W"))', 'n = timeframe . change(tf)',
                           'n = (timeframe. // the day\n     change("D"))', 't = time // open\n  ("D")',
                           'c = (time_close)("D")', 'n = (timeframe).change("D")',
                           'h = ticker.heikinashi(syminfo.tickerid)',
                           'v = request.security(syminfo.tickerid, "240", ta.cum(close), calc_bars_count = 2)',
                           'u = "https://example.com" + str.tostring(time("D"))']))
    assert not any(map(reads, ["t = time", "plot(time_close)", "x = input.time(0)", "t = timestamp(2025, 1, 1)",
                               "t = strategy.closedtrades.entry_time(0)", "p = timeframe.period",
                               "t = syminfo.ticker", '// time("D") on a daily chart\nt = time']))
    # Long comment blocks and dividers after the time variable are scanned in linear time.
    started = time.monotonic()
    assert not reads("t = time " + "/" * 5000 + "\nplot(t)")
    assert not reads("// open time\n" * 20_000 + "t = time\n")
    assert not reads('s = "' + '\\"' * 20_000 + "\nt = time\n")  # an unclosed string
    assert time.monotonic() - started < 0.5


def test_a_follow_rebuild_with_windows_runs_in_full() -> None:
    # The adapter extends no history with windows, so no worker starts just to say so.
    from app.backtest.native_follow_sessions import FOLLOW_CONTRACT, FollowSessions

    def open_worker(*args):
        raise AssertionError("a worker started")

    wire = {"identity": {"follow_session": FOLLOW_CONTRACT}, "bars": [], "bar_boundaries": {"AAPL:240": {}}}
    assert FollowSessions(open_worker).run("base", {}, wire, threading.Event()) is None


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
    # The 13:30 4h bar sees the 1h bar that ends with it at 16:00 (close 100.5 + 6). Host matching
    # that requests a cut stock series keeps nominal closes and sees it at 17:30 instead.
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


@pytest.mark.skipif(not os.environ.get("NATIVE_TEST_PYTHON"), reason="requires the installed Pine runtime")
@pytest.mark.parametrize("mode", ["NATIVE", "CANDLESCOPE"])
def test_the_pine_runtime_reads_an_uncut_series_of_a_windowed_symbol(runtime, mode) -> None:
    from tests.test_native_backtests import terminal
    from tests.test_native_strategy_plugins import plugin

    sessions = calendar_by_id(ALPACA_CALENDAR_ID)
    chart, thirty = _range(runtime, "4h", calendar=sessions), _range(runtime, "30m", calendar=sessions)
    runtime.native.resolver = plugin
    source = ('//@version=6\nstrategy("thirty")\n'
              'plot(request.security("AAPL", "30", time_close))\nplot(time_close)\n')
    record = runtime.native.create(_runtime_payload(chart, source, [thirty], mode), f"thirty-{mode}")
    result = terminal(runtime.native, record["run_id"], timeout=60)
    assert result["state"] == "COMPLETED", result.get("error")
    requested, closes = _plots(result)
    # The registered symbol resolves its 30m series (no missing calendar timeframe), whose last
    # bar in each chart bar ends with it, at the session close for a cut chart bar.
    assert [closes[index] for index in (1, 3, 5, 6)] == [
        "11-24 16:00:00.000", "11-25 16:00:00.000", "11-26 16:00:00.000", "11-28 13:00:00.000"]
    assert requested == closes


@pytest.mark.skipif(not os.environ.get("NATIVE_TEST_PYTHON"), reason="requires the installed Pine runtime")
def test_host_matching_that_requests_the_chart_series_keeps_session_closes(runtime) -> None:
    from tests.test_native_backtests import terminal
    from tests.test_native_strategy_plugins import plugin

    chart = _range(runtime, "4h", calendar=calendar_by_id(ALPACA_CALENDAR_ID))
    runtime.native.resolver = plugin
    source = ('//@version=6\nstrategy("itself")\n'
              'plot(request.security("AAPL", "240", close))\nplot(time_close)\n')
    record = runtime.native.create(_runtime_payload(chart, source, [chart], "CANDLESCOPE"), "itself")
    result = terminal(runtime.native, record["run_id"], timeout=60)
    assert result["state"] == "COMPLETED", result.get("error")
    requested, closes = result["result"]["graphics"][0]["values"], _plots(result)[1]
    # The runtime reads the request from the chart (never ``na``) and closes cut bars with the session.
    assert requested == [100.5 + index for index in range(7)]
    assert [closes[index] for index in (1, 3, 5, 6)] == [
        "11-24 16:00:00.000", "11-25 16:00:00.000", "11-26 16:00:00.000", "11-28 13:00:00.000"]


def _runtime_payload(chart: dict, source: str, contexts: list[dict], mode: str) -> dict:
    return {"language": "pine", "source": source, "contexts": contexts,
            **{key: chart[key] for key in ("dataset_id", "data_epoch", "snapshot_hash", "start_time_ms",
                                           "end_time_ms", "interval", "exchange", "market_type")},
            "context": {"symbol": chart["symbol"], "timeframe": chart["timeframe"]},
            **(HOST if mode == "CANDLESCOPE" else {})}


def _plots(result: dict) -> list[list[str]]:
    return [[None if value is None else _ny(int(value)) for value in plot["values"]]
            for plot in result["result"]["graphics"]]


@pytest.mark.skipif(not os.environ.get("NATIVE_TEST_PYTHON"), reason="requires the installed Pine runtime")
@pytest.mark.parametrize("mode", ["NATIVE", "CANDLESCOPE"])
def test_the_pine_runtime_closes_a_cut_bar_with_the_session(runtime, mode) -> None:
    from tests.test_native_backtests import terminal
    from tests.test_native_strategy_plugins import plugin

    chart, _, btc = _week(runtime)
    runtime.native.resolver = plugin
    source = ('//@version=6\nstrategy("cut")\n'
              'b = request.security("BTCUSDT", "60", time_close)\n'
              'plot(time_close)\nplot(b)\nplot(timenow)\n')
    record = runtime.native.create(_runtime_payload(chart, source, [btc], mode), f"closes-{mode}")
    result = terminal(runtime.native, record["run_id"], timeout=60)
    assert result["state"] == "COMPLETED", result.get("error")
    closes, btc_closes, clocks = _plots(result)
    # time_close, the clock and the requested 24h market all stop at 16:00 (13:00 on the half day).
    assert [closes[index] for index in (1, 3, 5, 6)] == ["11-24 16:00:00.000", "11-25 16:00:00.000",
                                                         "11-26 16:00:00.000", "11-28 13:00:00.000"]
    assert [btc_closes[index] for index in (1, 3, 5, 6)] == [closes[index] for index in (1, 3, 5, 6)]
    assert [clocks[index] for index in (1, 3, 5, 6)] == SESSION_CLOSES


@pytest.mark.skipif(not os.environ.get("NATIVE_TEST_PYTHON"), reason="requires the installed Pine runtime")
def test_print_ticks_with_requested_data_run_to_the_session_close(runtime) -> None:
    from tests.test_native_backtests import terminal
    from tests.test_native_strategy_plugins import plugin

    chart = _week(runtime)[0]
    # The runtime takes no lower-timeframe request on print ticks, so BTC comes at the chart's 4h.
    btc = _range(runtime, "4h", exchange="binance", market_type="spot", symbol="BTCUSDT", hours=120)
    runtime.native.resolver = plugin
    # Four prints rebuild each frozen bar (open, high, low, close; volume 10) in its first minutes.
    events, sequence = [], 0
    bars = runtime.native._freeze(chart)
    for bar in bars:
        for offset, price in enumerate((bar["open"], bar["high"], bar["low"], bar["close"])):
            sequence += 1
            events.append({"time_ms": bar["time"] * 1000 + offset * 60_000, "role": "TRADES",
                           "payload": {"source_event_kind": "AGG_TRADE", "source_sequence": sequence,
                                       "price": str(price), "qty": "2.5"}})
    source = ('//@version=6\nstrategy("ticks", calc_on_every_tick=true)\n'
              'b = request.security("BTCUSDT", "240", time_close)\n'
              'plot(time_close)\nplot(b)\n')
    payload = {**_runtime_payload(chart, source, [btc], "CANDLESCOPE"), "execution_fidelity": "TRADE_TAPE",
               "execution_data": {"symbol": "AAPL", "events": events}, "cost_sensitivity_mode": "SKIP"}
    record = runtime.native.create(payload, "print-ticks")
    result = terminal(runtime.native, record["run_id"], timeout=60)
    assert result["state"] == "COMPLETED", result.get("error")
    # The cut bar's last observation, its close, comes at the session close.
    group = result["result"]["raw_output"]["execution_schedule"][1]
    assert _ny(group[-1]["evaluation"]["request_observed_at_ms"]) == SESSION_CLOSES[0]
    closes, btc_closes = _plots(result)[:2]
    # The cut bars close with the session; the latest BTC 4h bar then is the one ending 15:00.
    assert [closes[index] for index in (1, 6)] == ["11-24 16:00:00.000", "11-28 13:00:00.000"]
    assert [btc_closes[index] for index in (1, 6)] == ["11-24 15:00:00.000", "11-28 11:00:00.000"]
