from types import SimpleNamespace
from dataclasses import replace
from bisect import bisect_left, bisect_right

import pytest

from app.indicator.pine_host_inputs import requested_data
from candlescope_plugin_sdk import Bar, ExecuteBatchRequest, MarketContext


class _LocalCandles:
    query_row_limit = 10_000

    def __init__(self, bars, *, gap_ms=None, pending=False):
        self.bars = bars
        self.times = [bar.time * 1000 for bar in bars]
        self.gap_ms = gap_ms
        self.pending = pending
        self.calls = []

    def series_calendar(self, *_args, **_kwargs):
        return None

    def query(self, symbol, interval, *, start_ms=None, end_ms, limit, **kwargs):
        self.calls.append((start_ms, end_ms, limit))
        start = bisect_left(self.times, start_ms) if start_ms is not None else 0
        stop = bisect_right(self.times, end_ms)
        missing = self.gap_ms is not None and (start_ms or 0) <= self.gap_ms <= end_ms
        if missing and self.pending:
            return SimpleNamespace(bars=[], missing_ranges=[], history_state='pending')
        return SimpleNamespace(bars=self.bars[max(start, stop - min(limit, self.query_row_limit)):stop],
                               missing_ranges=[self.gap_ms] if missing else [], history_state='ready')


def _requested_markets(*symbols, timeframe='1'):
    return {'requests': [{'function': 'request.security', 'symbol': {'kind': 'literal', 'value': symbol},
                          'timeframe': {'kind': 'literal', 'value': timeframe}} for symbol in symbols]}


def _provider(query):
    return SimpleNamespace(query=query, query_row_limit=10_000, series_calendar=lambda *_a, **_kw: None)


def _daily(expression, symbol='"BINANCE:ETHUSDT"'):
    return f'plot(request.security({symbol}, "D", {expression}))'


@pytest.mark.parametrize('calls,available,limit', [
    (_daily('ta.sma(close, 50)'), 60, 51),
    (_daily('ta.ema(close, 50)'), 10_100, 10_000),
    (_daily('ta.ema(close, 50)'), 60, 10_000),
    (_daily('ta.sma(close, 6000)'), 6_100, 10_000),
    (_daily('close'), 60, 2),
    # A dynamic call can resolve to the same context as the literal one.
    (_daily('close') + '\n' + _daily('ta.sma(close, 50)', 'input.symbol("BINANCE:ETHUSDT")'), 60, 10_000),
])
def test_daily_requested_history_warms_up_before_the_first_minute(calls, available, limit):
    day = 86_400
    bucket = 20_000 * day
    origin = Bar(time=bucket + day - 120, open=1, high=1, low=1, close=1, volume=1)
    remote = [replace(origin, time=bucket + i * day) for i in range(-available, 1)]
    data = _LocalCandles(remote)
    request = ExecuteBatchRequest(
        source=f'//@version=6\nindicator("Warmup")\n{calls}',
        context=MarketContext('binance', 'spot', 'BTCUSDT', '1m'), bars=(origin,),
    )
    requirements = _requested_markets('BINANCE:ETHUSDT', timeframe='D')
    first = requested_data(request, requirements, data)['pineRequestBars']['BINANCE:ETHUSDT:D']
    assert [row['time'] for row in first] == [bar.time * 1000 for bar in remote[-limit-1:-1]]
    advanced = replace(request, bars=(*request.bars, replace(origin, time=origin.time + 60)))
    second = requested_data(advanced, requirements, data)['pineRequestBars']['BINANCE:ETHUSDT:D']
    assert second[:-1] == first
    assert second[-1]['time'] == bucket * 1000
    probes = [(end, limit) for start, end, limit in data.calls if start is None]
    assert probes == [(bucket * 1000 - 1, limit)] * 2


