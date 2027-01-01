"""Optional, host-resolved live series links (ADR-PLUGIN-003 P6).

An offer exports a single field of a real provider. An import is a data
declaration. The host projects the field, never gives a handle to either
plugin, and never calls back through another import.
"""
from __future__ import annotations

from .compatibility import service_pin
from .manifest import (
    INDICATOR,
    SERIES_EXPORT,
    SERIES_IMPORT,
    SERIES_PROVIDER,
    ManifestError,
    _object,
    identifier,
)
from .series import _bindings, _label, _list


def imported_series(config: dict) -> dict:
    """The local contract. Only a verified binding supplies a TTL at runtime."""
    return {
        "title": config["title"], "timing": "published",
        "fields": [{"id": config["field"], "unit": config["unit"]}],
        "bindings": config["bindings"],
    }


def validate_services(plugin_id, trust, entries, contributions, required) -> set[str]:
    """Validate declarations independently of the current installed set."""
    if trust != "restricted":
        raise ManifestError("public series links require restricted packages")
    by_id = {item.id: item for item in contributions}
    data = {entry.id for entry in entries if entry.kind == "data"}
    requested = {}
    pins = {}
    for item in contributions:
        if item.kind not in (SERIES_EXPORT, SERIES_IMPORT):
            continue
        c = item.configuration
        _label(c.get("title"), "service title")
        identifier(c.get("field"), "service field")
        if c.get("mode") != "live":
            raise ManifestError("only live series services are available")
        common = {"title", "field", "mode"}
        if "additionalModes" in c and c["additionalModes"] not in (["alert"], ["history"], ["alert", "history"]):
            raise ManifestError("invalid extra series modes")
        if item.kind == SERIES_EXPORT:
            _object(c, common | {"source", "license", "assets", "consumers"}, {"additionalModes"}, SERIES_EXPORT)
            source = by_id.get(identifier(c["source"], "export source"))
            if (source is None or source.kind != SERIES_PROVIDER or source.entry_id != item.entry_id
                    or c["license"] != "redistributable"):
                raise ManifestError("export requires a local redistributable series")
            actual = source.configuration
            if "history" in c.get("additionalModes", ()) and not actual.get("historyEntry"):
                raise ManifestError("sharing history requires a local archive")
            if (actual["timing"] != "published"
                    or not any(field["id"] == c["field"] for field in actual["fields"])):
                raise ManifestError("export requires a published source field")
            consumers = [identifier(v, "consumer") for v in _list(c["consumers"], "consumers", 32)]
            assets = [_label(v, "export asset") for v in _list(c["assets"], "export assets", 128)]
            if (len(set(assets)) != len(assets) or len(set(consumers)) != len(consumers)
                    or plugin_id in consumers or not set(assets) <= {b["asset"] for b in actual["bindings"]}):
                raise ManifestError("export needs distinct consumers and known assets")
        else:
            _object(c, common | {"provider", "version", "service", "bindings", "unit"}, {"beforeVersion", "additionalModes"}, SERIES_IMPORT)
            provider = identifier(c["provider"], "service provider")
            identifier(c["service"], "export id")
            pin = service_pin(c)
            if (item.entry_id not in data or provider == plugin_id or provider in required
                    or pins.setdefault(provider, pin) != pin):
                raise ManifestError("import requires a data entry and one separate optional provider pin")
            _label(c["unit"], "service unit")
            _bindings(c["bindings"])
            requested[item.id] = item.entry_id
    projections = set()
    for item in contributions:
        if item.kind == INDICATOR:
            spec = item.configuration["input"]
            if spec["type"] == "series" and requested.get(spec["source"]) == item.entry_id:
                projections.add(item.id)
    return projections


def accepts_series(consumer: str, request: dict, offer: dict, source: dict) -> bool:
    """No wildcards, inferred symbols, implicit unit conversion or wider scopes."""
    return (
        consumer in offer["consumers"] and request["field"] == offer["field"]
        and set(request.get("additionalModes", ())) <= set(offer.get("additionalModes", ()))
        and {"id": request["field"], "unit": request["unit"]} in source["fields"]
        and all(binding["asset"] in offer["assets"] and binding in source["bindings"]
                for binding in request["bindings"])
    )
