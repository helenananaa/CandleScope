"""The generator, author wire module and signed package reader share the same grammar."""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from candlescope_plugin_sdk.unified.diagnostics import diagnose
from candlescope_plugin_sdk.unified.manifest import Manifest, ManifestError
from candlescope_plugin_sdk.unified.public_api import negotiate, valid_wire

ROOT = Path(__file__).resolve().parents[3]
PROTOCOL = ROOT / "packages/plugin-protocol"
SCHEMA = json.loads((PROTOCOL / "manifest.schema.json").read_bytes())
CASES = json.loads((PROTOCOL / "conformance.json").read_bytes())


def test_check_bindings_and_every_example_manifest():
    subprocess.run([sys.executable, "-I", "-B", "-S", PROTOCOL / "generate.py", "--check"], check=True)
    Draft202012Validator.check_schema(SCHEMA)
    validator = Draft202012Validator(SCHEMA)
    examples = list((ROOT / "examples/unified-plugins").glob("*/manifest.json"))
    assert len(examples) >= 27
    for example in examples:
        raw = json.loads(example.read_bytes())
        assert valid_wire("Manifest", raw), example
        validator.validate(raw)
        assert valid_wire("Manifest", Manifest.from_wire(raw).to_wire())


@pytest.mark.parametrize(("type_name", "expected", "value"), CASES)
def test_protocol_shapes(type_name, expected, value):
    checker = Draft202012Validator({**SCHEMA, "$ref": "#/$defs/" + type_name})
    assert checker.is_valid(value) is expected
    assert valid_wire(type_name, value) is expected


def sample():
    return json.loads((ROOT / "examples/unified-plugins/rolling-channel/manifest.json").read_bytes())


def test_optional_is_reported_and_required_is_an_activation_barrier():
    raw = {**sample(), "requires": {"data": "1"}, "optional": {"unavailable": "6"}}
    parsed = Manifest.from_wire(raw)
    assert parsed.to_wire()["optional"] == raw["optional"]
    assert Manifest.from_wire(parsed.to_wire()) == parsed
    assert diagnose([parsed])["compatible"] and not parsed.missing_capabilities()
    assert parsed.compatibility()["unavailable"] == {"unavailable": "6"}
    future = Manifest.from_wire({**raw, "requires": {"charts": "999"}})
    assert not diagnose([future])["compatible"]
    assert "charts/999" in future.missing_capabilities()
    assert not negotiate({}, {"history": "2"})["enabled"]
    assert "optional" not in Manifest.from_wire(sample()).to_wire()


@pytest.mark.parametrize("extra", [
    {"requires": None}, {"requires": {"data": 1}}, {"optional": {"caps": "01"}},
    {"requires": {"series": "1"}, "optional": {"series": "1"}},
    {"requires": {"a" * 65: "1"}}, {"optional": {f"x{i}": "1" for i in range(33)}},
])
def test_malformed_requirements_never_reach_admission(extra):
    with pytest.raises(ManifestError):
        Manifest.from_wire({**sample(), **extra})
    with pytest.raises(ManifestError):
        Manifest.from_wire({**sample(), "hostApiVersion": 1, "optional": {}, "contributions": []})


def test_every_advertised_capability_can_be_required():
    from candlescope_plugin_sdk.unified.public_api import CAPABILITIES

    for name, versions in CAPABILITIES.items():
        for version in versions:
            request = {name: version}
            assert valid_wire("Capabilities", request)
            assert negotiate(request, {})["enabled"] == request


def test_frozen_protocol_refuses_regressions_and_missing_baseline(tmp_path):
    import copy
    import runpy

    verify = runpy.run_path(str(PROTOCOL / "generate.py"))["verify_floor"]
    scope = verify.__globals__
    original = scope["SPEC"]
    verify()
    for change in (
        lambda p: p["capabilities"].pop("workspace"),
        lambda p: p["capabilities"]["workspace"].remove("1"),
        lambda p: p["records"]["Surface"].pop("height"),
        lambda p: p["formula"]["arity"].update(sample=1),
        lambda p: p["enums"]["CandleField"].reverse(),
        lambda p: p["types"]["RowIndex"].update(range=[0, 32]),
        lambda p: p["fixtures"].pop(),
    ):
        scope["SPEC"] = copy.deepcopy(original)
        change(scope["SPEC"])
        with pytest.raises(ValueError):
            verify()
    scope["SPEC"] = copy.deepcopy(original)
    scope["SPEC"]["capabilities"]["workspace"].append("3")
    scope["SPEC"]["records"]["NewRecord"] = {"value": "string"}
    verify()
    scope["HERE"] = tmp_path
    with pytest.raises(ValueError, match="Missing v1"):
        verify()
    (tmp_path / "compatibility-v1.json").write_text("{}", encoding="utf8")
    with pytest.raises(ValueError, match="modified"):
        verify()
