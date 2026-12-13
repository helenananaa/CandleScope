"""Atomic, non-executable Adapter scaffolds for reviewed GitHub projects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from candlescope_plugin_sdk.platform_v2 import (
    JsonLimits,
    PlatformContractError,
    loads_strict,
)
from candlescope_plugin_sdk.unified import Manifest, ManifestError

from .errors import GitHubImportError, github_import_error
from .models import (
    ADAPTER_TEMPLATE_KINDS,
    ASSESSMENT_SCHEMA,
    BUILD_RECEIPT_SCHEMA,
    CONFORMANCE_PLAN_SCHEMA,
    MAX_ASSESSMENT_BYTES,
    SOURCE_LOCK_SCHEMA,
    UNIFIED_ENTRY_PROTOCOL,
    canonical_sha256,
)


SCAFFOLD_SCHEMA = "candlescope.adapter-scaffold/1"
_PLUGIN_ID = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?$")
_LOCAL_ID = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_ASSESSMENT_LIMITS = JsonLimits(
    max_message_bytes=MAX_ASSESSMENT_BYTES,
    max_depth=32,
    max_container_items=200_000,
    max_string_bytes=2 * 1024 * 1024,
)


@dataclass(frozen=True, slots=True)
class ScaffoldResult:
    root: Path
    template_kind: str
    plugin_id: str
    manifest_sha256: str
    source_lock_sha256: str
    files: tuple[dict[str, Any], ...]

    def to_wire(self) -> dict[str, Any]:
        return {
            "schemaVersion": SCAFFOLD_SCHEMA,
            "root": str(self.root),
            "templateKind": self.template_kind,
            "pluginId": self.plugin_id,
            "manifestSha256": self.manifest_sha256,
            "sourceLockSha256": self.source_lock_sha256,
            "status": "pending-human-review",
            "executable": False,
            "files": list(self.files),
        }


def _json_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")


def _sha256(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _safe_relative(path: str) -> str:
    candidate = PurePosixPath(path)
    if (
        not path
        or path.startswith(("/", "\\"))
        or "\\" in path
        or candidate.is_absolute()
        or any(part in {"", ".", ".."} for part in candidate.parts)
        or ":" in path
    ):
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_INTERNAL_PATH_INVALID",
            "scaffold template contains an unsafe path",
            details={"path": path},
        )
    return candidate.as_posix()


def _plugin_name(value: str | None, plugin_id: str) -> str:
    if value is None:
        value = plugin_id.replace(".", " ").replace("-", " ").title()
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 128:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID",
            "plugin name must contain 1 to 128 characters",
        )
    return value.strip()


def _local_id(plugin_id: str) -> str:
    candidate = re.sub(r"[^a-z0-9]+", "-", plugin_id.casefold()).strip("-")
    candidate = candidate[-64:].lstrip("0123456789-") or "adapter-command"
    if _LOCAL_ID.fullmatch(candidate) is None:
        return "adapter-command"
    return candidate


def _load_assessment(path: Path | None) -> tuple[dict[str, Any] | None, bytes | None]:
    if path is None:
        return None, None
    source = path.expanduser().resolve(strict=False)
    try:
        if source.is_symlink() or not source.is_file() or source.stat().st_size > MAX_ASSESSMENT_BYTES:
            raise github_import_error(
                "PLUGIN_ADAPTER_SCAFFOLD_ASSESSMENT_INVALID",
                "assessment must be a regular JSON file no larger than 8 MiB",
            )
        raw = source.read_bytes()
    except GitHubImportError:
        raise
    except OSError as exc:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ASSESSMENT_INVALID",
            "assessment could not be read",
            details={"errorType": type(exc).__name__},
        ) from exc
    try:
        value = loads_strict(raw, limits=_ASSESSMENT_LIMITS)
    except PlatformContractError as exc:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ASSESSMENT_INVALID",
            "assessment is not strict bounded JSON",
            details={"contractCode": exc.code},
        ) from exc
    if not isinstance(value, dict) or value.get("schemaVersion") != ASSESSMENT_SCHEMA:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ASSESSMENT_INVALID",
            "assessment schema is unsupported",
        )
    identity = value.get("assessmentSha256")
    unsigned = dict(value)
    unsigned.pop("assessmentSha256", None)
    if identity != canonical_sha256(unsigned):
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ASSESSMENT_INVALID",
            "assessment identity does not match its canonical content",
        )
    decision = value.get("decision")
    behavior = value.get("behavior")
    if (
        not isinstance(decision, dict)
        or decision.get("status") != "assessment-only"
        or decision.get("mayExecute") is not False
        or not isinstance(behavior, dict)
        or behavior.get("executedRepositoryCode") is not False
    ):
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ASSESSMENT_INVALID",
            "assessment does not preserve the non-execution boundary",
        )
    return dict(value), raw


def _runtime(template_kind: str) -> tuple[str, str]:
    """Return the unified sidecar runtime and its entry path in the package."""

    if template_kind == "java-library":
        return "java-jar", "runtime/adapter.jar"
    if template_kind == "native-cli":
        return "native-executable", "runtime/adapter"
    if template_kind == "service":
        return "python-module", "adapter/service.py"
    if template_kind in {"python-package", "sandbox-view"}:
        return "python-module", "adapter/main.py"
    if template_kind == "node-library":
        return "node-module", "runtime/main.mjs"
    if template_kind == "wasm-computation":
        return "wasm-component", "runtime/main.wasm"
    raise github_import_error(
        "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID",
        "unknown Adapter template kind",
        details={"templateKind": template_kind},
    )


def _conformance(plugin_id: str, command_id: str) -> dict[str, Any]:
    return {
        "schemaVersion": CONFORMANCE_PLAN_SCHEMA,
        "status": "pending-human-review",
        "protocol": UNIFIED_ENTRY_PROTOCOL,
        "transport": "jsonl/1",
        "pluginId": plugin_id,
        "commandId": command_id,
        "requiredCases": [
            "activate",
            "activateWrongIdentity",
            "invoke",
            "invokeInvalidInput",
            "cancel",
            "staleGeneration",
            "unknownMethod",
            "invalidUtf8",
            "duplicateJsonKey",
            "oversizedMessage",
            "endOfInput",
        ],
        "expectedTranscriptSha256": None,
    }


def _manifest(
    *,
    template_kind: str,
    plugin_id: str,
    plugin_name: str,
) -> tuple[dict[str, Any], str]:
    runtime, entry_path = _runtime(template_kind)
    entries: list[dict[str, Any]] = [
        {"id": "main", "kind": "sidecar", "runtime": runtime, "path": entry_path}
    ]
    if template_kind == "sandbox-view":
        entries.append({"id": "main-view", "kind": "sandbox-view", "path": "web/index.html"})
    # Third-party code starts restricted: it runs only where the host has an
    # isolated runtime for it. A reviewer may choose full trust deliberately,
    # and installing the package then asks the user to approve exactly that.
    manifest: dict[str, Any] = {
        "schema": "candlescope.unified-plugin/1",
        "id": plugin_id,
        "name": plugin_name,
        "version": "0.1.0",
        "hostApiVersion": 1,
        "trust": "restricted",
        "permissions": [],
        "entries": entries,
        "commands": [
            {
                "id": _local_id(plugin_id),
                "entryId": "main",
                "title": f"Run {plugin_name}",
            }
        ],
    }
    try:
        Manifest.from_wire(manifest)
    except ManifestError as exc:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_INTERNAL_MANIFEST_INVALID",
            "generated manifest failed the unified plugin contract",
            details={"reason": str(exc)},
        ) from exc
    return manifest, entry_path


# Standard library only, modelled on examples/unified-plugins/hello-command.
_PYTHON_SIDECAR = r'''"""Generated Adapter skeleton; review the upstream API before completing the source lock.

