"""An index derived from live entries. No registry files or extra executors."""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass

from candlescope_plugin_sdk.unified.manifest import INDICATOR, SERIES_PROVIDER

from app.data_sources.credentials import credential_epoch
from app.data_sources.registry import series_source_id

from .contract import ExtensionError, calculation, market_asset, observations, values

MAX_CONCURRENT = 4
MAX_PENDING = 64
MAX_CACHE_ENTRIES = 32
CALL_TIMEOUT_SECONDS = 8


@dataclass
class _Read:
    task: asyncio.Task
    waiters: int = 0


class ExtensionRuntime:
    def __init__(self, invoke, current, snapshot):
        self._invoke = invoke
        self._current = current
        self._snapshot = snapshot
        self._items = {}
        self._cache = OrderedDict()
        self._reads: dict[tuple, _Read] = {}
        self._running: dict[asyncio.Task, tuple[str, str]] = {}

    def register(self, contributions):
        for item in contributions:
            if item.kind in (SERIES_PROVIDER, INDICATOR):
                self._items[item.plugin_id, item.id] = item

    async def remove(self, plugin_id):
        # Stop accepting work before the first await. No obsolete task may
        # refill the cache after a new instance has taken over.
        for table in (self._items, self._cache, self._reads):
            for key in list(table):
                if key[0] == plugin_id:
                    del table[key]
        tasks = [task for task, (owner, _) in self._running.items() if owner == plugin_id]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _epoch(item) -> str:
        if not item.configuration.get("credentials"):
            return ""
        return credential_epoch(series_source_id(item.plugin_id, item.id, getattr(item, "isolation_id", None)))

    async def catalog(self) -> list[dict]:
        if not self._items:
            return []
        snapshot = await asyncio.to_thread(self._snapshot)
        result = []
        for item in self._items.values():
            identity = self._current(item, snapshot)
            if identity is None:
                continue
            config = {k: v for k, v in item.configuration.items() if k != "credentials"}
            result.append({
                "pluginId": item.plugin_id, "id": item.id, "kind": item.kind,
                "identity": identity, "entryId": item.entrypoint_id, "instanceId": item.instance,
                "credentialRevision": self._epoch(item), "configuration": config,
                "modes": ["live"],
            })
        return result

    async def _check(self, item, epoch):
        snapshot = await asyncio.to_thread(self._snapshot)
        if (self._items.get((item.plugin_id, item.id)) is not item
                or self._current(item, snapshot) is None or epoch != self._epoch(item)):
            raise ExtensionError("ACTIVATION_CHANGED")

    def _start(self, item, payload):
        owner = (item.plugin_id, item.instance)
        if (len(self._running) >= MAX_PENDING
                or sum(value == owner for value in self._running.values()) >= MAX_CONCURRENT):
            raise ExtensionError("BUSY")

        async def work():
            try:
                async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                    return await self._invoke(item, payload)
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

    async def _series(self, item, market, epoch):
        config = item.configuration
        asset = market_asset(config, market)
        key = (item.plugin_id, item.id, item.instance, epoch, asset)
        cached = self._cache.get(key)
        if cached is not None:
            expires, result = cached
            if time.monotonic() < expires:
                self._cache.move_to_end(key)
                return result
            del self._cache[key]
        read = self._reads.get(key)
        if read is None:
            read = _Read(self._start(item, {"operation": "series.read", "asset": asset}))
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
            now = time.time_ns() // 1_000_000
            rows = observations(reply, config, now)
            result = {"asset": asset, "observedAtMs": now, "observations": rows}
            self._cache[key] = (time.monotonic() + config["cacheTtlSeconds"], result)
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
            if item.kind == SERIES_PROVIDER:
                if set(body) != target | {"market"}:
                    raise ExtensionError("INVALID_MARKET")
                result = await self._series(item, body["market"], epoch)
            else:
                # Declarative projections have no sidecar call. A renderer
                # reads their declared series once and aligns it to local bars.
                if item.configuration["input"]["type"] != "close" or set(body) != target | {"close", "params"}:
                    raise ExtensionError("INVALID_INPUT")
                payload = calculation(item.configuration, body["close"], body["params"])
                reply = await self._start(item, payload)
                result = {"values": values(reply, len(payload["close"]))}
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ExtensionError("ACTIVATION_CHANGED") from None
        await self._check(item, epoch)
        return {"id": item.id, "instanceId": item.instance, "result": result}
