"""Package first-party runtimes from pinned release engines and current bridges.

Run with the packaged target CPython. No user plugin directory or QA artifact is
an input. Engines are the published upstream release wheels, verified against
their release manifest; the exact source archive, manifest and wheel hashes ship
beside the bundles. Published CandleScope release locks remain untouched.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
RECIPE = Path(__file__).with_name("desktop-plugin-sources.json")
# The Python indicator archive ships exactly these wheel versions; its version is the indicator's.
PYTHON_INDICATOR_WHEELS = {"candlescope-plugin-python-indicator": "0.1.0", "candlescope-plugin-sdk": "0.2.1"}


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def run(args, *, cwd=REPO, env=None):
    subprocess.run([str(x) for x in args], cwd=cwd, env=env, check=True)


def download(asset, cache):
    destination = cache / asset["filename"]
    if destination.exists():
        if sha(destination) != asset["sha256"]:
            raise ValueError(f"cached input digest mismatch: {destination.name}")
        return destination
    with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            with urllib.request.urlopen(asset["url"], timeout=60) as response:
                shutil.copyfileobj(response, tmp)
            tmp.flush()
            if sha(pending) != asset["sha256"]:
                raise ValueError(f"download digest mismatch: {asset['filename']}")
        except BaseException:
            tmp.close()  # Windows cannot unlink an open temporary file.
            pending.unlink(missing_ok=True)
            raise
    pending.replace(destination)
    return destination


def module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


def release_engine_wheel(engine, target, downloads, sources_out):
    """Ship the qualified release binary, with its exact source and manifest."""
    if engine.get("patch") or engine.get("patchSha256"):
        raise ValueError("release wheels cannot be combined with an unapplied source patch")
    asset = engine["wheels"].get(target)
    if asset is None:
        raise ValueError(f"no pinned release wheel for {target}")
    manifest_path = download(engine["manifest"], downloads)
    manifest = json.loads(manifest_path.read_text())
    if (manifest.get("commit") != engine["commit"] or manifest.get("version") != engine["version"]
            or manifest.get("tag") != "v" + engine["version"] or manifest.get("channel") != "stable"):
        raise ValueError("desktop engine release identity mismatch")
    matches = [row for row in manifest.get("assets", []) if row.get("filename") == asset["filename"]]
    if (len(matches) != 1 or "sha256:" + matches[0]["sha256"] != asset["sha256"]
            or matches[0]["size"] != asset["size"]):
        raise ValueError("desktop engine release asset mismatch")
    wheel = download(asset, downloads)
    if wheel.stat().st_size != asset["size"]:
        raise ValueError("desktop engine wheel size mismatch")
    archive = download(engine["archive"], downloads)
    for path in (archive, manifest_path):
        shutil.copy2(path, sources_out / path.name)
    return wheel


def export_engine_tests(name, engine, archive, output, cache):
    """Unpack the release's own Python tests and fixtures for the native release gates."""
    root = f"{name}-{engine['commit']}/"
    # Preserve the upstream python/tests -> ../../tests/fixtures layout.
    prefixes = (root + "python/tests/", root + "tests/fixtures/")
    with tempfile.TemporaryDirectory(prefix="engine-tests-", dir=cache) as temporary:
        with tarfile.open(archive) as tar:
            members = [m for m in tar.getmembers() if m.name.startswith(prefixes)]
            if not any(m.name.startswith(prefixes[0]) for m in members):
                raise ValueError(f"engine source archive has no python/tests: {archive.name}")
            # Strip the common archive prefix before extraction. Keeping its
            # commit hash in a second temporary directory exceeds MAX_PATH
            # on Windows with the upstream's long fixture file names.
            relative = [m.replace(name=m.name.removeprefix(root)) for m in members]
            tar.extractall(temporary, members=relative, filter="data")
        shutil.copytree(temporary, output / "engine-source", dirs_exist_ok=True)


