"""Cross-reference, size and release semantics for public chart presentations."""
import json
from pathlib import Path

import pytest

from candlescope_plugin_sdk.unified import Manifest, ManifestError
from candlescope_plugin_sdk.unified.presentation import validate_events

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "unified-plugins"


def example(name="economic-calendar", filename="manifest.json"):
    return json.loads((EXAMPLES / name / filename).read_bytes())


@pytest.mark.parametrize("name", ["economic-calendar", "market-heatmap"])
def test_public_ui_roundtrips_and_older_versions_cannot_take_over(name):
    raw = example(name)
    parsed = Manifest.from_wire(raw)
    assert Manifest.from_json(json.dumps(parsed.to_wire()).encode()) == parsed
    raw["hostApiVersion"] = 1
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("change", [
    lambda m: m.update(permissions=["network.connect/1"]),
    lambda m: m["entries"][0].update(kind="sidecar", runtime="python-module", path="payload.py"),
    lambda m: m["contributions"][0]["configuration"]["bindings"].append(
        m["contributions"][0]["configuration"]["bindings"][0]),
    lambda m: m["contributions"][1].update(entryId="sibling"),
    lambda m: m["contributions"][1]["configuration"].update(view="webview"),
    lambda m: m["contributions"][2]["configuration"].update(source="schedule"),
    lambda m: m["contributions"][2]["configuration"].update(color="url(https://example.org)"),
    lambda m: m["contributions"][2]["configuration"].update(onClick="orders.open"),
    lambda m: m["contributions"][2]["configuration"].update(position="atPriceMiddle"),
    lambda m: m["contributions"][2]["configuration"].update(shape="label"),
    lambda m: m["contributions"][3]["configuration"].update(target="other.package:plot"),
    lambda m: m["contributions"][3]["configuration"].update(target="flags"),
    lambda m: m["contributions"][3]["configuration"].update(target="show-flags"),
    lambda m: m["contributions"][3]["configuration"].update(slot="shell"),
    lambda m: m["contributions"].pop(),
])
def test_only_inert_complete_local_graphs_are_accepted(change):
    raw = example()
    change(raw)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("values", [
    {"field": "private"}, {"source": "other"}, {"scale": True}, {"scale": 0}, {"scale": -2},
    {"assets": []}, {"assets": ["BTC", "BTC"]}, {"assets": ["unknown"]},
    {"assets": ["BTC"] * 25}, {"maxAgeMs": 0}, {"credentials": {}},
])
def test_heatmap_limits(values):
    raw = example("market-heatmap")
    raw["contributions"][1]["configuration"].update(values)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


def test_declarations_do_not_expand_the_data_plane():
    raw = example("market-heatmap")
    raw["permissions"] = [{"id": "network.connect/1", "scope": {"hosts": ["quotes.example.org"]}}]
    assert Manifest.from_wire(raw).permissions == ("network.connect/1",)
    raw["contributions"][0]["configuration"]["timing"] = "period-end"
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


def events():
    return example(filename="events.json")


def verify(archive, **kw):
    return validate_events(archive, "releases", example()["contributions"][0]["configuration"], **kw)


def test_evidence_files_have_hard_limits_and_an_explicit_clock():
    doc = events()
    assert list(verify(doc, now_ms=doc["throughMs"])) == ["global"]
    with pytest.raises(ManifestError):
        verify(doc, now_ms=doc["throughMs"] - 1)
    with pytest.raises(ManifestError):
        verify([doc, doc])
    doc["revisions"] = doc["revisions"] * 33
    with pytest.raises(ManifestError):
        verify(doc)


@pytest.mark.parametrize("change", [
    lambda d: d.update(schema="candlescope.series-history/1"),
    lambda d: d.update(license="personal"),
    lambda d: d.update(tier="premium"),
    lambda d: d.update(basis="latest-only"),
    lambda d: d.update(asset="another"),
    lambda d: d["revisions"][0].pop("availableAtMs"),
    lambda d: d["revisions"][0].update(observedAtMs=0),
    lambda d: d["revisions"][0].update(availableAtMs=0),
    lambda d: d["revisions"][0].update(visible=True),
    lambda d: d["revisions"][0].update(expected=True),
    lambda d: d["revisions"][0].update(value=float("inf")),
    lambda d: d["revisions"][0].update(title="fake\nheadline"),
    lambda d: d["revisions"][0].update(status="withdrawn"),
    lambda d: d["revisions"][1].update(evidenceId=d["revisions"][0]["evidenceId"]),
    lambda d: d["revisions"][-1].update(eventTimeMs=d["revisions"][0]["eventTimeMs"] + 1),
    lambda d: d["revisions"][-1].update(unit="different"),
    lambda d: d["revisions"][-1].update(revision=1),
    lambda d: d["revisions"].reverse(),
])
def test_inconsistent_archives_rejected(change):
    doc = events()
    change(doc)
    with pytest.raises(ManifestError):
        verify(doc)
