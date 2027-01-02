"""Public release-archive contract. Evidence acceptance belongs to the host."""
from __future__ import annotations

import math

from .manifest import ManifestError, _object, _text
from .series import MAX_OBSERVATIONS, _integer, _list

HISTORY_SCHEMA = "candlescope.series-history/1"
HISTORY_MAX_BYTES = 256 * 1024
_MAX_CLOCK = 8_640_000_000_000_000


def _reference(value, key: str) -> str:
    text = _text(value, key, 160)
    if not text.isprintable():
        raise ManifestError(f"invalid {key}")
    return text


def validate_history(document: dict | list, source: str, configuration: dict, *,
                     now_ms: int | None = None) -> dict[str, dict]:
    """Index public ledgers by asset. Live account credentials never authorize historical data."""
    indexed = {}
    count = 0
    for ledger in _list(document if isinstance(document, list) else [document], "ledgers", 128):
        _ledger(ledger, source, configuration, now_ms)
        asset = ledger["asset"]
        if asset in indexed:
            raise ManifestError("duplicate history asset")
        count += len(ledger["revisions"])
        if count > MAX_OBSERVATIONS or count * len(configuration["fields"]) > 16_384:
            raise ManifestError("history exceeds archive limits")
        indexed[asset] = ledger
    return indexed


def _ledger(document: dict, source: str, configuration: dict, now_ms: int | None) -> None:
    _object(document, {
        "schema", "source", "asset", "tier", "license", "basis", "authority",
        "startMs", "throughMs", "revisions",
    }, set(), "release history")
    if (document["schema"] != HISTORY_SCHEMA or document["source"] != source
            or configuration["timing"] != "published"
            or not any(b["asset"] == document["asset"] for b in configuration["bindings"])):
        raise ManifestError("history source or asset mismatch")
    if document["tier"] != "public" or document["license"] != "redistributable":
        raise ManifestError("only redistributable public history is supported")
    if document["basis"] not in ("publication", "observation"):
        raise ManifestError("history requires publication or observation evidence")
    _reference(document["authority"], "authority")
    ceiling = _MAX_CLOCK if now_ms is None else min(_MAX_CLOCK, now_ms)
    start = _integer(document["startMs"], "startMs", 0, ceiling)
    end = _integer(document["throughMs"], "throughMs", start, ceiling)
    records = _list(document["revisions"], "revisions", MAX_OBSERVATIONS)
    fields = {field["id"] for field in configuration["fields"]}
    receipts: set[str] = set()
    latest: dict[int, int] = {}
    last = (-1, -1, -1)
    for row in records:
        _object(row, {
            "eventTimeMs", "availableAtMs", "observedAtMs", "revision", "evidenceId",
            "status", "values",
        }, set(), "history revision")
        event = _integer(row["eventTimeMs"], "eventTimeMs", 0, end)
        release = _integer(row["availableAtMs"], "availableAtMs", event, end)
        _integer(row["observedAtMs"], "observedAtMs", release, ceiling)
        revision = _integer(row["revision"], "revision", 0, 2**53 - 1)
        if (release, event, revision) <= last or revision <= latest.get(event, -1):
            raise ManifestError("history revisions must increase in publication order")
        last = (release, event, revision)
        latest[event] = revision
        evidence = _reference(row["evidenceId"], "evidenceId")
        if evidence in receipts:
            raise ManifestError("duplicate history evidence")
        receipts.add(evidence)
        values = row["values"]
        if (row["status"] not in ("published", "withdrawn")
                or not isinstance(values, dict) or set(values) != fields):
            raise ManifestError("invalid history status or fields")
        for value in values.values():
            if value is not None and (
                row["status"] == "withdrawn" or type(value) not in (int, float)
                or (type(value) is int and abs(value) > 2**53 - 1) or not math.isfinite(value)
            ):
                raise ManifestError("invalid history value or withdrawal")
