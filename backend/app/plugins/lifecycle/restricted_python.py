"""Provision a read-only CPython runtime without granting access to the host environment."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from app.plugins.security.python_runtime import prepare_pinned_python_runtime

from .paths import is_link
from .store import LifecycleError


def _provision(directory: Path):
    root = directory.parent
    if (directory.name != "bin" or directory.exists() or is_link(directory) or is_link(root)
            or directory.resolve().parent != root.resolve() or directory.resolve() == root.resolve()):
        raise LifecycleError("invalid restricted runtime directory")
    runtime = prepare_pinned_python_runtime(root / "verified", sys.executable)
    # Use the exact verified bytes. Only move between the two host-owned
    # siblings in this launch's initially empty temporary directory.
    verified = (root / "verified").resolve(strict=True)
    if (verified.parent != root.resolve() or runtime.root.resolve(strict=True).parent != verified
            or is_link(runtime.root) or is_link(root / "verified") or is_link(directory)):
        raise LifecycleError("invalid verified runtime location")
    runtime.root.rename(directory)


async def provision(executable: Path):
    task = asyncio.create_task(asyncio.to_thread(_provision, executable.parent))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def verify_host(path):
    if not any(os.path.samefile(path, exe) for exe in {sys.executable, sys._base_executable} if exe):
        raise LifecycleError("restricted Python requires the host interpreter")
