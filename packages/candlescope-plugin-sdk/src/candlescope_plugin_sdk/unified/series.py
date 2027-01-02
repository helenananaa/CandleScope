"""Public contracts for scalar sources and native chart indicators (ADR-PLUGIN-003).

Only the unified manifest is needed for discovery. A field projection runs in
the host and never forwards the chart to the sidecar that owns the data.
"""
from __future__ import annotations

import re
from typing import Any

from .manifest import INDICATOR, SERIES_IMPORT, SERIES_PROVIDER, ManifestError, _object, _text, identifier

CLOSE_PERMISSION = "indicator.input/1"
CLOSE_SCOPE = {"data": "live-close"}
MAX_WINDOW = 2048
MAX_OBSERVATIONS = 4096


def _integer(value: Any, label: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ManifestError(f"{label} must be an integer in [{low}, {high}]")
    return value


def _list(value: Any, label: str, limit: int) -> list:
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise ManifestError(f"{label} must contain 1 to {limit} items")
    return value


def _label(value: Any, label: str) -> str:
    value = _text(value, label, 80)
    if not value.isprintable():
        raise ManifestError(f"{label} must be printable")
    return value


def _bindings(bindings) -> None:
    markets = set()
    for binding in _list(bindings, "bindings", 128):
        _object(binding, {"exchange", "marketType", "symbol", "asset"}, set(), "binding")
        for key, value in binding.items():
            _label(value, key)
        market = (binding["exchange"], binding["marketType"], binding["symbol"])
        if market in markets:
            raise ManifestError("ambiguous series binding")
        markets.add(market)


def _source(config: dict, data_entries: set[str]) -> set[str]:
    _object(config, {"title", "fields", "bindings", "timing", "cacheTtlSeconds"},
            {"credentials", "historyEntry", "paging"}, SERIES_PROVIDER)
    _label(config["title"], "series title")
    _integer(config["cacheTtlSeconds"], "cacheTtlSeconds", 5, 86_400)
    if config["timing"] not in ("published", "period-end"):
        raise ManifestError("series timing must be published or period-end")
    fields: set[str] = set()
    for field in _list(config["fields"], "fields", 16):
        _object(field, {"id", "unit"}, set(), "field")
        field_id = identifier(field["id"], "field id")
        _label(field["unit"], "field unit")
        if field_id in fields:
            raise ManifestError("duplicate series field")
        fields.add(field_id)
    _bindings(config["bindings"])
    if "paging" in config:
        spec = config["paging"]
        _object(spec, {"pageSize", "maxPages", "lookbackMs", "incremental"}, set(), "series paging")
        _integer(spec["pageSize"], "pageSize", 1, 1024)
        _integer(spec["maxPages"], "maxPages", 1, 16)
        _integer(spec["lookbackMs"], "lookbackMs", 1, 366 * 86_400_000)
        if type(spec["incremental"]) is not bool or config["timing"] != "published":
            raise ManifestError("paging needs published observations and an explicit incremental choice")
    if "historyEntry" in config:
        if identifier(config["historyEntry"], "historyEntry") not in data_entries:
            raise ManifestError("historyEntry must reference a JSON data entry in this package")
        if config["timing"] != "published":
            raise ManifestError("history requires published series")
    return fields


def _indicator(config: dict, entry: str, sources: dict) -> bool:
    """Whether the calculation needs an explicit live chart input grant."""
    from .layers import validate_bars, validate_layers
    from .program import validate_program
    from .rolling import FIELDS, validate_window

    def validate(plan, candles):
        if isinstance(plan, dict) and plan.get("version") == 2:
            validate_program(plan, candles=candles)
        else:
            validate_window(plan)

    _object(config, {"title", "plot", "color", "input"}, {"parameters", "layers", "numericOutputs"}, INDICATOR)
    _label(config["title"], "indicator title")
    if config["plot"] not in ("line", "histogram"):
        raise ManifestError("indicator plot must be line or histogram")
    if not isinstance(config["color"], str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", config["color"]):
        raise ManifestError("indicator color must be #rrggbb")
    spec = config["input"]
    if not isinstance(spec, dict):
        raise ManifestError("indicator input must be an object")
    if "numericOutputs" in config and (spec.get("type") != "series" or "layers" not in config):
        raise ManifestError("numeric outputs require layered series")
    if spec.get("type") == "candles":
        _object(spec, {"type", "field", "window"}, set(), "candle input")
        if spec["field"] not in FIELDS or "parameters" in config or "layers" in config:
            raise ManifestError("candle calculations require a fixed OHLCV field")
        validate(spec["window"], True)
        return False
    if spec.get("type") == "series":
        _object(spec, {"type", "source", "field", "maxAgeMs"}, {"window"}, "series input")
        if "window" in spec:
            validate(spec["window"], False)
            if "layers" in config:
                raise ManifestError("window calculation requires a single projection")
        _integer(spec["maxAgeMs"], "maxAgeMs", 1, 366 * 86_400_000)
        source = sources.get(identifier(spec["source"], "source"))
        field = identifier(spec["field"], "field")
        if not source or source[0] != entry or field not in source[1]:
            raise ManifestError("indicator needs a declared series field on the same entry")
        if "parameters" in config:
            raise ManifestError("field projections do not accept parameters")
        if "layers" in config:
            validate_layers(config, source[1])
        return False
    if spec.get("type") == "close" and "layers" not in config:
        _object(spec, {"type", "window"}, set(), "close input")
        _integer(spec["window"], "indicator window", 1, MAX_WINDOW)
    elif spec.get("type") != "bars":
        raise ManifestError("unsupported indicator input")
    if "parameters" in config:
        names = set()
        for param in _list(config["parameters"], "parameters", 8):
            _object(param, {"key", "label", "min", "max", "default"}, set(), "integer parameter")
            key = identifier(param["key"], "parameter key")
            if not re.fullmatch("[a-z][a-z0-9]{0,31}", key) or key in names or key in (
                "constructor", "prototype",
            ):
                raise ManifestError("invalid or duplicate parameter key")
            names.add(key)
            _label(param["label"], "parameter label")
            low = _integer(param["min"], "parameter minimum", -1_000_000, 1_000_000)
            high = _integer(param["max"], "parameter maximum", low, 1_000_000)
            _integer(param["default"], "parameter default", low, high)
    if spec["type"] == "bars":
        validate_bars(config)
    return True


def validate_extensions(contributions, permissions, permission_scope, entries) -> None:
    data_entries = {entry.id for entry in entries if entry.kind == "data"}
    sources = {
        item.id: (item.entry_id, _source(item.configuration, data_entries))
        for item in contributions if item.kind == SERIES_PROVIDER
    }
    sources.update({item.id: (item.entry_id, {identifier(item.configuration.get("field"), "service field")})
                    for item in contributions if item.kind == SERIES_IMPORT})
    calculations = set()
    inputs = []
    acquisition = set()
    for item in contributions:
        if item.kind != INDICATOR:
            acquisition.add(item.entry_id)
        elif _indicator(item.configuration, item.entry_id, sources):
            calculations.add(item.entry_id)
            inputs.append(item.configuration["input"])
        elif item.configuration["input"].get("window"):
            spec = item.configuration["input"]
            if spec["type"] == "series":
                provider = next(c for c in contributions if c.id == spec["source"])
                if provider.kind == SERIES_PROVIDER and provider.configuration["timing"] != "published":
                    raise ManifestError("window calculations require published input")
    if calculations & acquisition:
        raise ManifestError("close calculations require a separate entry")
    if calculations:
        from .layers import BAR_FIELDS

        expected = CLOSE_SCOPE
        if any(spec["type"] == "bars" for spec in inputs):
            if acquisition or any(spec["type"] != "bars" for spec in inputs):
                raise ManifestError("bar indicators require a dedicated package")
            expected = {
                "data": "live-bars", "maxBars": max(spec["window"] for spec in inputs),
                "fields": [f for f in BAR_FIELDS if any(f in spec["fields"] for spec in inputs)],
            }
        scope = permission_scope(CLOSE_PERMISSION) if CLOSE_PERMISSION in permissions else None
        if (scope != expected or ("maxBars" in expected and type(scope["maxBars"]) is not int)):
            raise ManifestError("indicators require indicator.input/1 scoped to " + expected["data"])
        # Sidecars of one package share a private directory. Until the host
        # can isolate that storage, do not mix chart inputs with network access.
        if set(permissions) != {CLOSE_PERMISSION}:
            raise ManifestError(expected["data"] + " cannot be combined with other permissions")
    elif CLOSE_PERMISSION in permissions:
        raise ManifestError("indicator.input/1 requires a chart calculation")
    if sources and "network.connect/1" in permissions:
        # The v2 gateway scopes credentials and destinations to a package.
        # Never implicitly grant a second provider access to its sibling's key.
        if len(sources) != 1 or len(acquisition) != 1 or any(
            item.kind not in (SERIES_PROVIDER, INDICATOR) for item in contributions
        ):
            raise ManifestError("networked series require one dedicated provider per package")
