from __future__ import annotations

import base64
import csv
import errno
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.plugins.marketplace.github_import.assessment import (
    assess_github_repository,
    github_import_enabled,
    render_assessment_markdown,
    write_assessment,
)
from app.plugins.marketplace.github_import.errors import GitHubImportError
from app.plugins.marketplace.github_import.github import GitHubApiClient, GitHubApiResult
from app.plugins.marketplace.github_import.models import GitHubPin, GitHubRepository
from app.plugins.marketplace.github_import.build import (
    build_reviewed_adapter_package,
    validate_adapter_source,
)
from app.plugins.marketplace.github_import.cli import main as github_import_cli
from app.plugins.marketplace.github_import.models import UNIFIED_ENTRY_PROTOCOL
from app.plugins.marketplace.github_import.scaffold import scaffold_adapter
from app.plugins.lifecycle import PackageStore, verify_package
from app.plugins.lifecycle.runtime import UnifiedRuntime
from candlescope_plugin_sdk.platform_v2 import loads_strict
from candlescope_plugin_sdk.unified import Manifest


COMMIT = "17f8b3223456789012345678901234567890abcd"
TAG_OBJECT = "27f8b3223456789012345678901234567890abcd"
TREE = "37f8b3223456789012345678901234567890abcd"


def _sha(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _write_json(path: Path, value: dict[str, Any]) -> bytes:
    raw = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    path.write_bytes(raw)
    return raw


def _record_hash(value: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(value).digest()).rstrip(b"=")
    return f"sha256={digest.decode('ascii')}"


def _build_adapter_wheel(
    root: Path,
    *,
    entry: bytes | None = None,
    extra: dict[str, bytes] | None = None,
) -> Path:
    wheel = root / "wheels" / "local_completed_adapter-0.1.0-py3-none-any.whl"
    wheel.parent.mkdir()
    entries = {
        **(extra or {}),
        "adapter/__init__.py": (root / "adapter" / "__init__.py").read_bytes(),
        "adapter/main.py": (
            entry if entry is not None else (root / "adapter" / "main.py").read_bytes()
        ),
        "local_completed_adapter-0.1.0.dist-info/METADATA": (
            b"Metadata-Version: 2.4\nName: local-completed-adapter\n"
            b"Version: 0.1.0\nRequires-Python: >=3.11\n\n"
        ),
        "local_completed_adapter-0.1.0.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: CandleScope Phase 9 tests\n"
            b"Root-Is-Purelib: true\nTag: py3-none-any\n\n"
        ),
    }
    record_path = "local_completed_adapter-0.1.0.dist-info/RECORD"
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for path, raw in sorted(entries.items()):
        writer.writerow((path, _record_hash(raw), len(raw)))
    writer.writerow((record_path, "", ""))
    entries[record_path] = record.getvalue().encode("utf-8")
    with zipfile.ZipFile(wheel, "w", allowZip64=True) as archive:
        for path, raw in sorted(entries.items()):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, raw)
    return wheel


def _unified_transcript() -> dict[str, Any]:
    return {
        "schemaVersion": "candlescope.unified-entry-transcript/1",
        "protocol": UNIFIED_ENTRY_PROTOCOL,
        "transport": "jsonl/1",
        "requests": [
            {
                "jsonrpc": "2.0",
                "id": "activate-1",
                "generation": 1,
                "method": "activate",
                "params": {
                    "protocol": UNIFIED_ENTRY_PROTOCOL,
                    "identity": {
                        "pluginId": "local.completed-adapter",
                        "version": "0.1.0",
                        "packageSha256": "sha256:" + "4" * 64,
                        "generation": 1,
                        "entryId": "main",
                        "instanceId": "5" * 32,
                    },
                    "storage": "private",
                },
            }
        ],
        "expected": {
            "responseSha256": ["sha256:" + "2" * 64],
            "transcriptSha256": "sha256:" + "3" * 64,
        },
    }


def _rebind(root: Path) -> None:
    """Re-record the receipt and source lock after a deliberate source change."""

    receipt_path = root / "build-receipt.json"
    receipt = loads_strict(receipt_path.read_bytes())
    for item in receipt["outputs"]:
        raw = (root / item["path"]).read_bytes()
        item["sha256"], item["size"] = _sha(raw), len(raw)
    receipt_raw = _write_json(receipt_path, receipt)
    lock_path = root / "source-lock.json"
    lock = loads_strict(lock_path.read_bytes())
    lock["adapter"]["buildReceiptSha256"] = _sha(receipt_raw)
    _write_json(lock_path, lock)


