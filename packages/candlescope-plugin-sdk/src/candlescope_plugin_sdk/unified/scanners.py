"""Declarative screens over published indicator fields. No runtime handles."""
from __future__ import annotations

import math

from .manifest import (
    INDICATOR, SCANNER, SERIES_IMPORT, SERIES_PROVIDER, ManifestError, _object, identifier,
)
from .series import _label, _list

MAX_SCAN_ASSETS = 24
OPERATORS = ("gt", "gte", "lt", "lte")
RESEARCH_INTERVALS = 16


def valid_rule(operator, threshold) -> bool:
    return (operator in OPERATORS and type(threshold) in (int, float)
            and abs(threshold) <= 2**53 - 1 and math.isfinite(threshold))


def validate_scanners(trust, contributions) -> None:
    if trust != "restricted":
        raise ManifestError("scanners require a restricted package")
    by_id = {item.id: item for item in contributions}
    for item in contributions:
        if item.kind != SCANNER:
            continue
        c = item.configuration
        _object(c, {"title", "indicator", "assets", "operator", "threshold", "modes"}, set(), SCANNER)
        _label(c["title"], "scanner title")
        if not valid_rule(c["operator"], c["threshold"]):
            raise ManifestError("invalid scanner comparison")
        if c["modes"] not in (["live"], ["research"], ["live", "research"]):
            raise ManifestError("invalid scanner modes")
        plot = by_id.get(identifier(c["indicator"], "scanner indicator"))
        if plot is None or plot.kind != INDICATOR or plot.entry_id != item.entry_id or "layers" in plot.configuration:
            raise ManifestError("scanner needs an indicator on the same entry")
        source = by_id.get(plot.configuration["input"].get("source"))
        if (source is None or source.entry_id != item.entry_id
                or source.kind not in (SERIES_PROVIDER, SERIES_IMPORT)
                or (source.kind == SERIES_PROVIDER and source.configuration["timing"] != "published")):
            raise ManifestError("scanner needs a published field on the same entry")
        if "research" in c["modes"] and (
            "history" not in source.configuration.get("additionalModes", ()) if source.kind == SERIES_IMPORT
            else "historyEntry" not in source.configuration
        ):
            raise ManifestError("research requires a local series archive or explicit history sharing")
        assets = [_label(value, "asset") for value in _list(c["assets"], "assets", MAX_SCAN_ASSETS)]
        allowed = {b["asset"] for b in source.configuration["bindings"]}
        if len(set(assets)) != len(assets) or not set(assets) <= allowed:
            raise ManifestError("scanner needs distinct bound assets")
