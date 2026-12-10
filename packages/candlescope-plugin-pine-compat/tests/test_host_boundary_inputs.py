"""Frozen chart windows, as host bar calendars, coexist with explicit Pine Host inputs."""
import pytest

from candlescope_plugin_sdk import Bar, ExecuteBatchRequest, MarketContext
from candlescope_plugin_pine_compat import PineCompatRuntimePlugin


def test_calendar_indicator_preserves_metadata_and_requested_streams():
    start, end = 1709960400000, 1710046800000
    row = dict(time=start // 1000, open=10, high=12, low=9, close=11, volume=1)
    request = ExecuteBatchRequest(
        source='''//@version=6
indicator("combined Host inputs")
plot(time_close)
plot(syminfo.mintick)
plot(request.security("BINANCE:ETHUSDT", "1D", close))
''',
        context=MarketContext("binance", "spot", "BTCUSDT", "1d~c1~America/New_York"),
        bars=(Bar(**row),),
        options={
            "barBasis": {"id": "frozen-day/1", "windows": [[start, end]]},
            "pineChartMetadata": {"priceTickSize": "0.01", "currency": "USD"},
            "pineHost": {
                "contexts": [{"symbol": "BINANCE:ETHUSDT", "timeframe": "1D",
                              "bars": [{**row, "close": 12}]}],
                "symbolMetadata": {"BINANCE:ETHUSDT": {"priceTickSize": "0.01", "currency": "USD"}},
            },
        },
    )
    result = PineCompatRuntimePlugin().execute_batch(request)
    assert result.ok, result.diagnostics
    assert [[point.value for point in line.points] for line in result.output.series] == [[end], [0.01], [12]]


def test_a_calendar_indicator_keeps_same_symbol_requests_on_their_closes():
    # Registering the chart's windows registers its symbol; its hourly request keeps the closes
    # the runtime gave it before (open + 1h) instead of failing for a missing timeframe.
    start, end = 1709960400000, 1710046800000
    hours = [dict(time=(start + index * 3_600_000) // 1000, open=10, high=40, low=9, close=10 + index, volume=1)
             for index in range(24)]
    request = ExecuteBatchRequest(
        source='''//@version=6
indicator("same-symbol hours")
plot(time_close)
plot(request.security(syminfo.tickerid, "60", time_close))
plot(request.security(syminfo.tickerid, "60", close))
''',
        context=MarketContext("binance", "spot", "BTCUSDT", "1d~c1~America/New_York"),
        bars=(Bar(time=start // 1000, open=10, high=40, low=9, close=33, volume=1),),
        options={
            "barBasis": {"id": "frozen-day/1", "windows": [[start, end]]},
            "pineHost": {"contexts": [{"symbol": "BINANCE:BTCUSDT", "timeframe": "60", "bars": hours}]},
        },
    )
    result = PineCompatRuntimePlugin().execute_batch(request)
    assert result.ok, result.diagnostics
    assert [[point.value for point in line.points] for line in result.output.series] == [[end], [end], [33]]


def test_host_matching_hands_session_windows_to_the_runtime():
    # ADR-DATA-002 §7.6: a stock session cuts the last bar of the day short; the windows end it there.
    from candlescope_plugin_pine_compat import external_strategy, native_strategy
    from candlescope_plugin_pine_compat.external_stream import Stream

    assert external_strategy.describe()["bar_calendars"] == "host-bar-calendars/1"
    assert native_strategy.describe()["bar_calendars"] == "host-bar-calendars/1"
    windows = {"AAPL:240": {"id": "candlescope.session-closes/1:test", "windows": [[0, 14_400_000], [14_400_000, 23_400_000]]}}
    request = {"context": {"symbol": "AAPL", "timeframe": "240"}, "contexts": [], "bar_boundaries": windows}
    supplied = external_strategy.request_environment(request)
    assert "$boundaries" not in supplied
    assert supplied["$barCalendars"] == {"schemaVersion": 1, "symbols": [{
        "symbol": "AAPL", "timezone": "Etc/UTC", "timeframes": [{"timeframe": "240", "intervals": [
            {"open": 0, "close": 14_400_000, "tradingDay": 0},
            {"open": 14_400_000, "close": 23_400_000, "tradingDay": 0}]}]}]}
    assert "$barCalendars" not in external_strategy.request_environment({**request, "bar_boundaries": None})
    # A stream opening may carry them too: it passes the field check and stops at the contracts.
    with pytest.raises(ValueError, match="explicit stream and tick contracts required"):
        Stream({**request, "source": ""}, None, None)


def test_native_requests_keep_both_spellings_of_a_windowed_daily_series():
    # host-bar-boundaries/1 bound a request for "D" to the windowed "1D" series; calendars
    # share the intervals, and the adapter supplies the stream under both spellings.
    from candlescope_plugin_pine_compat import native_strategy

    day = 86_400_000
    bars = [dict(time=index * 86_400, open=1, high=2, low=0, close=1, volume=1) for index in range(2)]
    windows = {"id": "w", "windows": [[0, day], [day, 2 * day]]}
    explicit = {"schemaVersion": 1, "symbols": [{"symbol": "X:Z", "timezone": "Etc/UTC", "timeframes": [
        {"timeframe": "W", "intervals": [{"open": 0, "close": 7 * day, "tradingDay": 0}]}]}]}
    request = {"context": {"symbol": "X:Y", "timeframe": "1D"}, "bars": bars,
               "contexts": [{"symbol": "X:Z", "timeframe": "1W", "bars": bars[:1]}],
               "bar_boundaries": {"X:Y:1D": windows, "X:Z:1W": windows},
               "host_inputs": {"barCalendars": explicit}}
    supplied = native_strategy.requested_bars(request)
    assert supplied["X:Y:D"] == [{**bar, "time": bar["time"] * 1000} for bar in bars]
    assert supplied["X:Z:W"] is supplied["X:Z:1W"]
    # The user's explicit calendar keeps its symbol; the frozen windows describe the others.
    assert [item["symbol"] for item in supplied["$barCalendars"]["symbols"]] == ["X:Z", "X:Y"]
    assert supplied["$barCalendars"]["symbols"][0] == explicit["symbols"][0]
