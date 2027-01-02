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
        assets = {"examples/unified-plugins/research-board/" + name
                  for name in ("ranking.html", "spark.html", "bridge.js", "bridge.d.ts")}
        assets.update({"packages/candlescope-plugin-sdk/typescript/workspace-view" + s for s in (".js", ".d.ts")})
        assert {name.partition("/host/")[2] for name in cli.namelist()
                if name.endswith((".html", ".js", ".ts"))} == assets
        for name in cli.namelist():
            assert name.startswith("candlescope_plugin_tools")
            path = name.partition("/host/")[2]
            if path.endswith(".md"):
                assert path.startswith(("packages/candlescope-plugin-sdk/docs/", "packages/plugin-protocol/"))
            elif path not in assets:
                assert name.endswith((".py", ".mts", ".json", "METADATA", "RECORD", "entry_points.txt", "WHEEL", "LICENSE"))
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
        doc = json.loads(result.stdout)
        return doc.get("result", doc)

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
    assert run("reference", "--output", "api.html")["guides"] >= 5
    assert run("create", "smooth")["hasInventory"]
    assert len(run("test", "smooth", "--report", "preview.html")["studies"]) == 3
    assert run("create", "board", "--template", "research-board")["paired"]
    assert (tmp_path / "board/bridge.js").is_file()
    doctor = run("doctor")
    assert not doctor["executionTested"] and not doctor["trustGranted"]
