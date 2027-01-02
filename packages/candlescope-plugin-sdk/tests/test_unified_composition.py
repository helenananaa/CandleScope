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


def test_resolver_can_fall_back_by_service_scope_and_recheck_locked_bytes():
    from candlescope_plugin_sdk.unified.composition import Candidate, make_lock, resolve

    def artifact(raw, digit):
        return Candidate(Manifest.from_wire(raw), "archive", "sha256:" + digit * 64)

    consumer = artifact(sample("release-desk"), "a")
    source = sample("shared-releases")
    first = artifact(source, "b")
    source["version"] = "0.1.7"
    preferred = artifact(source, "c")
    source["version"] = "0.1.9"
    source["contributions"][-1]["configuration"]["consumers"] = ["another.desk"]
    incompatible = artifact(source, "d")
    assert resolve([consumer], [first, incompatible, preferred], services=True) == [preferred, consumer]
    lock = make_lock([consumer, first])
    assert resolve([consumer], [preferred, first], services=True, locked=lock) == [first, consumer]
    with pytest.raises(PlanError, match="Locked input"):
        resolve([consumer], [preferred], services=True, locked=lock)
    with pytest.raises(PlanError, match="SERVICE_SCOPE"):
        resolve([consumer], [incompatible], services=True)


@pytest.mark.parametrize("change", [
    {"operation": "eval"}, {"version": True}, {"operation": ["sum"]},
    {"length": 0}, {"length": 257}, {"length": 1.5}, {"units": "optional"},
])
def test_windows_are_closed_versioned_data_contracts(change):
    raw = sample("rolling-channel")
    raw["contributions"][0]["configuration"]["input"]["window"].update(change)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize(("operation", "result"), [
    ("sum", 3), ("mean", 1), ("minimum", -2), ("maximum", 4), ("change", 6),
    ("deviation", 6 ** 0.5), ("upperBand", 1 + 2 * 6 ** 0.5), ("lowerBand", 1 - 2 * 6 ** 0.5),
])
def test_each_window_operation_has_warmup_and_gaps(operation, result):
    from candlescope_plugin_sdk.unified.rolling import evaluate, validate_window

    plan = validate_window({"version": 1, "operation": operation, "length": 3})
    assert evaluate(plan, [-2, 1, 4]) == result
    for bad in ([], [1, 2], [0, False, 1], [1, None, 3], [1, float("nan"), 3], [1, 2, 2**53]):
        assert evaluate(plan, bad) is None


def test_compensated_window_does_not_erase_small_values_or_invent_an_overflow():
    from candlescope_plugin_sdk.unified.rolling import LIMIT, evaluate

    plan = {"version": 1, "operation": "sum", "length": 3}
    assert evaluate(plan, [LIMIT, 0.125, -LIMIT]) == 0.125
    assert evaluate(plan, [LIMIT, 0, 1]) is None
    assert evaluate({**plan, "operation": "mean"}, [LIMIT, 0, 1]) == (LIMIT + 1) / 3
