"""Bounded reads for live windows and explicit lookback. Cursors stay in the host."""
from __future__ import annotations

import re
from dataclasses import dataclass

from candlescope_plugin_sdk.unified.series import MAX_OBSERVATIONS

from .contract import ExtensionError, observations

_TOKEN = re.compile(r"[A-Za-z0-9._~=-]{1,256}")


@dataclass(frozen=True)
class PageSet:
    observations: list[dict]
    checkpoint: str
    end_ms: int
    pages: int
    incremental: bool


def bounds(spec, requested, now):
    if requested is None:
        return max(0, now - spec["lookbackMs"]), now
    if not isinstance(requested, dict) or set(requested) != {"startMs", "endMs"}:
        raise ExtensionError("INVALID_RANGE")
    start, end = requested["startMs"], requested["endMs"]
    if (type(start) is not int or type(end) is not int or not 0 <= start <= end <= now
            or end - start > spec["lookbackMs"]):
        raise ExtensionError("INVALID_RANGE")
    return start, end


def _token(value):
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ExtensionError("INVALID_DATA")
    return value


async def collect(invoke, config, asset, start, end, cutoff, previous=None):
    spec = config["paging"]
    if previous and (not spec["incremental"] or not start <= previous.end_ms <= end):
        previous = None
    data = {(r["eventTimeMs"], r["revision"]): r for r in previous.observations
            if r["eventTimeMs"] >= start} if previous else {}
    cursor = checkpoint = None
    seen = set()
    changed = False
    # One explicit reset may rebuild an expired checkpoint. Do not retry
    # transport failures, inconsistent pages, authorization or rate limiting.
    for page in range(1, spec["maxPages"] + 1):
        payload = {"operation": "series.page", "asset": asset, "startMs": start,
                   "endMs": end, "asOfMs": cutoff, "limit": spec["pageSize"],
                   "cursor": cursor, "since": previous.checkpoint if previous else None}
        response = await invoke(payload)
        if previous and page == 1 and response == {"error": "CHECKPOINT_EXPIRED"}:
            data.clear()
            previous = None
            payload["since"] = None
            response = await invoke(payload)
        if isinstance(response, dict) and set(response) == {"error"}:
            observations(response, config, cutoff)
        if not isinstance(response, dict) or set(response) != {"observations", "nextCursor", "checkpoint"}:
            raise ExtensionError("INVALID_DATA")
        received = _token(response["checkpoint"])
        if checkpoint is not None and checkpoint != received:
            raise ExtensionError("INVALID_DATA")
        checkpoint = received
        raw = response["observations"]
        if not isinstance(raw, list) or len(raw) > spec["pageSize"]:
            raise ExtensionError("INVALID_DATA")
        rows = observations({"observations": raw}, config, cutoff)
        if len(rows) != len(raw):
            raise ExtensionError("INVALID_DATA")
        for row in rows:
            key = row["eventTimeMs"], row["revision"]
            if not start <= key[0] <= end or (key in data and data[key] != row):
                raise ExtensionError("INVALID_DATA")
            if key not in data:
                changed = True
                data[key] = row
                if len(data) > MAX_OBSERVATIONS or len(data) * len(config["fields"]) > 16384:
                    raise ExtensionError("PAGE_LIMIT")
        cursor = response["nextCursor"]
        if cursor is None:
            if previous and changed and checkpoint == previous.checkpoint:
                raise ExtensionError("INVALID_DATA")
            checked = observations({"observations": list(data.values())}, config, cutoff)
            return PageSet(checked, checkpoint, end, page, previous is not None)
        if not raw or _token(cursor) in seen:
            raise ExtensionError("INVALID_DATA")
        seen.add(cursor)
    raise ExtensionError("PAGE_LIMIT")
