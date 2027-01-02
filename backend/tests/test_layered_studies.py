import json

import pytest
from candlescope_plugin_sdk.unified.manifest import Manifest, ManifestError

from app.plugins.capabilities.series.contract import ExtensionError, bar_outputs, bar_request
from tests.test_unified_extensions import target
from tests.test_market_socket import EXAMPLES, owner


def sample(name="range-channel"):
    return json.loads((EXAMPLES / name / "manifest.json").read_bytes())


def bar(high=3, low=1, close=2, volume=1, closed=True):
    return dict(high=high, low=low, close=close, volume=volume, closed=closed)


@pytest.mark.anyio
async def test_signed_channel_closed_breakouts_scope_and_removal(tmp_path):
    async with owner(tmp_path, "range-channel") as runtime:
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        host = runtime.providers.extensions
        entry, = await host.catalog()
        assert entry["modes"] == ["live"] and "signalId" not in entry
        bars = [bar(), bar(4), bar(6, 2, 5), bar(2, 0, 0), bar(8, 2, 7, 0), bar(10, 5, 9, closed=False)]
        body = {**target(entry), "params": {"period": 2}, "bars": bars}
        outputs = (await host.query(body))["result"]["outputs"]
        assert outputs == {
            "value": [None, None, 2.5, 3.5, 3, 4], "upper": [None, None, 4, 6, 6, 8],
            "lower": [None, None, 1, 1, 0, 0], "breakout": [None, None, 5, None, None, None],
            "breakdown": [None, None, None, 0, None, None],
        }
        bars[-1]["closed"] = True
        assert (await host.query(body))["result"]["outputs"]["breakout"][-1] == 9
        for change in ({"bars": [dict(bar(), open=1)]}, {"params": {"show_band": True}},
                       {"mode": "replay"}, {"close": [1]}, {"bars": []}):
            with pytest.raises(ExtensionError):
                await host.query({**body, **change})
        runtime.store.uninstall(entry["pluginId"], expected_revision=runtime.store.snapshot()["revision"])
        await runtime.reconcile()
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await host.query(body)
        assert not host._running


@pytest.mark.parametrize("error", [
    "close", "more", "window", "field", "order", "cap", "warmup", "name", "color", "pane", "band", "shape",
])
def test_reject_ambiguous_or_overprivileged_declarations(error):
    package = sample()
    config = package["contributions"][0]["configuration"]
    layers = config["layers"]
    scope = package["permissions"][0]["scope"]
    changes = {
        "close": lambda: package["permissions"][0].update(scope={"data": "live-close"}),
        "more": lambda: scope["fields"].append("timeMs"),
        "window": lambda: scope.update(maxBars=513),
        "field": lambda: config["input"]["fields"].append("account"),
        "order": lambda: config["input"]["fields"].reverse(),
        "cap": lambda: package["permissions"].append("network.connect/1"),
        "warmup": lambda: config["input"].update(warmup="unknown"),
        "name": lambda: layers["plots"][0].update(id="value"),
        "color": lambda: layers["plots"][0].update(color="unset"),
        "pane": lambda: layers.update(pane="sub"),
        "band": lambda: layers["fills"][0].update(to="breakout"),
        "shape": lambda: layers["markers"][0].update(shape="custom"),
    }
    changes[error]()
    with pytest.raises(ManifestError):
        Manifest.from_wire(package)


def test_layered_series_never_projects_an_undeclared_field():
    raw = sample("paged-activity")
    Manifest.from_wire(raw)
    raw["contributions"][-1]["configuration"]["layers"]["plots"][0]["field"] = "secret"
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


def test_input_column_shape_time_and_output_prefix():
    config = sample()["contributions"][0]["configuration"]
    config["input"]["fields"] = ["timeMs", "open", *config["input"]["fields"]]
    base = dict(bar(), timeMs=1000, open=2)
    for change in ({"open": 4}, {"timeMs": 1000}, {"timeMs": True}, {"timeMs": 500.5},
                   {"closed": 1}, {"volume": -1}, {"high": float("inf")}, {"close": 10**500}, {"low": "1"}):
        with pytest.raises(ExtensionError):
            bar_request(config, [base, {**base, "timeMs": 2000, **change}], {})
    payload = bar_request(config, [base, dict(base, timeMs=2000), dict(base, timeMs=3000)], {"period": 2})
    correct = {k: [None, None, 0] for k in ("value", "lower", "upper", "breakout", "breakdown")}
    assert bar_outputs(config, payload, {"outputs": correct}) == {"outputs": correct}
    for data in ([1, None, 0], [None, None, True], [None], [None, None, float("nan")], {}, None):
        with pytest.raises(ExtensionError):
            bar_outputs(config, payload, {"outputs": dict(correct, upper=data)})
    for result in ({"outputs": {}}, {"outputs": dict(correct, other=[])}, {"values": [1]}, {}):
        with pytest.raises(ExtensionError):
            bar_outputs(config, payload, result)
