"""Public, host-independent scanner examples and schema boundaries."""
import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

from candlescope_plugin_sdk.unified import Manifest, ManifestError
from candlescope_plugin_sdk.unified.history import validate_history
from candlescope_plugin_sdk.unified.scanners import MAX_SCAN_ASSETS, OPERATORS, valid_rule

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT.parents[1] / "examples" / "unified-plugins"


def example(name="activity-scan"):
    return json.loads((EXAMPLES / name / "manifest.json").read_bytes())


def test_published_scanner_example_and_schema_are_consistent():
    raw = example()
    validated = Manifest.from_wire(raw)
    assert Manifest.from_json(json.dumps(validated.to_wire())) == validated
    scores, _, scan = validated.contributions
    data = (EXAMPLES / "activity-scan" / "releases.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == "8cfd53d18f19b3a45c2757a4e442ead40fc7431097e7ed7c38bea1107afa5d1e"
    ledger = json.loads(data)
    assert list(validate_history(ledger, scores.id, scores.configuration)) == scan.configuration["assets"]
    schema = json.loads((ROOT / "schemas/scanner-1.json").read_bytes())
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    validator.validate(scan.to_wire())
    for invalid in ({"assets": ["A", "A"]}, {"threshold": 2**53}, {"modes": ["replay"]}):
        assert not validator.is_valid({**scan.to_wire(), "configuration": {**scan.configuration, **invalid}})
    config = schema["properties"]["configuration"]
    assert set(config["required"]) == set(scan.configuration)
    assert config["properties"]["assets"]["maxItems"] == MAX_SCAN_ASSETS
    assert config["properties"]["operator"]["enum"] == list(OPERATORS)
    assert config["additionalProperties"] is False
    assert schema["properties"]["kind"]["const"] == scan.kind
    snippet = (ROOT / "docs/scanners.md").read_text(encoding="utf8").split("```json")[1].split("```")[0]
    assert json.loads(snippet) == scan.to_wire()


@pytest.mark.parametrize("edit", [
    {"title": ""}, {"indicator": "scores"}, {"indicator": "unknown"}, {"indicator": "leaders"},
    {"assets": []}, {"assets": ["BTC", "BTC"]}, {"assets": ["BTC", "not-bound"]},
    {"assets": [None]}, {"assets": ["BTC"] * 25}, {"assets": "*"},
    {"modes": []}, {"modes": ["replay"]}, {"modes": ["research", "live"]},
    {"modes": ["live", "live"]}, {"modes": ["backtest"]}, {"modes": ["live", "order"]},
    {"operator": "equal"}, {"operator": None}, {"threshold": "1.5"}, {"threshold": False},
    {"threshold": None}, {"threshold": 2**53}, {"path": "file"}, {"endpoint": "host"},
    {"includeCredentials": True}, {"callback": "sidecar"}, {"maxAgeMs": 50},
])
def test_unknown_scopes_and_ambiguous_scanner_inputs_fail(edit):
    raw = example()
    raw["contributions"][-1]["configuration"].update(edit)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


def test_same_entry_and_release_evidence_are_mandatory():
    raw = example()
    source, indicator, scanner = raw["contributions"]
    scanner["entryId"] = "archive"
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)
    scanner["entryId"] = indicator["entryId"]
    raw["trust"] = "full-trust"
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)
    raw["trust"] = "restricted"
    del source["configuration"]["historyEntry"]
    with pytest.raises(ManifestError, match="research"):
        Manifest.from_wire(raw)
    scanner["configuration"]["modes"] = ["live"]
    Manifest.from_wire(raw)
    source["configuration"]["timing"] = "period-end"
    with pytest.raises(ManifestError, match="published"):
        Manifest.from_wire(raw)


def test_only_published_fields_can_be_scanned_and_imports_never_unlock_an_archive():
    close = example("close-average")
    screen = example()["contributions"][-1]
    screen["entryId"] = close["contributions"][0]["entryId"]
    screen["configuration"].update(indicator=close["contributions"][0]["id"], modes=["live"])
    close["contributions"].append(screen)
    with pytest.raises(ManifestError):
        Manifest.from_wire(close)

    board = example("funding-board")
    screen["entryId"] = "data"
    screen["configuration"].update(indicator="histogram", assets=["BTC", "ADA"], threshold=0)
    board["contributions"].append(screen)
    Manifest.from_wire(board)
    screen["configuration"]["modes"] = ["research"]
    with pytest.raises(ManifestError, match="research"):
        Manifest.from_wire(board)


@pytest.mark.parametrize("threshold", [None, True, [], {}, "0", 2**53, -2**53, float("inf"), float("nan")])
def test_non_numeric_or_non_portable_thresholds_fail(threshold):
    assert not valid_rule("gte", threshold)


@pytest.mark.parametrize("op", OPERATORS)
def test_zero_and_fractional_rules(op):
    for threshold in (0, -0.25, 0.00000001, 2**53 - 1):
        assert valid_rule(op, threshold)