def _complete_python_source(
    tmp_path: Path,
    *,
    trust: str | None = None,
    transcript: dict[str, Any] | None = None,
    wheel_entry: bytes | None = None,
    wheel_extra: dict[str, bytes] | None = None,
) -> Path:
    assessment = assess_github_repository(
        "https://github.com/BurntSushi/aho-corasick",
        GitHubPin("tag", "1.1.4"),
        allow_network=True,
        enabled=True,
        client=_FakeGitHub(),
        now=lambda: "2026-08-03T23:00:00Z",
    )
    _, evidence = write_assessment(assessment, tmp_path / "assessment.md")
    root = tmp_path / "complete-adapter"
    scaffold_adapter(
        "python-package",
        "local.completed-adapter",
        root,
        assessment_path=evidence,
    )
    pending = root / "licenses" / "UPSTREAM_LICENSE.pending"
    pending.unlink()
    license_bytes = b"Reviewed MIT license fixture\n"
    license_path = root / "licenses" / "LICENSE-MIT.txt"
    license_path.write_bytes(license_bytes)
    (root / "licenses" / "THIRD_PARTY_NOTICES.txt").write_text(
        "aho-corasick 1.1.4 - MIT OR Unlicense - reviewed fixture\n",
        encoding="utf-8",
        newline="\n",
    )
    transcript_raw = _write_json(
        root / "conformance" / "control-transcript.json",
        transcript if transcript is not None else _unified_transcript(),
    )
    if trust is not None:
        manifest_path = root / "manifest.json"
        manifest = loads_strict(manifest_path.read_bytes())
        manifest["trust"] = trust
        _write_json(manifest_path, manifest)
    _write_json(
        root / "sbom" / "cyclonedx.json",
        {
            "bomFormat": "CycloneDX",
            "specVersion": "1.5",
            "serialNumber": "urn:uuid:11111111-1111-4111-8111-111111111111",
            "version": 1,
            "components": [
                {
                    "type": "application",
                    "name": "local.completed-adapter",
                    "version": "0.1.0",
                }
            ],
            "dependencies": [],
        },
    )
    wheel_path = _build_adapter_wheel(root, entry=wheel_entry, extra=wheel_extra)
    entry_path = root / "adapter" / "main.py"
    entry_raw = entry_path.read_bytes()
    receipt_paths = sorted(
        {
            "adapter/main.py",
            "conformance/control-transcript.json",
            "licenses/LICENSE-MIT.txt",
            "licenses/THIRD_PARTY_NOTICES.txt",
            "manifest.json",
            "sbom/cyclonedx.json",
            wheel_path.relative_to(root).as_posix(),
        }
    )
    receipt_raw = _write_json(
        root / "build-receipt.json",
        {
            "schemaVersion": "candlescope.adapter-build-receipt/1",
            "status": "complete",
            "pluginId": "local.completed-adapter",
            "templateKind": "python-package",
            "reviewedCommit": COMMIT,
            "networkAccessDuringBuild": False,
            "sourceCompilation": False,
            "reproducibleBuilds": 2,
            "outputs": [
                {
                    "path": path,
                    "sha256": _sha((root / path).read_bytes()),
                    "size": (root / path).stat().st_size,
                }
                for path in receipt_paths
            ],
        },
    )
    lock_path = root / "source-lock.json"
    lock = loads_strict(lock_path.read_bytes())
    lock["status"] = "complete"
    lock["artifactPins"] = [
        {
            "name": "aho-corasick-1.1.4.crate",
            "role": "upstream-source",
            "url": "https://static.crates.io/crates/aho-corasick/aho-corasick-1.1.4.crate",
            "sha256": "sha256:" + "1" * 64,
            "size": 1,
            "licenseSpdx": "Unlicense OR MIT",
        }
    ]
    lock["licenses"] = {
        "reviewed": True,
        "redistributionApproved": True,
        "files": [
            {
                "name": "aho-corasick LICENSE-MIT",
                "role": "upstream-license",
                "url": "https://github.com/BurntSushi/aho-corasick/blob/1.1.4/LICENSE-MIT",
                "sha256": _sha(license_bytes),
                "size": len(license_bytes),
                "licenseSpdx": "MIT",
                "localPath": "licenses/LICENSE-MIT.txt",
            }
        ],
    }
    lock["adapter"] = {
        "publisher": "local-developer",
        "license": "GPL-3.0-only",
        "entryArtifact": "adapter/main.py",
        "entryArtifactSha256": _sha(entry_raw),
        "buildReceipt": "build-receipt.json",
        "buildReceiptSha256": _sha(receipt_raw),
        "conformanceTranscriptSha256": _sha(transcript_raw),
    }
    lock["review"] = {
        "confirmedBy": "phase9-test-reviewer",
        "confirmedAt": "2026-08-03T23:30:00Z",
        "stablePublicApi": True,
        "capabilities": [],
        "generatedSourceContainsHostInternalImports": False,
        "thirdPartyCodeExecutionApproved": True,
        "marketplaceApproved": False,
    }
    _write_json(lock_path, lock)
    return root


class _FakeGitHub:
    def __init__(self) -> None:
        cargo = b'[package]\nname = "aho-corasick"\nversion = "1.1.4"\nlicense = "Unlicense OR MIT"\n'
        license_content = b"MIT OR UNLICENSE placeholder\n"
        self.calls: list[tuple[str, dict[str, str], bool]] = []
        self.values: dict[str, dict[str, Any]] = {
            "/repos/BurntSushi/aho-corasick": {
                "full_name": "BurntSushi/aho-corasick",
                "private": False,
                "archived": False,
                "disabled": False,
                "fork": False,
                "default_branch": "master",
                "language": "Rust",
                "license": {"spdx_id": "Unlicense"},
            },
            "/repos/BurntSushi/aho-corasick/git/ref/tags/1.1.4": {
                "object": {"type": "tag", "sha": TAG_OBJECT}
            },
            f"/repos/BurntSushi/aho-corasick/git/tags/{TAG_OBJECT}": {
                "tag": "1.1.4",
                "object": {"type": "commit", "sha": COMMIT},
                "verification": {"verified": True, "reason": "valid"},
            },
            f"/repos/BurntSushi/aho-corasick/git/commits/{COMMIT}": {
                "sha": COMMIT,
                "tree": {"sha": TREE},
                "parents": [{"sha": "47f8b3223456789012345678901234567890abcd"}],
                "verification": {"verified": True, "reason": "valid"},
            },
            "/repos/BurntSushi/aho-corasick/languages": {"Rust": 200000},
            "/repos/BurntSushi/aho-corasick/contents/Cargo.toml": {
                "path": "Cargo.toml",
                "sha": "57f8b3223456789012345678901234567890abcd",
                "size": len(cargo),
                "encoding": "base64",
                "content": base64.b64encode(cargo).decode("ascii"),
            },
            "/repos/BurntSushi/aho-corasick/license": {
                "path": "LICENSE-MIT",
                "sha": "67f8b3223456789012345678901234567890abcd",
                "size": len(license_content),
                "encoding": "base64",
                "content": base64.b64encode(license_content).decode("ascii"),
                "license": {"spdx_id": "MIT", "name": "MIT License"},
            },
        }

    def get_object(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        allow_not_found: bool = False,
    ) -> GitHubApiResult:
        self.calls.append((path, dict(params or {}), allow_not_found))
        value = self.values.get(path)
        if value is None:
            if allow_not_found:
                return GitHubApiResult(404, None, 42)
            raise AssertionError(f"unexpected GitHub endpoint: {path}")
        return GitHubApiResult(200, value, 42)