@pytest.mark.parametrize('ordered', [False, True])
def test_large_requested_history_appends_across_the_query_cap(ordered):
    seed = Bar(time=1_700_000_040, open=1, high=1, low=1, close=1, volume=1)
    remote = [replace(seed, time=seed.time + index * 60) for index in range(10_400)]
    origin, last, advance = remote[350], remote[-2], remote[-1]
    source = _LocalCandles(remote[:-1])
    next_source = _LocalCandles(remote)
    if ordered:
        options = {'chartInput': {'sourceTimes': [origin.time, last.time]}}
        next_options = {'chartInput': {'sourceTimes': [origin.time, last.time, advance.time]}}
        first_bars = tuple(replace(seed, time=index) for index in (1, 2))
        next_bars = (*first_bars, replace(seed, time=3))
    else:
        options = next_options = {}
        first_bars, next_bars = (origin, last), (origin, last, advance)
    requirements = _requested_markets('BINANCE:ETHUSDT')
    request = ExecuteBatchRequest(source='', context=MarketContext('binance', 'spot', 'BTCUSDT', '1m'),
                                  options=options, bars=first_bars)
    first = requested_data(request, requirements, source)['pineRequestBars']['BINANCE:ETHUSDT:1']
    second = requested_data(replace(request, options=next_options, bars=next_bars), requirements,
                            next_source)['pineRequestBars']['BINANCE:ETHUSDT:1']
    assert second[:-1] == first
    assert len(first) == len(remote) - 1 and first[0]['time'] == seed.time * 1000
    assert second[-1]['time'] == advance.time * 1000
    for data in (source, next_source):
        assert sum(start is not None for start, _, _ in data.calls) > 1
        assert all(0 < limit <= data.query_row_limit for _, _, limit in data.calls)

    incomplete = _LocalCandles(remote, gap_ms=(origin.time - 60) * 1000)
    pending = _LocalCandles(remote, gap_ms=(origin.time + 60) * 1000, pending=True)
    pending_warmup = _LocalCandles(remote, gap_ms=(origin.time - 60) * 1000, pending=True)
    for data in (incomplete, pending, pending_warmup):
        assert requested_data(request, requirements, data).get('pineRequestError') == (
            'Prepare complete local data for BINANCE:ETHUSDT / 1 first.')


def test_requested_history_past_the_budget_reads_the_newest_page():
    seed = Bar(time=1_700_000_040, open=1, high=1, low=1, close=1, volume=1)
    remote = [replace(seed, time=seed.time + index * 60) for index in range(95_001)]
    markets = _requested_markets('BINANCE:ETHUSDT', 'BINANCE:SOLUSDT')
    shorter = remote[:60_001]
    request = ExecuteBatchRequest(source='', context=MarketContext('binance', 'spot', 'BTCUSDT', '1m'),
                                  bars=(shorter[350], shorter[-1]))
    bars = requested_data(request, markets, _LocalCandles(shorter))['pineRequestBars']
    assert len(bars['BINANCE:ETHUSDT:1']) == 60_001
    assert [row['time'] // 1000 for row in bars['BINANCE:SOLUSDT:1'][::9_999]] == [
        bar.time for bar in shorter[-10_000::9_999]]
    request = replace(request, bars=(remote[350], remote[-1]))
    result = requested_data(request, markets, _LocalCandles(remote))
    assert result.get('pineRequestError') == 'Requested contexts exceed the combined 100000-bar budget.'


@pytest.mark.anyio
@pytest.mark.parametrize("options,params,expected", [
    ({}, {}, "0"),
    ({}, {"__pineSessionEpoch": "legacy-reset"}, "legacy-reset"),
    ({"pineSessionEpoch": "owner-reset"}, {}, "owner-reset"),
    ({"pineSessionEpoch": "owner-reset"}, {"__pineSessionEpoch": "legacy-reset"}, "owner-reset"),
])
async def test_host_preparation_preserves_owner_epoch_and_legacy_default(options, params, expected):
    from app.indicator.pine_host import PineHostInputs
    from app.indicator.runtime_service import IndicatorRuntimeRequest

    inputs = PineHostInputs(lambda: None)
    request = IndicatorRuntimeRequest(language="pine", source='//@version=6\nindicator("epoch")\nplot(close)',
        exchange="binance", market_type="spot", symbol="BTCUSDT", interval="1m", bars=(), options=options, params=params)
    prepared, failure = await inputs.prepare(request, None, "pine")
    assert failure is None
    assert prepared.options["pineSessionEpoch"] == expected
    assert "__pineSessionEpoch" not in prepared.params
    assert request.options == options and request.params == params


