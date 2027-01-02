"""A repository checkout builds the distribution, authors need neither Git nor a source tree."""
import json
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_preview_wheels_include_the_same_sdk_and_run_outside_the_checkout(tmp_path):
    def build(path):
        response = subprocess.run(
            [sys.executable, "-B", str(ROOT / "backend/scripts/build_plugin_tools.py"), path],
            check=True, cwd=tmp_path, capture_output=True, timeout=90,
        )
        return json.loads(response.stdout)

    destination = tmp_path / "distribution"
    receipts = build(destination)
    assert len(receipts) == 2 and receipts == build(tmp_path / "second")
    installed = tmp_path / "isolated"
    with (zipfile.ZipFile(destination / receipts[0]["file"]) as sdk,
          zipfile.ZipFile(destination / receipts[1]["file"]) as cli):
        assert sdk.testzip() is None and cli.testzip() is None
        assert all(name.startswith("candlescope_plugin_tools") and name.endswith((
            ".py", ".mts", ".json", "METADATA", "RECORD", "entry_points.txt", "WHEEL", "LICENSE",
        )) for name in cli.namelist())
        files = [name for name in sdk.namelist() if name.startswith("candlescope_plugin_sdk/")]
        assert any(name.endswith("manifest-v3.schema.json") for name in files)
        for name in files:
            assert sdk.read(name) == cli.read("candlescope_plugin_tools/host/packages/candlescope-plugin-sdk/src/" + name)
        for wheel in (sdk, cli):
            assert all((installed / name).resolve().is_relative_to(installed) for name in wheel.namelist())
            wheel.extractall(installed)

    def run(*args):
        wrapper = (
            "import sys; sys.path.insert(0,sys.argv.pop(1)); "
            "from candlescope_plugin_tools import main; raise SystemExit(main())"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", wrapper, installed, *args],
            cwd=tmp_path, capture_output=True, timeout=45, check=True,
        )
        return json.loads(result.stdout)["result"]

    run("scaffold", "provider", "--plugin-id", "demo.source", "--name", "Source",
        "--template", "funding-rates", "--peer-id", "demo.ui")
    run("scaffold", "consumer", "--plugin-id", "demo.ui", "--name", "Panel",
        "--template", "funding-board", "--peer-id", "demo.source")
    report = run("check", "provider", "consumer", "--strict")
    assert report["compatible"] and report["activationOrder"] == ["demo.source", "demo.ui"]
    assert run("fixture", "feed", "feed.json") == {"scenario": "feed"}
    assert (tmp_path / "feed.json").read_bytes() == (ROOT / "examples/plugin-lab/feed.json").read_bytes().replace(
        b"\r\n", b"\n",
    )
    run("scaffold", "typed", "--plugin-id", "demo.published", "--name", "Published",
        "--template", "shared-releases-ts", "--peer-id", "demo.view")
    for name in ("provider", "consumer", "typed"):
        for path in (tmp_path / name).rglob("*"):
            if path.is_file():
                assert b"\r" not in path.read_bytes()
    doctor = run("doctor")
    assert not doctor["executionTested"] and not doctor["trustGranted"]
