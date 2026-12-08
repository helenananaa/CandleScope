"""Materialize a digest-pinned platform bundle and test its offline installation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

if __package__:
    from .build_bundle import build_locked_bundle, load_release_lock
else:
    from build_bundle import build_locked_bundle, load_release_lock


def download(url: str, path: Path, expected: str) -> None:
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != expected.removeprefix("sha256:"):
        raise ValueError(f"Release asset digest mismatch: {path.name}")
    path.write_bytes(data)


def materialize_sdk(record, output):
    path = output / record["artifactFilename"]
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"].removeprefix("sha256:"):
            raise ValueError("Built SDK wheel digest mismatch")
    else:
        download(record["releaseUrl"], path, record["sha256"])
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    lock = load_release_lock(args.lock)
    args.output.mkdir(parents=True, exist_ok=True)
    engine = lock["wheels"]["pine-compat-runtime"]
    manifest_path = args.output / "engine-manifest.json"
    download(engine["manifestUrl"], manifest_path, engine["manifestSha256"])
    manifest = json.loads(manifest_path.read_text())
    if manifest["commit"] != engine["releaseCommit"] or manifest["version"] != engine["version"]:
        raise ValueError("Engine release identity mismatch")
    if engine.get("patchSha256") and manifest["downstreamSource"]["patchSha256"] != engine["patchSha256"]:
        raise ValueError("Downstream engine patch mismatch")
    asset = next(item for item in manifest["assets"] if item["filename"] == engine["artifactFilename"])
    if asset["sha256"] != engine["sha256"].removeprefix("sha256:") or asset["size"] != engine["size"]:
        raise ValueError("Engine manifest asset mismatch")
    sdk = lock["wheels"]["candlescope-plugin-sdk"]
    bridge = lock["wheels"]["candlescope-plugin-pine-compat"]
    for record in (bridge, sdk, engine):
        if record.get("releaseUrl"):
            download(record["releaseUrl"], args.output / record["artifactFilename"], record["sha256"])
    wheels = tuple(args.output / record["artifactFilename"] for record in (bridge, sdk, engine))
    bundle_path = args.output / f"candlescope-pine-compat-{lock['plugin']['version']}-cp312-{args.platform}.cspkg"
    bundle = build_locked_bundle(wheels, bundle_path, lock_path=args.lock)
    if lock.get("bundle"):
        published = lock["bundle"]
        if bundle.sha256 != published["sha256"] or bundle.size != published["size"]:
            raise ValueError("Reconstructed bundle differs from qualified release")
        bundle_path = args.output / published["filename"]
        download(published["url"], bundle_path, published["sha256"])
    root = args.output / "managed-test"
    repository = Path(__file__).resolve().parents[3]
    cli = repository / "backend" / "scripts" / "candlescope_plugin.py"
    install = [sys.executable, str(cli), "--root", str(root), "--json", "install",
               str(bundle_path), "--sha256", bundle.sha256]
    check = [sys.executable, str(cli), "--root", str(root), "--json", "check", "candlescope.pine-compat"]
    for name, command in (("install", install), ("check", check)):
        result = subprocess.run(command, capture_output=True, text=True)
        (args.output / f"{name}-stdout.txt").write_text(result.stdout)
        (args.output / f"{name}-stderr.txt").write_text(result.stderr)
        if result.returncode:
            print(result.stdout, file=sys.stderr)
            print(result.stderr, file=sys.stderr)
            result.check_returncode()
        payload = json.loads(result.stdout)
        if payload.get("ok") is not True:
            raise ValueError(f"{name} failed: {payload}")
        (args.output / f"{name}-receipt.json").write_text(json.dumps(payload, indent=2) + "\n")
    subprocess.run([sys.executable, "-m", "pip", "install", "--force-reinstall", "--no-index", "--no-deps",
                    *map(str, wheels)], check=True)
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "NATIVE_CALENDAR_TEST": "1",
           "NATIVE_TEST_PYTHON": sys.executable, "PYTHONPATH": str(repository / "backend"),
           "DATA_DIR": str(args.output.resolve() / "data"), "CANDLE_DATA_DIR": str(args.output.resolve() / "data")}
    subprocess.run([sys.executable, "-c", "import sys, importlib.metadata as m, pine_compat as p; from candlescope_plugin_pine_compat.bar_grids import supported; assert m.version('pine-compat-runtime') == sys.argv[1], m.version('pine-compat-runtime'); assert supported(p), 'host bar calendars'; assert p.EVENT_REQUEST_SERIES_CONTRACT == 'renko-event-rows/1'; assert p.ORDERED_CHART_INPUT_CONTRACT == 'ordered-chart-input/1'", engine["version"]], check=True)
    subprocess.run([sys.executable, "-m", "pytest", "-o", "pythonpath=", "-q",
                    "-p", "pytest_asyncio.plugin", "-p", "anyio.pytest_plugin", "-p", "pytest_timeout", "--timeout=120",
                    f"--basetemp={args.output.resolve() / 'pytest-tmp'}", f"--junitxml={args.output.resolve() / 'published-host.xml'}",
                    str(repository / "packages/candlescope-plugin-pine-compat/tests/test_runtime.py"),
                    str(repository / "packages/candlescope-plugin-pine-compat/tests/test_native_sessions.py"),
                    str(repository / "packages/candlescope-plugin-pine-compat/tests/test_event_strategy.py"),
                    str(repository / "packages/candlescope-plugin-pine-compat/tests/test_chart_indicator_input.py"),
                    str(repository / "packages/candlescope-plugin-pine-compat/tests/test_plugin_bar_calendar_grids.py"),
                    str(repository / "backend/tests/test_native_calendar_basis.py")], env=env, check=True)
    print(f"Qualified {bundle_path.name}: {bundle.sha256}")


if __name__ == "__main__":
    main()
