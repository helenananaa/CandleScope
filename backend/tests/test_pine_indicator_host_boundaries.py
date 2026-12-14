"""Production host boundaries with local candles and a controlled sidecar."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from candlescope_plugin_sdk import AnalyzeResult, Bar, ExecuteBatchRequest, MarketContext

from app.indicator.calculation_registry import CalculationRegistry
from app.indicator.pine_calculation import PineCalculationRuntime
from app.indicator.pine_host import PineHostInputs
from app.indicator.pine_host_inputs import requested_data
from app.indicator.runtime_routes import IndicatorRuntimeRoute, IndicatorRuntimeRoutes
from app.indicator.runtime_service import IndicatorRuntimeService
from app.plugins.lifecycle.script_bundle import PINE_ID
from tests.test_pine_host_inputs import _LocalCandles, _requested_markets
from tests.test_pine_host_completion import bar, request
from tests.test_script_runtime_bases import Runtime, Counting, live, bars
from candlescope_plugin_pine_compat.host_inputs import normalize_indicator_options


@pytest.mark.parametrize("boundary,last", [(359998, 240), (359999, 300)])
def test_anchored_chart_reads_only_confirmed_requested_minutes(boundary, last):
    chart = Bar(time=60, open=1, high=1, low=1, close=1, volume=1)
    sdk = ExecuteBatchRequest(source='plot(request.security("BINANCE:ETHUSDT","1",close))',
        context=MarketContext("binance", "spot", "BTCUSDT", "5m~a1~60000"), bars=(chart,),
        options={"pineRevealedBoundaryMs": boundary})
    provider = _LocalCandles([replace(chart, time=t) for t in range(0, 421, 60)])
    result = requested_data(sdk, _requested_markets("BINANCE:ETHUSDT"), provider)
    assert "pineRequestError" not in result
    assert result["pineRequestBars"]["BINANCE:ETHUSDT:1"][-1]["time"] == last * 1000
    assert result["pineRequestObservation"]["observedAtMs"] == boundary
    assert provider.calls[-1][1] == boundary


@pytest.mark.anyio
async def test_extended_catalog_grid_is_bound_once_and_accepted_by_the_adapter(monkeypatch):
    def catalog(*args):
        return {"priceTickSize": "0.10", "quantityStep": "0.001", "quoteAsset": "USDT"}
    monkeypatch.setattr("app.indicator.pine_host_inputs.get_cached_symbol_metadata", catalog)
    monkeypatch.setattr("app.indicator.pine_host.get_cached_symbol_metadata", catalog)
    async def analyze(_, payload):
        normalize_indicator_options(payload.options)
        return AnalyzeResult(ok=True, executable=True)

    raw = replace(request(params={"__pineHost": {"libraries": {}}}), source="plot(close)")
    prepared, failure = await PineHostInputs(lambda: None).prepare(
        raw, SimpleNamespace(analyze=analyze), PINE_ID)
    assert failure is None, failure
    options = prepared.to_sdk_request().options
    assert "chartMetadata" not in options["pineHost"]
    assert normalize_indicator_options(options)["pineChartMetadata"]["priceTickSize"] == "0.10"


@pytest.mark.anyio
@pytest.mark.parametrize("symbol,venue,market,ticker", [
    ("BINANCE:ETHUSDT.P", "binance", "futures", "ETHUSDT"),
    ("BINANCE:ETHUSDT", "binance", "spot", "ETHUSDT"),
    ("OKX:ETH-USDT", "okx", "spot", "ETH-USDT"),
])
async def test_extended_request_uses_one_market_for_lease_query_and_metadata(
        monkeypatch, symbol, venue, market, ticker):
    opened, released, calls, metadata = [], [], [], []
    def catalog(exchange, market_type, symbol):
        metadata.append((exchange, market_type, symbol))
    monkeypatch.setattr("app.indicator.pine_host.get_cached_symbol_metadata", catalog)

    class Provider:
        async def ensure_stream(self, **kwargs):
            opened.append(kwargs)
        async def release_stream(self, **kwargs):
            released.append(kwargs)
        def query(self, symbol, interval, **kwargs):
            calls.append((kwargs["exchange"], kwargs["market_type"], symbol))
            close = 215 if kwargs["market_type"] == "futures" else 105
            return SimpleNamespace(bars=[replace(bar(0), close=close), bar(1), bar(2)],
                                   history_state="ready", missing_ranges=[])

    async def analyze(*args):
        return AnalyzeResult(ok=True, executable=True, meta={
            "hostBindings": {"chartSymbol": "OKX:BTC-USDT", "chartTimeframe": "1"},
            "hostRequirements": _requested_markets(symbol),
        })
    raw = replace(request(params={"__pineHost": {"libraries": {}}}, transport="websocket.snapshot",
                          options={"pineLeaseId": "chart"}),
                  source=f'plot(request.security("{symbol}", "1", close))',
                  exchange="okx", symbol="BTC-USDT", bars=(bar(0),))
    host = PineHostInputs(lambda: Provider())
    try:
        prepared, failure = await host.prepare(raw, SimpleNamespace(analyze=analyze), PINE_ID)
        assert failure is None, failure
        assert calls == [(venue, market, ticker)]
        assert (opened[0]["exchange"], opened[0]["market_type"], opened[0]["symbol"]) == calls[0]
        assert metadata[-1] == calls[0]
        context, = prepared.options["pineHost"]["contexts"]
        assert context["symbol"] == symbol
        assert [row["close"] for row in context["bars"]] == [215 if market == "futures" else 105]
    finally:
        await host.release("chart")
    assert released == opened


@pytest.mark.anyio
@pytest.mark.parametrize("disable_during_sweep", [False, True])
async def test_disabling_pine_frees_all_idle_calculation_slots(tmp_path, disable_during_sweep):
    runtime = Runtime(tmp_path)
    runtime.activate()
    host = Counting(runtime)
    service = IndicatorRuntimeService(IndicatorRuntimeRoutes((
        IndicatorRuntimeRoute("pine", "sidecar", PINE_ID),)), host=host)
    now = [0]
    registry = service.calculations = CalculationRegistry(
        clock=lambda: now[0], idle_seconds=1, sweep_seconds=0.01)
    freed = set()
    async def release(owner):
        freed.add(owner)
    service.release_inputs = release
    async def create(owner_id):
        calc = await PineCalculationRuntime.open(service, request(), owner_id=owner_id,
                                                 series_reference="fixture", start=1)
        await host.execute_batch(PINE_ID, live(bars(3), stream=owner_id))
        return calc

    ids = {await registry.open(create) for _ in range(8)}
    assert len(host.outputs) == 8 and len(host.windows[PINE_ID]) == 8
    runtime.packages[PINE_ID]["coreReady"] = False
    now[0] = 2
    try:
        if disable_during_sweep:
            # The activation has been revoked but is still draining. A failed
            # release must not open capacity until the owner is actually gone.
            for _ in range(100):
                if registry.snapshot()["retiring"] == 8:
                    break
                await asyncio.sleep(0.01)
            assert registry.snapshot()["retiring"] == 8
            await asyncio.sleep(0.03)
            assert not freed
        runtime.running.clear()
        for _ in range(100):
            if registry.snapshot()["entries"] == 0:
                break
            await asyncio.sleep(0.01)
        assert registry.snapshot()["entries"] == 0
        assert freed == ids and not host.outputs and not host.windows[PINE_ID]
    finally:
        runtime.packages[PINE_ID]["coreReady"] = True
        runtime.activate()
        try:
            if not registry.snapshot()["entries"]:
                assert await registry.open(create) not in ids
        finally:
            await service.stop()


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["unconfirmed", "future", "on_boundary"])
async def test_extended_replay_does_not_promote_forming_or_future_bars(kind):
    end = bar(1).time * 1000 - (2 if kind == "future" else 1)
    raw = replace(request(params={"__pineHost": {"libraries": {}}},
                          options={"pineRevealedBoundaryMs": end}), bars=(bar(0, False),))
    async def analyze(*args):
        return AnalyzeResult(ok=True, executable=True, meta={
            "hostBindings": {"chartSymbol": "BINANCE:BTCUSDT", "chartTimeframe": "1"},
            "hostRequirements": _requested_markets("BINANCE:ETHUSDT"),
        })
    remote = [bar(-1), bar(0, kind != "unconfirmed")]
    manager = SimpleNamespace(query=lambda *args, **kwargs: SimpleNamespace(
        bars=remote, history_state="ready", missing_ranges=[]))
    prepared, failure = await PineHostInputs(lambda: manager).prepare(
        raw, SimpleNamespace(analyze=analyze), PINE_ID)
    assert failure is None
    context, = prepared.options["pineHost"]["contexts"]
    assert not context["forming"]
    assert [row["time"] for row in context["bars"]] == (
        [bar(-1).time, bar(0).time] if kind == "on_boundary" else [bar(-1).time]
    )


def test_local_request_resolves_perpetual_without_a_spot_alias():
    calls = []
    candle = Bar(time=120, open=1, high=1, low=1, close=1, volume=1)
    sdk = ExecuteBatchRequest(source="", context=MarketContext("okx", "spot", "BTC-USDT", "1m"),
                              bars=(candle,))
    provider = _LocalCandles([candle])
    query = provider.query
    def record(symbol, interval, **kwargs):
        calls.append((kwargs["exchange"], kwargs["market_type"], symbol))
        return query(symbol, interval, **kwargs)
    provider.query = record
    requirement = _requested_markets("BINANCE:ETHUSDT.P")
    result = requested_data(sdk, requirement, provider)
    assert "pineRequestError" not in result
    assert set(calls) == {("binance", "futures", "ETHUSDT")}
    calls.clear()
    explicit = {"symbol": "BINANCE:ETHUSDT.P", "timeframe": "1", "marketType": "spot"}
    result = requested_data(replace(sdk, options={"pineRequestContexts": [explicit]}), requirement, provider)
    assert "PINE_REQUEST_MARKET_CONFLICT" in result["pineRequestError"]
    assert not calls


@pytest.mark.anyio
async def test_extended_request_preserves_explicit_market_and_rejects_conflicting_spot():
    symbol = "BINANCE:ETHUSDT.P"
    async def analyze(*args):
        return AnalyzeResult(ok=True, executable=True, meta={
            "hostBindings": {"chartSymbol": "BINANCE:BTCUSDT", "chartTimeframe": "1"},
            "hostRequirements": _requested_markets(symbol),
        })
    calls = []
    def query(ticker, interval, **kwargs):
        calls.append((ticker, kwargs["market_type"]))
        return SimpleNamespace(bars=[bar(0)], history_state="ready", missing_ranges=[])

    host = PineHostInputs(lambda: SimpleNamespace(query=query))
    for market in ("usdm", "spot"):
        context = {"symbol": symbol, "timeframe": "1", "marketType": market}
        raw = replace(request(params={"__pineHost": {"libraries": {}}, "__pineContexts": [context]}),
                      source=f'plot(request.security("{symbol}", "1", close))')
        _, failure = await host.prepare(raw, SimpleNamespace(analyze=analyze), PINE_ID)
        if market == "usdm":
            assert failure is None
        else:
            assert failure.diagnostics[0].code == "PINE_REQUEST_MARKET_CONFLICT"
    assert calls == [("ETHUSDT", "usdm")]
