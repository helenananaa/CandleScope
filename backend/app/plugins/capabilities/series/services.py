"""Host-only, single-hop sharing of approved live observations (ADR-PLUGIN-003)."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from candlescope_plugin_sdk.unified.manifest import (
    INDICATOR, MENU_ITEM, METHOD, METHOD_USE, PANEL, SERIES_EXPORT, SERIES_IMPORT, SERIES_PROVIDER, WORKSPACE,
)
from candlescope_plugin_sdk.unified.methods import negotiate
from candlescope_plugin_sdk.unified.services import accepts_series, imported_series

from .contract import ExtensionError, market_asset
from .methods import MethodState

if TYPE_CHECKING:
    from ...lifecycle.providers import ProviderContribution

MAX_SHARED_WAITERS = 64
MAX_LINK_WAITERS = 8


@dataclass(eq=False)
class Link:
    request: ProviderContribution
    source: ProviderContribution | None
    epoch: str
    details: dict
    review_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    token: str = ""
    jobs: set = field(default_factory=set)
    methods: MethodState = field(default_factory=MethodState)

    def wire(self):
        return {**self.details, "reviewId": self.review_id, "approved": bool(self.token)}

    def revoke(self):
        self.token = ""
        self.methods.revoke()
        self.review_id = uuid.uuid4().hex
        for job in tuple(self.jobs):
            if not job.cancelling():
                job.cancel()


def _party(identity, snapshot):
    record = snapshot["plugins"][identity["pluginId"]]
    signer = record.get("localPublisher") or record.get("marketplace") or {}
    return {**identity, "publisherId": signer.get("publisherId"),
            "publisherKeyId": signer.get("publisherKeyId")}


def _local_import(item, items):
    """Follow only the SDK-checked, package-local presentation graph."""
    pid = item.plugin_id
    if item.kind == MENU_ITEM:
        item = items[pid, item.configuration["target"]]
    if item.kind == PANEL:
        item = items[pid, item.configuration["source"]]
    elif item.kind == INDICATOR:
        spec = item.configuration["input"]
        if spec["type"] == "series":
            item = items[pid, spec["source"]]
    return (pid, item.id) if item.kind == SERIES_IMPORT else None


class ServiceLinks:
    """Grants live only while these exact two activations and the source credential live."""

    def __init__(self, owner):
        self.owner = owner
        self.links: dict[tuple[str, str], Link] = {}
        self.waiters = 0

    def _retire(self, key):
        link = self.links.pop(key, None)
        if link is not None:
            link.revoke()
            return tuple(link.jobs)
        return ()

    def remove(self, pid):
        jobs = []
        for key, link in tuple(self.links.items()):
            if pid in (key[0], link.request.configuration["provider"]):
                jobs.extend(self._retire(key))
        return jobs

    def _resolve(self, item, snapshot):
        host = self.owner
        key = item.plugin_id, item.id
        if host._items.get(key) is not item:
            return None
        consumer = host._current(item, snapshot)
        if not consumer or not host._reference_current(item, snapshot):
            self._retire(key)
            return None
        c = item.configuration
        offer = host._items.get((c["provider"], c["service"]))
        provider = None
        source = None
        protocol = None
        reason = "SERVICE_UNAVAILABLE"
        kind = METHOD if item.kind == METHOD_USE else SERIES_EXPORT
        if offer is not None and offer.kind == kind and host._reference_current(offer, snapshot):
            provider = host._current(offer, snapshot)
        if provider:
            if provider["version"] != c["version"]:
                reason = "SERVICE_VERSION"
            elif kind == METHOD:
                protocol, reason = negotiate(item.plugin_id, c, offer.configuration)
                if protocol is not None:
                    source = offer
            else:
                candidate = host._items.get((c["provider"], offer.configuration["source"]))
                if (candidate and candidate.kind == SERIES_PROVIDER and candidate.instance == offer.instance
                        and host._current(candidate, snapshot) == provider):
                    if accepts_series(item.plugin_id, c, offer.configuration, candidate.configuration):
                        reason = None
                        source = candidate
                    else:
                        reason = "SERVICE_SCOPE"
        # A trial may still roll back. It is never a party to a user grant.
        if any((snapshot.get(trial) or {}).get("pluginId") in (item.plugin_id, c["provider"])
               for trial in ("marketplaceTrial", "localTrial")):
            reason, source = "SERVICE_UNAVAILABLE", None
        details = {
            "pluginId": item.plugin_id, "id": item.id, "request": c,
            **({"protocol": protocol} if kind == METHOD else {}),
            "consumer": _party(consumer, snapshot),
            "provider": _party(provider, snapshot) if provider else None,
            "reason": reason,
        }
        epoch = host._epoch(source) if source else ""
        previous = self.links.get(key)
        if (previous and previous.request is item and previous.source is source
                and previous.epoch == epoch and previous.details == details):
            return previous
        self._retire(key)
        link = self.links[key] = Link(item, source, epoch, details)
        return link

    def discover(self, snapshot):
        links = {}
        for key, item in self.owner._items.items():
            if item.kind in (SERIES_IMPORT, METHOD_USE) and (link := self._resolve(item, snapshot)):
                links[key] = link
        return links

    def reviews(self, links):
        """Keep a saved indicator diagnosable without publishing a callable source."""
        if not links:
            return []
        rows = {key: {**link.wire(), "indicators": []} for key, link in links.items()}
        for item in self.owner._items.values():
            if item.kind == INDICATOR:
                row = rows.get(_local_import(item, self.owner._items))
                if row is not None:
                    row["indicators"].append(item.id)
        return list(rows.values())

    def project(self, links, item, wire):
        """Expose a live-only native projection under the consumer's own stable ID."""
        if item.kind in (SERIES_EXPORT, METHOD, METHOD_USE):
            return None
        if item.kind == WORKSPACE:
            return wire
        key = _local_import(item, self.owner._items)
        if key is None:
            return wire
        link = links.get(key)
        if not link or not link.token:
            return None
        wire["credentialRevision"] = link.token
        wire["modes"] = ["live"]
        if item.kind == SERIES_IMPORT:
            wire["kind"] = SERIES_PROVIDER
            wire["configuration"] = {
                **imported_series(item.configuration),
                "cacheTtlSeconds": link.source.configuration["cacheTtlSeconds"],
            }
        return wire

    async def review(self, body):
        if (set(body) != {"pluginId", "id", "reviewId", "approved"} or type(body["approved"]) is not bool
                or not all(isinstance(body[k], str) and 0 < len(body[k]) <= 128 for k in ("pluginId", "id", "reviewId"))):
            raise ExtensionError("INVALID_TARGET")
        snapshot = await asyncio.to_thread(self.owner._snapshot)
        item = self.owner._items.get((body["pluginId"], body["id"]))
        if not item or item.kind not in (SERIES_IMPORT, METHOD_USE):
            raise ExtensionError("ACTIVATION_CHANGED")
        link = self._resolve(item, snapshot)
        if not link or link.review_id != body["reviewId"]:
            raise ExtensionError("ACTIVATION_CHANGED")
        if link.details["reason"]:
            raise ExtensionError(link.details["reason"])
        if body["approved"]:
            if not link.token:
                link.token = uuid.uuid4().hex
                link.review_id = uuid.uuid4().hex
        else:
            link.revoke()
            if link.jobs:
                await asyncio.gather(*tuple(link.jobs), return_exceptions=True)
        return {"approved": body["approved"]}

    def require(self, item, snapshot, token):
        link = self._resolve(item, snapshot)
        if not link:
            raise ExtensionError("ACTIVATION_CHANGED")
        if link.details["reason"]:
            raise ExtensionError(link.details["reason"])
        if not token or token != link.token:
            raise ExtensionError("SERVICE_APPROVAL")
        return link

    async def read(self, item, market, token):
        asset = market_asset(item.configuration, market)
        snapshot = await asyncio.to_thread(self.owner._snapshot)
        link = self.require(item, snapshot, token)
        if self.waiters >= MAX_SHARED_WAITERS or len(link.jobs) >= MAX_LINK_WAITERS:
            raise ExtensionError("BUSY")
        # Cancelling this task releases just the consumer's waiter on the
        # provider cache. Ordinary subscribers to the same read keep it alive.
        task = asyncio.create_task(self.owner._series(link.source, market, link.epoch))
        link.jobs.add(task)
        self.waiters += 1
        try:
            raw = await task
            await self.owner._check(item, token)
            if raw["asset"] != asset:
                raise ExtensionError("INVALID_DATA")
            key = item.configuration["field"]
            return {
                "asset": asset, "observedAtMs": raw["observedAtMs"],
                "observations": [
                    {"eventTimeMs": r["eventTimeMs"], "availableAtMs": r["availableAtMs"],
                     "revision": r["revision"], "values": {key: r["values"][key]}}
                    for r in raw["observations"]
                ],
            }
        finally:
            self.waiters -= 1
            link.jobs.discard(task)
