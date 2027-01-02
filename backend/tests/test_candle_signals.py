"""Identical non-executable candle plans in the UI, alerts and reference BAR strategy."""
import csv
import hashlib
import json
import math
import struct
from copy import deepcopy
from types import SimpleNamespace

import pytest
from app.alerts.runtime import AlertRuntimeEngine
from app.backtest.errors import BacktestError
from app.backtest.release_input import restore_window, window_for
from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.capabilities.series.projection import Timeline
from candlescope_plugin_sdk.unified import Manifest, ManifestError
from candlescope_plugin_sdk.unified.rolling import evaluate

from tests.test_alerts_runtime import FakeDataManager, _bar_event
from tests.test_extension_consumers import AlertFacade, _repeat_backtest, _rule
from tests.test_extension_decisions import install_sample, running
from tests.test_extension_history import MARKET, stamp
from tests.test_local_publishers import _Vault, independent
from tests.test_unified_providers import EXAMPLES


def manifest():
    return json.loads((EXAMPLES / "rolling-channel" / "manifest.json").read_bytes())


def test_window_plan_needs_explicit_static_data_and_bounded_algorithm():
    doc = manifest()
    Manifest.from_wire(doc)
    for extra in ({"length": 0}, {"length": 257}, {"length": True}, {"version": 2},
                  {"operation": "exec"}, {"script": "anything"}):
        bad = deepcopy(doc)
        bad["contributions"][0]["configuration"]["input"]["window"].update(extra)
        with pytest.raises(ManifestError):
            Manifest.from_wire(bad)
    for change in ({"trust": "full"}, {"permissions": ["network.connect/1"]}):
        with pytest.raises(ManifestError):
            Manifest.from_wire({**doc, **change})
    plan = doc["contributions"][0]["configuration"]["input"]["window"]
    assert evaluate(plan, [1, None, 3]) is None and evaluate(plan, [0, 0, 0]) == 0


def test_rolling_projection_handles_late_corrections_and_retractions_without_lookahead():
    def revision(t, published, n, value):
        return {"eventTimeMs": t, "availableAtMs": published, "revision": n, "values": {"score": value}}

    rows = [revision(10, 11, 1, 2), revision(20, 21, 1, 6), revision(10, 23, 2, 4),
            revision(20, 27, 2, None), revision(30, 31, 1, 10), revision(40, 41, 1, 14)]
    plan = {"field": "score", "maxAgeMs": 10, "window": {"version": 1, "operation": "mean", "length": 2}}
    timeline = Timeline.build(rows, plan)
    for end in range(11, 51):
        prefix = Timeline.build([r for r in rows if r["availableAtMs"] <= end], plan)
        assert timeline.at(end, 500) == prefix.at(end, end)
    assert [timeline.at(t, t).value for t in [12, 21, 22, 23, 27, 31, 41, 50]] == [None, 4, 4, 5, None, None, 12, None]


@pytest.mark.anyio
async def test_candle_checkpoint_and_revocation(tmp_path):
    store = independent(tmp_path / "store", _Vault())
    install_sample(store, tmp_path, "rolling-channel", data=True)
    async with running(store) as host:
        plot, upper, lower = await host.catalog()
        assert plot["modes"] == ["live", "alert", "replay", "backtest"]
        assert len({e["candleSnapshot"] for e in [plot, upper, lower]}) == 3
        pin = plot["candleSnapshot"]
        frozen = host.prepare(pin, MARKET, stamp(1), stamp(2))
        assert frozen.receipt["decision"] == "bar-close"
        a, b = window_for(frozen), window_for(frozen)
        for i in range(2):
            assert a.observe({"open_time_ms": i, "close": str(1+i)}, i) is None
        saved = a.snapshot()
        restore_window(b, {"indicatorWindow": saved}, 2)
        for bad in [{"snapshotId": "wrong"}, {"values": []}, {"values": [1, float("inf")]}, {"lastOpenMs": -1}]:
            with pytest.raises(BacktestError):
                restore_window(b, {"indicatorWindow": {**saved, **bad}}, 2)
        for t, value in enumerate([3, 0, 1, 2, None, 2, 5], 2):
            bar = {"open_time_ms": t, "close": value}
            assert a.observe(bar, t) == b.observe(bar, t)
        with pytest.raises(ExtensionError):
            b.observe({"open_time_ms": 12, "close": "4"}, 11)
        with pytest.raises(ExtensionError):
            host.prepare(pin, MARKET, stamp(1), stamp(2), approval="invented")
        store.disable(plot["pluginId"], expected_revision=store.snapshot()["revision"])
        with pytest.raises(ExtensionError):
            host.prepare(pin, MARKET, stamp(1), stamp(2))


@pytest.mark.anyio
async def test_close_crossing_uses_only_confirmed_bars_and_gap_is_not_zero(tmp_path):
    store = independent(tmp_path / "store", _Vault())
    install_sample(store, tmp_path, "rolling-channel", data=True)
    async with running(store) as host:
        field = (await host.catalog())[0]["signalId"]
        facade = AlertFacade(store_path=tmp_path / "alerts.json")
        rule = facade.save_rule(_rule(field, value=50))
        bars = [_bar_event(close, timestamp_ms=stamp(9, n)) for n, close in enumerate([60, 60, 60, 0, 1])]
        manager = FakeDataManager([b.bar for b in bars[:3]])
        manager.query_latest = lambda *a, **kw: SimpleNamespace(
            complete=True, bars=manager.seed_bars, retryable=False, missing_ranges=[],
        )
        engine = AlertRuntimeEngine(facade=facade, data_manager=manager, signal_reader=host.alert_read,
                                    signal_lookback=host.candle_lookback)
        await engine.start()
        try:
            manager.seed_bars.extend([bars[3].bar, bars[4].bar])
            emitted = await engine.evaluate_event(rule["id"], bars[3])
            assert emitted and emitted["values"]["ext:" + field] == 40
            manager.query_latest = lambda *a, **kw: SimpleNamespace(complete=False, bars=[])
            assert await engine.evaluate_event(rule["id"], bars[4]) is None
            assert len(facade.list_history(rule_id=rule["id"])) == 1
        finally:
            await engine.stop()


@pytest.mark.anyio
async def test_two_real_backtests_produce_identical_pinned_candle_traces(tmp_path):
    store = independent(tmp_path / "store", _Vault())
    install_sample(store, tmp_path, "rolling-channel", data=True)
    async with running(store) as host:
        plot = (await host.catalog())[0]
        with (EXAMPLES.parent / "Release-demo-BTCUSDT-1h.csv").open() as stream:
            rows = list(csv.reader(stream))[1:]
        samples = []
        expected = []
        for row in rows:
            when = int(row[0])
            if not stamp(3, 5) <= when < stamp(10, 13):
                continue
            samples.append(float(row[4]))
            value = None if len(samples) < 3 else math.fsum(samples[-3:]) / 3
            if not expected or value != expected[-1][1]:
                expected.append((when, value))
        assert len(samples) == 176 and len(expected) > 150
        trace = b"".join(struct.pack(">d", math.fsum(samples[i-2:i+1]) / 3) for i in range(2, len(samples)))
        assert hashlib.sha256(trace).hexdigest() == "0787f3fac62aeaef6e54d486051d81ed005d6c8140ae3e4627dc60568998d05e"
        await _repeat_backtest(tmp_path, host, plot, expected=expected)
