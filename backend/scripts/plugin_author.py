"""Independent author commands. Never write a grant or start a plugin."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.manifest import identifier

from app.plugins.lifecycle import verify_package
from app.plugins.lifecycle.publisher_preview import create_preview
from app.plugins.trust import PluginTrust

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "unified-plugins"
TEMPLATES = {
    "close-average": ("average.py",),
    "social-data": ("source.py",),
    "live-feed": ("provider.py",),
    "paged-activity": ("source.py",),
    "range-channel": ("channel.py",),
    "metrics-service": ("engine.py",),
    "metrics-desk": ("desk.json",),
    "public-releases": ("source.py", "releases.json"),
    "economic-calendar": ("events.json",),
    "market-heatmap": ("source.py",),
    "funding-rates": ("source.py", "sbom/cyclonedx.json"),
    "funding-board": ("data.json", "sbom/cyclonedx.json"),
    "activity-scan": ("source.py", "activity.json", "releases.json"),
    "activity-scan-ts": ("source.mts", "activity.json", "releases.json"),
    "practice-balance": ("view.json",),
    "practice-ticket": ("view.json",),
}
COMMANDS = {"scaffold", "preview-init", "verify-local", "scan-support"}


def register_commands(commands):
    commands.add_parser("scan-support", help="inspect local scanner runtime prerequisites without executing a plugin")
    scaffold = commands.add_parser("scaffold", help="create a new source tree from a public SDK example")
    scaffold.add_argument("destination", type=Path)
    scaffold.add_argument("--plugin-id", required=True)
    scaffold.add_argument("--name", required=True)
    scaffold.add_argument("--template", choices=sorted(TEMPLATES), default="close-average")
    scaffold.add_argument("--peer-id", help="other plugin ID for a paired service example")
    preview = commands.add_parser("preview-init", help="create a clean desktop publisher preview profile")
    preview.add_argument("destination", type=Path)
    check = commands.add_parser("verify-local", help="check an independent identity without trusting or running it")
    check.add_argument("package", type=Path)
    check.add_argument("--publisher", required=True)
    check.add_argument("--plugin-id", required=True)
    check.add_argument("--fingerprint", required=True)


def run_command(args):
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

    pid = identifier(args.plugin_id, "plugin id")
    if pid == "candlescope" or pid.startswith("candlescope."):
        raise ValueError("Choose an independent plugin ID")
    typescript = args.template == "activity-scan-ts"
    source = EXAMPLES / ("activity-scan" if typescript else args.template)
    files = {entry: (source / entry).read_bytes() for entry in TEMPLATES[args.template]}
    manifest = json.loads((source / "manifest.json").read_bytes())
    manifest.update(id=pid, name=args.name, version="0.1.0")
    if typescript:
        sdk = EXAMPLES.parents[1] / "packages/candlescope-plugin-sdk/typescript/series.mts"
        files["candlescope.mts"] = sdk.read_bytes()
        entry = next(e for e in manifest["entries"] if e["kind"] == "sidecar")
        entry.update(runtime="node-module", path="source.mts")
    if args.peer_id:
        if args.template == "funding-board":
            manifest["contributions"][0]["configuration"]["provider"] = args.peer_id
        elif args.template == "funding-rates":
            manifest["contributions"][1]["configuration"]["consumers"] = [args.peer_id]
        elif args.template in ("metrics-service", "metrics-desk"):
            for item in manifest["contributions"]:
                if item["kind"] == "service-method/1":
                    item["configuration"]["consumers"] = [args.peer_id]
                elif item["kind"] == "service-use/1":
                    item["configuration"]["provider"] = args.peer_id
        else:
            raise ValueError("--peer-id requires a paired service example")
    Manifest.from_wire(manifest)
    args.destination.mkdir(parents=True, exist_ok=False)
    with (args.destination / "manifest.json").open("x", encoding="utf8") as output:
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
    for archive in ("releases.json", "events.json"):
        if archive in files:
            result["archiveSha256"] = hashlib.sha256(files[archive]).hexdigest()
    return result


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
