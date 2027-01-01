"""Compile host field projections from one verified activation, without invoking an entry."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from candlescope_plugin_sdk.platform_v2 import canonical_sha256
from candlescope_plugin_sdk.unified.history import validate_history
from candlescope_plugin_sdk.unified.manifest import INDICATOR, SERIES_PROVIDER

from .candles import EVALUATOR
from .projection import Timeline


@dataclass(frozen=True, slots=True)
class FrozenSignal:
    """Only this offline index and its receipt enter the trusted backtest host."""

    snapshot_id: str
    receipt: dict
    timeline: Timeline | None


@dataclass(frozen=True, slots=True)
class Signal:
    indicator: Any
    source: Any
    signal_id: str
    dependencies: tuple
    frozen: dict[str, FrozenSignal]
    link: Any = None
    grant: str = ""

    @property
    def alertable(self):
        return not self.link or "alert" in self.source.configuration["additionalModes"]


def _dependency_closure(package, packages):
    pending = list(package["manifest"].dependencies)
    found = {}
    while pending:
        plugin, version = pending.pop()
        if plugin in found:
            continue
        dep = packages[plugin]
        if not dep["coreReady"] or dep["identity"].plugin_version != version:
            raise ValueError("inactive series dependency")
        found[plugin] = dep["identity"]
        pending.extend(dep["manifest"].dependencies)
    return tuple(found[k] for k in sorted(found))


def _artifact(identity):
    # Generation and process instance bind authorization, not the reproducible data identity.
    return {k: v for k, v in identity.to_wire().items() if k != "generation"}


def archive_summary(digest: str, ledgers: dict) -> dict:
    """Only review metadata travels with discovery, never the records themselves."""
    return {
        "sha256": digest,
        "assets": [{
            **{k: ledger[k] for k in ("authority", "asset", "basis", "tier", "license", "startMs", "throughMs")},
            "count": len(ledger["revisions"]),
            "firstEvidence": ledger["revisions"][0]["evidenceId"],
            "lastEvidence": ledger["revisions"][-1]["evidenceId"],
        } for ledger in ledgers.values()],
    }


def compile_signals(contributions, package, packages):
    sources = {item.id: item for item in contributions
               if item.kind == SERIES_PROVIDER and item.configuration["timing"] == "published"}
    if not sources:
        return compile_candles(contributions, package, packages), {}, {}
    deps = _dependency_closure(package, packages)
    archives = {}
    ledgers = {}
    for source in sources.values():
        entry_id = source.configuration.get("historyEntry")
        if not entry_id:
            continue
        entry = next(item for item in package["manifest"].entries if item.id == entry_id)
        data = package["data"][entry_id]
        ledgers[source.id] = validate_history(data, source.id, source.configuration, now_ms=time.time_ns() // 1_000_000)
        archives[source.plugin_id, source.id] = archive_summary(package["files"][entry.path], ledgers[source.id])

    signals = {}
    for item in contributions:
        if item.kind != INDICATOR or "layers" in item.configuration:
            continue
        spec = item.configuration["input"]
        source = sources.get(spec.get("source"))
        if source is None:
            continue
        config = source.configuration
        unit = next(f["unit"] for f in config["fields"] if f["id"] == spec["field"])
        profile = {
            "evaluator": "candlescope.as-of/1", "decision": "bar-open", "timeZone": "UTC",
            "plugin": _artifact(package["identity"]), "dependencies": [_artifact(dep) for dep in deps],
            "indicator": item.id, "input": spec, "unit": unit, "bindings": config["bindings"],
        }
        # Never reuse alert approvals across independent local publisher installations.
        signal_id = canonical_sha256({**profile, "isolationId": source.isolation_id}).split(":")[1]
        frozen = {}
        if archive := archives.get((source.plugin_id, source.id)):
            for summary in archive["assets"]:
                asset = summary["asset"]
                data = ledgers[source.id][asset]
                receipt = {**profile, "archive": {**summary, "sha256": archive["sha256"]}}
                frozen[asset] = FrozenSignal(
                    canonical_sha256(receipt), receipt,
                    Timeline.build(data["revisions"], spec, archive=data),
                )
        signals[item.plugin_id, item.id] = Signal(item, source, signal_id, deps, frozen)
    return signals, archives, {(package["manifest"].id, source): ledgers[source] for source in ledgers}


def shared_catalog(host, link):
    """Metadata for only the assets covered by both signed parties."""
    request = link.request.configuration
    if "history" not in request.get("additionalModes", ()):
        return None
    provider = link.source
    key = provider.plugin_id, provider.id
    archived = host._archives.get(key)
    if archived:
        assets = {b["asset"] for b in request["bindings"]}
        summary = [row for row in archived["assets"] if row["asset"] in assets]
        if summary:
            return {"sha256": archived["sha256"], "assets": summary, "approved": key in host._approved,
                    "sharedFrom": provider.plugin_id}
    return None


def compile_shared(host, link):
    """No provider invocation. Keep raw evidence in the source owner only."""
    source = link.request
    provider = link.source
    config = source.configuration
    if not config.get("additionalModes") or not link.token:
        return {}
    summary = shared_catalog(host, link)
    deps = (*host._series_dependencies[source.plugin_id], *host._series_dependencies[provider.plugin_id])
    artifacts = {key: {k: v for k, v in link.details[key].items() if k != "generation"}
                 for key in ("provider", "consumer")}
    signals = {}
    for key, plot in host._items.items():
        if plot.plugin_id != source.plugin_id or plot.kind != INDICATOR or "layers" in plot.configuration:
            continue
        spec = plot.configuration["input"]
        if spec.get("source") != source.id or plot.entrypoint_id != source.entrypoint_id:
            continue
        profile = {
            "evaluator": "candlescope.as-of/1", "decision": "bar-open", "timeZone": "UTC",
            "plugin": artifacts["consumer"], "import": source.id, "export": config["service"],
            "provider": artifacts["provider"], "source": provider.id,
            "dependencies": [_artifact(dep) for dep in deps],
            "indicator": plot.id, "input": spec, "unit": config["unit"], "bindings": config["bindings"],
        }
        alert_id = canonical_sha256({**profile, "isolation": [source.isolation_id, provider.isolation_id]}).split(":")[1]
        frozen = {}
        if summary:
            ledgers = host._ledgers[provider.plugin_id, provider.id]
            for meta in summary["assets"]:
                asset = meta["asset"]
                receipt = {**profile, "archive": {**meta, "sha256": summary["sha256"]}}
                data = ledgers[asset]
                frozen[asset] = FrozenSignal(
                    canonical_sha256(receipt), receipt,
                    Timeline.build(data["revisions"], spec, archive=data),
                )
        signals[key] = Signal(plot, source, alert_id, deps, frozen, link, link.token)
    return signals


def compile_candles(items, package, packages):
    signals = {}
    for plot in items:
        if plot.kind != INDICATOR or plot.configuration["input"]["type"] != "candles":
            continue
        spec = plot.configuration["input"]
        deps = _dependency_closure(package, packages)
        profile = {
            "evaluator": EVALUATOR, "decision": "bar-close", "timeZone": "UTC",
            "plugin": _artifact(package["identity"]), "dependencies": [_artifact(dep) for dep in deps],
            "indicator": plot.id, "input": spec, "unit": "volume" if spec["field"] == "volume" else "price",
        }
        identity = canonical_sha256({**profile, "isolationId": plot.isolation_id}).split(":")[1]
        pinned = FrozenSignal(canonical_sha256(profile), profile, None)
        signals[plot.plugin_id, plot.id] = Signal(plot, plot, identity, deps, {"candles": pinned})
    return signals
