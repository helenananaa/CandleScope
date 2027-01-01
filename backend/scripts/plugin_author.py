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
    "public-releases": ("source.py", "releases.json"),
    "economic-calendar": ("events.json",),
    "market-heatmap": ("source.py",),
}
COMMANDS = {"scaffold", "preview-init", "verify-local"}


def register_commands(commands):
    scaffold = commands.add_parser("scaffold", help="create a new source tree from a public SDK example")
    scaffold.add_argument("destination", type=Path)
    scaffold.add_argument("--plugin-id", required=True)
    scaffold.add_argument("--name", required=True)
    scaffold.add_argument("--template", choices=sorted(TEMPLATES), default="close-average")
    preview = commands.add_parser("preview-init", help="create a clean desktop publisher preview profile")
    preview.add_argument("destination", type=Path)
    check = commands.add_parser("verify-local", help="check an independent identity without trusting or running it")
    check.add_argument("package", type=Path)
    check.add_argument("--publisher", required=True)
    check.add_argument("--plugin-id", required=True)
    check.add_argument("--fingerprint", required=True)


def run_command(args):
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
    source = EXAMPLES / args.template
    files = {entry: (source / entry).read_bytes() for entry in TEMPLATES[args.template]}
    manifest = json.loads((source / "manifest.json").read_bytes())
    manifest.update(id=pid, name=args.name, version="0.1.0")
    Manifest.from_wire(manifest)
    args.destination.mkdir(parents=True, exist_ok=False)
    with (args.destination / "manifest.json").open("x", encoding="utf8") as output:
        output.write(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    for entry, contents in files.items():
        with (args.destination / entry).open("xb") as output:
            output.write(contents)
    result = {"id": pid, "template": args.template, "executorsAttached": False}
    for archive in ("releases.json", "events.json"):
        if archive in files:
            result["archiveSha256"] = hashlib.sha256(files[archive]).hexdigest()
    return result
