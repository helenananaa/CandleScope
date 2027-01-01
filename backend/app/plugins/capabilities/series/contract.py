"""Validate inputs and bound sidecar results before caching or returning them."""
from __future__ import annotations

import math

from candlescope_plugin_sdk.unified.series import MAX_OBSERVATIONS


class ExtensionError(ValueError):
    """Only host-defined error codes cross the renderer boundary."""


def number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _clock(value) -> bool:
    return type(value) is int and 0 <= value <= 9_007_199_254_740_991


def market_asset(config: dict, market: dict) -> str:
    if not isinstance(market, dict) or set(market) != {"exchange", "marketType", "symbol"}:
        raise ExtensionError("INVALID_MARKET")
    if not all(isinstance(item, str) and 1 <= len(item) <= 80 for item in market.values()):
        raise ExtensionError("INVALID_MARKET")
    for binding in config["bindings"]:
        if all(binding[key] == value for key, value in market.items()):
            return binding["asset"]
    raise ExtensionError("NO_COVERAGE")


def calculation(config: dict, closes, params) -> dict:
    if (not isinstance(closes, list) or not 1 <= len(closes) <= config["input"]["window"]
            or not all(number(value) for value in closes)):
        raise ExtensionError("INVALID_CLOSE_WINDOW")
    schema = {item["key"]: item for item in config.get("parameters", ())}
    if not isinstance(params, dict) or set(params) - schema.keys():
        raise ExtensionError("INVALID_PARAMETERS")
    values = {}
    for key, item in schema.items():
        value = params.get(key, item["default"])
        if type(value) is not int or not item["min"] <= value <= item["max"]:
            raise ExtensionError("INVALID_PARAMETERS")
        values[key] = value
    return {"operation": "indicator.compute", "close": closes, "params": values}


def _checked(result, field: str) -> list:
    if isinstance(result, dict) and set(result) == {"error"} and result["error"] in (
        "NO_COVERAGE", "CREDENTIAL_MISSING", "AUTH_REFUSED", "RATE_LIMITED",
        "SERVICE_UNAVAILABLE", "INVALID_DATA", "BUSY",
    ):
        raise ExtensionError(result["error"])
    if not isinstance(result, dict) or set(result) != {field} or not isinstance(result[field], list):
        raise ExtensionError("INVALID_DATA")
    return result[field]


def values(result, count: int) -> list:
    data = _checked(result, "values")
    if len(data) != count or not all(value is None or number(value) for value in data):
        raise ExtensionError("INVALID_DATA")
    return data


def observations(result, config: dict, now_ms: int) -> list:
    """Keep separate publication versions, including explicit gaps.

    Dates with no publication evidence may only be displayed as period-end
    research values. No extrapolation to a historical availability time.
    """
    rows = _checked(result, "observations")
    fields = {field["id"] for field in config["fields"]}
    if len(rows) > MAX_OBSERVATIONS or len(rows) * len(fields) > 16_384:
        raise ExtensionError("INVALID_DATA")
    published = config["timing"] == "published"
    keys = set()
    checked = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "eventTimeMs", "availableAtMs", "revision", "values"
        }:
            raise ExtensionError("INVALID_DATA")
        event, release, revision = row["eventTimeMs"], row["availableAtMs"], row["revision"]
        data = row["values"]
        if (not _clock(event) or not _clock(revision) or (event, revision) in keys
                or not isinstance(data, dict) or set(data) != fields
                or any(value is not None and not number(value) for value in data.values())):
            raise ExtensionError("INVALID_DATA")
        keys.add((event, revision))
        if published:
            if not _clock(release) or release < event:
                raise ExtensionError("INVALID_DATA")
        elif release is not None:
            raise ExtensionError("INVALID_DATA")
        if (release if published else event) <= now_ms:
            checked.append(row)
    checked.sort(key=lambda row: (
        row["availableAtMs"] if published else row["eventTimeMs"],
        row["eventTimeMs"], row["revision"],
    ))
    # A late correction of an older period cannot replace a newer reading.
    # Revisions of a given period must progress in publication order.
    revisions = {}
    for row in checked:
        event = row["eventTimeMs"]
        if row["revision"] <= revisions.get(event, -1):
            raise ExtensionError("INVALID_DATA")
        revisions[event] = row["revision"]
    return checked
