"""Independent author commands. Never write a grant or start a plugin."""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from app.plugins.lifecycle import build_package, verify_package
from app.plugins.lifecycle.publisher_preview import create_preview
from app.plugins.trust import PluginTrust
from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.manifest import identifier

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "unified-plugins"
TEMPLATES = {
    "close-average": ("average.py",),
    "social-data": ("source.py",),
    "live-feed": ("provider.py",),
    "paged-activity": ("source.py",),
    "paged-activity-ts": ("source.mts",),
    "range-channel": ("channel.py",),
    "metrics-service": ("engine.py",),
    "shared-releases": ("source.py", "releases.json"),
    "shared-releases-ts": ("source.mts", "releases.json"),
    "release-desk": ("data.json",),
    "rolling-channel": ("data.json",),
    "adaptive-study": ("data.json", "sbom/cyclonedx.json"),
    "metrics-desk": ("desk.json",),
    "research-source": ("engine.py",),
    "research-board": ("desk.json", "ranking.html", "spark.html", "bridge.js", "bridge.d.ts"),
    "public-releases": ("source.py", "releases.json"),
    "layered-releases": ("source.py", "releases.json"),
    "economic-calendar": ("events.json",),
    "market-heatmap": ("source.py",),
    "funding-rates": ("source.py", "sbom/cyclonedx.json"),
    "funding-board": ("data.json", "sbom/cyclonedx.json"),
    "activity-scan": ("source.py", "activity.json", "releases.json"),
    "activity-scan-ts": ("source.mts", "activity.json", "releases.json"),
    "practice-balance": ("view.json",),
    "practice-ticket": ("view.json",),
}
COMMANDS = {"create", "doctor", "fixture", "check", "scaffold", "preview-init", "verify-local", "scan-support"}


def register_commands(commands):
    doctor = commands.add_parser("doctor", help="inspect compatibility and runtime prerequisites without execution")
    doctor.add_argument("projects", nargs="*", type=Path, help="optional sources, archives or manifests")
    fixture = commands.add_parser("fixture", help="copy a bundled offline scenario to a new file")
    fixture.add_argument("name", choices=("feed", "channel", "pages", "http", "denied"))
    fixture.add_argument("destination", type=Path)
    check = commands.add_parser("check", help="check source trees, data entries and service compatibility offline")
    check.add_argument("projects", type=Path, nargs="+")
    check.add_argument("--previous", type=Path, help="compare a previous source or archive of the same ID")
    check.add_argument("--strict", action="store_true", help="fail on unresolved optional services")
    check.add_argument("--pool", action="append", type=Path, default=[],
                       help="consider a local dependency candidate (repeat for more versions)")
    locks = check.add_mutually_exclusive_group()
    locks.add_argument("--lock-out", type=Path, help="create a reproducible plugin set without overwriting a file")
    locks.add_argument("--locked", type=Path, help="require unchanged set members, exact bytes and order")
    commands.add_parser("scan-support", help="inspect local scanner runtime prerequisites without executing a plugin")
    for name in ("create", "scaffold"):
        old = name == "scaffold"
        scaffold = commands.add_parser(name, help="create a new source tree from a public SDK example")
        scaffold.add_argument("destination", type=Path)
        scaffold.add_argument("--plugin-id", required=old)
        scaffold.add_argument("--name", required=old)
        scaffold.add_argument("--template", choices=sorted(TEMPLATES), default="close-average" if old else "adaptive-study")
        scaffold.add_argument("--peer-id", help="other plugin ID for a paired service example")
    preview = commands.add_parser("preview-init", help="create a clean desktop publisher preview profile")
    preview.add_argument("destination", type=Path)
    check = commands.add_parser("verify-local", help="check an independent identity without trusting or running it")
    check.add_argument("package", type=Path)
    check.add_argument("--publisher", required=True)
    check.add_argument("--plugin-id", required=True)
    check.add_argument("--fingerprint", required=True)


def _candidate(path):
    from app.plugins.lifecycle.preflight import validate_data
    from candlescope_plugin_sdk.platform_v2 import canonical_sha256
    from candlescope_plugin_sdk.unified.composition import Candidate

    if path.is_dir():
        # Exercise the real bundle reader, including file and entry checks.
        # No key, persistent registry, runtime or developer override is needed.
        with tempfile.TemporaryDirectory(prefix="cs-check-") as scratch:
            archive = Path(scratch) / "check.cspkg"
            package = build_package(path, archive)
            validate_data(archive, package)
            return Candidate(package.manifest, "source", canonical_sha256(package.files))
    if path.suffix.lower() == ".cspkg":
        package = verify_package(path)
        validate_data(path, package)
        return Candidate(package.manifest, "archive", package.sha256)
    from candlescope_plugin_sdk.unified.manifest import MAX_MANIFEST_BYTES

    with path.open("rb") as stream:
        return Candidate(Manifest.from_json(stream.read(MAX_MANIFEST_BYTES + 1)), "manifest", None)


