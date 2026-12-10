"""Freeze a release from four successful native CI artifacts, without rebuilding.

The bridge and SDK wheels and the bundles become CandleScope release assets. The
Pine engine is the official pine-compat-runtime release: locks point at its own
wheel and manifest, which the qualification artifacts must match exactly.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tomllib
import xml.etree.ElementTree as ET


PLATFORMS = {
    "windows-amd64": "release-lock.json",
    "linux-x86_64": "release-lock.linux-x86_64.json",
    "macos-arm64": "release-lock.macos-arm64.json",
    "macos-x86_64": "release-lock.macos-x86_64.json",
}


def digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def write(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[3]
    release = repo / "packages/candlescope-plugin-pine-compat/release"
    recipe = json.loads((repo / "frontend/scripts/desktop-plugin-sources.json").read_text())
    provenance = recipe["engines"]["pine-compat-runtime"]
    assert "patch" not in provenance and "patchSha256" not in provenance, "engine must be the official release"
    version = tomllib.loads((repo / "packages/candlescope-plugin-pine-compat/pyproject.toml").read_text(
        encoding="utf-8"))["project"]["version"]
    tag = f"candlescope-plugin-pine-compat-v{version}"
    base = f"https://github.com/helenananaa/CandleScope/releases/download/{tag}"
    assets: dict[str, Path] = {}
    locks = {}
    entries = []
    qualifications = {}
    for platform, lock_name in PLATFORMS.items():
        root = args.artifacts / f"pine-host-contracts-{platform}"
        receipt = json.loads((root / "qualification-receipt.json").read_text())
        assert receipt["qualified"] is True and receipt["head"] == args.head, platform
        assert set(receipt["contracts"]) == {"host-bar-calendars/1", "renko-event-rows/1", "ordered-chart-input/1"}
        suites = list(ET.parse(root / "host-contracts.xml").getroot().iter("testsuite"))
        assert suites and all(int(s.attrib[k]) == 0 for s in suites for k in ("errors", "failures", "skipped"))
        tests = sum(int(s.attrib["tests"]) for s in suites)
        assert tests > 0
        lock = json.loads((root / "candlescope-plugin-pine-compat.lock.json").read_text())
        assert lock["plugin"]["version"] == version and lock["engineProvenance"] == provenance
        assert receipt.get("engine") == provenance["version"], platform
        manifest = json.loads((root / "manifest.json").read_text())
        assert manifest == receipt["bundle_manifest"]
        entry, = manifest["plugins"]
        engine = lock["wheels"]["pine-compat-runtime"]
        pinned = provenance["wheels"][f"{entry['platform']['system']}-{entry['platform']['machine']}"]
        assert (engine["version"], engine["artifactFilename"], engine["sha256"], engine["size"]) == (
            provenance["version"], pinned["filename"], pinned["sha256"], pinned["size"]), platform
        engine_path = root / engine["artifactFilename"]
        assert digest(engine_path) == engine["sha256"] and engine_path.stat().st_size == engine["size"], engine_path
        hosted = {package: record for package, record in lock["wheels"].items() if package != "pine-compat-runtime"}
        for record in [*hosted.values(), entry]:
            filename = record.get("artifactFilename", record.get("filename"))
            path = root / filename
            assert digest(path) == record["sha256"] and path.stat().st_size == record["size"], path
            if filename in assets:
                assert digest(assets[filename]) == digest(path), f"Cross-platform wheel mismatch: {filename}"
            assets[filename] = path
        lock["releaseStatus"] = "pinned-official-engine"
        lock["qualification"] = {"head": args.head, "runUrl": args.run_url, "tests": tests, "platform": platform}
        for record in hosted.values():
            record.update(source="github-release", releaseTag=tag,
                          releaseUrl=f"{base}/{record['artifactFilename']}")
        engine.update(source="github-release", releaseTag="v" + provenance["version"], releaseUrl=pinned["url"],
                      releaseCommit=provenance["commit"], manifestUrl=provenance["manifest"]["url"],
                      manifestSha256=provenance["manifest"]["sha256"])
        entry["url"] = f"{base}/{entry['filename']}"
        lock["bundle"] = entry
        locks[lock_name] = lock
        entries.append(entry)
        qualifications[platform] = lock["qualification"]
    # All inputs are verified before creating output or replacing current locks.
    args.output.mkdir(parents=True, exist_ok=False)
    for name, path in assets.items():
        shutil.copy2(path, args.output / name)
    for name, lock in locks.items():
        current = release / name
        previous = json.loads(current.read_text())
        if previous["plugin"]["version"] != lock["plugin"]["version"]:
            archived = current.with_name(current.stem + "." + previous["plugin"]["version"] + ".json")
            if archived.exists():
                assert archived.read_bytes() == current.read_bytes(), archived
            else:
                shutil.copy2(current, archived)
        write(current, lock)
        write(args.output / name, lock)
    catalog = {"schemaVersion": 1, "plugins": entries}
    write(repo / "backend/app/official-plugin-releases.json", catalog)
    write(args.output / "manifest.json", catalog)
    write(args.output / "qualification.json", qualifications)
    shutil.copy2(repo / "frontend/scripts/desktop-plugin-sources.json", args.output / "desktop-plugin-sources.json")
    for platform in PLATFORMS:
        root = args.artifacts / f"pine-host-contracts-{platform}"
        for filename in ("qualification-receipt.json", "host-contracts.xml"):
            shutil.copy2(root / filename, args.output / f"{platform}-{filename}")
    (args.output / "SHA256SUMS").write_text("".join(
        f"{digest(p).removeprefix('sha256:')}  {p.name}\n" for p in sorted(args.output.iterdir()) if p.is_file()), encoding="utf-8")
    print(json.dumps(qualifications, indent=2))


if __name__ == "__main__":
    main()
