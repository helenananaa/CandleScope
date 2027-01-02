"""Declaration boundaries are portable and do not need an exchange or a plugin process."""
import json
from pathlib import Path

import jsonschema
import pytest

from candlescope_plugin_sdk.unified import Manifest, ManifestError
from candlescope_plugin_sdk.unified.practice import amount

ROOT = Path(__file__).resolve().parents[1]


def example(name="practice-ticket"):
    return json.loads((ROOT.parents[1] / "examples/unified-plugins" / name / "manifest.json").read_bytes())


@pytest.mark.parametrize("name", ["practice-ticket", "practice-balance"])
def test_practice_examples_and_machine_readable_declarations(name):
    schema = json.loads((ROOT / "schemas/practice-1.json").read_bytes())
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    raw = example(name)
    package = Manifest.from_wire(raw)
    assert Manifest.from_wire(package.to_wire()) == package
    for item in raw["contributions"]:
        validator.validate(item)
        assert not validator.is_valid({**item, "configuration": {**item["configuration"], "accountId": "any"}})


@pytest.mark.parametrize("change", [
    {"hostApiVersion": 1}, {"trust": "full-trust"}, {"permissions": ["network.connect/1"]},
    {"dependencies": {"another.author": "1.0.0"}}, {"commands": [{"id": "a", "entryId": "card", "title": "T"}]},
    {"entries": [{"id": "card", "kind": "sidecar", "runtime": "python-module", "path": "x.py"}]},
    {"entries": [*example()["entries"], {"id": "other", "kind": "data", "path": "x.json"}]},
])
def test_exclusive_declarative_boundary(change):
    with pytest.raises(ManifestError):
        Manifest.from_wire({**example(), **change})


@pytest.mark.parametrize("sections", [[], ["funds"], ["fills"], ["positions", "funds"],
                                       ["positions", "positions"], ["funds", "positions", "credentials"]])
def test_orders_need_explicit_funds_and_position_disclosure(sections):
    raw = example()
    raw["contributions"][0]["configuration"]["sections"] = sections
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("change", [
    {"account": "another.card"}, {"accountId": "live"}, {"price": "2"}, {"endpoint": "url"},
    {"maxNotional": "1000.00000001"}, {"maxNotional": "1200"}, {"maxNotional": 1}, {"maxNotional": "0.99"},
    {"type": "limit"}, {"orderId": "author"}, {"sides": []}, {"sides": ["buy", "sell", "short"]},
    {"sides": ["buy", "buy"]}, {"sides": ["sell", "buy"]}, {"sides": [False]},
    {"assets": []}, {"assets": [{"base": "BTC", "quantity": "0.1", "price": "2"}]},
    {"assets": [{"base": "BTC", "quantity": "1"}, {"base": "BTC", "quantity": "2"}]},
    {"assets": [{"base": "USDT", "quantity": "5"}]}, {"assets": [{"base": "X\n1", "quantity": "1"}]},
    {"assets": [{"base": "AA" + str(i), "quantity": "1"} for i in range(9)]},
])
def test_cannot_enlarge_the_execution_surface(change):
    raw = example()
    raw["contributions"][1]["configuration"].update(change)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("value", [1, 0, 1.1, True, None, "", "0", "0.0", "-1", "+1", "01", "1e-2",
                                   "NaN", "Infinity", " 0.1", "1\n", "１", "0.000000001", "100000000"])
def test_only_positive_decimal_text_is_allowed(value):
    with pytest.raises(ManifestError):
        amount(value)


def test_a_ticket_cannot_supply_an_alternate_target_or_contribution():
    for target in ("account-provider/1", "order-executor/1", "panel/1", "practice-account/1"):
        raw = example()
        raw["contributions"].append({"id": "alternate", "entryId": "card",
                                     "kind": target, "configuration": {}})
        with pytest.raises(ManifestError):
            Manifest.from_wire(raw)
    raw = example()
    raw["contributions"] = raw["contributions"][1:]
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)
