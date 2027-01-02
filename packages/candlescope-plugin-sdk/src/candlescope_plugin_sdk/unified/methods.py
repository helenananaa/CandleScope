"""Finite method schemas and workspace references for public extensions."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .compatibility import service_pin
from .manifest import (
    METHOD,
    METHOD_USE,
    WORKSPACE,
    ManifestError,
    _object,
    identifier,
)
from .public_api import ENUMS, valid_wire
from .series import _integer, _label, _list

METHOD_KEYS = {"title", "mode", "protocol", "inputs", "outputs", "maxRows"}
TYPES = ENUMS["ScalarType"]


@dataclass(frozen=True)
class ServiceCall:
    consumer: str
    protocol: int
    mode: str
    sequence: int
    inputs: dict


def scalar(value, kind):
    if kind == "boolean":
        return type(value) is bool
    if kind == "integer":
        return type(value) is int and abs(value) <= 2**53 - 1
    if kind == "number":
        return type(value) in (int, float) and abs(value) <= 2**53 - 1 and math.isfinite(value)
    return (kind == "text" and isinstance(value, str) and 1 <= len(value) <= 80
            and value.isprintable() and value == value.strip())


def _key(value, seen):
    key = identifier(value, "method field")
    if key in seen or key in ("constructor", "prototype") or not re.fullmatch("[a-z][a-z0-9]{0,31}", key):
        raise ManifestError("invalid or duplicate field id")
    seen.add(key)
    return key


def _inputs(values, controls=False):
    if not isinstance(values, list) or len(values) > 4:
        raise ManifestError("expected at most four method inputs")
    result, names = {}, set()
    for row in values:
        keys = {"id", "type", "choices"}
        _object(row, keys | ({"title", "default"} if controls else set()), set(), "method input")
        key = _key(row["id"], names)
        options = _list(row["choices"], "choices", 32)
        if (row["type"] not in TYPES[:3] or not all(scalar(v, row["type"]) for v in options)
                or len(set(options)) != len(options)):
            raise ManifestError("expected distinct, typed input choices")
        if controls:
            _label(row["title"], "control title")
            if not scalar(row["default"], row["type"]) or row["default"] not in options:
                raise ManifestError("unknown selection")
        result[key] = {k: row[k] for k in keys}
    return result


def _method(item, plugin, required, sidecars, data):
    offer = item.kind == METHOD
    c = item.configuration
    keys = METHOD_KEYS | ({"consumers", "license"} if offer else {"provider", "version", "service"})
    if c.get("mode") == "subscription":
        keys.add("intervalMs")
    _object(c, keys, set() if offer else {"beforeVersion"}, item.kind)
    _label(c["title"], "method title")
    if c["mode"] not in ("query", "subscription", "command"):
        raise ManifestError("unknown service mode")
    if c["mode"] == "subscription":
        _integer(c["intervalMs"], "subscription interval", 1000, 60000)
    limits = _object(c["protocol"], {"min", "max"}, set(), "method protocol")
    _integer(limits["min"], "minimum protocol", 1, 65535)
    _integer(limits["max"], "maximum protocol", limits["min"], 65535)
    _integer(c["maxRows"], "method row limit", 1, 64)
    _inputs(c["inputs"])
    names = set()
    for column in _list(c["outputs"], "method output", 8):
        _object(column, {"id", "type", "unit"}, set(), "method column")
        _key(column["id"], names)
        _label(column["unit"], "output unit")
        if column["type"] not in TYPES:
            raise ManifestError("unknown method output")
    if offer:
        peers = [identifier(p, "consumer") for p in _list(c["consumers"], "consumers", 32)]
        if (item.entry_id not in sidecars or plugin in peers or len(set(peers)) != len(peers)
                or c["license"] != "redistributable"):
            raise ManifestError("invalid provider or method audience")
    else:
        provider = identifier(c["provider"], "method provider")
        identifier(c["service"], "method service")
        service_pin(c)
        if provider == plugin or provider in required or item.entry_id not in data:
            raise ManifestError("method requires a separate optional provider and a data entry")


def _surface(description, columns, fields, available):
    if not valid_wire("Surface", description) or description["entryId"] not in available:
        raise ManifestError("isolated widget needs its own signed sandbox view")
    available.remove(description["entryId"])
    key = description.get("focusColumn")
    if key is None and "markets" not in description:
        return
    if key not in columns or fields[key] != "text" or not description.get("markets"):
        raise ManifestError("market mapping requires a named visible text column")
    seen = set()
    for row in description["markets"]:
        if not scalar(row["key"], "text") or row["key"] in seen:
            raise ManifestError("invalid or duplicate row key")
        seen.add(row["key"])
        for field in ("exchange", "marketType", "symbol"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", row[field]):
                raise ManifestError("invalid chart destination")


def _workspace(item, requests, used, data, available):
    c = _object(item.configuration, {"title", "controls", "widgets"}, set(), WORKSPACE)
    if item.entry_id not in data:
        raise ManifestError("workspace requires a data entry")
    _label(c["title"], "workspace title")
    controls = _inputs(c["controls"], controls=True)
    seen, selected, bound = set(), set(), set()
    for row in _list(c["widgets"], "workspace widgets", 8):
        _object(row, {"id", "title", "method", "view", "columns"}, {"surface"}, "widget")
        _key(row["id"], seen)
        _label(row["title"], "widget title")
        use = requests.get(identifier(row["method"], "widget method"))
        if use is None or use.entry_id != item.entry_id or use.id in selected:
            raise ManifestError("widget requires one distinct local method reference")
        used.add(use.id)
        selected.add(use.id)
        request = use.configuration
        for field in request["inputs"]:
            if controls.get(field["id"]) != field:
                raise ManifestError("workspace control and method input differ")
            bound.add(field["id"])
        view = row["view"]
        if (view not in ("metrics", "table", "trend", "button", "surface")
                or (view == "button") != (request["mode"] == "command")):
            raise ManifestError("commands require an explicit action widget")
        fields = {field["id"]: field["type"] for field in request["outputs"]}
        columns = _list(row["columns"], "widget columns", 8)
        if (not all(isinstance(k, str) and k in fields for k in columns)
                or len(set(columns)) != len(columns)
                or (view == "trend" and (len(columns) != 1 or fields[columns[0]] not in ("number", "integer")))):
            raise ManifestError("invalid method display columns")
        if view == "surface":
            _surface(row.get("surface"), columns, fields, available)
        elif "surface" in row:
            raise ManifestError("renderer is only valid on isolated widgets")
    if bound != set(controls):
        raise ManifestError("workspace contains unbound controls")


def validate_methods(plugin, entries, items, required, permissions, commands, *, surfaces=False):
    sidecars = {e.id for e in entries if e.kind == "sidecar" and e.runtime == "python-module"}
    data = {e.id for e in entries if e.kind == "data" and e.id not in ("layout", "theme")}
    available = {e.id for e in entries if e.kind == "sandbox-view"}
    if available and (not surfaces or sidecars or required):
        raise ManifestError("isolated views require an independent restricted workspace and explicit capabilities")
    if (permissions or commands or len(sidecars | data | available) != len(entries)
            or any(item.kind not in (METHOD, METHOD_USE, WORKSPACE) for item in items)
            or sidecars != {item.entry_id for item in items if item.kind == METHOD}):
        raise ManifestError("typed service packages cannot combine privileged or unrelated entries")
    requests, pins = {}, {}
    for item in items:
        if item.kind == WORKSPACE:
            continue
        _method(item, plugin, required, sidecars, data)
        if item.kind == METHOD_USE:
            requests[item.id] = item
            c = item.configuration
            pin = service_pin(c)
            if pins.setdefault(c["provider"], pin) != pin:
                raise ManifestError("method provider pins disagree")
    used = set()
    for item in items:
        if item.kind == WORKSPACE:
            _workspace(item, requests, used, data, available)
    if available:
        raise ManifestError("unbound isolated view")
    if used != set(requests):
        raise ManifestError("each service request must be bound to a workspace")


def negotiate(client, request, offer):
    low = max(request["protocol"]["min"], offer["protocol"]["min"])
    high = min(request["protocol"]["max"], offer["protocol"]["max"])
    if low > high:
        return None, "SERVICE_VERSION"
    if client not in offer["consumers"] or any(request.get(k) != offer.get(k)
                                               for k in ("inputs", "outputs", "maxRows", "mode", "intervalMs")):
        return None, "SERVICE_SCOPE"
    return high, None


def workspace_view(manifest, entry):
    """Only explicitly routed, verified workspace pages are eligible for set or lab handling."""
    return (entry.kind == "sandbox-view" and manifest.trust == "restricted" and any(
        c.kind == WORKSPACE and any(w.get("surface", {}).get("entryId") == entry.id
                                    for w in c.configuration["widgets"]) for c in manifest.contributions
    ))