def run_command(args):
    if args.command == "doctor":
        return doctor(args.projects)
    if args.command == "fixture":
        data = (EXAMPLES.parent / "plugin-lab" / (args.name + ".json")).read_bytes().replace(b"\r\n", b"\n")
        with args.destination.open("xb") as target:
            target.write(data)
        return {"scenario": args.name}
    if args.command == "check":
        from candlescope_plugin_sdk.platform_v2 import JsonLimits, loads_strict
        from candlescope_plugin_sdk.unified.composition import (
            lock_rows,
            make_lock,
            resolve,
        )
        from candlescope_plugin_sdk.unified.diagnostics import (
            compare_manifests,
            diagnose,
        )

        if len(args.projects) + len(args.pool) > 256:
            raise ValueError("Too many projects")
        locked = None
        if args.locked:
            with args.locked.open("rb") as stream:
                locked = loads_strict(stream.read(131073), limits=JsonLimits(max_message_bytes=131072))
                lock_rows(locked)
        roots = [_candidate(path) for path in args.projects]
        selected = roots
        if args.pool or args.locked:
            selected = resolve(roots, [_candidate(path) for path in args.pool], services=args.strict, locked=locked)
        packages = [c.manifest for c in selected]
        result = diagnose(packages)
        result["manifestOnly"] = [c.manifest.id for c in selected if c.kind == "manifest"]
        if args.pool:
            result["resolved"] = [c.manifest.id for c in selected if c not in roots]
        if args.previous:
            old = _candidate(args.previous).manifest
            new = next((p for p in packages if p.id == old.id), None)
            if new is None:
                raise ValueError("Missing replacement for previous plugin ID")
            from app.plugins.lifecycle.local_publishers import _scope

            result["upgrade"] = {
                **compare_manifests(old, new),
                "scopeChanged": _scope(old) != _scope(new),
                "requiresServiceReview": any(old.id in (r["consumer"], r["provider"]) for r in result["links"]),
            }
        if args.locked:
            result["locked"] = True
        if args.lock_out and (result["compatible"] or not args.strict):
            result["lock"] = make_lock(selected)
            with args.lock_out.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(result["lock"], indent=2) + "\n")
        return result
    if args.command == "scan-support":
        return scan_support()
    if args.command == "preview-init":
        return create_preview(args.destination)
    if args.command == "verify-local":
        package = verify_package(args.package)
        PluginTrust.load(args.trust_policy).check_local_candidate(package)
        if (package.publisher_id != args.publisher or package.manifest.id != args.plugin_id
                or package.signer_id != args.fingerprint):
            raise ValueError("Independent publisher, plugin ID or fingerprint does not match")
        return {**package.review(), "fingerprintMatched": True, "executorsAttached": False}

    if args.command == "create":
        import re

        stem = re.sub(r"[^a-z0-9]+", "-", args.destination.name.lower()).strip("-")[:64].rstrip("-")
        if not args.plugin_id and not stem:
            raise ValueError("Use --plugin-id to choose an ASCII identifier for this directory")
        args.plugin_id = args.plugin_id or "local." + stem
        args.name = args.name or args.destination.name
    pid = identifier(args.plugin_id, "plugin id")
    if pid == "candlescope" or pid.startswith("candlescope."):
        raise ValueError("Choose an independent plugin ID")
    typescript = args.template.endswith("-ts")
    source = EXAMPLES / args.template.removesuffix("-ts")
    # Templates are text. Generate the same bytes from the wheel and from
    # either checkout convention. Never normalize a user's project or a lock.
    files = {entry: (source / entry).read_bytes().replace(b"\r\n", b"\n") for entry in TEMPLATES[args.template]}
    manifest = json.loads((source / "manifest.json").read_bytes())
    manifest.update(id=pid, name=args.name, version="0.1.0")
    if typescript:
        sdk = EXAMPLES.parents[1] / "packages/candlescope-plugin-sdk/typescript/series.mts"
        files["candlescope.mts"] = sdk.read_bytes().replace(b"\r\n", b"\n")
        entry = next(e for e in manifest["entries"] if e["kind"] == "sidecar")
        entry.update(runtime="node-module", path="source.mts")
    if args.peer_id:
        if args.template in ("funding-board", "release-desk"):
            manifest["contributions"][0]["configuration"]["provider"] = args.peer_id
        elif args.template in ("funding-rates", "shared-releases", "shared-releases-ts"):
            next(c for c in manifest["contributions"] if c["kind"] == "series-export/1")["configuration"]["consumers"] = [args.peer_id]
        elif args.template in ("metrics-service", "metrics-desk", "research-source", "research-board"):
            for item in manifest["contributions"]:
                if item["kind"] == "service-method/1":
                    item["configuration"]["consumers"] = [args.peer_id]
                elif item["kind"] == "service-use/1":
                    item["configuration"]["provider"] = args.peer_id
        else:
            raise ValueError("--peer-id requires a paired service example")
    Manifest.from_wire(manifest)
    args.destination.mkdir(parents=True, exist_ok=False)
    with (args.destination / "manifest.json").open("x", encoding="utf8", newline="\n") as output:
        output.write(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    for entry, contents in files.items():
        if entry == "sbom/cyclonedx.json":
            sbom = json.loads(contents)
            sbom["metadata"]["component"].update(name=pid, version=manifest["version"])
            contents = (json.dumps(sbom, ensure_ascii=False, indent=2) + "\n").encode()
            (args.destination / "sbom").mkdir()
        with (args.destination / entry).open("xb") as output:
            output.write(contents)
    result = {"id": pid, "template": args.template, "executorsAttached": False}
    if args.command == "create":
        result.update(requires=manifest.get("requires", {}), hasInventory="sbom/cyclonedx.json" in files,
                      paired=any(c["kind"] in {"service-use/1", "service-method/1", "series-import/1", "series-export/1"}
                                 for c in manifest.get("contributions", [])))
    for archive in ("releases.json", "events.json"):
        if archive in files:
            result["archiveSha256"] = hashlib.sha256(files[archive]).hexdigest()
    return result


def doctor(projects):
    from types import SimpleNamespace

    from app.plugins.lifecycle import PackageStore
    from app.plugins.lifecycle.runtime import UnifiedRuntime
    from app.plugins.lifecycle.support import support
    from candlescope_plugin_sdk.unified.diagnostics import diagnose

    if len(projects) > 256:
        raise ValueError("Too many projects")
    candidates = [_candidate(project) for project in projects]
    result = support()
    graph = diagnose([c.manifest for c in candidates])
    checks = []
    # Same static preflight used in the installer, without acquiring its
    # runtime lock or reading a user's registry.
    with tempfile.TemporaryDirectory(prefix="cs-check-") as scratch:
        runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), PackageStore(Path(scratch) / "store"))
        for candidate in candidates:
            m = candidate.manifest
            try:
                runtime.validate_activation(m)
                reason = None
            except ValueError as exc:
                reason = str(exc)
            try:
                runtime.validate_marketplace_scope(m)
                market = True
            except ValueError:
                market = False
            checks.append({
                "pluginId": m.id, "version": m.version, "input": candidate.kind,
                "scope": sorted(m.permissions), "runtimes": sorted({e.runtime or e.kind for e in m.entries}),
                "blocked": reason, "marketplaceScope": market, "compatibility": m.compatibility(),
                "contributions": sorted({item.kind for item in m.contributions}),
            })
    return {**result, "projects": checks, "links": graph["links"], "activationOrder": graph["activationOrder"],
            "trustGranted": False, "compatible": graph["compatible"] and not any(c["blocked"] for c in checks)}


def scan_support():
    """Read-only preflight. Only activation exercises the sandbox and the entry."""
    import platform
    import sys

    from app.plugins.lifecycle import LifecycleError, restricted_node
    from app.plugins.security.sandbox import restricted_runtime_profile

    node = restricted_runtime_profile("node-module")
    reason = None
    try:
        restricted_node.verify_executable()
    except LifecycleError as error:
        reason = str(error)
    return {
        "platform": sys.platform, "architecture": platform.machine(),
        "contract": "scanner/1", "protocol": "candlescope.unified-entry/1",
        "python-module": {"sandboxSupported": restricted_runtime_profile("python-module").supported()},
        "node-module": {
            "sandboxSupported": node.supported(), "version": restricted_node.NODE_VERSION,
            "expectedSha256": restricted_node.NODE_SHA256, "binaryVerified": reason is None,
            "reason": reason, "permissions": [], "sourceVariable": restricted_node.NODE_ENV,
        },
    }
