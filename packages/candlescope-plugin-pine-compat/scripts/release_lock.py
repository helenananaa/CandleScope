"""Read the Pine release lock and check a wheel set against it.

The desktop build (`frontend/scripts/prepare-desktop-plugins.py`) uses these
checks before it packs the unified Pine archive. They only read files: nothing
here builds, installs or imports the application.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path
from typing import Any


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCK_PATH = PACKAGE_ROOT / "release" / "release-lock.json"
EXPECTED_WHEEL_ORDER = (
    "candlescope-plugin-pine-compat",
    "candlescope-plugin-sdk",
    "pine-compat-runtime",
)
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


class ReleaseLockError(ValueError):
    """The release lock and supplied wheelhouse do not describe one release."""


@dataclass(frozen=True, slots=True)
class WheelRecord:
    path: Path
    package: str
    version: str
    sha256: str


def _normalize_package(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value.strip()).lower()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def load_release_lock(path: Path = DEFAULT_LOCK_PATH) -> dict[str, Any]:
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseLockError(f"unable to read release lock: {exc}") from exc
    if not isinstance(lock, dict) or lock.get("schemaVersion") != 1:
        raise ReleaseLockError("release lock schemaVersion must be 1")
    plugin = lock.get("plugin")
    python = lock.get("python")
    wheels = lock.get("wheels")
    probe = lock.get("probe")
    if not all(isinstance(item, dict) for item in (plugin, python, wheels, probe)):
        raise ReleaseLockError("release lock sections are invalid")
    if (plugin.get("id") != "candlescope.pine-compat"
        or plugin.get("package") != "candlescope-plugin-pine-compat"
        or plugin.get("version") not in {"0.2.0", "0.3.0.dev1", "0.3.0", "0.3.1", "0.3.2", "0.3.3", "0.4.0"}):
        raise ReleaseLockError("release lock plugin identity is unsupported")
    assert isinstance(wheels, dict)
    if tuple(wheels) != EXPECTED_WHEEL_ORDER:
        raise ReleaseLockError(
            "release lock wheels must be ordered as bridge, SDK, and Pine engine"
        )
    for package, expected in wheels.items():
        if not isinstance(expected, dict) or not isinstance(expected.get("version"), str):
            raise ReleaseLockError(f"release lock wheel {package!r} is invalid")
    engine = wheels["pine-compat-runtime"]
    expected_engine = {
        "0.2.0": "0.2.0", "0.3.0.dev1": "0.3.0rc1", "0.3.0": "0.3.0",
        "0.3.1": "0.3.1", "0.3.2": "0.3.2", "0.3.3": "0.3.2+cs.1", "0.4.0": "0.3.3+cs.1",
    }[plugin["version"]]
    if (lock.get("releaseStatus") == "host-incremental-candidate-unpublished" and plugin["version"] == "0.3.2"
            and engine.get("source") == "isolated-source-candidate"):
        expected_engine = "0.3.2+external.1"
    if (engine["version"] != expected_engine
        or wheels["candlescope-plugin-pine-compat"]["version"] != plugin["version"]):
        raise ReleaseLockError("release lock bridge and engine versions disagree")
    if not isinstance(engine.get("sha256"), str) or not _SHA256.fullmatch(engine["sha256"]):
        raise ReleaseLockError("release lock Pine engine wheel requires a SHA-256")
    for key in ("analysisSha256", "executionSha256"):
        value = probe.get(key)
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ReleaseLockError(f"release lock probe.{key} is invalid")
    return lock


def inspect_wheel(path: Path | str) -> WheelRecord:
    wheel_path = Path(path).expanduser().resolve(strict=False)
    if not wheel_path.is_file() or wheel_path.suffix != ".whl":
        raise ReleaseLockError(f"input is not a wheel: {wheel_path}")
    try:
        with zipfile.ZipFile(wheel_path, "r") as archive:
            metadata_paths = [
                name
                for name in archive.namelist()
                if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            ]
            if len(metadata_paths) != 1:
                raise ReleaseLockError(
                    f"wheel {wheel_path.name!r} must contain one dist-info/METADATA"
                )
            metadata = BytesParser().parsebytes(archive.read(metadata_paths[0]))
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        raise ReleaseLockError(f"unable to inspect wheel {wheel_path.name!r}: {exc}") from exc
    package = metadata.get("Name")
    version = metadata.get("Version")
    if not isinstance(package, str) or not package.strip():
        raise ReleaseLockError(f"wheel {wheel_path.name!r} has no package name")
    if not isinstance(version, str) or not version.strip():
        raise ReleaseLockError(f"wheel {wheel_path.name!r} has no version")
    return WheelRecord(
        path=wheel_path,
        package=_normalize_package(package),
        version=version.strip(),
        sha256=_sha256_file(wheel_path),
    )


def collect_locked_wheels(
    wheel_paths: list[Path | str] | tuple[Path | str, ...],
    lock: dict[str, Any],
) -> tuple[WheelRecord, ...]:
    records: dict[str, WheelRecord] = {}
    for raw_path in wheel_paths:
        record = inspect_wheel(raw_path)
        if record.package in records:
            raise ReleaseLockError(f"duplicate wheel package: {record.package}")
        records[record.package] = record
    missing = sorted(set(EXPECTED_WHEEL_ORDER) - set(records))
    extra = sorted(set(records) - set(EXPECTED_WHEEL_ORDER))
    if missing or extra:
        raise ReleaseLockError(f"wheel set mismatch: missing={missing}, extra={extra}")
    locked = lock["wheels"]
    for package in EXPECTED_WHEEL_ORDER:
        if records[package].version != locked[package]["version"]:
            raise ReleaseLockError(
                f"{package} version mismatch: expected {locked[package]['version']}, "
                f"found {records[package].version}"
            )
    if records["pine-compat-runtime"].sha256 != locked["pine-compat-runtime"]["sha256"]:
        raise ReleaseLockError(
            "pine-compat-runtime wheel SHA-256 does not match the pinned GitHub Release asset"
        )
    for package in EXPECTED_WHEEL_ORDER:
        pinned = locked[package].get("sha256")
        if pinned is not None and records[package].sha256 != pinned:
            raise ReleaseLockError(f"{package} wheel SHA-256 does not match the release lock")
    return tuple(records[package] for package in EXPECTED_WHEEL_ORDER)
