"""Check immutable data before a local install can displace a working package."""
from __future__ import annotations

import hashlib
import time
import zipfile

from candlescope_plugin_sdk.platform_v2 import JsonLimits, loads_strict
from candlescope_plugin_sdk.unified.history import validate_history
from candlescope_plugin_sdk.unified.manifest import EVENT_SOURCE, SERIES_PROVIDER
from candlescope_plugin_sdk.unified.presentation import validate_events

from .appearance import appearance_kind, parse_appearance

LIMIT = 256 * 1024


def parse_data(manifest, entry, raw, digest):
    if len(raw) > LIMIT or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("data entry exceeds its budget or changed after verification")
    kind = appearance_kind(entry)
    if kind:
        return parse_appearance(kind, raw, manifest.trust)
    return loads_strict(raw, limits=JsonLimits(max_message_bytes=LIMIT))


def validate_data(archive, package):
    manifest = package.manifest
    entries = [entry for entry in manifest.entries if entry.kind == "data"]
    if not entries:
        return
    now = time.time_ns() // 1_000_000
    with zipfile.ZipFile(archive) as source:
        for entry in entries:
            with source.open(entry.path) as stream:
                raw = stream.read(LIMIT + 1)
            digest = package.files[entry.path]["sha256"].removeprefix("sha256:")
            value = parse_data(manifest, entry, raw, digest)
            for item in manifest.contributions:
                config = item.configuration
                if item.kind == SERIES_PROVIDER and config.get("historyEntry") == entry.id:
                    validate_history(value, item.id, config, now_ms=now)
                if item.kind == EVENT_SOURCE and item.entry_id == entry.id:
                    validate_events(value, item.id, config, now_ms=now)
