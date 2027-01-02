"""Qualified TypeScript sidecar for restricted, permission-free series.

The host copies a single approved binary into a fresh read-only sandbox root.
Neither PATH, a plugin-supplied runtime, nor Electron is an interpreter source.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import platform
import sys
from pathlib import Path

from candlescope_plugin_sdk.unified.manifest import INDICATOR, SCANNER, SERIES_EXPORT, SERIES_PROVIDER

from .paths import is_link
from .store import LifecycleError

NODE_ENV = "CANDLESCOPE_PLUGIN_NODE_EXECUTABLE"
BUNDLED_ENV = "CANDLESCOPE_BUNDLED_PLUGIN_NODE"
# Windows x64 node.exe, Node.js 24.22.3. Each additional digest requires a
# new sandbox and live-entry qualification. No executable is downloaded.
NODE_VERSION = "24.22.3"
NODE_SHA256 = "86fc4785327db5f5c7558dc6156c543b433c313e813a222e088086222ab4afa6"
NODE_SIZE = 93_944_648
UNAVAILABLE = "RESTRICTED_NODE_UNAVAILABLE"
UNQUALIFIED = "RESTRICTED_NODE_NOT_QUALIFIED"
SCOPE = "RESTRICTED_NODE_SCOPE"


def windows_x64() -> bool:
    return sys.platform == "win32" and platform.machine().lower() in {"amd64", "x86_64"}


def user_target() -> Path | None:
    home = Path(os.environ.get("LOCALAPPDATA", ""))
    if not windows_x64() or not home.is_absolute() or len(home.drive) != 2:
        return None
    return home / "CandleScope" / "plugin-runtimes" / ("node-" + NODE_VERSION + "-" + NODE_SHA256[:12])


def resolve_host() -> tuple[str, Path | None]:
    if not windows_x64():
        return "unsupported", None
    for variable, label in ((NODE_ENV, "explicit"), (BUNDLED_ENV, "bundled")):
        if variable in os.environ:
            path = Path(os.environ[variable])
            if not path.is_absolute() or len(path.drive) != 2 or path.name.lower() != "node.exe":
                return label, None
            return label, path
    user = user_target()
    if user is not None and (user.exists() or is_link(user)):
        return "managed", user / "node.exe"
    directory = Path(os.environ.get("ProgramFiles", ""))
    if not directory.is_absolute() or len(directory.drive) != 2:
        return "system", None
    return "system", directory / "nodejs" / "node.exe"


def host_executable() -> Path | None:
    return resolve_host()[1]


def validate_scope(manifest) -> None:
    # The existing node-module spelling gains one specific restricted
    # profile. Do not enable legacy commands, other entries or host handles.
    entries = [e for e in manifest.entries if e.kind != "data"]
    if (manifest.host_api_version != 2 or manifest.trust != "restricted"
            or len(entries) != 1 or entries[0].runtime != "node-module"
            or not entries[0].path.endswith((".mts", ".mjs"))
            or manifest.commands or manifest.permissions or manifest.permission_scopes
            or not any(c.kind == SERIES_PROVIDER for c in manifest.contributions)
            or any(c.entry_id != entries[0].id or c.kind not in (SERIES_PROVIDER, INDICATOR, SCANNER, SERIES_EXPORT)
                   or c.kind == SERIES_PROVIDER and (
                       c.configuration["timing"] != "published" or "credentials" in c.configuration
                   ) for c in manifest.contributions)):
        raise LifecycleError(SCOPE)


def verify_executable(destination: Path | None = None) -> None:
    verify_copy(host_executable(), destination)


def verify_copy(source: Path | None, destination: Path | None = None) -> None:
    if source is None or not windows_x64() or not source.is_absolute() or len(source.drive) != 2:
        raise LifecycleError(UNAVAILABLE)
    try:
        if is_link(source) or is_link(source.parent) or not source.is_file():
            raise LifecycleError(UNAVAILABLE)
        if source.stat().st_size != NODE_SIZE:
            raise LifecycleError(UNQUALIFIED)
        with source.open("rb") as stream:
            if destination is None:
                digest = hashlib.file_digest(stream, "sha256")
            else:
                # Validate the bytes that will actually run, even if the
                # system installation changed after the review.
                digest = hashlib.sha256()
                with destination.open("xb") as copy:
                    remaining = NODE_SIZE
                    while remaining:
                        block = stream.read(min(1024 * 1024, remaining))
                        if not block:
                            raise LifecycleError(UNQUALIFIED)
                        remaining -= len(block)
                        digest.update(block)
                        copy.write(block)
                    if stream.read(1):
                        raise LifecycleError(UNQUALIFIED)
        if digest.hexdigest() != NODE_SHA256:
            raise LifecycleError(UNQUALIFIED)
    except OSError as error:
        raise LifecycleError(UNAVAILABLE) from error


async def provision(destination: Path) -> None:
    # Never release the disposable directory while the copy thread owns it.
    task = asyncio.create_task(asyncio.to_thread(verify_executable, destination))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def cleanup(directory) -> None:
    # When the AppContainer launcher is terminated, Windows can keep the
    # child's image (Node or CPython) mapped briefly after the job closes. Retain ownership
    # until the exact disposable directory is gone, or report a real failure.
    for attempt in range(7):
        try:
            directory.cleanup()
            return
        except PermissionError as exc:
            if attempt == 6 or getattr(exc, "winerror", None) not in (5, 32):
                raise
            await asyncio.sleep(0.025 * 2**attempt)


def arguments(root: Path, path: Path) -> tuple[str, ...]:
    # The verified tree contains no links. Keep Node from walking ancestors
    # outside the AppContainer's read grant to resolve its own entry path.
    return ("--preserve-symlinks-main", "--preserve-symlinks", "--no-addons",
            "--no-global-search-paths", "--max-old-space-size=96", "--permission",
            "--allow-fs-read=" + str(root), str(path))
