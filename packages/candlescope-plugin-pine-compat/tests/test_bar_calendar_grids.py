"""Frozen candle windows reach the runtime as host bar calendars.

These are the host-bar-boundaries/1 scenarios (DST-shortened windows, a
two-day grid, requests, timeframe.change, missing windows, realtime parity, a
daily grid cut at 00:00 Asia/Shanghai), now through ``$barCalendars``. The
calendars keep Etc/UTC, so only bar boundaries change.
"""
import pine_compat
import pytest

from candlescope_plugin_pine_compat import bar_grids

DAY = 86_400_000
HOUR = 3_600_000

# Irregular, contiguous daily windows: the third one opens an hour early (DST).
WINDOWS = [[0, DAY], [DAY, 2 * DAY - HOUR], [2 * DAY - HOUR, 3 * DAY - HOUR], [3 * DAY - HOUR, 4 * DAY - HOUR]]
TWO_DAYS = [[0, WINDOWS[1][1]], [WINDOWS[2][0], WINDOWS[3][1]]]
BARS = [dict(time=open_, open=1, high=2, low=0, close=1, volume=1) for open_, _ in WINDOWS]
ENDS = [end for _, end in WINDOWS]


def options(windows=WINDOWS):
    """What the native adapter hands the runtime for a chart and a 2D context with frozen windows."""
    grids = {"TEST:1D": {"id": "test-day/1", "windows": windows},
             "TEST:2D": {"id": "test-two-days/1", "windows": TWO_DAYS}}
    supplied = {"TEST:2D": [BARS[0], BARS[2]], "$barCalendars": bar_grids.calendars(grids)}
    bar_grids.alias_streams(supplied, grids, "TEST:1D", BARS)
    return dict(chart_symbol="TEST", chart_timeframe="1D", request_bars=supplied)


def plots(source, bars=BARS, **kwargs):
    return [plot["values"] for plot in pine_compat.run_script(source, bars, **kwargs)["plots"]]


def test_windows_govern_closes_cross_period_requests_and_changes():
    assert plots('''//@version=6
indicator("windows")
plot(time_close)
plot(time_close("D"))
plot(time_close("2D"))
plot(request.security(syminfo.tickerid, "D", time_close))
plot(request.security(syminfo.tickerid, "2D", time_close))
plot(timeframe.change("2D") ? 1 : 0)
''', **options()) == [
        ENDS, ENDS, [TWO_DAYS[0][1]] * 2 + [TWO_DAYS[1][1]] * 2, ENDS,
        [None, TWO_DAYS[0][1], TWO_DAYS[0][1], TWO_DAYS[1][1]], [0, 0, 1, 0]]


def test_only_the_boundaries_change():
    # Etc/UTC calendars labelled with the UTC date of each open: every other clock value is
    # what the runtime gives the same bars without windows.
    source = '''//@version=6
indicator("labels")
plot(time_tradingday)
plot(dayofmonth)
plot(dayofweek)
plot(hour)
plot(syminfo.timezone == "Etc/UTC" ? 1 : 0)
plot(ta.vwap)
plot(timestamp(2024, 1, 2))
'''
    windowed = plots(source, **options())
    assert windowed == plots(source, chart_symbol="TEST", chart_timeframe="1D")
    assert windowed[0] == [0, DAY, DAY, 2 * DAY]


@pytest.mark.parametrize("expr", ['time_close("3D")', 'timeframe.change("3D") ? 1 : 0'])
def test_a_timeframe_the_host_did_not_freeze_fails_instead_of_using_utc(expr):
    with pytest.raises(ValueError, match="missing bar calendar timeframe"):
        plots(f'//@version=6\nindicator("missing")\nplot({expr})\n', **options())


def test_a_chart_bar_outside_the_frozen_windows_fails():
    with pytest.raises(ValueError, match="missing bar calendar coverage"):
        plots('//@version=6\nindicator("missing")\nplot(time_close)\n', **options(WINDOWS[:2]))


@pytest.mark.parametrize("windows", [[], [[1, 0]], [[0, 2], [1, 3]], [[False, DAY]], [[0, DAY, 1]]])
def test_invalid_windows_fail(windows):
    with pytest.raises((ValueError, TypeError)):
        plots('//@version=6\nindicator("bad")\nplot(time_close)\n', **options(windows))