The host starts this file as a sidecar and speaks __PROTOCOL__ as JSON lines
on stdin/stdout. Only the package root is importable, so ship dependencies as
reviewed wheels; the build unpacks them into the package.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PROTOCOL = "__PROTOCOL__"
ENTRY_ID = "main"
MAX_FRAME_BYTES = 1024 * 1024
MAX_GENERATION = 2**53 - 1
MANIFEST = json.loads((Path(__file__).resolve().parents[1] / "manifest.json").read_bytes())
IDENTITY_FIELDS = {"pluginId", "version", "packageSha256", "generation", "entryId", "instanceId"}


def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def activation(params: object, generation: int) -> dict[str, object]:
    if not isinstance(params, dict) or params.get("protocol") != PROTOCOL:
        raise ValueError("invalid unified activation protocol")
    identity = params.get("identity")
    if not isinstance(identity, dict) or set(identity) != IDENTITY_FIELDS:
        raise ValueError("invalid unified activation identity")
    digest, instance = identity["packageSha256"], identity["instanceId"]
    if (
        identity["pluginId"] != MANIFEST["id"]
        or identity["version"] != MANIFEST["version"]
        or type(identity["generation"]) is not int
        or identity["generation"] != generation
        or identity["entryId"] != ENTRY_ID
        or not isinstance(digest, str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
        or not isinstance(instance, str)
        or not re.fullmatch(r"[a-f0-9]{32}", instance)
    ):
        raise ValueError("invalid unified activation identity")
    # The host sends commands only after this exact acknowledgement.
    return {"protocol": PROTOCOL, "identity": identity}


def handle(payload: dict[str, object]) -> dict[str, object]:
    # TODO: validate input, call only the reviewed public upstream API, and return canonical data.
    return {"status": "adapter-not-implemented"}


def invoke(params: object) -> dict[str, object]:
    if not isinstance(params, dict) or set(params) != {"input"} or not isinstance(params["input"], dict):
        raise ValueError("command input must be an object")
    return handle(params["input"])


def serve() -> int:
    current = None
    while line := sys.stdin.buffer.readline(MAX_FRAME_BYTES + 2):
        if not line.endswith(b"\n") or len(line.rstrip(b"\r\n")) > MAX_FRAME_BYTES:
            return 2
        try:
            request = json.loads(line, object_pairs_hook=unique_keys)
        except (UnicodeError, ValueError):
            return 2
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return 2
        method = request.get("method")
        if method == "cancel" and "id" not in request:
            continue
        generation = request.get("generation")
        if "id" not in request or type(generation) is not int or not 1 <= generation <= MAX_GENERATION:
            return 2
        response = {"jsonrpc": "2.0", "id": request["id"], "generation": generation}
        try:
            if method == "activate" and current is None:
                response["result"] = activation(request.get("params"), generation)
                current = generation
            elif method == "invoke" and generation == current:
                response["result"] = invoke(request.get("params"))
            else:
                raise ValueError("unsupported method or inactive generation")
        except ValueError as error:
            response["error"] = {
                "code": -32602,
                "message": str(error),
                "data": {"code": "INVALID_CONTRACT"},
            }
        sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
'''


def _python_source() -> str:
    return _PYTHON_SIDECAR.replace("__PROTOCOL__", UNIFIED_ENTRY_PROTOCOL)


def _source_files(template_kind: str) -> dict[str, bytes]:
    if template_kind == "java-library":
        return {
            "src/main/java/io/candlescope/adapter/Main.java": b'''package io.candlescope.adapter;

// Generated skeleton. Add only the reviewed upstream library. No CandleScope Java SDK speaks the
// unified entry protocol (ADR-PLUGIN-002), so this entry implements it directly.
// TODO: speak candlescope.unified-entry/1 over JSONL: echo the exact activation identity, then
// validate input, honour cancellation, and return canonical output. The host runs `java -jar`,
// so set Main-Class in the jar manifest.
public final class Main {
    private Main() {}

    public static void main(String[] args) {
        throw new IllegalStateException("complete source lock and Adapter implementation before build");
    }
}
''',
            "build.gradle.kts": b'''plugins { java }

repositories { /* Add only reviewed, digest-pinned repositories after human approval. */ }
dependencies { /* Add exact upstream artifacts after license review. */ }
''',
        }
    if template_kind == "native-cli":
        return {
            "Cargo.toml": b'''[package]
name = "candlescope-generated-native-adapter"
version = "0.1.0"
edition = "2021"
publish = false

[dependencies]
# Add exact reviewed dependencies, generate Cargo.lock, and record crate checksums in source-lock.json.
''',
            "src/main.rs": b'''fn main() {
    // TODO: speak candlescope.unified-entry/1 over JSONL (echo the exact activation identity)
    // and call only the reviewed upstream API.
    panic!("complete source lock and Adapter implementation before build");
}
''',
        }
    if template_kind == "python-package":
        return {
            "adapter/__init__.py": b"\"\"\"Generated public Adapter package.\"\"\"\n",
            "adapter/main.py": _python_source().encode("utf-8"),
            "pyproject.toml": b'''[build-system]
requires = []
build-backend = ""

[project]
name = "candlescope-generated-adapter"
version = "0.1.0"
dependencies = []
''',
        }
    if template_kind == "node-library":
        return {
            "package.json": _json_bytes(
                {
                    "name": "candlescope-generated-node-adapter",
                    "version": "0.1.0",
                    "private": True,
                    "type": "module",
                    "scripts": {},
                    "dependencies": {},
                    "devDependencies": {},
                }
            ),
            "src/main.ts": b'''// Generated skeleton. Import only the reviewed upstream package. No CandleScope Node SDK speaks the
// unified entry protocol (ADR-PLUGIN-002), so this entry implements it directly.
// TODO: speak candlescope.unified-entry/1 over JSONL (echo the exact activation identity) without
// install scripts, dynamic imports, workers, or child processes.
throw new Error("complete source lock and Adapter implementation before build");
''',
            "tsconfig.json": _json_bytes(
                {
                    "compilerOptions": {
                        "target": "ES2024",
                        "module": "NodeNext",
                        "moduleResolution": "NodeNext",
                        "strict": True,
                        "outDir": "runtime",
                    },
                    "include": ["src/**/*.ts"],
                }
            ),
        }
    if template_kind == "wasm-computation":
        return {
            "Cargo.toml": b'''[package]
name = "candlescope-generated-wasm-adapter"
version = "0.1.0"
edition = "2021"
publish = false

[dependencies]
# Add exact reviewed dependencies. No CandleScope Rust/WASM SDK speaks the unified entry protocol
# (ADR-PLUGIN-002), so this entry implements it directly.
''',
            "src/main.rs": b'''fn main() {
    // TODO: expose wasi:cli/run and speak candlescope.unified-entry/1 over stdin/stdout JSONL only.
    panic!("complete source lock and Adapter implementation before build");
}
''',
        }
    if template_kind == "service":
        return {
            "adapter/__init__.py": b"\"\"\"Generated managed service Adapter package.\"\"\"\n",
            "adapter/service.py": _python_source().encode("utf-8"),
            "SERVICE_BOUNDARY.md": b'''# Managed service boundary

- Keep the lifecycle on the CandleScope unified entry process (candlescope.unified-entry/1).
- Do not spawn a daemon until process count, shutdown, ports, authentication, and cleanup are reviewed.
- Never inherit secrets, network, or filesystem authority from the assessment.
''',
        }
    if template_kind == "sandbox-view":
        return {
            "adapter/__init__.py": b"\"\"\"Generated sandbox-view descriptor package.\"\"\"\n",
            "adapter/main.py": _python_source().encode("utf-8"),
            "web/index.html": b'''<!doctype html>
<html lang="en">
  <head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Adapter view</title></head>
  <body><main id="app">Review UI bridge messages before enabling this view.</main><script src="app.js"></script></body>
</html>
''',
            "web/app.js": b'''"use strict";
// Use only the documented CandleScope UI bridge. Do not fetch remote code or access the parent DOM.
window.addEventListener("message", () => {});
''',
        }
    raise github_import_error(
        "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID",
        "unknown Adapter template kind",
        details={"templateKind": template_kind},
    )


def _readme(template_kind: str, plugin_id: str, artifact: str) -> bytes:
    return f"""# {plugin_id} Adapter scaffold

状态：`PENDING_HUMAN_REVIEW_NOT_EXECUTABLE`

模板：`{template_kind}`；计划入口：`{artifact}`（统一插件包，`candlescope.unified-plugin/1`）。

1. 审核 `assessment/github-assessment.json` 的固定 tag/commit、许可证和包元数据；
2. 独立获取上游 source/package/release artifact，记录 URL、size、SHA-256 和许可证；
3. 只调用稳定公共 API，实现输入验证、canonical output、取消和诊断；入口进程走
   `candlescope.unified-entry/1`：激活时原样回显宿主给的身份，之后才处理命令；
4. 按 `conformance/control-transcript.json` 的用例跑完一致性测试，换成完成的
   `candlescope.unified-entry-transcript/1` 记录；
5. 生成确定性运行产物、SBOM、完整 licenses/notices 和 build receipt；Python 入口和依赖放在
   `wheels/` 里的纯 Python wheel 中，build 会把它们解到包根目录（宿主只让包根目录可导入）；
6. 人工把 `source-lock.json` 改成 `complete`，填写确认者、时间、全部 artifact pin；
7. 显式运行 `candlescope-plugin v3 build <源目录> <输出.cspkg>`；pending lock 会被拒绝；
8. `candlescope-plugin v3 inspect` 核对后，在设置 → 插件里放入这个 `.cspkg`，审核信任级别后启用。

`manifest.json` 默认 `trust: restricted`：只在宿主有隔离运行时的系统上运行（目前是 Windows
AppContainer，Python 和原生可执行文件）。Java、Node 和 WASM 入口还没有隔离运行时，restricted 的这类包
在 build 时会被拒绝。改成 `full-trust` 意味着代码以用户权限运行，安装时会要求用户确认完全信任。

assessment、scaffold 和 CI 模板都不会 clone 或执行第三方代码。`ci/` 下的 workflow 不是活动的
GitHub Actions 文件；审核并固定所有 action commit 后，贡献者才可自行复制到 `.github/workflows/`。
""".encode("utf-8")


def _ci_template() -> bytes:
    return b'''name: CandleScope Adapter review
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      # TODO: pin every action to a reviewed full commit SHA before activating this workflow.
      # TODO: run only repository-owned validation; never execute assessment output.
      - run: echo "pending human review; no third-party build executed"
'''


def _source_lock(
    *,
    template_kind: str,
    plugin_id: str,
    artifact: str,
    publisher: str,
    license_spdx: str,
    assessment: dict[str, Any] | None,
    assessment_bytes: bytes | None,
) -> dict[str, Any]:
    repository = assessment.get("repository", {}) if assessment else {}
    pin = assessment.get("resolvedPin", {}) if assessment else {}
    return {
        "schemaVersion": SOURCE_LOCK_SCHEMA,
        "status": "pending-human-review",
        "templateKind": template_kind,
        "pluginId": plugin_id,
        "assessment": {
            "present": assessment is not None,
            "schemaVersion": assessment.get("schemaVersion") if assessment else None,
            "sha256": _sha256(assessment_bytes) if assessment_bytes is not None else None,
            "assessmentIdentity": assessment.get("assessmentSha256") if assessment else None,
        },
        "upstream": {
            "repository": repository.get("url"),
            "pinKind": pin.get("kind"),
            "requestedPin": pin.get("requested"),
            "commit": pin.get("commitSha"),
        },
        "artifactPins": [],
        "licenses": {
            "reviewed": False,
            "redistributionApproved": False,
            "files": [],
        },
        "adapter": {
            # The unified manifest has no publisher or license fields; the
            # reviewed source lock keeps them with the rest of the provenance.
            "publisher": publisher,
            "license": license_spdx,
            "entryArtifact": artifact,
            "entryArtifactSha256": None,
            "buildReceipt": "build-receipt.json",
            "buildReceiptSha256": None,
            "conformanceTranscriptSha256": None,
        },
        "review": {
            "confirmedBy": None,
            "confirmedAt": None,
            "stablePublicApi": False,
            "capabilities": [],
            "generatedSourceContainsHostInternalImports": False,
            "thirdPartyCodeExecutionApproved": False,
            "marketplaceApproved": False,
        },
    }


def scaffold_adapter(
    template_kind: str,
    plugin_id: str,
    output: Path,
    *,
    name: str | None = None,
    publisher: str = "local-developer",
    license_spdx: str = "GPL-3.0-only",
    assessment_path: Path | None = None,
) -> ScaffoldResult:
    if template_kind not in ADAPTER_TEMPLATE_KINDS:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID",
            "template kind is unsupported",
            details={"supported": list(ADAPTER_TEMPLATE_KINDS)},
        )
    if not isinstance(plugin_id, str) or _PLUGIN_ID.fullmatch(plugin_id) is None:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID",
            "plugin id is invalid",
        )
    plugin_name = _plugin_name(name, plugin_id)
    for field, value, maximum in (
        ("publisher", publisher, 64),
        ("license", license_spdx, 64),
    ):
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
            raise github_import_error(
                "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID",
                f"{field} is invalid",
            )
    if _LOCAL_ID.fullmatch(publisher.strip()) is None:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID",
            "publisher must be a lowercase local identifier",
        )
    assessment, assessment_bytes = _load_assessment(assessment_path)
    conformance_bytes = _json_bytes(_conformance(plugin_id, _local_id(plugin_id)))
    manifest, artifact = _manifest(
        template_kind=template_kind,
        plugin_id=plugin_id,
        plugin_name=plugin_name,
    )
    manifest_bytes = _json_bytes(manifest)
    source_lock = _source_lock(
        template_kind=template_kind,
        plugin_id=plugin_id,
        artifact=artifact,
        publisher=publisher.strip(),
        license_spdx=license_spdx.strip(),
        assessment=assessment,
        assessment_bytes=assessment_bytes,
    )
    source_lock_bytes = _json_bytes(source_lock)
    build_receipt_bytes = _json_bytes(
        {
            "schemaVersion": BUILD_RECEIPT_SCHEMA,
            "status": "pending-human-review",
            "pluginId": plugin_id,
            "templateKind": template_kind,
            "reviewedCommit": None,
            "networkAccessDuringBuild": None,
            "sourceCompilation": None,
            "reproducibleBuilds": 0,
            "outputs": [],
        }
    )
    files: dict[str, bytes] = {
        "manifest.json": manifest_bytes,
        "source-lock.json": source_lock_bytes,
        "build-receipt.json": build_receipt_bytes,
        "conformance/control-transcript.json": conformance_bytes,
        "sbom/cyclonedx.json": _json_bytes(
            {
                "bomFormat": "CycloneDX",
                "specVersion": "1.5",
                "serialNumber": "urn:uuid:00000000-0000-0000-0000-000000000000",
                "version": 1,
                "metadata": {"properties": [{"name": "status", "value": "pending-human-review"}]},
                "components": [],
                "dependencies": [],
            }
        ),
        "licenses/THIRD_PARTY_NOTICES.txt": (
            "PENDING HUMAN REVIEW\n\nList every upstream and transitive dependency, version, "
            "copyright, SPDX expression, source URL, digest, and required notice before build.\n"
        ).encode("utf-8"),
        "licenses/UPSTREAM_LICENSE.pending": b"Replace with verified upstream license bytes.\n",
        "ci/candlescope-adapter-ci.yml": _ci_template(),
        "README_zh.md": _readme(template_kind, plugin_id, artifact),
        **_source_files(template_kind),
    }
    if assessment_bytes is not None:
        files["assessment/github-assessment.json"] = assessment_bytes
    for path in tuple(files):
        _safe_relative(path)
    source_text = "\n".join(
        content.decode("utf-8", errors="ignore")
        for path, content in files.items()
        if path.startswith(("src/", "adapter/"))
    ).casefold()
    forbidden = ("from app.", "import app.", "backend/app/", "backend\\app\\")
    if any(value in source_text for value in forbidden):
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_INTERNAL_IMPORT_FORBIDDEN",
            "generated source imports CandleScope Host internals",
        )

    root = output.expanduser().resolve(strict=False)
    if root.exists():
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_OUTPUT_EXISTS",
            "scaffold output already exists; choose an empty new directory",
            details={"path": str(root)},
        )
    root.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix=f".{root.name}.scaffold-", dir=str(root.parent))
    ).resolve(strict=True)
    if temporary.parent != root.parent:
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_OUTPUT_INVALID",
            "scaffold staging directory escaped the output parent",
        )
    try:
        for relative, content in sorted(files.items()):
            target = temporary / Path(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        os.replace(temporary, root)
    except OSError as exc:
        if temporary.exists() and temporary.parent == root.parent:
            shutil.rmtree(temporary)
        raise github_import_error(
            "PLUGIN_ADAPTER_SCAFFOLD_WRITE_FAILED",
            "scaffold could not be written atomically",
            details={"errorType": type(exc).__name__},
        ) from exc
    inventory = tuple(
        {
            "path": path,
            "size": len(content),
            "sha256": _sha256(content),
        }
        for path, content in sorted(files.items())
    )
    return ScaffoldResult(
        root=root,
        template_kind=template_kind,
        plugin_id=plugin_id,
        manifest_sha256=_sha256(manifest_bytes),
        source_lock_sha256=_sha256(source_lock_bytes),
        files=inventory,
    )


__all__ = ["SCAFFOLD_SCHEMA", "ScaffoldResult", "scaffold_adapter"]
