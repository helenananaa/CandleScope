from app.api.v1.stream_indicator_payloads import _script_runtime_request
from candlescope_plugin_sdk import Bar


def test_pine_session_identity_is_subscription_local_and_excludes_http_ranges():
    first = dict(language="pine", script="plot(close)", exchange="binance",
                 market_type="spot", symbol="BTCUSDT", interval="1m")
    second = dict(first)
    a = _script_runtime_request(first, [], transport="websocket.snapshot")
    again = _script_runtime_request(first, [], transport="websocket.snapshot")
    b = _script_runtime_request(second, [], transport="websocket.snapshot")
    assert a.options["pineSessionId"] == again.options["pineSessionId"]
    assert a.options["pineSessionId"] != b.options["pineSessionId"]
    assert "pineSessionId" not in _script_runtime_request(
        first, [], transport="http.range"
    ).options
    assert "pineSessionId" not in _script_runtime_request(
        {**first, "language": "community-lang"}, [], transport="websocket.snapshot"
    ).options


def test_pine_owner_survives_reconnect_and_keeps_restart_epoch_separate():
    meta = dict(language="pine", script="plot(close)", exchange="binance", market_type="spot",
                symbol="BTCUSDT", interval="1m", pineSessionOwner="workspace/window/cell/indicator")
    first = _script_runtime_request(dict(meta), [], transport="websocket.snapshot")
    resumed = _script_runtime_request({**meta, "params": {"__pineSessionEpoch": "restart"}}, [], transport="websocket.snapshot")
    other = _script_runtime_request({**meta, "pineSessionOwner": "other"}, [], transport="websocket.snapshot")
    assert first.options["pineSessionId"] == resumed.options["pineSessionId"] != other.options["pineSessionId"]
    assert resumed.options["pineSessionEpoch"] == "restart"


def test_pine_reconnect_keeps_the_requested_history_origin():
    meta = dict(language="pine", script="plot(close)", exchange="binance", market_type="spot",
                symbol="BTCUSDT", interval="1m", pineSessionOwner="workspace/window/cell/origin")
    window = lambda *times: [Bar(time=t, open=1, high=1, low=1, close=1, volume=1) for t in times]
    origin = lambda bars, **extra: _script_runtime_request(
        {**meta, **extra}, bars, transport="websocket.snapshot").options["pineRequestOrigin"]
    assert origin(window(600, 660)) == 600
    assert origin(window(660, 720)) == 600
    assert origin(window(60, 720)) == 60
    assert origin(window(720), params={"__pineSessionEpoch": "restart"}) == 720
    assert origin(window(720), params={"__pineAlerts": True}) == 60
    assert origin(window(720), script="plot(open)") == 720
    assert origin(window(780)) == 780
