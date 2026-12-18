"""Indicator history boundaries across live, range and cached computations."""
from dataclasses import replace

import pytest

from app.data_engine.data_manager.models import BarData
from app.indicator import create_engine
from app.indicator.indicators.rsi import RSIIndicator
from app.indicator.range_projection import compute_builtin_range_patch_from_bars, replace_range_from_snapshot
from app.indicator.range_result_service import IndicatorRangeResultService
from app.indicator.warmup import indicator_warmup_bars


def bars(count):
    return [BarData(time=1_700_000_040 + i * 60, open=100, high=103, low=90,
                    close=100 + i % 4, volume=i + 1) for i in range(count)]


def meta(name="MA", period=3):
    return dict(kind="builtin", name=name, params={"period": period}, symbol="BTCUSDT",
                interval="1m", market_type="spot", exchange="binance")


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["MA", "EMA"])
async def test_live_seed_cannot_mask_preheated_history(name):
    service = IndicatorRangeResultService(ttl_seconds=60, max_entries=8)
    engine = create_engine()
    service.bind_engine(engine)
    source = bars(100)
    start, end = source[-8].time, source[-1].time
    info = meta(name)
    key, _ = engine.subscribe("BTCUSDT", "1m", "spot", name, info["params"], source[-8:])
    info["indicatorId"] = key.uid

    async def compute():
        return compute_builtin_range_patch_from_bars("a", info, start, end, source, "page", 8)

    expected = await compute()
    service.put_payload(info, expected, start=start, end=end)
    engine.on_bars_backfilled("BTCUSDT", "1m", source[-8:])
    actual, _, _ = await service.get_or_compute(meta=info, start=start, end=end, compute=compute)
    assert actual["lines"] == expected["lines"]
    assert actual["seed"]["state"] == "converged"
    service.clear()
    engine.on_bars_backfilled("BTCUSDT", "1m", source[-8:])
    actual, _, _ = await service.get_or_compute(meta=info, start=start, end=end, compute=compute)
    assert actual["lines"] == expected["lines"]


@pytest.mark.parametrize("explicit_seed", [False, True])
def test_older_correction_reseeds_partial_live_ema_only_until_converged(explicit_seed):
    engine = create_engine()
    params = {"period": 5}
    needed = indicator_warmup_bars("EMA", params) + 1
    source = bars(needed)
    key, _ = engine.subscribe("BTCUSDT", "1m", "spot", "EMA", params,
                              source[-8:], desired_seed_bars=needed if explicit_seed else None)
    dirty = {"start": source[0].time, "end": source[-9].time}
    plan = engine.plan_series_correction("BTCUSDT", "1m", dirty_range=dirty)
    assert plan["requiresRecompute"] and plan["requiredTargetBars"] == needed
    engine.on_bars_backfilled("BTCUSDT", "1m", source)
    expected = create_engine().compute("BTCUSDT", "1m", "spot", "EMA", params, source)
    assert engine.get_result(key).get_latest() == expected.get_latest()
    older = {"start": source[0].time - 60, "end": source[0].time - 60}
    assert not engine.plan_series_correction("BTCUSDT", "1m", dirty_range=older)["requiresRecompute"]


@pytest.mark.parametrize("prices, expected", [([102, 101, 100], 0), ([100, 102, 101], 200/3),
                                               ([101, 101, 101], 50)])
def test_rsi_flat_tail_preserves_ratio_through_underflow(prices, expected):
    items = [replace(bar, close=value) for bar, value in zip(bars(1203), prices + [prices[-1]] * 1200)]
    rsi = RSIIndicator({"period": 2})
    rsi.init(items[:3])
    for bar in items[3:]:
        rsi.update_partial(bar)
        assert rsi.get_preview()["rsi"] == pytest.approx(expected)
        rsi.update_closed(bar)
        assert rsi.get_latest()["rsi"] == pytest.approx(expected)
    rsi.recompute(items)
    assert rsi.get_latest()["rsi"] == pytest.approx(expected)


@pytest.mark.anyio
async def test_calendar_expansion_keeps_friday_for_monday_warmup():
    service = IndicatorRangeResultService(ttl_seconds=60, max_entries=8)
    friday, monday, tuesday, wednesday = [
        replace(bar, time=1_704_441_600 + offset * 86400)
        for bar, offset in zip(bars(4), (0, 3, 4, 5))
    ]
    info = {**meta(), "exchange": "twelvedata", "symbol": "ABC", "interval": "1d"}

    async def suffix():
        return [monday, tuesday, wednesday]

    async def prefix(start, end, warmup):
        assert (start, end, warmup) == (monday.time, monday.time, 1)
        return [friday, monday]

    await service.get_or_query_bars(meta=info, start=tuesday.time, end=wednesday.time,
                                    warmup_bars=1, query=suffix)
    expanded = await service.get_or_query_bars(meta=info, start=monday.time, end=wednesday.time,
                                              warmup_bars=1, query=suffix, query_segment=prefix)
    assert expanded == [friday, monday, tuesday, wednesday]


@pytest.mark.parametrize("name, output", [("MACD", "hist"), ("VOL", "vol")])
def test_retained_histogram_colors_follow_live_output_and_rebuild(name, output):
    engine = create_engine()
    source = bars(5060)
    key, initial = engine.subscribe("BTCUSDT", "1m", "spot", name, {}, source[:100])
    for bar in source[100:]:
        engine.on_bar_closed("BTCUSDT", "1m", bar)
    old_colors = initial.outputs[output].color_data
    for _ in range(2):
        series = engine.get_result(key).outputs[output]
        assert len(series.data) == 5000
        assert [point["time"] for point in series.color_data] == [point.timestamp for point in series.data]
        assert old_colors[-1]["time"] == source[99].time
        engine.on_bars_backfilled("BTCUSDT", "1m", source)


@pytest.mark.parametrize("offset", [1, 4])
def test_child_projection_counts_actual_bars_including_null_outputs(offset):
    source = bars(8)
    source = [replace(bar, time=bar.time + (172800 if i else 0)) for i, bar in enumerate(source)]
    parent = compute_builtin_range_patch_from_bars("client", meta(period=5), source[0].time,
                                                   source[-1].time, source, "page", 8)
    child = replace_range_from_snapshot(parent, reason="page", start_s=source[offset].time,
                                        end_s=source[offset + 2].time)
    assert child["seed"] == {"seedBars": offset, "warmupBars": 4,
                             "state": "partial" if offset < 4 else "converged"}
    assert child["targetBars"] == 3
    assert "_targetTimes" not in child
    assert parent["seed"]["seedBars"] == 0
