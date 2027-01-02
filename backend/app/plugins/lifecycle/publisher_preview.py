"""Explicitly opt in with a fresh set of desktop, data and plugin directories."""
from __future__ import annotations

from pathlib import Path

from .local_publishers import LocalPublishers
from .paths import is_link

PREVIEW_ROOT = "CANDLESCOPE_PLUGIN_PREVIEW_ROOT"
MARKER = ".candlescope-publisher-preview"
FORMAT = b"candlescope.publisher-preview/1"
DIRECTORIES = {
    "CANDLESCOPE_DESKTOP_USER_DATA": "desktop",
    "CANDLE_DATA_DIR": "data",
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT": "platform",
}


def create_preview(path: Path) -> dict:
    # Never adopt an existing profile, not even an apparently empty one.
    root = path.resolve()
    if is_link(path) or path.exists():
        raise ValueError("Choose a new publisher preview directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in DIRECTORIES.values():
        (root / name).mkdir(mode=0o700)
    with (root / MARKER).open("xb") as marker:
        marker.write(FORMAT)
    return {"environment": {PREVIEW_ROOT: str(root)}, "executorsAttached": False}


def preview_authority(environ, platform: Path) -> LocalPublishers | None:
    value = environ.get(PREVIEW_ROOT)
    if not value:
        return None
    root = Path(value)
    marker = root / MARKER
    if (not root.is_absolute() or root.resolve() != root or is_link(root)
            or not marker.is_file() or is_link(marker) or marker.stat().st_size != len(FORMAT)
            or marker.read_bytes() != FORMAT or platform != root / "platform"
            or environ.get("CANDLESCOPE_PLUGIN_DEVELOPMENT") == "1"):
        raise ValueError("Invalid independent publisher preview profile")
    for variable, name in DIRECTORIES.items():
        child = root / name
        if (not child.is_dir() or is_link(child) or child.resolve() != child
                or Path(environ.get(variable, "")) != child):
            raise ValueError("Publisher preview requires separate application data")
    return LocalPublishers(platform / "unified")