def source_digest(directory):
    digest = hashlib.sha256()
    files = [directory / "pyproject.toml", directory / "README.md"]
    files += sorted((directory / "src").rglob("*.py"))
    for file in files:
        digest.update(str(file.relative_to(directory)).encode())
        digest.update(b"\0")
        digest.update(file.read_bytes())
    return "sha256:" + digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--qualification", action="store_true", help="Export wheels and engine tests for native release gates")
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.cache = args.cache.resolve()
    recipe = json.loads(RECIPE.read_text())
    target = f"{platform.system()}-{platform.machine()}"
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    if python_version != recipe["pythonVersion"] or target not in recipe["platforms"]:
        raise ValueError(f"no pinned desktop plugin inputs for {target} CPython {python_version}")
    args.cache.mkdir(parents=True, exist_ok=True)
    downloads = args.cache / "downloads"
    downloads.mkdir(exist_ok=True)
    if (args.output / "manifest.json").exists():
        # Written only by the retired schema-1 qualification; never mix it with unified output.
        raise ValueError(f"{args.output} holds a retired qualification manifest.json; use a fresh --output")
    args.output.mkdir(parents=True, exist_ok=True)
    sources_out = args.output / "sources"
    sources_out.mkdir(exist_ok=True)
    engine_wheels = {}
    for name, engine in recipe["engines"].items():
        engine_wheels[name] = release_engine_wheel(engine, target, downloads, sources_out)
        if args.qualification:
            export_engine_tests(name, engine, download(engine["archive"], downloads), args.output, args.cache)

    sys.path[:0] = [str(REPO / "backend"), str(REPO / "packages" / "candlescope-plugin-sdk" / "src")]
    from app.plugins.lifecycle.script_bundle import PYTHON_ID, build_pine_package, build_script_package
    from desktop_plugin_signatures import preview_signer

    # No release credentials are made available to wheel builds. Official
    # release jobs re-sign these exact file tables in a separate step.
    signer = preview_signer(args.output)

    # Current SDK/bridge source is always built, so source edits cannot be
    # hidden by a same-version cached wheel from an earlier package.
    with tempfile.TemporaryDirectory(prefix="bridges-", dir=args.cache) as temporary:
        built = Path(temporary)
        packages = ["candlescope-plugin-sdk", "candlescope-plugin-python-indicator",
                    *(e["bridge"] for e in recipe["engines"].values())]
        for name in packages:
            run([args.uv, "build", "--wheel", "--python", sys.executable, "--out-dir", built, REPO / "packages" / name])
        canonicalizer = module(REPO / "packages/candlescope-plugin-pine-compat/scripts/canonicalize_wheel.py", "desktop_canonicalizer")
        for wheel in built.glob("*.whl"):
            canonicalizer.canonicalize(wheel)
        if args.qualification:
            for wheel in [*built.glob("*.whl"), *engine_wheels.values()]:
                shutil.copy2(wheel, args.output / wheel.name)
        for name, engine in recipe["engines"].items():
            bridge = REPO / "packages" / engine["bridge"]
            builder = module(bridge / "scripts" / "release_lock.py", f"desktop_release_lock_{name.replace('-', '_')}")
            lock = json.loads((bridge / "release" / "release-lock.json").read_text())
            records = {r.package: r for r in (builder.inspect_wheel(p) for p in built.glob("*.whl"))}
            engine_record = builder.inspect_wheel(engine_wheels[name])
            if engine_record.version != engine["version"]:
                raise ValueError(f"{name} wheel is {engine_record.version}, but the source recipe pins {engine['version']}")
            records[name] = engine_record
            lock["releaseStatus"] = "desktop-source-build-unpublished"
            # Published locks remain immutable; source builds get a new lock.
            source_probe = recipe.get("bridgeProbes", {}).get(engine["bridge"])
            if source_probe is not None:
                probe_path = REPO / source_probe["path"]
                if sha(probe_path) != source_probe["sha256"]:
                    raise ValueError("source bridge probe changed without updating its digest")
                lock["probe"] = json.loads(probe_path.read_text())
            elif records[engine["bridge"]].version != lock["plugin"]["version"]:
                raise ValueError("a new source bridge version requires its own pinned probe")
            lock["plugin"]["version"] = records[engine["bridge"]].version
            lock.pop("bundle", None)
            lock.pop("qualification", None)
            lock["engineProvenance"] = engine
            lock["bridgeSourceSha256"] = source_digest(bridge)
            lock["sdkSourceSha256"] = source_digest(REPO / "packages" / "candlescope-plugin-sdk")
            for package in lock["wheels"]:
                record = records[package]
                lock["wheels"][package] = {
                    "version": record.version, "artifactFilename": record.path.name,
                    "sha256": record.sha256, "size": record.path.stat().st_size,
                }
            lock_path = args.output / f"{engine['bridge']}.lock.json"
            lock_path.write_text(json.dumps(lock, indent=2) + "\n")
            # The written lock must still pair this bridge with its engine version.
            builder.load_release_lock(lock_path)
            locked_paths = [records[p].path for p in lock["wheels"]]
            locked = builder.collect_locked_wheels(locked_paths, lock)
            unified_bundle = args.output / f"candlescope-pine-unified-{lock['plugin']['version']}-{target}.cspkg"
            unified = build_pine_package([wheel.path for wheel in locked], lock["plugin"]["version"], unified_bundle, signer=signer)
            (args.output / "unified-pine.json").write_text(json.dumps({
                "schema": "candlescope.bundled-unified-pine/1", "filename": unified_bundle.name,
                "sha256": unified.sha256, "size": unified.size,
            }, indent=2) + "\n", encoding="utf-8")
        python_package = REPO / "packages/candlescope-plugin-python-indicator"
        python_wheels = [next(built.glob("candlescope_plugin_python_indicator-*.whl")),
                         next(built.glob("candlescope_plugin_sdk-*.whl"))]
        inspector = module(REPO / "packages/candlescope-plugin-pine-compat/scripts/release_lock.py",
                           "desktop_wheel_inspector")
        found = {record.package: record.version for record in map(inspector.inspect_wheel, python_wheels)}
        if found != PYTHON_INDICATOR_WHEELS:
            raise ValueError(f"the Python indicator archive needs {PYTHON_INDICATOR_WHEELS}, built {found}")
        indicator_version = PYTHON_INDICATOR_WHEELS["candlescope-plugin-python-indicator"]
        python_bundle = args.output / f"candlescope-plugin-python-indicator-{indicator_version}-{target}.cspkg"
        python_result = build_script_package(PYTHON_ID, python_wheels, indicator_version, python_bundle, signer=signer)
        (args.output / "unified-python.json").write_text(json.dumps({
            "schema": "candlescope.bundled-unified-python/1", "filename": python_bundle.name,
            "sha256": python_result.sha256, "size": python_result.size,
        }, indent=2) + "\n")
        (args.output / "python-indicator.lock.json").write_text(json.dumps({
            "releaseStatus": "desktop-source-build-unpublished",
            "sourceSha256": source_digest(python_package),
            "sdkSourceSha256": source_digest(REPO / "packages/candlescope-plugin-sdk"),
            "probeSha256": sha(python_package / "release/probe.json"),
            "wheels": [{"filename": p.name, "sha256": sha(p)} for p in python_wheels],
        }, indent=2) + "\n")
        (args.output / "indicator-runtime-routes.json").write_text(json.dumps({
            "schemaVersion": 1, "routes": [
                {"language": "pine", "mode": "sidecar", "runtimeId": "candlescope.pine-compat"},
                {"language": "python", "mode": "sidecar", "runtimeId": "candlescope.python-indicator"},
            ],
        }, indent=2) + "\n")
        shutil.copy2(RECIPE, sources_out / RECIPE.name)
    print(f"Built and verified bundled runtimes for {target}: {args.output}")


if __name__ == "__main__":
    main()
