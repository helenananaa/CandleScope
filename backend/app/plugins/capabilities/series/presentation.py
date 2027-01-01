"""Host-only projection of signed public events and live heatmap cells."""
from __future__ import annotations

import time

from candlescope_plugin_sdk.platform_v2 import canonical_sha256
from candlescope_plugin_sdk.unified.manifest import EVENT_SOURCE, PANEL, PRESENTATION_KINDS, SERVICE_KINDS
from candlescope_plugin_sdk.unified.presentation import validate_events

from .contract import ExtensionError, _clock, market_asset
from .projection import Timeline
from .signals import _dependency_closure, archive_summary


def compile_presentations(contributions, package, packages):
    events, archives, references = {}, {}, {}
    menu = [item for item in contributions if item.kind in PRESENTATION_KINDS | SERVICE_KINDS]
    if not menu:
        return events, archives, references
    entries = {e.id: e for e in package["manifest"].entries}
    deps = _dependency_closure(package, packages)
    for item in menu:
        key = item.plugin_id, item.id
        # A preference can be restored across restarts of the exact grant.
        # Replacing a publisher, package or dependency cannot inherit a view.
        pin = canonical_sha256({
            "plugin": item.plugin_id, "package": package["identity"].package_sha256,
            "dependencies": [d.package_sha256 for d in deps],
            "isolation": item.isolation_id, "id": item.id, "kind": item.kind,
        })
        references[key] = (pin, deps)
        if item.kind == EVENT_SOURCE:
            entry = entries[item.entrypoint_id]
            ledgers = validate_events(package["data"][entry.id], item.id, item.configuration,
                                      now_ms=time.time_ns() // 1_000_000)
            events[key] = ledgers
            archives[key] = archive_summary(package["files"][entry.path], ledgers)
    return events, archives, references


def project_events(ledger: dict, first: int, cutoff: int, offset: int) -> list[dict]:
    """Collapse revisions per event, *after* clipping to the approved public clock."""
    if not ledger["startMs"] <= cutoff <= ledger["throughMs"]:
        raise ExtensionError("NO_COVERAGE")
    selected = {}
    for row in ledger["revisions"]:
        if row["availableAtMs"] > cutoff:
            break
        if (row["eventTimeMs"] < first or (ledger["basis"] == "observation" and row["observedAtMs"] > cutoff)):
            continue
        selected[row["eventId"]] = row
    # Include a tombstone in the list. A drawing may only use a published row.
    return [
        {**{k: row[k] for k in ("eventId", "eventTimeMs", "availableAtMs", "revision", "status",
                                 "title", "unit", "value", "expected", "evidenceId")},
         "displayTimeMs": row["eventTimeMs"] - offset}
        for row in sorted(selected.values(), key=lambda v: (-v["eventTimeMs"], v["eventId"]))
    ]


def _window(clock, market):
    from app.replay.training.release_window import ReleaseWindow

    labels = {"runId", "sessionId", "trackId", "dataEpoch"}
    if (not isinstance(clock, dict) or set(clock) != labels | {"cursorMs", "sourceSequence", "firstOpenMs"}
            or not all(isinstance(clock[k], str) and 0 < len(clock[k]) <= 160 for k in labels)
            or not all(_clock(clock[k]) for k in ("cursorMs", "sourceSequence", "firstOpenMs"))
            or clock["firstOpenMs"] > clock["cursorMs"]):
        raise ExtensionError("INVALID_REPLAY")
    return ReleaseWindow(clock["runId"], clock["sessionId"], clock["trackId"], clock["dataEpoch"],
                         market["exchange"], market["marketType"], market["symbol"],
                         clock["cursorMs"], clock["sourceSequence"])


async def read_events(extensions, training, body: dict) -> dict:
    from .replay import released_window

    labels = {"pluginId", "id", "instanceId", "approvalId", "mode"}
    if (set(body) != labels | {"market", "clock"}
            or not all(isinstance(body[k], str) and 0 < len(body[k]) <= 160 for k in labels)):
        raise ExtensionError("INVALID_TARGET")
    key = body["pluginId"], body["id"]
    item = extensions._items.get(key)
    if item is None or item.kind != EVENT_SOURCE or item.instance != body["instanceId"]:
        raise ExtensionError("ACTIVATION_CHANGED")
    market, clock = body["market"], body["clock"]
    asset = market_asset(item.configuration, market)
    if body["mode"] == "replay" and training is not None:
        window = _window(clock, market)
    elif body["mode"] == "live" and clock is None:
        window = None
    else:
        raise ExtensionError("MODE_UNSUPPORTED")

    async def authorize():
        boundary = (0, 0) if window is None else await released_window(
            window, training, clock["firstOpenMs"], window.cursor_ms,
        )
        await extensions._check(item, "")
        if extensions._approved.get(key) != body["approvalId"]:
            raise ExtensionError("EVIDENCE_REQUIRED")
        return boundary

    revision, offset = await authorize()
    ledger = extensions._events[key][asset]
    if window is None:
        # This is the last known version in a public archive, never a strategy input.
        first = ledger["startMs"]
        cutoff = min(ledger["throughMs"], time.time_ns() // 1_000_000)
    else:
        first = clock["firstOpenMs"] + offset
        cutoff = window.cursor_ms + offset
    events = project_events(ledger, first, cutoff, offset)
    latest, current_offset = await authorize()
    if latest < revision or current_offset != offset:
        raise ExtensionError("REPLAY_CHANGED")
    return {**body, "asset": asset, "asOfMs": cutoff, "events": events}


async def heatmap_cell(extensions, source, body: dict, epoch: str) -> dict:
    panel_id = body["panelId"]
    panel = extensions._items.get((source.plugin_id, panel_id)) if isinstance(panel_id, str) else None
    if (not panel or panel.kind != PANEL or panel.instance != source.instance
            or panel.configuration["view"] != "heatmap" or panel.configuration["source"] != source.id):
        raise ExtensionError("INVALID_TARGET")
    asset = market_asset(source.configuration, body["market"])
    spec = panel.configuration
    if asset not in spec["assets"]:
        raise ExtensionError("NO_COVERAGE")
    # Use the same per-entry gates, inflight deduplication and credential-sensitive
    # cache as live indicators. Return one value, never an entire multi-asset ledger.
    await extensions._check(panel, "")
    result = await extensions._series(source, body["market"], epoch)
    await extensions._check(panel, "")
    now = time.time_ns() // 1_000_000
    reading = Timeline.build(result["observations"], spec).at(now, now)
    return {"panelId": panel_id, "asset": asset, "state": reading.state,
            "value": reading.value, "eventTimeMs": reading.event_ms, "asOfMs": now,
            "observedAtMs": result["observedAtMs"]}
