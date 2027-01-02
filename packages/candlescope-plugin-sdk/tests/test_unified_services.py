"""P6 author contracts, without an installer or an executor."""
import json
from pathlib import Path

import pytest

from candlescope_plugin_sdk.unified import Manifest, ManifestError, PlanError, activation_order
from candlescope_plugin_sdk.unified.services import accepts_series

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "unified-plugins"


def example(name):
    return json.loads((EXAMPLES / ("funding-" + name) / "manifest.json").read_bytes())


def test_optional_pin_can_be_unavailable_but_never_avoid_cycle_preflight():
    board = Manifest.from_wire(example("board"))
    raw = example("rates")
    rates = Manifest.from_wire(raw)
    for m in (board, rates):
        assert Manifest.from_json(json.dumps(m.to_wire())) == m
    assert activation_order([board]) == (board,)
    assert activation_order([board, rates]) == (rates, board)
    raw["dependencies"] = {board.id: board.version}
    with pytest.raises(PlanError, match="cycle"):
        activation_order([board, Manifest.from_wire(raw)])
    raw["version"] = "0.2.0"
    assert activation_order([Manifest.from_wire(raw), board])[0] == board


@pytest.mark.parametrize("change", [
    {"source": "public-rate"}, {"field": "private"}, {"license": "restricted"},
    {"assets": []}, {"assets": ["UNKNOWN"]}, {"assets": ["BTC"] * 2},
    {"consumers": []}, {"consumers": ["*"]}, {"consumers": ["example.funding-rates"]},
    {"consumers": ["example.board"] * 2}, {"mode": "alert"}, {"mode": "replay"},
    {"credentials": {}}, {"field": ["rate"]}, {"source": None},
])
def test_exports_are_bounded_redistributable_and_local(change):
    raw = example("rates")
    raw["contributions"][1]["configuration"].update(change)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("change", [
    {"provider": "example.funding-board"}, {"provider": "*"}, {"version": "latest"},
    {"version": "^0.1.0"}, {"mode": "history"}, {"service": "a:b"}, {"bindings": []},
    {"field": "other"}, {"unit": ""}, {"credentials": "apiKey"}, {"field": {}},
    {"license": "private"}, {"historyEntry": "data"}, {"cacheTtlSeconds": 1},
])
def test_imports_are_exact_live_field_requests(change):
    raw = example("board")
    raw["contributions"][0]["configuration"].update(change)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("change", [
    lambda m: m.update(dependencies={"example.funding-rates": "0.1.0"}),
    lambda m: m.update(trust="full-trust"),
    lambda m: m.update(permissions=["network.connect/1"]),
    lambda m: m["contributions"][0]["configuration"].pop("field"),
    lambda m: m["contributions"][1]["configuration"].update(input={"type": "close", "window": 3}),
    lambda m: m["entries"][0].update(kind="sidecar", runtime="python-module", path="reader.py"),
    lambda m: m["contributions"][2]["configuration"].update(assets=["XRP"]),
    lambda m: m["contributions"][2]["configuration"].update(field="contracts"),
    lambda m: m["contributions"][1].update(entryId="other"),
])
def test_imports_have_no_executable_handle_or_implicit_rights(change):
    raw = example("board")
    change(raw)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


def test_export_and_import_must_agree_on_items_and_identity():
    board, rates = example("board"), example("rates")
    request = board["contributions"][0]["configuration"]
    source, offer = [x["configuration"] for x in rates["contributions"]]
    assert accepts_series(board["id"], request, offer, source)
    assert not accepts_series("other", request, offer, source)
    for change in ({"field": "contracts"}, {"unit": "bps"}, {"bindings": source["bindings"]},
                   {"bindings": [{**source["bindings"][0], "marketType": "futures"}]}):
        assert not accepts_series(board["id"], {**request, **change}, offer, source)
    rates["permissions"] = [{"id": "network.connect/1", "scope": {"hosts": ["feed.example.org"]}}]
    assert Manifest.from_wire(rates).permissions == ("network.connect/1",)
    rates["contributions"][0]["configuration"]["timing"] = "period-end"
    with pytest.raises(ManifestError):
        Manifest.from_wire(rates)
