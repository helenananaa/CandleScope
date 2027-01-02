"""Host-drawn indicator layers and approved live chart fields."""
from __future__ import annotations

import re

from .manifest import ManifestError, _object, identifier
from .series import _integer, _label, _list

BAR_FIELDS = ("timeMs", "open", "high", "low", "close", "volume", "closed")


def validate_bars(config):
    spec = config["input"]
    _object(spec, {"type", "window", "fields", "warmup"}, set(), "bar input")
    window = _integer(spec["window"], "indicator window", 1, 512)
    fields = _list(spec["fields"], "input fields", len(BAR_FIELDS))
    if fields != [key for key in BAR_FIELDS if key in fields]:
        raise ManifestError("expected distinct bar fields in canonical order")
    warmup = spec["warmup"]
    if isinstance(warmup, str):
        if not any(p["key"] == warmup and 0 <= p["min"] <= p["max"] < window
                   for p in config.get("parameters", ())):
            raise ManifestError("unknown or out-of-window warmup parameter")
    else:
        _integer(warmup, "warmup", 0, window - 1)
    validate_layers(config)


def validate_layers(config, fields=None):
    layers = config.get("layers")
    _object(layers, {"pane"}, {"plots", "fills", "markers"}, "indicator layers")
    if layers["pane"] not in ("main", "sub"):
        raise ManifestError("invalid indicator pane")
    names = {"value"}
    lines = {"value"} if config["plot"] == "line" else set()

    def entries(group, limit, required):
        if group not in layers:
            return
        for layer in _list(layers[group], group, limit):
            _object(layer, {"id", "title", "color"} | required, set(), "indicator layer")
            key = identifier(layer["id"], "layer id")
            if not re.fullmatch(r"[a-z][a-z0-9]{0,31}", key) or key in names | {"constructor", "prototype"}:
                raise ManifestError("invalid or duplicate layer id")
            names.add(key)
            _label(layer["title"], "layer title")
            pattern = r"#[a-fA-F0-9]{8}" if group == "fills" else r"#[a-fA-F0-9]{6}"
            if not isinstance(layer["color"], str) or not re.fullmatch(pattern, layer["color"]):
                raise ManifestError("invalid layer color")
            yield layer

    for p in entries("plots", 5, {"plot", "field"} if fields is not None else {"plot"}):
        if p["plot"] not in ("line", "histogram", "dots"):
            raise ManifestError("invalid plot type")
        if p["plot"] == "line":
            lines.add(p["id"])
        if fields is not None and identifier(p["field"], "layer field") not in fields:
            raise ManifestError("unknown series layer field")
    for m in entries("markers", 2, {"shape"}):
        if fields is not None or layers["pane"] != "main" or m["shape"] not in ("arrowUp", "arrowDown"):
            raise ManifestError("markers need a main pane bar calculation")
    for band in entries("fills", 3, {"from", "to"}):
        if (identifier(band["from"], "from") not in lines or identifier(band["to"], "to") not in lines
                or band["from"] == band["to"]):
            raise ManifestError("a band needs two distinct lines")


def output_ids(config):
    return {"value"} | {p["id"] for key in ("plots", "markers") for p in config["layers"].get(key, ())}
