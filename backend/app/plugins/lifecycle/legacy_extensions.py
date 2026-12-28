"""Read preserved extension records without repackaging unverified content."""

from __future__ import annotations

from app.plugins.trusted_extensions.store import ExtensionStore


def legacy_extensions(store):
    legacy = ExtensionStore(store.root.parent)
    legacy._check_links(legacy.state_path)
    if not legacy.state_path.exists():
        return []
    catalog = legacy.catalog()
    return [
        {
            "id": item["manifest"]["id"],
            "name": item["manifest"]["name"],
            "version": item["manifest"].get("version"),
            "digest": item["digest"],
            "enabled": item["enabled"],
            "error": item["error"],
            "appearanceOnly": not item["error"] and not item["manifest"].get("entries"),
        }
        for item in catalog["plugins"]
    ]
