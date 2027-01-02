"""Public extension declarations are validated without executing entrypoints."""
import json
from pathlib import Path

import pytest

from candlescope_plugin_sdk.unified import Manifest, ManifestError
from candlescope_plugin_sdk.unified.history import validate_history

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "unified-plugins"


def example(name):
    return json.loads((EXAMPLES / name / "manifest.json").read_bytes())


@pytest.mark.parametrize("name", ["social-data", "close-average", "public-releases"])
def test_public_study_metadata_roundtrips(name):
    raw = example(name)
    parsed = Manifest.from_wire(raw)
    assert Manifest.from_wire(parsed.to_wire()) == parsed
    assert parsed.host_api_version == 2
    assert parsed.trust == "restricted"


def test_public_history_is_data_only_and_cannot_be_inferred_from_a_period_end():
    raw = example("public-releases")
    source = raw["contributions"][0]
    config = source["configuration"]
    data = json.loads((EXAMPLES / "public-releases" / "releases.json").read_bytes())
    assert set(validate_history(data, source["id"], config)) == {"bitcoin", "ethereum"}
    config["timing"] = "period-end"
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)
    config.update(timing="published", historyEntry="source")
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("change", [
    {"type": "series", "source": "unknown", "field": "mentions", "maxAgeMs": 1},
    {"type": "series", "source": "social", "field": "unknown", "maxAgeMs": 1},
    {"type": "series", "source": "social", "field": "mentions", "maxAgeMs": False},
    {"type": "series", "source": "social", "field": "mentions", "maxAgeMs": 1, "future": True},
    {"type": "close", "window": 50},
    {"type": "unknown"},
])
def test_projection_input_must_reference_local_series(change):
    raw = example("social-data")
    raw["contributions"][1]["configuration"]["input"] = change
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("mode", ["market", "field", "timing", "credential-owner", "ttl", "title", "weak-type"])
def test_series_rejects_ambiguity_and_unknown_semantics(mode):
    raw = example("social-data")
    data = raw["contributions"][0]["configuration"]
    if mode == "market":
        data["bindings"].append({**data["bindings"][0], "asset": "other"})
    elif mode == "field":
        data["fields"].append(data["fields"][0])
    elif mode == "timing":
        data["timing"] = "guess"
    elif mode == "credential-owner":
        raw["contributions"].append({**raw["contributions"][0], "id": "other"})
    elif mode == "ttl":
        data["cacheTtlSeconds"] = -1
    elif mode == "title":
        data["title"] = "Bad\u202eTitle"
    else:
        data["fields"][0]["unit"] = 3
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("mode", ["scope", "missing", "network", "unused", "window", "params", "plot", "color"])
def test_close_input_requires_bounded_window_and_exclusive_scope(mode):
    raw = example("close-average")
    spec = raw["contributions"][0]["configuration"]
    if mode == "scope":
        raw["permissions"][0]["scope"]["data"] = "all"
    elif mode == "missing":
        raw["permissions"].clear()
    elif mode == "network":
        raw["permissions"].extend(example("social-data")["permissions"])
    elif mode == "unused":
        raw["contributions"].clear()
    elif mode == "window":
        spec["input"]["window"] = 2049
    elif mode == "params":
        spec["parameters"][0]["default"] = True
    elif mode == "plot":
        spec["plot"] = "unknown"
    else:
        spec["color"] = "transparent"
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)
