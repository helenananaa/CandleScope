"""Builds Platform v2 bundles for tests (ADR-PLUGIN-001 P4).

The product reads v2 bundles a predecessor install left and never builds or
installs them; tests still need real ones to seed that predecessor and to check
the reader. This is the retired installer's builder, unchanged.
"""

from __future__ import annotations

import os
import stat
import tempfile
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path

from candlescope_plugin_sdk.platform_v2 import (
    MANIFEST_SCHEMA_VERSION_V2,
    MANIFEST_SCHEMA_VERSION_V3,
    NativeExecutableRuntime,
    NodeModuleRuntime,
    PlatformContractError,
    PluginManifest,
)

from app.plugin_installer_v2.bundle import (
    ArtifactRecord,
    BUNDLE_DESCRIPTOR_PATH,
    BUNDLE_EXTENSION,
    BUNDLE_FORMAT_V2,
    BUNDLE_FORMAT_V3,
    BUNDLE_SCHEMA_VERSION_V2,
    BUNDLE_SCHEMA_VERSION_V3,
    BundleEnvelope,
    Compatibility,
    ContentRecord,
    DEFAULT_HOST_VERSION,
    DEFAULT_PYTHON_REQUIRES,
    MANIFEST_PATH,
    MAX_ENTRY_BYTES,
    SBOM_PATH,
    VerifiedPlatformBundle,
    _ALLOWED_ARCH,
    _ALLOWED_OS,
    _CONTENT_ARTIFACT_ROLES,
    _CONTENT_PREFIXES,
    _RUNTIME_ARTIFACT_ROLES,
    _canonical_json_bytes,
    _parse_python_requirement,
    _runtime_artifact_path,
    _safe_archive_path,
    _sha256_bytes,
    _strict_json,
    _string_set,
    inspect_platform_bundle,
)
from app.plugin_installer_v2.errors import PlatformBundleError


def _content_kind(path: str) -> str:
    if path == MANIFEST_PATH:
        return "manifest"
    for kind, prefix in _CONTENT_PREFIXES.items():
        if path.startswith(prefix) and path != prefix:
            return kind
    raise PlatformBundleError(
        f"bundle source contains an unsupported file outside the platform layout: {path!r}"
    )


def _artifact_role_by_runtime_path(
    manifest: PluginManifest,
    runtime_paths: Sequence[str] = (),
) -> dict[str, str]:
    roles: dict[str, str] = {}
    for entrypoint in manifest.normalized_entrypoints:
        path = _runtime_artifact_path(entrypoint.runtime)
        if path is None:
            continue
        role = _RUNTIME_ARTIFACT_ROLES[entrypoint.runtime.kind]
        existing = roles.get(path)
        if existing is not None and existing != role:
            raise PlatformBundleError(
                "one runtime artifact cannot have multiple roles",
                plugin_id=manifest.plugin.id,
                details={"path": path, "roles": sorted({existing, role})},
            )
        roles[path] = role
    if any(
        isinstance(entrypoint.runtime, NodeModuleRuntime)
        for entrypoint in manifest.normalized_entrypoints
    ):
        for path in runtime_paths:
            if path.startswith("runtime/") and path.casefold().endswith(".mjs"):
                roles[path] = _RUNTIME_ARTIFACT_ROLES["node-module"]
    return roles


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    return info