@pytest.mark.parametrize(
    "value",
    [
        "http://github.com/owner/repo",
        "https://example.com/owner/repo",
        "https://user:secret@github.com/owner/repo",
        "https://github.com/owner/repo/issues",
        "https://github.com/owner/repo/",
        "https://github.com/owner//repo",
        "https://github.com/owner/repo?tab=readme",
        "https://github.com/owner/%2e%2e",
        "git@github.com:owner/repo.git",
    ],
)
def test_repository_parser_rejects_noncanonical_or_ambiguous_urls(value: str) -> None:
    with pytest.raises(GitHubImportError) as raised:
        GitHubRepository.parse(value)
    assert raised.value.code == "PLUGIN_GITHUB_IMPORT_REPOSITORY_INVALID"


def test_pin_parser_requires_immutable_commit_or_safe_tag() -> None:
    assert GitHubPin("tag", "1.1.4").value == "1.1.4"
    assert GitHubPin("commit", COMMIT).value == COMMIT
    for kind, value in (("commit", "17f8b32"), ("tag", "../main"), ("tag", "a@{b")):
        with pytest.raises(GitHubImportError) as raised:
            GitHubPin(kind, value)
        assert raised.value.code == "PLUGIN_GITHUB_IMPORT_PIN_INVALID"


def test_feature_flag_is_default_off_and_strict() -> None:
    assert github_import_enabled({}) is False
    assert github_import_enabled({"CANDLESCOPE_PLUGIN_GITHUB_IMPORT_ENABLED": "on"})
    with pytest.raises(GitHubImportError) as raised:
        github_import_enabled({"CANDLESCOPE_PLUGIN_GITHUB_IMPORT_ENABLED": "sometimes"})
    assert raised.value.code == "PLUGIN_GITHUB_IMPORT_CONFIGURATION_INVALID"


def test_assessment_cannot_reach_client_when_disabled_or_unconfirmed() -> None:
    client = _FakeGitHub()
    with pytest.raises(GitHubImportError) as disabled:
        assess_github_repository(
            "https://github.com/BurntSushi/aho-corasick",
            GitHubPin("tag", "1.1.4"),
            allow_network=True,
            enabled=False,
            client=client,
        )
    assert disabled.value.code == "PLUGIN_GITHUB_IMPORT_FEATURE_DISABLED"
    assert client.calls == []
    with pytest.raises(GitHubImportError) as unconfirmed:
        assess_github_repository(
            "https://github.com/BurntSushi/aho-corasick",
            GitHubPin("tag", "1.1.4"),
            allow_network=False,
            enabled=True,
            client=client,
        )
    assert unconfirmed.value.code == "PLUGIN_GITHUB_IMPORT_NETWORK_CONFIRMATION_REQUIRED"
    assert client.calls == []


def test_assessment_resolves_signed_tag_without_downloading_or_executing() -> None:
    assessment = assess_github_repository(
        "https://github.com/BurntSushi/aho-corasick.git",
        GitHubPin("tag", "1.1.4"),
        allow_network=True,
        enabled=True,
        client=_FakeGitHub(),
        now=lambda: "2026-08-03T23:00:00Z",
    )
    assert assessment["resolvedPin"] == {
        "kind": "tag",
        "requested": "1.1.4",
        "commitSha": COMMIT,
        "treeSha": TREE,
        "parents": ["47f8b3223456789012345678901234567890abcd"],
        "commitVerification": {"verified": True, "reason": "valid"},
        "annotatedTags": [
            {
                "sha": TAG_OBJECT,
                "tag": "1.1.4",
                "verification": {"verified": True, "reason": "valid"},
            }
        ],
    }
    assert assessment["release"] == {"status": "not-published", "assets": []}
    assert assessment["license"]["sha256"].startswith("sha256:")
    assert assessment["packageMetadata"][0]["projection"] == {
        "license": "Unlicense OR MIT",
        "name": "aho-corasick",
        "version": "1.1.4",
    }
    assert assessment["classification"]["suggestedTemplate"] == "native-cli"
    assert set(assessment["behavior"].values()) >= {False, True}
    assert not any(
        assessment["behavior"][key]
        for key in (
            "clonedRepository",
            "downloadedReleaseAssets",
            "executedRepositoryCode",
            "executedWorkflow",
            "executedInstallScript",
            "executedBinary",
        )
    )
    assert assessment["decision"] == {
        "status": "assessment-only",
        "mayBuild": False,
        "mayInstall": False,
        "mayExecute": False,
        "nextStep": "human-review-and-complete-source-lock",
    }


