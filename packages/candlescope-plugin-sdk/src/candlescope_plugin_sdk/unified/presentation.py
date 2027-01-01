"""Inert, package-local UI declarations and public event archives (ADR-PLUGIN-003)."""
from __future__ import annotations

import math
import re

from .history import _MAX_CLOCK, _reference
from .manifest import (
    CHART_LAYER, EVENT_SOURCE, MENU_ITEM, PANEL, PRESENTATION_KINDS, SERIES_IMPORT, SERIES_PROVIDER,
    ManifestError, _object, identifier,
)
from .series import _bindings, _integer, _label, _list

EVENT_SCHEMA = "candlescope.events/1"
MAX_EVENT_ROWS = 256
MAX_HEATMAP_ASSETS = 24


def _number(value, label: str):
    if (type(value) not in (int, float) or abs(value) > 2**53 - 1
            or not math.isfinite(value)):
        raise ManifestError(f"invalid {label}")
    return value


def validate_presentations(contributions, entries) -> None:
    """Validate the directed graph before granting any capability or starting code."""
    by_id = {item.id: item for item in contributions}
    data = {entry.id for entry in entries if entry.kind == "data"}
    targets, visuals, calendars, sources = set(), set(), set(), set()
    for item in contributions:
        if item.kind not in PRESENTATION_KINDS:
            continue
        c = item.configuration
        _label(c.get("title"), "presentation title")
        if item.kind == EVENT_SOURCE:
            _object(c, {"title", "bindings"}, set(), EVENT_SOURCE)
            if item.entry_id not in data:
                raise ManifestError("event source requires a JSON data entry")
            _bindings(c["bindings"])
            calendars.add(item.id)
            continue
        if item.kind == MENU_ITEM:
            _object(c, {"title", "target", "slot"}, set(), MENU_ITEM)
            target = by_id.get(identifier(c["target"], "menu target"))
            if (c["slot"] != "chart.extensions" or not target or target.kind not in (PANEL, CHART_LAYER)
                    or target.entry_id != item.entry_id or target.id in targets):
                raise ManifestError("menu requires a distinct local panel or chart layer")
            targets.add(target.id)
            continue
        source = by_id.get(identifier(c.get("source"), "visual source"))
        if not source or source.entry_id != item.entry_id:
            raise ManifestError("visual source must belong to the same entry")
        visuals.add(item.id)
        sources.add(source.id)
        if item.kind == CHART_LAYER:
            _object(c, {"title", "source", "shape", "position", "color", "text"}, set(), CHART_LAYER)
            if (source.kind != EVENT_SOURCE or c["shape"] not in ("circle", "square", "arrowUp", "arrowDown")
                    or c["position"] not in ("aboveBar", "belowBar") or c["text"] not in ("title", "value")
                    or not isinstance(c["color"], str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c["color"])):
                raise ManifestError("invalid event marker")
        elif c.get("view") == "events" and source.kind == EVENT_SOURCE:
            _object(c, {"title", "source", "view"}, set(), PANEL)
        elif c.get("view") == "heatmap" and source.kind in (SERIES_PROVIDER, SERIES_IMPORT):
            if source.kind == SERIES_IMPORT:
                from .services import imported_series

                _heatmap(c, imported_series(source.configuration))
            else:
                _heatmap(c, source.configuration)
        else:
            raise ManifestError("unsupported panel view or source")
    if targets != visuals or not calendars <= sources:
        raise ManifestError("each calendar needs a view and each visual needs one menu item")


def _heatmap(c: dict, source: dict) -> None:
    _object(c, {"title", "source", "view", "field", "maxAgeMs", "scale", "assets"}, set(), PANEL)
    field = identifier(c["field"], "heatmap field")
    if source["timing"] != "published" or not any(f["id"] == field for f in source["fields"]):
        raise ManifestError("heatmap requires a published field")
    _integer(c["maxAgeMs"], "heatmap maxAgeMs", 1, 366 * 86_400_000)
    if _number(c["scale"], "heatmap scale") <= 0:
        raise ManifestError("heatmap scale must be positive")
    assets = [_label(v, "heatmap asset") for v in _list(c["assets"], "assets", MAX_HEATMAP_ASSETS)]
    if (len(set(assets)) != len(assets)
            or not set(assets) <= {b["asset"] for b in source["bindings"]}):
        raise ManifestError("heatmap assets must be distinct and explicitly bound")


def validate_events(document: dict | list, source: str, configuration: dict, *,
                    now_ms: int | None = None) -> dict[str, dict]:
    """Return reviewed-schema ledgers by asset. The host owns evidence approval."""
    assets = {b["asset"] for b in configuration["bindings"]}
    ceiling = _MAX_CLOCK if now_ms is None else min(_MAX_CLOCK, now_ms)
    result = {}
    count = 0
    for ledger in _list(document if isinstance(document, list) else [document], "event ledgers", 128):
        _object(ledger, {
            "schema", "source", "asset", "tier", "license", "basis", "authority",
            "startMs", "throughMs", "revisions",
        }, set(), "event ledger")
        asset = _label(ledger["asset"], "event asset")
        if (asset in result or asset not in assets or ledger["source"] != source
                or ledger["schema"] != EVENT_SCHEMA or ledger["tier"] != "public"
                or ledger["license"] != "redistributable"
                or ledger["basis"] not in ("publication", "observation")):
            raise ManifestError("invalid event archive scope or evidence basis")
        _reference(ledger["authority"], "authority")
        start = _integer(ledger["startMs"], "startMs", 0, ceiling)
        end = _integer(ledger["throughMs"], "throughMs", start, ceiling)
        rows = _list(ledger["revisions"], "event revisions", MAX_EVENT_ROWS)
        count += len(rows)
        if count > MAX_EVENT_ROWS:
            raise ManifestError("too many event revisions")
        _validate_rows(rows, start, end, ceiling)
        result[asset] = ledger
    if set(result) != assets:
        raise ManifestError("missing event asset")
    return result


def _validate_rows(rows: list, start: int, end: int, ceiling: int) -> None:
    seen, latest = set(), {}
    previous = (-1, "", -1)
    for row in rows:
        _object(row, {
            "eventId", "eventTimeMs", "availableAtMs", "observedAtMs", "revision",
            "evidenceId", "title", "unit", "value", "expected", "status",
        }, set(), "event revision")
        key = identifier(row["eventId"], "event id")
        event = _integer(row["eventTimeMs"], "eventTimeMs", start, end)
        release = _integer(row["availableAtMs"], "availableAtMs", event, end)
        _integer(row["observedAtMs"], "observedAtMs", release, ceiling)
        version = _integer(row["revision"], "revision", 0, 2**53 - 1)
        _label(row["title"], "event title")
        unit = _label(row["unit"], "event unit")
        receipt = _reference(row["evidenceId"], "event evidence")
        anchor, last_unit, last_version = latest.get(key, (event, unit, -1))
        if ((release, key, version) <= previous or version <= last_version
                or event != anchor or unit != last_unit or receipt in seen):
            raise ManifestError("inconsistent event identity, evidence or revision order")
        previous = (release, key, version)
        latest[key] = event, unit, version
        seen.add(receipt)
        if row["status"] not in ("published", "withdrawn"):
            raise ManifestError("invalid event status")
        for field in ("expected", "value"):
            if row[field] is not None:
                if row["status"] == "withdrawn":
                    raise ManifestError("withdrawals cannot carry numbers")
                _number(row[field], field)