def _replace_file(source: Path, destination: Path) -> None:
    deadline = time.monotonic() + (5.0 if os.name == "nt" else 0.0)
    while True:
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            retryable = os.name == "nt" and getattr(exc, "winerror", None) in {5, 32}
            if not retryable or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def build_platform_bundle(
    source_directory: Path | str,
    output_path: Path | str,
    *,
    python_requires: str | None = DEFAULT_PYTHON_REQUIRES,
    operating_systems: Sequence[str] = ("linux", "macos", "windows"),
    architectures: Sequence[str] = ("arm64", "x86_64"),
    host_version: str = DEFAULT_HOST_VERSION,
    force: bool = False,
) -> VerifiedPlatformBundle:
    source = Path(source_directory).expanduser().resolve(strict=False)
    output = Path(output_path).expanduser().resolve(strict=False)
    if not source.is_dir() or source.is_symlink():
        raise PlatformBundleError("bundle source must be a real directory")
    if output.suffix.lower() != BUNDLE_EXTENSION:
        raise PlatformBundleError(
            f"bundle output must use the {BUNDLE_EXTENSION} extension"
        )
    if output == source or source in output.parents:
        raise PlatformBundleError("bundle output must be outside the source directory")
    raw_files: dict[str, bytes] = {}
    for candidate in sorted(source.rglob("*")):
        if candidate.is_symlink():
            raise PlatformBundleError("bundle source must not contain symbolic links")
        if candidate.is_dir():
            continue
        if not candidate.is_file():
            raise PlatformBundleError("bundle source must contain regular files only")
        relative = candidate.relative_to(source).as_posix()
        _safe_archive_path(relative, "bundle source")
        if relative == BUNDLE_DESCRIPTOR_PATH:
            raise PlatformBundleError(
                "bundle.json is generated and must not exist in the source"
            )
        _content_kind(relative)
        try:
            data = candidate.read_bytes()
        except OSError as exc:
            raise PlatformBundleError(
                f"unable to read bundle source {relative!r}: {exc}"
            ) from exc
        if not data or len(data) > MAX_ENTRY_BYTES:
            raise PlatformBundleError(
                f"bundle source {relative!r} is empty or too large"
            )
        if relative.endswith(".json"):
            data = _canonical_json_bytes(
                _strict_json(data, f"bundle source {relative!r}")
            )
        raw_files[relative] = data
    if MANIFEST_PATH not in raw_files or SBOM_PATH not in raw_files:
        raise PlatformBundleError(
            f"bundle source must contain {MANIFEST_PATH} and {SBOM_PATH}"
        )
    manifest_value = _strict_json(raw_files[MANIFEST_PATH], "plugin manifest")
    try:
        manifest = PluginManifest.from_wire(manifest_value)
    except PlatformContractError as exc:
        raise PlatformBundleError(
            "plugin manifest violates the public SDK contract",
            details={"contractCode": exc.code, "path": exc.path},
        ) from exc
    if (
        manifest.schema_version == MANIFEST_SCHEMA_VERSION_V2
        and python_requires is None
    ):
        raise PlatformBundleError("schema-v2 bundle requires Python compatibility")
    probe_assets: list[tuple[str, str]] = []
    for probe in manifest.probes:
        path = f"probes/{probe.id}.json"
        if path not in raw_files:
            raise PlatformBundleError(f"bundle source is missing probe asset {path!r}")
        probe_assets.append((probe.id, path))
    records = tuple(
        ContentRecord(path, _content_kind(path), _sha256_bytes(data), len(data))
        for path, data in sorted(raw_files.items())
    )
    operating_system_values = _string_set(
        list(operating_systems), "operatingSystems", _ALLOWED_OS
    )
    architecture_values = _string_set(
        list(architectures), "architectures", _ALLOWED_ARCH
    )
    artifacts: tuple[ArtifactRecord, ...] = ()
    envelope_schema_version = BUNDLE_SCHEMA_VERSION_V2
    envelope_format = BUNDLE_FORMAT_V2
    if manifest.schema_version == MANIFEST_SCHEMA_VERSION_V3:
        envelope_schema_version = BUNDLE_SCHEMA_VERSION_V3
        envelope_format = BUNDLE_FORMAT_V3
        runtime_roles = _artifact_role_by_runtime_path(
            manifest,
            tuple(record.path for record in records if record.kind == "runtime"),
        )
        native_platforms = {
            runtime.artifact: (runtime.operating_systems, runtime.architectures)
            for runtime in (item.runtime for item in manifest.normalized_entrypoints)
            if isinstance(runtime, NativeExecutableRuntime)
        }
        artifact_values: list[ArtifactRecord] = []
        for record in records:
            if record.path == MANIFEST_PATH:
                continue
            if record.kind == "runtime":
                role = runtime_roles.get(record.path)
                if role is None:
                    raise PlatformBundleError(
                        "bundle source contains an unreferenced runtime artifact",
                        plugin_id=manifest.plugin.id,
                        details={"path": record.path},
                    )
            else:
                role = _CONTENT_ARTIFACT_ROLES.get(record.kind)
                if role is None:
                    raise PlatformBundleError(
                        "bundle source content has no artifact role",
                        details={"path": record.path, "kind": record.kind},
                    )
            artifact_os, artifact_arch = native_platforms.get(
                record.path,
                (operating_system_values, architecture_values),
            )
            artifact_values.append(
                ArtifactRecord(
                    record.path,
                    role,
                    record.sha256,
                    record.size,
                    artifact_os,
                    artifact_arch,
                )
            )
        artifacts = tuple(artifact_values)
    envelope = BundleEnvelope(
        compatibility=Compatibility(
            python=(
                _parse_python_requirement(python_requires)
                if python_requires is not None
                else None
            ),
            operating_systems=operating_system_values,
            architectures=architecture_values,
        ),
        contents=records,
        probe_assets=tuple(sorted(probe_assets)),
        artifacts=artifacts,
        schema_version=envelope_schema_version,
        format=envelope_format,
    )
    descriptor_bytes = _canonical_json_bytes(envelope.to_wire())
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary_handle = tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{output.name}.",
            suffix=f".part{BUNDLE_EXTENSION}",
            dir=output.parent,
            delete=False,
        )
        temporary = Path(temporary_handle.name)
        temporary_handle.close()
    except OSError as exc:
        raise PlatformBundleError(f"unable to prepare bundle output: {exc}") from exc
    try:
        with zipfile.ZipFile(temporary, "w", allowZip64=True) as archive:
            archive.writestr(_zip_info(BUNDLE_DESCRIPTOR_PATH), descriptor_bytes)
            for path, data in sorted(raw_files.items()):
                archive.writestr(_zip_info(path), data)
        with temporary.open("r+b") as handle:
            handle.flush()
            os.fsync(handle.fileno())
        inspect_platform_bundle(temporary, host_version=host_version)
        if output.exists() and not force:
            raise PlatformBundleError(f"bundle output already exists: {output}")
        _replace_file(temporary, output)
        _fsync_directory(output.parent)
    except PlatformBundleError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise PlatformBundleError(f"unable to build plugin bundle: {exc}") from exc
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass
    return inspect_platform_bundle(output, host_version=host_version)