def test_markdown_and_machine_evidence_are_atomic_and_non_executable(tmp_path: Path) -> None:
    assessment = assess_github_repository(
        "https://github.com/BurntSushi/aho-corasick",
        GitHubPin("tag", "1.1.4"),
        allow_network=True,
        enabled=True,
        client=_FakeGitHub(),
        now=lambda: "2026-08-03T23:00:00Z",
    )
    markdown = render_assessment_markdown(assessment)
    assert "ASSESSMENT_ONLY_NOT_EXECUTABLE" in markdown
    assert "不得 build、install 或 execute" in markdown
    output, evidence = write_assessment(assessment, tmp_path / "assessment.md")
    assert output.read_text(encoding="utf-8") == markdown
    assert evidence.read_text(encoding="utf-8").endswith("\n")
    with pytest.raises(GitHubImportError) as exists:
        write_assessment(assessment, output)
    assert exists.value.code == "PLUGIN_GITHUB_IMPORT_OUTPUT_EXISTS"


def test_github_client_rejects_arbitrary_origins_and_path_escape() -> None:
    assert GitHubApiClient._url("/repos/owner/repo", {"ref": COMMIT}).startswith(
        "https://api.github.com/repos/owner/repo?"
    )
    for path in (
        "https://evil.example/repos/owner/repo",
        "/repos/owner/../repo",
        "/users/owner",
        "/repos/owner/repo?ref=main",
    ):
        with pytest.raises(GitHubImportError) as raised:
            GitHubApiClient._url(path, None)
        assert raised.value.code == "PLUGIN_GITHUB_IMPORT_INTERNAL_ENDPOINT_INVALID"


def test_github_client_token_is_bounded_and_never_enters_the_url() -> None:
    client = GitHubApiClient(token="github-test-token")
    headers = client._request_headers()
    assert headers["Authorization"] == "Bearer github-test-token"
    assert "github-test-token" not in client._url("/repos/owner/repo", None)
    for token in ("", " leading", "trailing ", "line\nbreak"):
        with pytest.raises(GitHubImportError) as raised:
            GitHubApiClient(token=token)
        assert raised.value.code == "PLUGIN_GITHUB_IMPORT_CONFIGURATION_INVALID"


@pytest.mark.parametrize(
    "template_kind",
    [
        "java-library",
        "native-cli",
        "python-package",
        "node-library",
        "wasm-computation",
        "service",
        "sandbox-view",
    ],
)
def test_all_scaffolds_are_unified_pending_and_non_executable(
    tmp_path: Path,
    template_kind: str,
) -> None:
    root = tmp_path / template_kind
    result = scaffold_adapter(
        template_kind,
        f"local.example-{template_kind}",
        root,
    )
    assert result.root == root.resolve()
    manifest = Manifest.from_json((root / "manifest.json").read_bytes())
    assert manifest.trust == "restricted"
    assert manifest.host_api_version == 1
    (sidecar,) = [entry for entry in manifest.entries if entry.kind == "sidecar"]
    assert [(command.entry_id, command.id) for command in manifest.commands] == [
        ("main", f"local-example-{template_kind}")
    ]
    plan = loads_strict((root / "conformance" / "control-transcript.json").read_bytes())
    assert plan["protocol"] == UNIFIED_ENTRY_PROTOCOL
    lock = loads_strict((root / "source-lock.json").read_bytes())
    assert lock["schemaVersion"] == "candlescope.adapter-source-lock/2"
    assert lock["adapter"]["entryArtifact"] == sidecar.path
    assert lock["adapter"]["publisher"] == "local-developer"
    # The Java, Node and Rust/WASM SDKs spoke only the retired Platform v2
    # protocol (ADR-PLUGIN-002); no template may send authors to them.
    for generated_file in root.rglob("*"):
        if generated_file.is_file():
            text = generated_file.read_bytes().decode("utf-8", errors="replace")
            assert "public CandleScope" not in text and "CandleScope SDK" not in text
    if sidecar.runtime == "python-module":
        generated = (root / sidecar.path).read_text(encoding="utf-8")
        assert f'PROTOCOL = "{UNIFIED_ENTRY_PROTOCOL}"' in generated
        assert "platform_v2" not in generated
        compile(generated, sidecar.path, "exec")
    receipt = loads_strict((root / "build-receipt.json").read_bytes())
    assert lock["status"] == "pending-human-review"
    assert lock["review"]["thirdPartyCodeExecutionApproved"] is False
    assert lock["artifactPins"] == []
    assert receipt["status"] == "pending-human-review"
    assert not (root / ".github").exists()
    assert (root / "ci" / "candlescope-adapter-ci.yml").is_file()
    assert not any(path.is_file() for path in root.glob("runtime/*"))
    source = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for folder in (root / "src", root / "adapter")
        if folder.exists()
        for path in folder.rglob("*")
        if path.is_file()
    ).casefold()
    assert "from app." not in source
    assert "import app." not in source
    assert "backend/app/" not in source


def test_scaffold_copies_non_executable_assessment_but_does_not_promote_it(
    tmp_path: Path,
) -> None:
    assessment = assess_github_repository(
        "https://github.com/BurntSushi/aho-corasick",
        GitHubPin("tag", "1.1.4"),
        allow_network=True,
        enabled=True,
        client=_FakeGitHub(),
        now=lambda: "2026-08-03T23:00:00Z",
    )
    _, evidence = write_assessment(assessment, tmp_path / "assessment.md")
    root = tmp_path / "adapter"
    scaffold_adapter(
        "native-cli",
        "local.aho-corasick",
        root,
        assessment_path=evidence,
    )
    lock = loads_strict((root / "source-lock.json").read_bytes())
    copied = loads_strict((root / "assessment/github-assessment.json").read_bytes())
    assert lock["upstream"]["commit"] == COMMIT
    assert lock["status"] == "pending-human-review"
    assert lock["review"]["thirdPartyCodeExecutionApproved"] is False
    assert copied["decision"]["mayExecute"] is False