@pytest.mark.parametrize("boundary,expected", [(179998,[0,60000]),(179999,[0,60000,120000])])
def test_observed_indicator_requests_preserve_the_inclusive_confirmation_boundary(boundary,expected):
    bars=(Bar(time=120,open=1,high=1,low=1,close=1,volume=1,is_closed=False),)
    request=ExecuteBatchRequest(source="",context=MarketContext("binance","spot","BTCUSDT","1m"),
        bars=bars,options={"pineExecutionTimeMs":185000,"pineRevealedBoundaryMs":boundary})
    requirements={"requests":[{"function":"request.security","symbol":{"kind":"literal","value":"BINANCE:ETHUSDT"},
        "timeframe":{"kind":"literal","value":"1"}}]}
    result=requested_data(request,requirements,_LocalCandles([replace(bars[0],time=t,is_closed=True)
        for t in (0,60,120,180)]))
    assert [row["time"] for row in result["pineRequestBars"]["BINANCE:ETHUSDT:1"]]==expected
    assert result["pineRequestObservation"]=={"contract":"candlescope.pine-indicator-observations/1","observedAtMs":boundary}


def test_local_requested_data_never_exposes_unconfirmed_remote_close():
    bars = (Bar(time=120, open=1, high=1, low=1, close=1, volume=1),)
    request = ExecuteBatchRequest(
        source="", context=MarketContext("binance", "spot", "BTCUSDT", "1m"), bars=bars
    )
    seen = []

    def query(*args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(
            bars=[
                Bar(time=t, open=1, high=1, low=1, close=1, volume=1)
                for t in (0, 120, 240)
            ],
            missing_ranges=[],
        )

    result = requested_data(
        request,
        {
            "requests": [
                {
                    "function": "request.security",
                    "symbol": {"kind": "literal", "value": "BINANCE:ETHUSDT"},
                    "timeframe": {"kind": "literal", "value": "2"},
                }
            ]
        },
        _provider(query),
    )
    assert [bar["time"] for bar in result["pineRequestBars"]["BINANCE:ETHUSDT:2"]] == [
        0
    ]
    assert all(kwargs["auto_backfill"] is False for _, kwargs in seen)
    assert seen[-1][1]["end_ms"] == 179999


def test_cross_exchange_and_missing_context_fail_explicitly():
    request = ExecuteBatchRequest(
        source="",
        context=MarketContext("binance", "spot", "BTCUSDT", "1m"),
        bars=(Bar(time=120, open=1, high=1, low=1, close=1, volume=1),),
    )
    requirement = {
        "requests": [
            {
                "function": "request.security",
                "symbol": {"kind": "literal", "value": "OTHER:BTCUSDT"},
                "timeframe": {"kind": "literal", "value": "1"},
            }
        ]
    }
    def unavailable(*args, **kwargs):
        raise ValueError("Unknown exchange OTHER")
    assert "pineRequestError" in requested_data(request, requirement, _provider(unavailable))
    assert "pineRequestError" in requested_data(request, requirement, None)


def test_cross_exchange_uses_exact_venue_and_explicit_market_type():
    seen = []
    request = ExecuteBatchRequest(
        source="", context=MarketContext("binance", "usdm", "BTCUSDT", "1m"),
        bars=(Bar(time=120, open=1, high=1, low=1, close=1, volume=1),),
        options={"pineRequestContexts": [{"symbol": "OKX:BTC-USDT", "timeframe": "1", "marketType": "spot"}]},
    )
    def query(*args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(bars=request.bars, missing_ranges=[])
    requirements = {"requests": [{"function": "request.security", "symbol": {"kind": "literal", "value": "OKX:BTC-USDT"}, "timeframe": {"kind": "literal", "value": "1"}}]}
    result = requested_data(request, requirements, _provider(query))
    assert "OKX:BTC-USDT:1" in result["pineRequestBars"]
    assert seen[0][0] == ("BTC-USDT", "1m")
    assert seen[0][1]["exchange"] == "okx"
    assert seen[0][1]["market_type"] == "spot"
    assert seen[0][1]["auto_backfill"] is False


def test_inherited_chart_symbol_and_timeframe_are_resolved_without_source_guessing():
    from app.indicator.pine_host_inputs import requested_contexts
    request = ExecuteBatchRequest(source="", context=MarketContext("binance", "spot", "BTCUSDT", "2h"), bars=())
    requirements = [{"function": "request.security", "symbol": {"kind": "rootChartSymbol"}, "timeframe": {"kind": "currentContextTimeframe"}}]
    assert requested_contexts(request, requirements) == [("BINANCE:BTCUSDT", "120", "spot")]
    requirements[0]["symbol"] = {"kind": "runtimeExpression"}
    with pytest.raises(ValueError, match="explicit"):
        requested_contexts(request, requirements)
    request = replace(request, options={"pineRequestContexts": [{"symbol": "OKX:ETH-USDT", "timeframe": "D"}]})
    assert requested_contexts(request, requirements) == [("OKX:ETH-USDT", "D", "spot")]


@pytest.mark.parametrize("contexts", [None, {}, [{"symbol": "x", "timeframe": "0"}], [{"symbol": "x", "timeframe": "1", "marketType": False}], [{"symbol": "x", "timeframe": "1", "secret": "x"}], [{"symbol": "x", "timeframe": "1", "marketType": "spot"}, {"symbol": "x", "timeframe": "1", "marketType": "usdm"}]])
def test_invalid_provider_declarations_are_not_ignored(contexts):
    from app.indicator.pine_host_inputs import requested_contexts
    request = ExecuteBatchRequest(source="", context=MarketContext("binance", "spot", "BTCUSDT", "1m"), bars=(), options={"pineRequestContexts": contexts})
    with pytest.raises(ValueError):
        requested_contexts(request, [])


def test_inherited_usdm_symbol_uses_perpetual_identity_and_exact_storage_instrument():
    calls = []
    request = ExecuteBatchRequest(source="", context=MarketContext("binance", "usdm", "BTCUSDT", "1m"), bars=(Bar(time=120, open=1, high=1, low=1, close=1, volume=1),))
    def query(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(bars=request.bars, missing_ranges=[])
    result = requested_data(request, {"requests": [{"function": "request.security", "symbol": {"kind": "currentContextSymbol"}, "timeframe": {"kind": "literal", "value": "1"}}]}, _provider(query))
    assert "BINANCE:BTCUSDT.P:1" in result["pineRequestBars"]
    assert calls[0][0] == ("BTCUSDT", "1m")
    assert calls[0][1]["market_type"] == "usdm"


def test_requested_metadata_uses_the_exact_auxiliary_market_and_preserves_explicit_values(monkeypatch):
    from app.indicator import pine_host_inputs
    calls = []
    def metadata(exchange, market, symbol):
        calls.append((exchange, market, symbol))
        return {"priceTickSize": ".25", "quoteAsset": "USDT"}
    monkeypatch.setattr(pine_host_inputs, "get_cached_symbol_metadata", metadata)
    context = {"symbol": "BINANCE:ETHUSDT.P", "timeframe": "1", "marketType": "usdm"}
    request = ExecuteBatchRequest(source="", context=MarketContext("okx", "spot", "BTC-USDT", "1m"),
        bars=(Bar(time=120, open=1, high=1, low=1, close=1, volume=1),), options={"pineRequestContexts": [context]})
    requirements = {"requests": [{"function": "request.security", "symbol": {"kind": "runtimeExpression"}, "timeframe": {"kind": "literal", "value": "1"}}]}
    result = requested_data(request, requirements, _LocalCandles(request.bars))
    assert calls == [("binance", "usdm", "ETHUSDT")]
    assert result["pineRequestSymbolMetadata"] == {"BINANCE:ETHUSDT.P": {"priceTickSize": ".25", "currency": "USDT"}}
    explicit = {"priceTickSize": ".5", "currency": "USDT", "quantityPrecision": 3}
    result = requested_data(replace(request, options={"pineRequestContexts": [{**context, "metadata": explicit}]}), requirements,
        _LocalCandles(request.bars))
    assert result["pineRequestSymbolMetadata"][context["symbol"]] == explicit


def test_ordered_chart_requested_data_uses_source_clock_and_revealed_cutoff():
    # Execution keys 1,2 are output identities, never dates or provider query bounds.
    bars = tuple(Bar(time=i,open=100,high=100,low=100,close=100,volume=1,is_closed=False) for i in (1,2))
    request = ExecuteBatchRequest(source='',context=MarketContext('binance','spot','BTCUSDT','1m'),bars=bars,
        options={'chartInput':{'sourceTimes':[120,120]},'pineRevealedBoundaryMs':179998,'pineExecutionTimeMs':179998})
    data = _LocalCandles([replace(bars[0],time=t,is_closed=True) for t in (0,60,120,180)])
    result=requested_data(request,{'requests':[{'function':'request.security','symbol':{'kind':'literal','value':'BINANCE:ETHUSDT'},
        'timeframe':{'kind':'literal','value':'1'}}]},data)
    assert data.calls[-1][:2] == (0, 179998)
    assert [row['time'] for row in result['pineRequestBars']['BINANCE:ETHUSDT:1']] == [0, 60000]
    assert result['pineRequestObservation']['observedAtMs'] == 179998


@pytest.mark.anyio
async def test_extended_pine_host_ranges_use_real_chart_source_times():
    from app.indicator.pine_host import PineHostInputs
    from app.indicator.runtime_service import IndicatorRuntimeRequest
    from candlescope_plugin_sdk import AnalyzeResult
    seen=[]
    def query(*args,**kwargs):
        seen.append(kwargs)
        return SimpleNamespace(bars=[Bar(time=120,open=1,high=1,low=1,close=1,volume=1)],missing_ranges=[],history_state='ready')
    async def analyze(*args):
        return AnalyzeResult(ok=True,executable=True,meta={
            'hostBindings':{'chartSymbol':'BINANCE:BTCUSDT','chartTimeframe':'1'},
            'hostRequirements':{'requests':[{'symbol':{'kind':'literal','value':'BINANCE:ETHUSDT'},
                'timeframe':{'kind':'literal','value':'1'}}]}})
    request=IndicatorRuntimeRequest(language='pine',source='//@version=6\nindicator("x")\nplot(close)',
        exchange='binance',market_type='spot',symbol='BTCUSDT',interval='1m',
        bars=tuple(dict(time=i,open=1,high=1,low=1,close=1,volume=1,is_closed=False) for i in (1,2)),
        options={'chartInput':{'sourceTimes':[120,120]},'pineRevealedBoundaryMs':179998,
            'pineHost':{'requestWarmupBars':{'BINANCE:ETHUSDT:1':0}}})
    prepared,failure=await PineHostInputs(lambda:SimpleNamespace(query=query)).prepare(request,SimpleNamespace(analyze=analyze),'pine')
    assert failure is None, failure
    assert seen[0]['start_ms'] == 60000
    assert seen[0]['end_ms'] == 179998
    assert not seen[0]['auto_backfill']
