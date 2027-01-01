import json
from pathlib import Path

import pytest

from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.compatibility import accepts_version
from candlescope_plugin_sdk.unified.manifest import ManifestError
from candlescope_plugin_sdk.unified.outputs import expand_outputs
from candlescope_plugin_sdk.unified.planning import PlanError, activation_order

EXAMPLES = Path(__file__).resolve().parents[3] / "examples/unified-plugins"


def sample(name="layered-releases"):
    return json.loads((EXAMPLES / name / "manifest.json").read_bytes())


def test_expansion_is_deterministic_and_keeps_signed_metadata():
    spec = sample()
    manifest = Manifest.from_wire(spec)
    items = expand_outputs(manifest.contributions)
    assert [c.id for c in items[-2:]] == ["score", "mentions"]
    assert [c.configuration["input"]["field"] for c in items[-2:]] == ["activity", "count"]
    assert len(manifest.to_wire()["contributions"]) == 3
    assert expand_outputs(Manifest.from_wire(manifest.to_wire()).contributions) == items


@pytest.mark.parametrize("mapping", [{}, {"value": "activity", "posts": "x"},
                                      {"value": "x", "posts": "x"}, {"value": "a", "other": "x"}])
def test_numeric_output_ids_are_distinct_and_complete(mapping):
    spec = sample()
    spec["contributions"][1]["configuration"]["numericOutputs"] = mapping
    with pytest.raises(ManifestError):
        Manifest.from_wire(spec)


def test_range_edges_participate_in_cycle_check_and_old_pins_stay_exact():
    consumer, provider = sample("funding-board"), sample("funding-rates")
    provider["version"] = "0.1.5"
    provider["dependencies"] = {consumer["id"]: consumer["version"]}
    activation_order([Manifest.from_wire(x) for x in (consumer, provider)])
    config = consumer["contributions"][0]["configuration"]
    config["beforeVersion"] = "0.2.0"
    with pytest.raises(PlanError, match="cycle"):
        activation_order([Manifest.from_wire(x) for x in (consumer, provider)])
    assert accepts_version(config, "0.1.5")
    assert not accepts_version(config, "0.1.5-dev")
    assert not accepts_version(config, "0.2.0")
    for upper in ("0.1.0", "0.2.0-beta", "1.0.1", None):
        with pytest.raises(ManifestError):
            Manifest.from_wire({**consumer, "contributions": [
                {**consumer["contributions"][0], "configuration": {**config, "beforeVersion": upper}},
                *consumer["contributions"][1:]]})


@pytest.mark.parametrize("case", json.loads((EXAMPLES.parent / "plugin-contracts/service-versions.json").read_bytes()))
def test_service_version_contract_shared_with_renderer(case):
    from candlescope_plugin_sdk.unified.compatibility import service_pin

    if case.get("invalid"):
        with pytest.raises(ManifestError):
            service_pin(case["request"])
        return
    for version in case["accept"]:
        assert accepts_version(case["request"], version)
    for version in case["reject"]:
        assert not accepts_version(case["request"], version)