def test_scaffold_rejects_assessment_content_with_stale_identity(tmp_path: Path) -> None:
    assessment = assess_github_repository(
        "https://github.com/BurntSushi/aho-corasick",
        GitHubPin("tag", "1.1.4"),
        allow_network=True,
        enabled=True,
        client=_FakeGitHub(),
        now=lambda: "2026-08-03T23:00:00Z",
    )
    assessment["classification"]["suggestedTemplate"] = "service"
    evidence = tmp_path / "tampered-assessment.json"
    _write_json(evidence, assessment)
    with pytest.raises(GitHubImportError) as raised:
        scaffold_adapter(
            "native-cli",
            "local.tampered-assessment",
            tmp_path / "adapter",
            assessment_path=evidence,
        )
    assert raised.value.code == "PLUGIN_ADAPTER_SCAFFOLD_ASSESSMENT_INVALID"


def test_scaffold_refuses_existing_output_and_invalid_identity(tmp_path: Path) -> None:
    output = tmp_path / "adapter"
    output.mkdir()
    sentinel = output / "sentinel.txt"
    sentinel.write_text("owned by user", encoding="utf-8")
    with pytest.raises(GitHubImportError) as exists:
        scaffold_adapter("native-cli", "local.valid", output)
    assert exists.value.code == "PLUGIN_ADAPTER_SCAFFOLD_OUTPUT_EXISTS"
    assert sentinel.read_text(encoding="utf-8") == "owned by user"
    with pytest.raises(GitHubImportError) as invalid:
        scaffold_adapter("native-cli", "../invalid", tmp_path / "other")
    assert invalid.value.code == "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID"
    with pytest.raises(GitHubImportError) as publisher:
        scaffold_adapter(
            "native-cli",
            "local.valid",
            tmp_path / "publisher",
            publisher="Not A Local Id",
        )
    assert publisher.value.code == "PLUGIN_ADAPTER_SCAFFOLD_ARGUMENT_INVALID"


def test_pending_scaffold_cannot_be_built(tmp_path: Path) -> None:
    root = tmp_path / "pending"
    scaffold_adapter("python-package", "local.pending", root)
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_LOCK_INCOMPLETE"


def test_completed_source_lock_binds_assessment_artifact_license_and_receipt(
    tmp_path: Path,
) -> None:
    root = _complete_python_source(tmp_path)
    validated = validate_adapter_source(root)
    assert validated.plugin_id == "local.completed-adapter"
    assert validated.upstream_commit == COMMIT
    assert validated.entry_path == "adapter/main.py"
    assert validated.artifact_pins[0]["role"] == "upstream-source"
    assert validated.license_files[0]["localPath"] == "licenses/LICENSE-MIT.txt"


