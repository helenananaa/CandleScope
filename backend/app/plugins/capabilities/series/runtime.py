"""An index derived from live entries. No registry files or extra executors."""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass

from candlescope_plugin_sdk.unified.manifest import (
    EVENT_SOURCE, INDICATOR, PRESENTATION_KINDS, SERIES_IMPORT, SERIES_PROVIDER, SERVICE_KINDS, WORKSPACE,
)

from app.data_sources.credentials import credential_epoch
from app.data_sources.registry import series_source_id
from app.plugins.lifecycle.remembered import scope
from app.plugins.security.errors import PlatformSecurityError

from .contract import ExtensionError, bar_outputs, bar_request, calculation, market_asset, observations, values
from . import paging
from .presentation import compile_presentations, heatmap_cell, read_events
from .projection import Timeline
from .services import ServiceLinks
from .scanners import Scanners
from .signals import FrozenSignal, Signal, compile_signals

MAX_CONCURRENT = 4
MAX_PENDING = 64
MAX_CACHE_ENTRIES = 32
CALL_TIMEOUT_SECONDS = 8


@dataclass
class _Read:
    task: asyncio.Task
    waiters: int = 0


class ExtensionRuntime:
    def __init__(self, invoke, current, snapshot, dependency_current=None, *, data_clock=None, decisions=None):
        self.decisions = decisions
        self.review_lock = asyncio.Lock()
        self._persistent = set()
        self._denied = set()
        self._dependencies = {}
        self._series_dependencies = {}
        self._ledgers = {}
        self._invoke = invoke
        self._current = current
        self._snapshot = snapshot
        self._items = {}
        self._dependency_current = dependency_current
        # Only publication cutoffs and data cache lifetimes are replayable.
        # Capability expiry, concurrency limits and cancellation keep real time.
        self._now_ms = data_clock.now_ms if data_clock else lambda: time.time_ns() // 1_000_000
        self._seconds = data_clock.seconds if data_clock else time.monotonic
        self._signals: dict[tuple[str, str], Signal] = {}
        self._live: dict[str, Signal] = {}
        self._pins: dict[str, Signal] = {}
        self._archives: dict[tuple[str, str], dict] = {}
        self._approved: dict[tuple[str, str], str] = {}
        self._events: dict[tuple[str, str], dict] = {}
        self._references: dict[tuple[str, str], tuple] = {}
        self.services = ServiceLinks(self)
        self.scanners = Scanners(self)
        self._history_slots = asyncio.Semaphore(MAX_CONCURRENT)
        self._history_pending = 0
        self._cache = OrderedDict()
        self._baselines = OrderedDict()
        self._reads: dict[tuple, _Read] = {}
        self._running: dict[asyncio.Task, tuple[str, str]] = {}

    def register(self, contributions, *, package=None, packages=None):
        if package is not None:
            from .signals import _dependency_closure

            signals, archives, ledgers = compile_signals(contributions, package, packages)
            pid = package["manifest"].id
            self._ledgers.update(ledgers)
            self._series_dependencies[pid] = _dependency_closure(package, packages)
            self._dependencies[pid] = [d.to_wire() for d in self._series_dependencies[pid]]
            events, summaries, references = compile_presentations(contributions, package, packages)
            self.scanners.register(contributions, package)
            self._events.update(events)
            self._archives.update(summaries)
            self._references.update(references)
            self._archives.update(archives)
            self._publish(signals)
        for item in contributions:
            if item.kind in (SERIES_PROVIDER, INDICATOR) or item.kind in PRESENTATION_KINDS | SERVICE_KINDS:
                self._items[item.plugin_id, item.id] = item

    def _publish(self, signals):
        self._signals.update(signals)
        for signal in signals.values():
            self._live[signal.signal_id] = signal
            for frozen in signal.frozen.values():
                self._pins[frozen.snapshot_id] = signal

    def _unpublish(self, link):
        for key, signal in list(self._signals.items()):
            if signal.link is link:
                del self._signals[key]
                self._live.pop(signal.signal_id, None)
                for frozen in signal.frozen.values():
                    self._pins.pop(frozen.snapshot_id, None)

    def _approval(self, signal):
        source = signal.link.source if signal.link else signal.source
        approval = self._approved.get((source.plugin_id, source.id))
        if approval and signal.link:
            from candlescope_plugin_sdk.platform_v2 import canonical_sha256

            return canonical_sha256([approval, signal.grant]).split(":")[1][:32]
        return approval

    async def remove(self, plugin_id):
        # Stop accepting work before the first await. No obsolete task may
        # refill the cache after a new instance has taken over.
        for signal in tuple(self._signals.values()):
            if signal.indicator.plugin_id == plugin_id:
                self._live.pop(signal.signal_id, None)
                for frozen in signal.frozen.values():
                    self._pins.pop(frozen.snapshot_id, None)
        for table in (self._ledgers, self._items, self._cache, self._reads, self._baselines, self._signals, self._archives, self._approved,
                      self._events, self._references):
            for key in list(table):
                if key[0] == plugin_id:
                    del table[key]
        self._persistent.difference_update({k for k in self._persistent if k[0] == plugin_id})
        self._dependencies.pop(plugin_id, None)
        self._series_dependencies.pop(plugin_id, None)
        tasks = self.services.remove(plugin_id)
        tasks.extend(self.scanners.remove(plugin_id))
        tasks.extend(task for task, (owner, _) in self._running.items() if owner == plugin_id)
        for task in set(tasks):
            if not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _epoch(item) -> str:
        if not item.configuration.get("credentials"):
            return ""
        return credential_epoch(series_source_id(item.plugin_id, item.id, getattr(item, "isolation_id", None)))

    async def catalog(self) -> list[dict]:
        return (await self.discovery())[0]

    async def discovery(self) -> tuple[list[dict], list[dict]]:
        if not self._items:
            return [], []
        async with self.review_lock:
            accepted = (await asyncio.to_thread(self.decisions.accepted) if self.decisions else set()) - self._denied
            snapshot = await asyncio.to_thread(self._snapshot)
            return self._discovery(snapshot, accepted)

    def _archive_scope(self, key, snapshot):
        if not self.decisions:
            return None
        return scope(snapshot, [key[0]], {
            "archive": self._archives[key]["sha256"], "id": key[1],
            "dependencies": self._dependencies.get(key[0], []),
        })

    async def persist(self, scopes, remember, snapshot):
        if remember and not all(scopes):
            raise ExtensionError("INVALID_TARGET")
        scopes = [s for s in scopes if s]
        if not scopes or (not remember and not self.decisions.path.exists()):
            return
        try:
            await asyncio.to_thread(self.decisions.change, scopes, remember=remember, revision=snapshot["revision"])
        except (OSError, ValueError, PlatformSecurityError) as exc:
            if not remember:
                self._denied.update(s[0] for s in scopes)
            raise ExtensionError("APPROVAL_STORAGE") from exc
        if remember:
            self._denied.difference_update(s[0] for s in scopes)

    def _discovery(self, snapshot, accepted):
        links = self.services.discover(snapshot)
        self.services.restore(links, snapshot, accepted)
        archive_states = {}
        for key in self._archives:
            decision = self._archive_scope(key, snapshot)
            if decision and decision[0] in accepted and self._current(self._items[key], snapshot):
                if key not in self._approved:
                    self._approved[key] = uuid.uuid4().hex
                    self._persistent.add(key)
            elif key in self._persistent:
                self._persistent.discard(key)
                self._approved.pop(key, None)
            if decision:
                archive_states[key] = key in self._persistent
        result = []
        for item in self._items.values():
            identity = self._current(item, snapshot)
            if identity is None:
                continue
            config = {k: v for k, v in item.configuration.items() if k != "credentials"}
            key = (item.plugin_id, item.id)
            extra = {}
            if item.kind in PRESENTATION_KINDS or item.kind == WORKSPACE:
                if not self._reference_current(item, snapshot):
                    continue
                extra["viewKey"] = self._references[key][0]
                if item.kind == EVENT_SOURCE and key in self._approved:
                    extra["approvalId"] = self._approved[key]
            if archive := self._archives.get(key):
                extra["archive"] = {**archive, "approved": key in self._approved}
                if key in archive_states:
                    extra["archive"]["remembered"] = archive_states[key]
            signal = self._signals.get(key)
            if signal and self._valid(signal, snapshot):
                extra["signalId"] = signal.signal_id
                if signal.indicator is signal.source:
                    extra["candleSnapshot"] = signal.frozen["candles"].snapshot_id
                approval = self._approval(signal)
                if approval and signal.frozen:
                    extra["history"] = [
                        {"asset": asset, "snapshotId": frozen.snapshot_id, "approvalId": approval}
                        for asset, frozen in signal.frozen.items()
                    ]
            modes = ["live", *(["alert"] if "signalId" in extra and signal.alertable else []),
                     *(["replay", "backtest"] if "history" in extra or "candleSnapshot" in extra else [])]
            if item.kind in PRESENTATION_KINDS:
                source = item
                for field in ("target", "source"):
                    if field in source.configuration:
                        source = self._items[item.plugin_id, source.configuration[field]]
                if source.kind == EVENT_SOURCE:
                    modes = ["live", "replay"] if (item.plugin_id, source.id) in self._approved else []
            visible = self.services.project(links, item, {
                "pluginId": item.plugin_id, "id": item.id, "kind": item.kind,
                "identity": identity, "entryId": item.entrypoint_id, "instanceId": item.instance,
                "credentialRevision": self._epoch(item), "configuration": config,
                "modes": modes, **extra,
            })
            if visible is not None:
                result.append(visible)
        return result, self.services.reviews(links)

    def _reference_current(self, item, snapshot):
        ref = self._references.get((item.plugin_id, item.id))
        return ref is not None and all(self._dependency_current(dep, snapshot) for dep in ref[1])

    def _valid(self, signal, snapshot):
        if signal.link:
            link = signal.link
            key = signal.source.plugin_id, signal.source.id
            if (self.services.links.get(key) is not link or link.token != signal.grant
                    or self._epoch(link.source) != link.epoch or self._current(link.source, snapshot) is None
                    or any((snapshot.get(k) or {}).get("pluginId") in (key[0], link.source.plugin_id)
                           for k in ("marketplaceTrial", "localTrial"))):
                return False
        return (self._live.get(signal.signal_id) is signal
                and self._current(signal.source, snapshot) is not None
                and self._current(signal.indicator, snapshot) is not None
                and all(self._dependency_current(dep, snapshot) for dep in signal.dependencies))

    async def review_history(self, body: dict) -> dict:
        async with self.review_lock:
            return await self._review_history(body)

    async def _review_history(self, body):
        remember = body.get("remember", False)
        if (type(remember) is not bool or (remember and body.get("approved") is not True)
                or set(body) - {"remember"} != {"pluginId", "id", "instanceId", "sha256", "approved"}
                or type(body["approved"]) is not bool
                or not all(isinstance(body[k], str) for k in ("pluginId", "id", "instanceId", "sha256"))):
            raise ExtensionError("INVALID_TARGET")
        key = body["pluginId"], body["id"]
        archive = self._archives.get(key)
        source = self._items.get(key)
        if not archive or body["sha256"] != archive["sha256"]:
            raise ExtensionError("EVIDENCE_REQUIRED")
        if source is None or source.instance != body["instanceId"]:
            raise ExtensionError("ACTIVATION_CHANGED")
        snapshot = await asyncio.to_thread(self._snapshot)
        if self._current(source, snapshot) is None or self._items.get(key) is not source:
            raise ExtensionError("ACTIVATION_CHANGED")
        if any((snapshot.get(t) or {}).get("pluginId") == key[0] for t in ("localTrial", "marketplaceTrial")):
            raise ExtensionError("ACTIVATION_CHANGED")
        choice = self._archive_scope(key, snapshot)
        if body["approved"]:
            if key not in self._approved:
                await self.persist([choice], remember, snapshot)
                await self._check(source, self._epoch(source))
                self._approved[key] = uuid.uuid4().hex
                if remember:
                    self._persistent.add(key)
        else:
            self._approved.pop(key, None)
            self._persistent.discard(key)
            await self.persist([choice], False, snapshot)
        return {"approved": key in self._approved}

    async def replay(self, training, body: dict):
        from .replay import replay_values

        return await self._history_call(replay_values, training, body)

    async def events(self, training, body: dict):
        return await self._history_call(read_events, training, body)

    async def _history_call(self, operation, training, body):
        if self._history_pending >= MAX_PENDING:
            raise ExtensionError("BUSY")
        self._history_pending += 1
        try:
            async with asyncio.timeout(CALL_TIMEOUT_SECONDS), self._history_slots:
                return await operation(self, training, body)
        except TimeoutError as exc:
            raise ExtensionError("TIMEOUT") from exc
        finally:
            self._history_pending -= 1

    async def activation_snapshot(self):
        return await asyncio.to_thread(self._snapshot)

    def prepare(self, pin: str, market: dict, start: int, end: int, *,
                approval: str | None = None, snapshot=None) -> FrozenSignal:
        """Admission on a host worker, before execution. No store calls from the evaluator."""
        signal = self._pins.get(pin) if isinstance(pin, str) else None
        if signal is None or not signal.frozen:
            raise ExtensionError("EVIDENCE_REQUIRED")
        if snapshot is None:
            snapshot = self._snapshot()
        if signal.indicator is signal.source:
            # Only BAR research can consume this inert recipe. The archive
            # replay endpoint requires approval and never accepts supplied bars.
            if approval is not None or not self._valid(signal, snapshot):
                raise ExtensionError("EVIDENCE_REQUIRED")
            return signal.frozen["candles"]
        accepted = self._approval(signal)
        if not accepted or (approval is not None and accepted != approval):
            raise ExtensionError("EVIDENCE_REQUIRED")
        if not self._valid(signal, snapshot):
            raise ExtensionError("ACTIVATION_CHANGED")
        asset = market_asset(signal.source.configuration, market)
        frozen = signal.frozen.get(asset)
        if frozen is None or frozen.snapshot_id != pin:
            raise ExtensionError("NO_COVERAGE")
        frozen.timeline.require_coverage(start, end)
        return frozen

    async def validate_alert_pins(self, fields):
        """Check a save without fetching data or binding a provisional activation."""
        snapshot = await asyncio.to_thread(self._snapshot)
        provisional = {(snapshot.get(k) or {}).get("pluginId") for k in ("localTrial", "marketplaceTrial")}
        for field in fields:
            signal = self._live.get(field.removeprefix("ext:"))
            if signal is None or not signal.alertable or signal.source.plugin_id in provisional or not self._valid(signal, snapshot):
                raise ExtensionError("ACTIVATION_CHANGED")

    def candle_lookback(self, ids):
        return max((signal.indicator.configuration["input"]["window"]["length"] for k in ids
                    if (signal := self._live.get(k)) and signal.indicator is signal.source), default=0)

    async def alert_read(self, signal_ids, market: dict, at_ms: int, prior_ms: int | None, *, bars=None):
        """Resolve one rule against a consistent set of activations and credential epochs."""
        if not 1 <= len(signal_ids) <= 3:
            raise ExtensionError("INVALID_TARGET")
        snapshot = await asyncio.to_thread(self._snapshot)
        batch = []
        for key in signal_ids:
            signal = self._live.get(key)
            if signal is None or not signal.alertable or not self._valid(signal, snapshot):
                raise ExtensionError("ACTIVATION_CHANGED")
            batch.append((signal, signal.grant or self._epoch(signal.source)))
        async def acquire(signal, epoch):
            if signal.indicator is signal.source:
                from .candles import alert_values

                return alert_values(signal.indicator.configuration["input"], bars, at_ms, prior_ms)
            return await self._series(signal.source, market, epoch)

        try:
            results = await asyncio.gather(*(
                acquire(signal, epoch) for signal, epoch in batch
            ), return_exceptions=True)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ExtensionError("ACTIVATION_CHANGED") from None
        snapshot = await asyncio.to_thread(self._snapshot)
        current, previous, scope = {}, {}, []
        for (signal, epoch), result in zip(batch, results):
            if not self._valid(signal, snapshot) or epoch != (signal.grant or self._epoch(signal.source)):
                raise ExtensionError("ACTIVATION_CHANGED")
            if isinstance(result, ExtensionError):
                raise result
            if isinstance(result, BaseException):
                raise ExtensionError("SERVICE_UNAVAILABLE")
            if signal.indicator is signal.source:
                current[signal.signal_id], last = result
                if prior_ms is not None:
                    previous[signal.signal_id] = last
                scope.append((signal.signal_id, signal.source.instance, epoch))
                continue
            index = Timeline.build(result["observations"], signal.indicator.configuration["input"])
            current[signal.signal_id] = index.at(at_ms, at_ms).value
            if prior_ms is not None and 0 <= prior_ms < at_ms:
                previous[signal.signal_id] = index.at(prior_ms, at_ms).value
            scope.append((signal.signal_id, signal.source.instance, epoch))
        return current, previous, tuple(scope)

    async def _check(self, item, epoch):
        snapshot = await asyncio.to_thread(self._snapshot)
        if item.kind == SERIES_IMPORT:
            self.services.require(item, snapshot, epoch)
            return
        if (self._items.get((item.plugin_id, item.id)) is not item
                or (item.kind in PRESENTATION_KINDS and not self._reference_current(item, snapshot))
                or self._current(item, snapshot) is None or epoch != self._epoch(item)):
            raise ExtensionError("ACTIVATION_CHANGED")

    def _start(self, item, payload, *, page=None):
        owner = (item.plugin_id, item.instance)
        if (len(self._running) >= MAX_PENDING
                or sum(value == owner for value in self._running.values()) >= MAX_CONCURRENT):
            raise ExtensionError("BUSY")

        async def work():
            try:
                async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                    if page:
                        epoch, start, end, cutoff, baseline = page

                        async def invoke(request):
                            await self._check(item, epoch)
                            return await self._invoke(item, request)

                        return await paging.collect(invoke, item.configuration, payload["asset"],
                                                    start, end, cutoff, baseline)
                    return await self._invoke(item, payload)
            except ExtensionError:
                raise
            except TimeoutError as exc:
                raise ExtensionError("TIMEOUT") from exc
            except Exception as exc:
                # A sidecar error may contain upstream text or private data.
                raise ExtensionError("SERVICE_UNAVAILABLE") from exc
            finally:
                self._running.pop(asyncio.current_task(), None)

        task = asyncio.create_task(work())
        self._running[task] = owner
        # A cancelled task may never have entered work().
        task.add_done_callback(lambda done: self._running.pop(done, None))
        return task

    async def _series(self, item, market, epoch, requested=None):
        if item.kind == SERIES_IMPORT:
            return await self.services.read(item, market, epoch)
        config = item.configuration
        asset = market_asset(config, market)
        key = (item.plugin_id, item.id, item.instance, epoch, asset)
        page = None
        if "paging" in config:
            cutoff = self._now_ms()
            start, end = paging.bounds(config["paging"], requested, cutoff)
            if requested is not None:
                key += (start, end)
            page = (epoch, start, end, cutoff, self._baselines.get(key))
        cached = self._cache.get(key)
        if cached is not None:
            expires, result = cached
            if self._seconds() < expires:
                self._cache.move_to_end(key)
                return result
            del self._cache[key]
        read = self._reads.get(key)
        if read is None:
            read = _Read(self._start(item, {"operation": "series.read", "asset": asset}, page=page))
            self._reads[key] = read
        if read.waiters >= MAX_PENDING:
            raise ExtensionError("BUSY")
        read.waiters += 1
        try:
            reply = await asyncio.shield(read.task)
            await self._check(item, epoch)
            cached = self._cache.get(key)
            if cached is not None:
                return cached[1]
            now = self._now_ms()
            if isinstance(reply, paging.PageSet):
                result = {"asset": asset, "observedAtMs": now, "observations": reply.observations,
                          "paging": {"pages": reply.pages, "incremental": reply.incremental,
                                     "endMs": reply.end_ms}}
                if config["paging"]["incremental"] and requested is None:
                    self._baselines[key] = reply
                    self._baselines.move_to_end(key)
                    while len(self._baselines) > MAX_CACHE_ENTRIES:
                        self._baselines.popitem(last=False)
            else:
                rows = observations(reply, config, now)
                result = {"asset": asset, "observedAtMs": now, "observations": rows}
            self._cache[key] = (self._seconds() + config["cacheTtlSeconds"], result)
            while len(self._cache) > MAX_CACHE_ENTRIES:
                self._cache.popitem(last=False)
            return result
        finally:
            read.waiters -= 1
            if not read.waiters:
                if self._reads.get(key) is read:
                    del self._reads[key]
                if not read.task.done():
                    read.task.cancel()
                await asyncio.gather(read.task, return_exceptions=True)

    async def query(self, body: dict) -> dict:
        # Instance ids are fresh even for a restart at the same digest and
        # generation. The store is also checked on both sides of every read.
        target = {"pluginId", "id", "instanceId", "credentialRevision", "mode"}
        if not all(isinstance(body.get(key), str) for key in target):
            raise ExtensionError("INVALID_TARGET")
        if body["mode"] != "live":
            raise ExtensionError("MODE_UNSUPPORTED")
        item = self._items.get((body["pluginId"], body["id"]))
        if item is None or item.instance != body["instanceId"]:
            raise ExtensionError("ACTIVATION_CHANGED")
        epoch = body["credentialRevision"]
        await self._check(item, epoch)
        try:
            if item.kind in (SERIES_PROVIDER, SERIES_IMPORT) and set(body) == target | {"market", "panelId"}:
                result = await heatmap_cell(self, item, body, epoch)
            elif (item.kind == SERIES_PROVIDER and "paging" in item.configuration
                  and set(body) == target | {"market", "range"} and isinstance(body["range"], dict)):
                result = await self._series(item, body["market"], epoch, body["range"])
            elif item.kind in (SERIES_PROVIDER, SERIES_IMPORT):
                if set(body) != target | {"market"}:
                    raise ExtensionError("INVALID_MARKET")
                result = await self._series(item, body["market"], epoch)
            elif item.kind == INDICATOR and item.configuration["input"]["type"] == "bars":
                if set(body) != target | {"bars", "params"}:
                    raise ExtensionError("INVALID_INPUT")
                payload = bar_request(item.configuration, body["bars"], body["params"])
                result = bar_outputs(item.configuration, payload, await self._start(item, payload))
            elif item.kind == INDICATOR:
                # Declarative projections have no sidecar call. A renderer
                # reads their declared series once and aligns it to local bars.
                if item.configuration["input"]["type"] != "close" or set(body) != target | {"close", "params"}:
                    raise ExtensionError("INVALID_INPUT")
                payload = calculation(item.configuration, body["close"], body["params"])
                reply = await self._start(item, payload)
                result = {"values": values(reply, len(payload["close"]))}
            else:
                raise ExtensionError("INVALID_TARGET")
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ExtensionError("ACTIVATION_CHANGED") from None
        await self._check(item, epoch)
        return {"id": item.id, "instanceId": item.instance, "result": result}
