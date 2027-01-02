"""Host-owned multi-asset screens over live fields and reviewed as-of snapshots."""
from __future__ import annotations

import asyncio
import operator
import time
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any

from candlescope_plugin_sdk.platform_v2 import canonical_sha256
from candlescope_plugin_sdk.unified.alignment import align
from candlescope_plugin_sdk.unified.manifest import SCANNER, SERIES_IMPORT
from candlescope_plugin_sdk.unified.scanners import MAX_SCAN_ASSETS, RESEARCH_INTERVALS, valid_rule

from .contract import ExtensionError
from .projection import Timeline

MAX_SCANS = 4
SCAN_WORKERS = 2
SCAN_TIMEOUT = 24
COMPARISONS = {"gte": operator.ge, "gt": operator.gt, "lte": operator.le, "lt": operator.lt}
ROW_ERRORS = frozenset({
    "TIMEOUT", "BUSY", "SERVICE_UNAVAILABLE", "INVALID_DATA", "NO_COVERAGE",
    "AUTH_REFUSED", "CREDENTIAL_MISSING", "RATE_LIMITED",
})
STOP_READING = frozenset({"AUTH_REFUSED", "CREDENTIAL_MISSING", "RATE_LIMITED"})
TARGET = {"pluginId", "id", "instanceId", "credentialRevision", "assets", "operator", "threshold", "mode"}


def _point(timeline: Timeline, at: int) -> dict:
    reading = timeline.at(at, at)
    index = bisect_right(timeline.starts, at) - 1
    return {
        "state": reading.state, "value": reading.value, "eventTimeMs": reading.event_ms,
        "visibleAtMs": timeline.starts[index] if index >= 0 else None, "revision": reading.revision,
    }