def test_realtime_replacement_and_confirmation_match_batch():
    source = '//@version=6\nindicator("stream")\nplot(time_close)\nplot(ta.sma(close, 2))\n'
    session = pine_compat.create_realtime_session(source, **options())
    session.seed(BARS[:1])
    session.update_forming({**BARS[1], "close": 2})
    session.update_forming(BARS[1])
    session.update_confirmed(BARS[1])
    for bar in BARS[2:]:
        session.update_confirmed(bar)
    assert session.result()["plots"] == pine_compat.run_script(source, BARS, **options())["plots"]


def test_a_daily_grid_cut_in_another_timezone():
    # Daily candles cut at 00:00 Asia/Shanghai (16:00 UTC), weeks from Monday. The calendar
    # keeps Etc/UTC, so dates and the trading day stay those of each candle's UTC open.
    base = 1_704_067_200_000  # 2024-01-01T00:00:00Z, a Monday
    cut = base - 8 * HOUR
    daily = [[cut + i * DAY, cut + (i + 1) * DAY] for i in range(14)]
    weekly = [[cut, cut + 7 * DAY], [cut + 7 * DAY, cut + 14 * DAY]]
    bars = [dict(time=cut + i * DAY, open=1, high=2, low=0, close=1, volume=1) for i in range(10)]
    calendars = bar_grids.calendars({"BINANCE:BTCUSDT:1D": {"windows": daily},
                                     "BINANCE:BTCUSDT:W": {"windows": weekly}})
    assert plots('''//@version=6
indicator("shanghai")
plot(time_close - time)
plot(dayofmonth)
plot(dayofweek)
plot(time_tradingday)
plot(timeframe.change("W") ? 1 : 0)
plot(time_close("W"))
plot(syminfo.timezone == "Etc/UTC" ? 1 : 0)
''', bars, chart_symbol="BINANCE:BTCUSDT", chart_timeframe="1D",
                 request_bars={"$barCalendars": calendars}) == [
        [DAY] * 10,
        [31, *range(1, 10)],
        [1, 2, 3, 4, 5, 6, 7, 1, 2, 3],
        [base + (i - 1) * DAY for i in range(10)],
        [0] * 7 + [1, 0, 0],
        [cut + 7 * DAY] * 7 + [cut + 14 * DAY] * 3,
        [1] * 10,
    ]


def test_an_explicit_calendar_keeps_its_symbol():
    explicit = {"schemaVersion": 1, "symbols": [{"symbol": "TEST", "timezone": "America/New_York",
                                                 "timeframes": [{"timeframe": "D", "intervals": [
                                                     {"open": 0, "close": DAY, "tradingDay": 0}]}]}]}
    merged = bar_grids.calendars({"TEST:1D": {"windows": WINDOWS}, "OTHER:60": {"windows": [[0, HOUR]]}}, explicit)
    assert [item["symbol"] for item in merged["symbols"]] == ["TEST", "OTHER"]
    assert merged["symbols"][0] == explicit["symbols"][0]
    assert merged["symbols"][1] == {"symbol": "OTHER", "timezone": "Etc/UTC", "timeframes": [
        {"timeframe": "60", "intervals": [{"open": 0, "close": HOUR, "tradingDay": 0}]}]}


@pytest.mark.parametrize("timeframe,opens", [
    ("60", [0, HOUR, 3 * HOUR]),
    ("1D", [DAY, 2 * DAY]),
    ("W", [4 * DAY, 11 * DAY, 25 * DAY]),
    ("2W", [4 * DAY]),
    ("M", [0, 31 * DAY, 59 * DAY]),
    ("3M", [90 * DAY]),
    ("15S", [0, 15_000]),
])
def test_nominal_windows_keep_the_closes_of_an_unregistered_series(timeframe, opens):
    # A registered chart symbol keeps its other requested timeframes on the closes the runtime
    # gave them before: for each bar, time_close of that timeframe on a series without windows.
    windows = bar_grids.nominal_windows(timeframe, opens)["windows"]
    assert len(windows) == 1000
    bars = [dict(time=opened, open=1, high=2, low=0, close=1, volume=1) for opened in opens]
    expected = plots('//@version=6\nindicator("nominal")\nplot(time_close)\n', bars,
                     chart_symbol="TEST", chart_timeframe=timeframe)[0]
    closes = [min(close, following) for close, following in zip(expected, [*opens[1:], expected[-1]])]
    assert [window for window in windows if window[0] in opens] == [list(pair) for pair in zip(opens, closes)]
    assert all(left[1] <= right[0] for left, right in zip(windows, windows[1:]))