def test_completed_source_lock_detects_entry_tampering(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    with (root / "adapter" / "main.py").open("ab") as stream:
        stream.write(b"# tampered\n")
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_DIGEST_MISMATCH"


def test_completed_source_lock_detects_bundled_artifact_tampering(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    wheel = next((root / "wheels").glob("*.whl"))
    with wheel.open("ab") as stream:
        stream.write(b"tampered")
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_DIGEST_MISMATCH"


def test_completed_source_lock_rejects_host_internal_imports(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    internal = root / "src" / "host_internal.py"
    internal.parent.mkdir(exist_ok=True)
    internal.write_text("from app.plugins.center import supervisor\n", encoding="utf-8")
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_HOST_IMPORT_FORBIDDEN"


def test_build_ships_the_reviewed_entry_and_unpacked_wheels_as_a_unified_package(
    tmp_path: Path,
) -> None:
    root = _complete_python_source(tmp_path)
    output = tmp_path / "completed.cspkg"
    validated, package = build_reviewed_adapter_package(root, output)
    assert validated.plugin_id == package.manifest.id == "local.completed-adapter"
    verified = verify_package(output)
    assert verified.sha256 == package.sha256
    assert verified.review()["manifest"]["trust"] == "restricted"
    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        shipped_entry = archive.read("adapter/main.py")
        shipped_manifest = archive.read("manifest.json")
    assert shipped_entry == (root / "adapter" / "main.py").read_bytes()
    assert shipped_manifest == (root / "manifest.json").read_bytes()
    assert {
        "bundle.json",
        "manifest.json",
        "adapter/__init__.py",
        "adapter/main.py",
        "local_completed_adapter-0.1.0.dist-info/METADATA",
        "licenses/LICENSE-MIT.txt",
        "sbom/cyclonedx.json",
    } <= names
    # Wheels are unpacked; review evidence and build sources stay out.
    assert not any(
        name.startswith(("wheels/", "conformance/", "assessment/", "ci/"))
        or name in {"source-lock.json", "build-receipt.json", "pyproject.toml"}
        for name in names
    )


@pytest.mark.parametrize("part", ["manifest", "source-lock", "transcript"])
def test_platform_v2_adapter_sources_are_refused_with_an_update_hint(
    tmp_path: Path,
    part: str,
) -> None:
    legacy_transcript = {
        **_unified_transcript(),
        "schemaVersion": "candlescope.plugin-v2-transcript.v1",
        "protocol": "candlescope.plugin/2",
    }
    root = _complete_python_source(
        tmp_path, transcript=legacy_transcript if part == "transcript" else None
    )
    if part == "manifest":
        _write_json(
            root / "manifest.json",
            {
                "schemaVersion": 3,
                "plugin": {"id": "local.completed-adapter", "version": "0.1.0"},
            },
        )
    elif part == "source-lock":
        lock = loads_strict((root / "source-lock.json").read_bytes())
        lock["schemaVersion"] = "candlescope.adapter-source-lock/1"
        _write_json(root / "source-lock.json", lock)
    with pytest.raises(GitHubImportError) as raised:
        build_reviewed_adapter_package(root, tmp_path / "legacy.cspkg")
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_UPDATE_REQUIRED"
    assert "scaffold-adapter" in raised.value.message
    assert not (tmp_path / "legacy.cspkg").exists()


def test_build_refuses_a_wheel_that_changes_the_reviewed_entry(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path, wheel_entry=b"print('not reviewed')\n")
    validate_adapter_source(root)  # Every input matches its receipt digest.
    with pytest.raises(GitHubImportError) as raised:
        build_reviewed_adapter_package(root, tmp_path / "changed.cspkg")
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_DIGEST_MISMATCH"
    assert raised.value.details == {"path": "adapter/main.py"}
    assert not (tmp_path / "changed.cspkg").exists()


@pytest.mark.parametrize(
    "member",
    [
        "local_completed_adapter-0.1.0.data/scripts/tool",
        "vendored-1.0+local.dist-info/RECORD",
        "vendored-paths.pth",
        "manifest.json",
        "LICENSES/license-mit.txt",
        "bundle.json",
        "adapter/name with space.py",
    ],
)
def test_build_refuses_wheel_members_it_cannot_unpack_faithfully(
    tmp_path: Path,
    member: str,
) -> None:
    root = _complete_python_source(tmp_path, wheel_extra={member: b"x\n"})
    with pytest.raises(GitHubImportError) as raised:
        build_reviewed_adapter_package(root, tmp_path / "wheel.cspkg")
    assert raised.value.code == "PLUGIN_ADAPTER_BUILD_OUTPUT_INVALID"
    assert not (tmp_path / "wheel.cspkg").exists()


def test_build_output_is_created_once_unless_forced(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    output = tmp_path / "out" / "adapter.cspkg"
    output.parent.mkdir()
    output.write_bytes(b"user file")
    with pytest.raises(GitHubImportError) as exists:
        build_reviewed_adapter_package(root, output)
    assert exists.value.code == "PLUGIN_ADAPTER_BUILD_OUTPUT_EXISTS"
    assert output.read_bytes() == b"user file"
    _, package = build_reviewed_adapter_package(root, output, force=True)
    assert verify_package(output).sha256 == package.sha256
    assert sorted(path.name for path in output.parent.iterdir()) == ["adapter.cspkg"]
    for invalid in (root / "runtime" / "self.cspkg", tmp_path / "adapter.zip"):
        with pytest.raises(GitHubImportError) as raised:
            build_reviewed_adapter_package(root, invalid)
        assert raised.value.code == "PLUGIN_ADAPTER_BUILD_OUTPUT_INVALID"
        assert not invalid.exists()


@pytest.mark.anyio
async def test_built_python_adapter_answers_the_unified_entry_protocol(
    tmp_path: Path, signed_plugin_host,
) -> None:
    # Restricted sidecars need an isolated runtime (Windows AppContainer);
    # the reviewer-chosen full-trust variant runs the same generated entry here.
    root = _complete_python_source(tmp_path, trust="full-trust")
    from scripts.plugin_signing import sign_archive
    from tests.plugin_signing_testkit import KEY, PUBLISHER

    unsigned = tmp_path / "candidate.cspkg"
    build_reviewed_adapter_package(root, unsigned)
    with pytest.raises(ValueError, match="PLUGIN_SIGNATURE_UPDATE_REQUIRED"):
        PackageStore(tmp_path / "store").stage(unsigned)
    package = sign_archive(unsigned, tmp_path / "run.cspkg", KEY, PUBLISHER)
    app = SimpleNamespace(state=SimpleNamespace())
    runtime = UnifiedRuntime(app, PackageStore(tmp_path / "store"))
    await runtime.start()
    try:
        staged = runtime.store.stage(tmp_path / "run.cspkg")
        assert staged.sha256 == package.sha256
        runtime.store.activate(
            staged.sha256,
            expected_revision=runtime.store.snapshot()["revision"],
            acknowledgement=f"full-trust:{staged.sha256}",
        )
        await runtime.reconcile()
        assert runtime.errors == {}
        (command,) = runtime.command_catalog()
        result = await runtime.invoke_command(
            "local.completed-adapter",
            command["id"],
            command["identity"],
            command["instanceId"],
            {"text": "波浪"},
        )
        assert result == {"status": "adapter-not-implemented"}
    finally:
        await runtime.stop()


def test_v3_cli_checks_builds_and_inspects_unified_packages(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _complete_python_source(tmp_path)
    output = tmp_path / "completed.cspkg"
    assert github_import_cli(["--json", "source-lock-check", str(root)]) == 0
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["sourceLock"]["executionApprovedBySourceLock"] is True
    assert github_import_cli(["--json", "build", str(root), str(output)]) == 0
    build_payload = json.loads(capsys.readouterr().out)
    assert build_payload["package"]["manifest"]["id"] == "local.completed-adapter"
    assert github_import_cli(["--json", "inspect", str(output)]) == 0
    inspect_payload = json.loads(capsys.readouterr().out)
    assert inspect_payload["package"]["packageSha256"] == (
        build_payload["package"]["packageSha256"]
    )
    legacy = tmp_path / "legacy-v2.cspkg"
    with zipfile.ZipFile(legacy, "w") as archive:
        archive.writestr(
            "bundle.json",
            json.dumps({"schemaVersion": 3, "format": "candlescope.plugin-bundle/3"}),
        )
        archive.writestr(
            "manifest.json",
            json.dumps({"schemaVersion": 3, "plugin": {"id": "local.legacy"}}),
        )
    assert github_import_cli(["--json", "inspect", str(legacy)]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "PLUGIN_PACKAGE_INVALID"
    assert "update" in error["message"]


@pytest.mark.parametrize("runtime", ["java-jar", "node-module", "wasm-component"])
def test_restricted_sidecars_without_an_isolated_runtime_are_refused(
    tmp_path: Path,
    runtime: str,
) -> None:
    root = _complete_python_source(tmp_path)
    manifest = loads_strict((root / "manifest.json").read_bytes())
    manifest["entries"][0]["runtime"] = runtime
    _write_json(root / "manifest.json", manifest)
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_MANIFEST_INVALID"
    assert raised.value.details == {"runtime": runtime}
    assert "full-trust" in raised.value.message


def test_transcript_without_a_unified_activation_is_not_evidence(tmp_path: Path) -> None:
    carried_over = {
        **_unified_transcript(),
        "requests": [
            {
                "jsonrpc": "2.0",
                "id": "handshake-1",
                "generation": 0,
                "method": "handshake",
                "params": {},
            }
        ],
    }
    root = _complete_python_source(tmp_path, transcript=carried_over)
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_LOCK_INCOMPLETE"


def test_gate_refuses_a_receipt_for_a_different_manifest_than_it_parsed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.plugins.marketplace.github_import import build as build_module

    root = _complete_python_source(tmp_path)
    read = build_module._file
    swapped = []

    def read_then_swap(base: Path, relative: str, *, maximum: int):
        result = read(base, relative, maximum=maximum)
        if relative == "manifest.json" and not swapped:
            # Another completed revision lands right after the gate parsed
            # the manifest; its receipt and lock are internally consistent.
            swapped.append(True)
            manifest = loads_strict((root / "manifest.json").read_bytes())
            manifest["trust"] = "full-trust"
            _write_json(root / "manifest.json", manifest)
            _rebind(root)
        return result

    monkeypatch.setattr(build_module, "_file", read_then_swap)
    with pytest.raises(GitHubImportError) as raised:
        build_reviewed_adapter_package(root, tmp_path / "swapped.cspkg")
    assert swapped
    assert raised.value.code == "PLUGIN_ADAPTER_BUILD_RECEIPT_INVALID"
    assert "validated manifest" in raised.value.message
    assert not (tmp_path / "swapped.cspkg").exists()


def test_build_never_leaves_a_partial_file_where_hard_links_are_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _complete_python_source(tmp_path)
    output_folder = tmp_path / "exfat"
    output_folder.mkdir()
    link = os.link

    def no_links_on_the_output_drive(source, destination, *args, **kwargs):
        if Path(destination).parent == output_folder:
            raise OSError(errno.EPERM, "hard links are not supported here")
        return link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_links_on_the_output_drive)
    output = output_folder / "adapter.cspkg"
    if os.name == "nt":
        # Windows renames without replacing, so a new output still works.
        _, package = build_reviewed_adapter_package(root, output)
        assert verify_package(output).sha256 == package.sha256
    else:
        with pytest.raises(GitHubImportError) as refused:
            build_reviewed_adapter_package(root, output)
        assert refused.value.code == "PLUGIN_ADAPTER_BUILD_OUTPUT_INVALID"
        assert "--force" in refused.value.message
        assert list(output_folder.iterdir()) == []
        _, package = build_reviewed_adapter_package(root, output, force=True)
        assert verify_package(output).sha256 == package.sha256
    with pytest.raises(GitHubImportError) as exists:
        build_reviewed_adapter_package(root, output)
    assert exists.value.code == "PLUGIN_ADAPTER_BUILD_OUTPUT_EXISTS"
    assert sorted(path.name for path in output_folder.iterdir()) == ["adapter.cspkg"]


def test_generated_sidecar_stops_on_a_duplicate_json_key(tmp_path: Path) -> None:
    root = tmp_path / "adapter"
    scaffold_adapter("python-package", "local.duplicate-keys", root)
    identity = {
        "pluginId": "local.duplicate-keys",
        "version": "0.1.0",
        "packageSha256": "sha256:" + "4" * 64,
        "generation": 1,
        "entryId": "main",
        "instanceId": "5" * 32,
    }
    activate = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "generation": 1,
            "method": "activate",
            "params": {"protocol": UNIFIED_ENTRY_PROTOCOL, "identity": identity},
        }
    )
    duplicate = (
        '{"jsonrpc":"2.0","id":2,"generation":1,"method":"invoke",'
        '"params":{"input":{"x":1}},"params":{"input":{"x":2}}}'
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-B", str(root / "adapter" / "main.py")],
        input=f"{activate}\n{duplicate}\n".encode("utf-8"),
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 2
    (acknowledgement,) = completed.stdout.decode("utf-8").splitlines()
    assert json.loads(acknowledgement)["result"] == {
        "protocol": UNIFIED_ENTRY_PROTOCOL,
        "identity": identity,
    }


@pytest.mark.parametrize(
    "field,value",
    [("pluginId", "local.other-adapter"), ("version", "0.2.0"), ("entryId", "worker")],
)
def test_transcript_must_activate_this_adapter_version_and_entry(
    tmp_path: Path,
    field: str,
    value: str,
) -> None:
    transcript = _unified_transcript()
    transcript["requests"][0]["params"]["identity"][field] = value
    root = _complete_python_source(tmp_path, transcript=transcript)
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_LOCK_INCOMPLETE"


def test_receipt_and_lock_must_bind_the_same_transcript_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.plugins.marketplace.github_import import build as build_module

    root = _complete_python_source(tmp_path)
    path = root / "conformance" / "control-transcript.json"
    newer = {**_unified_transcript(), "requests": _unified_transcript()["requests"] * 2}
    newer["expected"]["responseSha256"] = ["sha256:" + "2" * 64] * 2
    newer_raw = (
        json.dumps(newer, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    lock = loads_strict((root / "source-lock.json").read_bytes())
    lock["adapter"]["conformanceTranscriptSha256"] = _sha(newer_raw)
    _write_json(root / "source-lock.json", lock)
    read = build_module._file
    seen = []

    def read_then_replace(base: Path, relative: str, *, maximum: int):
        result = read(base, relative, maximum=maximum)
        if relative == "conformance/control-transcript.json" and not seen:
            # The receipt saw the old transcript; an editor saves the new one.
            seen.append(True)
            path.write_bytes(newer_raw)
        return result

    monkeypatch.setattr(build_module, "_file", read_then_replace)
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert seen
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_DIGEST_MISMATCH"


def test_build_reports_output_folders_it_cannot_create(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    blocker = tmp_path / "not-a-folder"
    blocker.write_bytes(b"file")
    with pytest.raises(GitHubImportError) as raised:
        build_reviewed_adapter_package(root, blocker / "adapter.cspkg")
    assert raised.value.code == "PLUGIN_ADAPTER_BUILD_OUTPUT_INVALID"


def test_build_reports_a_damaged_compressed_wheel_member(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    wheel = next((root / "wheels").glob("*.whl"))
    with zipfile.ZipFile(wheel, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("adapter/extra.py", b"VALUE = 1\n" * 64)
    with zipfile.ZipFile(wheel) as archive:
        info = archive.getinfo("adapter/extra.py")
    raw = bytearray(wheel.read_bytes())
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    raw[start] = 0xFF  # Deflate block type 3 is reserved: zlib refuses it.
    wheel.write_bytes(bytes(raw))
    _rebind(root)
    with pytest.raises(GitHubImportError) as raised:
        build_reviewed_adapter_package(root, tmp_path / "damaged.cspkg")
    assert raised.value.code == "PLUGIN_ADAPTER_BUILD_OUTPUT_INVALID"
    assert raised.value.details["member"] == "adapter/extra.py"


def test_sbom_must_cover_every_bundled_wheel(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    sbom = loads_strict((root / "sbom" / "cyclonedx.json").read_bytes())
    # The SBOM still lists the adapter, but at an older version than the wheel.
    sbom["components"] = [
        {"type": "application", "name": "local.completed-adapter", "version": "0.0.9"}
    ]
    _write_json(root / "sbom" / "cyclonedx.json", sbom)
    _rebind(root)
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_LOCK_INCOMPLETE"
    assert raised.value.details == {"missing": ["local-completed-adapter==0.1.0"]}


@pytest.mark.parametrize(
    "change",
    [
        lambda frame: frame["params"]["identity"].pop("packageSha256"),
        lambda frame: frame["params"]["identity"].update(instanceId="not-hex"),
        lambda frame: frame["params"]["identity"].update(generation=2),
        lambda frame: frame.pop("id"),
    ],
)
def test_transcript_activation_must_be_a_frame_the_host_could_send(
    tmp_path: Path,
    change: Any,
) -> None:
    transcript = _unified_transcript()
    change(transcript["requests"][0])
    root = _complete_python_source(tmp_path, transcript=transcript)
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_LOCK_INCOMPLETE"


def test_retired_pyne_manifest_keeps_its_retirement_diagnostic(tmp_path: Path) -> None:
    root = _complete_python_source(tmp_path)
    _write_json(
        root / "manifest.json",
        {"schemaVersion": 1, "plugin": {"id": "candlescope.pyne", "version": "0.1.0"}},
    )
    with pytest.raises(GitHubImportError) as raised:
        validate_adapter_source(root)
    assert raised.value.code == "PLUGIN_ADAPTER_SOURCE_MANIFEST_INVALID"
    assert raised.value.details["reason"].startswith("Pyne is retired")


def test_cli_starts_without_the_marketplace_service_or_backend_settings() -> None:
    # ADR-PLUGIN-001 P5 put the CLI inside app.plugins.marketplace. Importing it
    # must not load the marketplace's cryptography or the backend settings, so a
    # plugin author's lightweight environment and `v3 --help` keep working.
    backend = Path(__file__).resolve().parents[1]
    script = (
        "import sys\n"
        "import app.plugins.marketplace.github_import.cli\n"
        "loaded = sorted(name for name in sys.modules if name in {\n"
        "    'cryptography', 'app.core.config',\n"
        "    'app.plugins.marketplace.crypto', 'app.plugins.marketplace.service'})\n"
        "assert not loaded, loaded\n"
    )
    # The checkout's SDK first, as the CLI's own bootstrap does; inherited paths keep
    # the environment's other dependencies.
    paths = [str(backend), str(backend.parent / "packages/candlescope-plugin-sdk/src")]
    if os.environ.get("PYTHONPATH"):
        paths.append(os.environ["PYTHONPATH"])
    subprocess.run(
        [sys.executable, "-c", script], cwd=backend, check=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(paths)},
    )