@dataclass(frozen=True)
class Screen:
    item: Any
    indicator: Any
    source: Any
    identity: dict
    runtime: str

    @property
    def key(self):
        return self.item.plugin_id, self.item.id

    def validate(self, body):
        research = body.get("mode") == "research"
        if body.get("mode") not in self.item.configuration["modes"]:
            raise ExtensionError("MODE_UNSUPPORTED")
        keys = TARGET | {"fromMs", "throughMs", "approvalId"} if research else TARGET
        if (set(body) != keys or not isinstance(body["credentialRevision"], str)
                or not valid_rule(body["operator"], body["threshold"])):
            raise ExtensionError("INVALID_INPUT")
        assets = body["assets"]
        if (not isinstance(assets, list) or not 1 <= len(assets) <= MAX_SCAN_ASSETS
                or any(not isinstance(asset, str) or asset not in self.item.configuration["assets"]
                       for asset in assets) or len(set(assets)) != len(assets)):
            raise ExtensionError("INVALID_MARKET")
        if research:
            start, end = body["fromMs"], body["throughMs"]
            if (type(start) is not int or type(end) is not int or not 0 <= start <= end
                    or end - start < RESEARCH_INTERVALS or end > time.time_ns() // 1_000_000):
                raise ExtensionError("INVALID_RANGE")
            if not isinstance(body["approvalId"], str) or not body["approvalId"]:
                raise ExtensionError("EVIDENCE_REQUIRED")

    def market(self, asset):
        # Bindings may alias the same asset on several chart markets. All
        # provider calls receive just the signed asset, never a user URL.
        binding = next(b for b in self.source.configuration["bindings"] if b["asset"] == asset)
        return {k: binding[k] for k in ("exchange", "marketType", "symbol")}


class Scanners:
    """No extra executor or saved approval. Rebuild from the current activation."""

    def __init__(self, owner):
        self.owner = owner
        self.entries = {}
        self.jobs = {}

    def register(self, contributions, package):
        by_id = {item.id: item for item in contributions}
        for item in contributions:
            if item.kind != SCANNER:
                continue
            plot = by_id[item.configuration["indicator"]]
            source = by_id[plot.configuration["input"]["source"]]
            entry = next(e for e in package["manifest"].entries if e.id == item.entrypoint_id)
            screen = Screen(item, plot, source, package["identity"].to_wire(), entry.runtime or entry.kind)
            self.entries[screen.key] = screen

    def remove(self, pid):
        for key in list(self.entries):
            if key[0] == pid:
                del self.entries[key]
        return [task for (plugin, _), task in self.jobs.items() if plugin == pid]

    def catalog(self, visible):
        by_id = {(row["pluginId"], row["id"]): row for row in visible}
        results = []
        for (pid, sid), screen in self.entries.items():
            plot = by_id.get((pid, screen.indicator.id))
            source = by_id.get((pid, screen.source.id))
            if (not plot or not source or plot["instanceId"] != screen.item.instance
                    or (screen.source.kind != SERIES_IMPORT and not plot.get("signalId"))):
                continue
            history = plot.get("history")
            results.append({
                "pluginId": pid, "id": sid, "kind": SCANNER,
                "identity": screen.identity, "runtime": screen.runtime,
                "instanceId": screen.item.instance, "configuration": screen.item.configuration,
                "source": screen.source.id, "credentialRevision": source["credentialRevision"],
                "approvalId": history[0]["approvalId"] if history else None,
            })
        return results

    async def _check(self, screen, body):
        host = self.owner
        snapshot = await host.activation_snapshot()
        source = screen.source
        pid = source.plugin_id
        if (self.entries.get(screen.key) is not screen or host._current(screen.indicator, snapshot) != screen.identity
                or host._items.get((pid, source.id)) is not source):
            raise ExtensionError("ACTIVATION_CHANGED")
        if source.kind == SERIES_IMPORT:
            host.services.require(source, snapshot, body["credentialRevision"])
            if body["mode"] == "research":
                signal = host._signals.get((pid, screen.indicator.id))
                if not signal or not host._valid(signal, snapshot) or host._approval(signal) != body["approvalId"]:
                    raise ExtensionError("EVIDENCE_REQUIRED")
        else:
            signal = host._signals.get((pid, screen.indicator.id))
            if (signal is None or not host._valid(signal, snapshot)
                    or host._epoch(source) != body["credentialRevision"]):
                raise ExtensionError("ACTIVATION_CHANGED")
            if body["mode"] == "research" and host._approved.get((pid, source.id)) != body["approvalId"]:
                raise ExtensionError("EVIDENCE_REQUIRED")
        return snapshot

    def _research(self, screen, body, snapshot):
        signal = self.owner._signals[screen.item.plugin_id, screen.indicator.id]
        start, end = body["fromMs"], body["throughMs"]
        samples = [start + (end - start) * i // RESEARCH_INTERVALS for i in range(RESEARCH_INTERVALS + 1)]
        result, timelines = [], {}
        for asset in body["assets"]:
            pinned = signal.frozen.get(asset)
            try:
                if pinned is None:
                    raise ExtensionError("NO_COVERAGE")
                ledger = self.owner.prepare(pinned.snapshot_id, screen.market(asset), start, end,
                                            approval=body["approvalId"], snapshot=snapshot)
            except ExtensionError as exc:
                if str(exc) != "NO_COVERAGE":
                    raise
                result.append({"asset": asset, "error": "NO_COVERAGE"})
                continue
            timeline = timelines[asset] = ledger.timeline
            result.append({
                "asset": asset, "snapshotId": ledger.snapshot_id, "basis": ledger.receipt["archive"]["basis"],
                "before": _point(timeline, start), "reading": _point(timeline, end),
            })
        if timelines:
            grid = align(timelines, samples, revealed_ms=end)
            for row in result:
                if "error" not in row:
                    row["samples"] = [tick[row["asset"]].value for tick in grid]
        return result

    async def _live(self, screen, body, cutoff):
        host = self.owner
        results = {}
        queue = iter(body["assets"])
        stopped = False

        async def worker():
            nonlocal stopped
            for asset in queue:
                if not stopped:
                    await self._check(screen, body)
                if stopped:
                    results[asset] = {"asset": asset, "error": "NOT_REQUESTED"}
                    continue
                try:
                    data = await host._series(screen.source, screen.market(asset), body["credentialRevision"])
                    timeline = Timeline.build(data["observations"], screen.indicator.configuration["input"])
                    results[asset] = {"asset": asset, "observedAtMs": data["observedAtMs"],
                                      "reading": _point(timeline, cutoff)}
                except ExtensionError as exc:
                    code = str(exc)
                    if code not in ROW_ERRORS:
                        raise
                    results[asset] = {"asset": asset, "error": code}
                    if code in STOP_READING:
                        stopped = True

        tasks = [asyncio.create_task(worker()) for _ in range(min(len(body["assets"]), SCAN_WORKERS))]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return [results[asset] for asset in body["assets"]]

    async def run(self, body):
        if not isinstance(body, dict) or not all(isinstance(body.get(k), str) for k in ("pluginId", "id", "instanceId")):
            raise ExtensionError("INVALID_TARGET")
        screen = self.entries.get((body["pluginId"], body["id"]))
        if screen is None or screen.item.instance != body["instanceId"]:
            raise ExtensionError("ACTIVATION_CHANGED")
        screen.validate(body)
        key = screen.item.plugin_id, screen.item.instance
        if len(self.jobs) >= MAX_SCANS or key in self.jobs:
            raise ExtensionError("BUSY")
        self.jobs[key] = asyncio.current_task()
        try:
            async with asyncio.timeout(SCAN_TIMEOUT):
                snapshot = await self._check(screen, body)
                research = body["mode"] == "research"
                end = body["throughMs"] if research else time.time_ns() // 1_000_000
                rows = self._research(screen, body, snapshot) if research else await self._live(screen, body, end)
                await self._check(screen, body)
                test = COMPARISONS[body["operator"]]
                for row in rows:
                    value = row.get("reading", {}).get("value")
                    row["matched"] = value is not None and test(value, body["threshold"])
                source = screen.source
                field = screen.indicator.configuration["input"]["field"]
                unit = (source.configuration["unit"] if source.kind == SERIES_IMPORT else
                        next(f["unit"] for f in source.configuration["fields"] if f["id"] == field))
                receipt = {
                    "schema": "candlescope.scan/1", "evaluator": "candlescope.as-of/1",
                    **{k: screen.identity[k] for k in ("pluginId", "version", "packageSha256")},
                    "id": screen.item.id, "indicator": screen.indicator.id, "field": field, "unit": unit,
                    "mode": body["mode"], "operator": body["operator"], "threshold": body["threshold"],
                    "throughMs": end, "rows": rows,
                }
                if research:
                    receipt["fromMs"] = body["fromMs"]
                    provider = (self.owner._signals[screen.item.plugin_id, screen.indicator.id].link.source
                                if source.kind == SERIES_IMPORT else source)
                    receipt["archiveSha256"] = self.owner._archives[provider.plugin_id, provider.id]["sha256"]
                # Reproducibility is independent of an approval or restart.
                # Bind delivery to this instance outside the stable digest.
                return {**receipt, "receiptId": canonical_sha256(receipt),
                        "generation": screen.identity["generation"], "instanceId": screen.item.instance}
        except TimeoutError as exc:
            raise ExtensionError("TIMEOUT") from exc
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ExtensionError("ACTIVATION_CHANGED") from None
        finally:
            self.jobs.pop(key, None)
