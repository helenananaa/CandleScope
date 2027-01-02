"""Install only known bytes. Preparation never starts a process or changes the trust policy."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile

from . import restricted_node as node
from .paths import is_link
from .store import LifecycleError

# https://github.com/nodejs/node/blob/v24.22.3/LICENSE (UTF-8, LF)
NOTICE_SHA256 = "5888dbb9a1d2b18f2c3e6c5f6af1b39de658372b402a0577b002777f14c62ace"


def read_notice(path):
    if is_link(path) or not path.is_file():
        raise LifecycleError("Missing Node.js distribution notice")
    with path.open("rb") as stream:
        data = stream.read(256 * 1024).replace(b"\r\n", b"\n")
        if stream.read(1) or hashlib.sha256(data).hexdigest() != NOTICE_SHA256:
            raise LifecycleError("Use the Node.js " + node.NODE_VERSION + " LICENSE")
    return data


def prepare(source: Path, *, output=None, license_file=None):
    user = output is None
    destination = node.user_target() if user else output.absolute()
    if not node.windows_x64() or destination is None or source.name.lower() != "node.exe":
        raise LifecycleError(node.UNAVAILABLE)
    if is_link(destination) or len(destination.drive) != 2 or is_link(destination.parent):
        raise LifecycleError("Choose a local runtime directory without links")
    if user and license_file is not None:
        raise LifecycleError("Only --output uses a separate license")
    if not user and license_file is None:
        raise LifecycleError("A matching --license is required to bundle Node.js")
    notice = read_notice(license_file) if license_file is not None else None
    result = {"version": node.NODE_VERSION, "sha256": node.NODE_SHA256, "runtime": "node-module",
              "target": "managed" if user else "bundle", "executed": False}
    if destination.exists():
        if not user:
            raise LifecycleError("Choose a new runtime directory")
        node.verify_copy(source.absolute())
        node.verify_copy(destination / "node.exe")
        return {**result, "installed": False}
    if user:
        destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".cs-node-") as directory:
        stage = Path(directory) / "node"
        stage.mkdir(mode=0o700)
        node.verify_copy(source.absolute(), stage / "node.exe")
        if notice is not None:
            (stage / "LICENSE").write_bytes(notice)
        # Windows rename fails if another preparer has already published its copy.
        stage.rename(destination)
    return {**result, "installed": True}
