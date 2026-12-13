#!/usr/bin/env python3
"""Phase 9 GitHub assessment/scaffold and real second-Adapter release gate."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import uuid
from pathlib import Path
from typing import Any


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
CONTRACT_PATH = (
    BACKEND_ROOT
    / "tests"
    / "fixtures"
    / "plugin_platform_multi_runtime"
    / "phase9_contract_v2.json"
)
ASSESSMENT_PATH = (
    REPOSITORY_ROOT / "docs" / "plugin-adapters" / "aho-corasick-assessment.json"
)
ADAPTER_ROOT = REPOSITORY_ROOT / "examples" / "plugins" / "aho-corasick-adapter"
MANIFEST_PATH = ADAPTER_ROOT / "manifest.json"
SOURCE_LOCK_PATH = ADAPTER_ROOT / "source-lock.json"
SUPPLY_LOCK_PATH = ADAPTER_ROOT / "supply-chain.lock.json"
TRANSCRIPT_PATH = ADAPTER_ROOT / "conformance" / "control-transcript.json"
CONTRACT_SCHEMA_VERSION = "candlescope.plugin-platform.multi-runtime.phase9-contract/2"
EXPECTED_BUNDLE_SHA256 = (
    "sha256:7c507284903053e9c45e4acb3766e34c101e70d247c62760c071a98ea7b9a67d"
)
TEMPLATE_KINDS = [
    "java-library",
    "native-cli",
    "node-library",
    "python-package",
    "sandbox-view",
    "service",
    "wasm-computation",
]


class Phase9GateError(RuntimeError):
    pass


def _json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise Phase9GateError(f"JSON root is not an object: {path}")
    return value


def _sha256_path(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return "sha256:" + value.hexdigest()


def capture_contract() -> dict[str, Any]:
    assessment = _json(ASSESSMENT_PATH)
    manifest = _json(MANIFEST_PATH)
    supply = _json(SUPPLY_LOCK_PATH)
    transcript = _json(TRANSCRIPT_PATH)
    receipt = _json(ADAPTER_ROOT / "build-receipt.json")
    return {
        "schemaVersion": CONTRACT_SCHEMA_VERSION,
        "implementedOn": "2026-08-03",
        "lockMigratedOn": "2026-08-16",
        "previousContractSha256": (
            "sha256:e129fc40ee6d4a8eabfb6bb969d6aba226a50bbd10281eefb72c244f2a691df"
        ),
        "assessment": {
            "schemaVersion": assessment["schemaVersion"],
            "repository": assessment["repository"]["url"],
            "tag": assessment["resolvedPin"]["requested"],
            "tagObject": assessment["resolvedPin"]["annotatedTags"][0]["sha"],
            "commit": assessment["resolvedPin"]["commitSha"],
            "commitVerified": assessment["resolvedPin"]["commitVerification"][
                "verified"
            ],
            "assessmentIdentity": assessment["assessmentSha256"],
            "assessmentFileSha256": _sha256_path(ASSESSMENT_PATH),
            "releaseStatus": assessment["release"]["status"],
            "executedRepositoryCode": assessment["behavior"][
                "executedRepositoryCode"
            ],
            "mayExecute": assessment["decision"]["mayExecute"],
        },
        "helper": {
            "flag": "CANDLESCOPE_PLUGIN_GITHUB_IMPORT_ENABLED",
            "defaultEnabled": False,
            "networkConfirmationRequired": True,
            "fixedApiOrigin": "https://api.github.com",
            "optionalTokenEnvironments": ["GITHUB_TOKEN", "GH_TOKEN"],
            "clone": False,
            "releaseAssetDownload": False,
            "repositoryWorkflowExecution": False,
            "installScriptExecution": False,
            "binaryExecution": False,
            "pendingSourceLockExecutable": False,
        },
        "scaffold": {
            "schemaVersion": "candlescope.adapter-scaffold/1",
            "templates": TEMPLATE_KINDS,
            "activeWorkflowGenerated": False,
            "hostInternalImportsAllowed": False,
            "atomicNewDirectoryOnly": True,
            "bundleDevelopmentTreeSeparated": True,
            "receiptBindsEveryPackageInput": True,
        },
        "referenceAdapter": {
            "pluginId": manifest["plugin"]["id"],
            "version": manifest["plugin"]["version"],
            "publisher": manifest["plugin"]["publisher"],
            "runtimeKind": manifest["backend"]["entrypoints"][0]["runtime"]["kind"],
            "runtimeArtifact": manifest["backend"]["entrypoints"][0]["runtime"][
                "artifact"
            ],
            "runtimeSha256": supply["releaseArtifact"]["sha256"],
            "runtimeSize": supply["releaseArtifact"]["size"],
            "target": supply["target"],
            "buildPath": supply["buildPath"],
            "rustc": supply["toolchain"]["rustc"],
            "cargo": supply["toolchain"]["cargo"],
            "upstreamCrates": [
                {
                    key: item[key]
                    for key in ("name", "version", "sha256", "size", "licenseSpdx")
                }
                for item in supply["dependencies"]
            ],
            "sourceCompilation": receipt["sourceCompilation"],
            "networkAccessDuringBuild": receipt["networkAccessDuringBuild"],
            "reproducibleBuilds": receipt["reproducibleBuilds"],
            "sourceLockSha256": _sha256_path(SOURCE_LOCK_PATH),
            "buildReceiptSha256": _sha256_path(ADAPTER_ROOT / "build-receipt.json"),
            "transcriptResponses": len(transcript["expected"]["responseSha256"]),
            "transcriptSha256": transcript["expected"]["transcriptSha256"],
            "bundleSha256": EXPECTED_BUNDLE_SHA256,
            "permissions": manifest["permissions"],
            "hostInternalImports": False,
            "upstreamAlgorithmCopied": False,
        },
        "exitGate": {
            "secondProject": "BurntSushi/aho-corasick",
            "assessmentToLocalInstall": True,
            "freshInstall": True,
            "quickRepeat": True,
            "freshProcessCheck": True,
            "disableEnable": True,
            "helperRollbackPreservesBundle": True,
            "nativeFlagOffFailsClosed": True,
        },
    }


def run_gate() -> dict[str, Any]:
    # ADR-PLUGIN-001 Q5: `v3 build` produces unified packages and refuses this
    # Platform v2 Adapter source. The recorded gate evidence stays as written.
    raise Phase9GateError(
        "the Phase 9 gate built a Platform v2 bundle, which ADR-PLUGIN-001 Q5 retired; "
        "its recorded evidence stays in docs/PLUGIN_PLATFORM_MULTI_RUNTIME_PHASE9_zh.md. "
        "Unified Adapter builds are covered by tests/test_plugin_github_import_v3.py"
    )


def _atomic_write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--print-contract", action="store_true")
    parser.add_argument("--write-contract", action="store_true")
    parser.add_argument("--run-gate", action="store_true")
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args(argv)
    if arguments.run_gate:
        value = run_gate()
    else:
        value = capture_contract()
    if arguments.write_contract:
        _atomic_write(CONTRACT_PATH, value)
    if arguments.output is not None:
        _atomic_write(arguments.output, value)
    if arguments.print_contract or arguments.run_gate or arguments.output is None:
        print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
