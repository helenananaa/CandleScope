"""Windows file API paths for the hash-addressed market archives."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote


def archive_tree_root(path: Path) -> Path:
    """Canonical I/O spelling for roots with arbitrarily deep descendants."""
    return archive_io_path(path, reserve=248)


def archive_io_path(path: Path, *, reserve: int = 0) -> Path:
    """Allow space for descendants without changing published relative keys.

    Win32 measures the limit in UTF-16 code units. Extended names require
    absolute, normalized paths and a separate UNC spelling. Do not resolve
    symbolic links here; archive containment checks still own that decision.
    """
    if os.name != "nt":
        return path
    raw = str(path)
    if raw.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    value = os.path.abspath(raw)
    if len(value.encode("utf-16-le", "surrogatepass")) // 2 + reserve < 248:
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def readonly_archive_uri(path: Path) -> str:
    """SQLite requires an empty URI authority, even for extended Windows paths."""
    if os.name == "nt" and path.as_posix().startswith("//"):
        # Path.as_uri treats the extended path marker as a URI authority.
        # Keep it in the path and escape its '?' so the mode stays read-only.
        return "file://" + quote(path.as_posix(), safe="/:") + "?mode=ro"
    return path.as_uri() + "?mode=ro"
