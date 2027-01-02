"""Offline, portable public plugin contract checks. Never import an author entry."""
from __future__ import annotations

import hashlib
import json
import platform
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

if __package__:
    from .plugin_sdk_isolation import SDK_SOURCE, REPOSITORY_ROOT, pin_in_repo_plugin_sdk
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from plugin_sdk_isolation import SDK_SOURCE, REPOSITORY_ROOT, pin_in_repo_plugin_sdk

pin_in_repo_plugin_sdk()
from candlescope_plugin_sdk.unified import (
    Manifest, ManifestError, PlanError, activation_order,
)

EXAMPLES = REPOSITORY_ROOT / "examples" / "unified-plugins"
CONTRACT = "candlescope.public-plugins.portable/1"
REQUIRED = {
    "activity-scan", "close-average", "economic-calendar", "funding-rates", "funding-board",
    "research-board", "research-source",
    "live-feed", "market-heatmap", "metrics-desk", "metrics-service", "paged-activity",
    "rolling-channel", "adaptive-study", "release-desk", "shared-releases",
    "practice-balance", "practice-ticket", "public-releases", "layered-releases", "range-channel", "social-data",
}


def source_digest(root, files):
    """Hash names and file contents independent of checkout line endings."""
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
        if not path.is_file() or path.is_symlink() or root.resolve() not in path.resolve().parents:
            raise ValueError("Source must be a regular checkout file")
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
    return digest.hexdigest()


def negative_cases(manifests):
    changes = (
        ("wss-wildcard", "live-feed", ("permissions", 0, "scope", "domains"), ["*.example.com"]),
        ("page-budget", "paged-activity", ("contributions", 0, "configuration", "paging", "maxPages"), 17),
        ("chart-budget", "range-channel", ("permissions", 0, "scope", "maxBars"), 513),
        ("reversed-protocol", "metrics-desk", ("contributions", 0, "configuration", "protocol", "min"), 3),
        ("empty-output-map", "layered-releases", ("contributions", 1, "configuration", "numericOutputs"), {}),
        ("empty-service-range", "funding-board", ("contributions", 0, "configuration", "beforeVersion"), "0.1.0"),
        ("future-host", "close-average", ("hostApiVersion",), 9999),
        ("missing-owner", "metrics-service", ("contributions", 0, "entryId"), "absent"),
        ("invalid-runtime", "live-feed", ("entries", 0, "runtime"), "unmanaged"),
    )
    for label, example, address, invalid in changes:
        raw = deepcopy(manifests[example].to_wire())
        target = raw
        for step in address[:-1]:
            target = target[step]
        target[address[-1]] = invalid
        try:
            Manifest.from_wire(raw)
        except ManifestError:
            yield label
        else:
            raise ValueError("Unexpectedly accepted " + label)

    service, desk = manifests["metrics-service"], manifests["metrics-desk"]
    wrong = replace(service, version="90.0.0")
    # Optional workspaces can still open in degraded mode. Hard dependency
    # pins on a separate package must stop the plan before any entry runs.
    activation_order([desk])
    activation_order([wrong, desk])
    pinned = replace(manifests["paper"], dependencies=((service.id, service.version),))
    activation_order([pinned, service])
    for label, entries in (
        ("mismatched-dependency", [wrong, pinned]),
        ("missing-dependency", [pinned]),
        ("ambiguous-identity", [service, service]),
    ):
        try:
            activation_order(entries)
        except PlanError:
            yield label
        else:
            raise ValueError("Unexpectedly planned " + label)


def qualify(examples=EXAMPLES):
    paths = sorted(examples.glob("*/manifest.json"))
    manifests = {}
    for path in paths:
        manifest = Manifest.from_json(path.read_bytes())
        if manifest != Manifest.from_wire(manifest.to_wire()):
            raise ValueError("Round trip changed " + manifest.id)
        manifests[path.parent.name] = manifest
    if not (REQUIRED | {"paper"}).issubset(manifests):
        raise ValueError("Missing required examples")
    ordered = [m.id for m in activation_order(manifests.values())]
    if ordered != [m.id for m in activation_order(reversed(list(manifests.values())))]:
        raise ValueError("Activation order depends on traversal order")
    for user, owner in (("research-board", "research-source"), ("metrics-desk", "metrics-service"), ("funding-board", "funding-rates")):
        if ordered.index(manifests[owner].id) >= ordered.index(manifests[user].id):
            raise ValueError("Service was scheduled after its consumer")
    rejected = list(negative_cases(manifests))
    return {
        "schema": CONTRACT, "system": platform.system(), "arch": platform.machine(),
        "python": platform.python_version(), "implementation": platform.python_implementation(),
        "sdkSha256": source_digest(SDK_SOURCE, (SDK_SOURCE / "candlescope_plugin_sdk").rglob("*.py")),
        "manifestsSha256": source_digest(examples, paths),
        "activationOrder": ordered, "rejected": rejected, "result": "passed",
        "executedPlugins": False, "desktopQualified": False,
    }


if __name__ == "__main__":
    print(json.dumps(qualify(), sort_keys=True))
