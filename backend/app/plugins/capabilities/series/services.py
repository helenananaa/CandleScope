"""Host-only, single-hop sharing of approved live observations (ADR-PLUGIN-003)."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from candlescope_plugin_sdk.unified.diagnostics import resolve_offer
from candlescope_plugin_sdk.unified.manifest import (
    INDICATOR,
    MENU_ITEM,
    METHOD,
    METHOD_USE,
    PANEL,
    SERIES_EXPORT,
    SERIES_IMPORT,
    SERIES_PROVIDER,
    WORKSPACE,
)
from candlescope_plugin_sdk.unified.services import imported_series

from app.plugins.lifecycle.remembered import scope

from .contract import ExtensionError, market_asset
from .methods import MethodState
from .signals import compile_shared, shared_catalog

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
    remembered: bool | None = None
    jobs: set = field(default_factory=set)
    methods: MethodState = field(default_factory=MethodState)

    def wire(self):
        return {**self.details, "reviewId": self.review_id, "approved": bool(self.token),
                **({"remembered": self.remembered} if self.remembered is not None else {})}

    def revoke(self):
        self.token = ""
        self.remembered = None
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
            self.owner._unpublish(link)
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
            candidate = offer if kind == METHOD else host._items.get((c["provider"], offer.configuration["source"]))
            if (candidate and candidate.instance == offer.instance
                    and (kind == METHOD or candidate.kind == SERIES_PROVIDER)
                    and host._current(candidate, snapshot) == provider):
                protocol, reason = resolve_offer(
                    item.plugin_id, c, provider["version"], offer.configuration, candidate.configuration,
                )
                if reason is None and "history" in c.get("additionalModes", ()):
                    ledgers = host._ledgers.get((c["provider"], candidate.id), {})
                    if not any(b["asset"] in ledgers for b in c["bindings"]):
                        reason = "SERVICE_SCOPE"
                if reason is None:
                    source = candidate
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
        """Expose an approved native projection under the consumer's own stable ID."""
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
        if item.kind == SERIES_IMPORT:
            archive = shared_catalog(self.owner, link)
            if archive:
                wire["archive"] = archive
            wire["kind"] = SERIES_PROVIDER
            wire["configuration"] = {
                **imported_series(item.configuration),
                "cacheTtlSeconds": link.source.configuration["cacheTtlSeconds"],
            }
        return wire

    def _scope(self, link, snapshot):
        c = link.request.configuration
        if (not self.owner.decisions or not link.source or link.epoch or link.source.configuration.get("credentials")
                or c["mode"] not in ("query", "live")):
            return None
        parties = [link.request.plugin_id, c["provider"]]
        return scope(snapshot, parties, {
            "service": link.details,
            "dependencies": [self.owner._dependencies.get(pid, []) for pid in parties],
        })

    def restore(self, links, snapshot, accepted):
        for link in links.values():
            choice = self._scope(link, snapshot)
            if choice and choice[0] in accepted:
                if not link.token:
                    link.token = uuid.uuid4().hex
                    link.review_id = uuid.uuid4().hex
                    link.remembered = True
                    self.owner._publish(compile_shared(self.owner, link))
            elif link.remembered:
                self.owner._unpublish(link)
                link.revoke()
            if choice and link.remembered is None:
                link.remembered = False

    def _checked(self, body, snapshot, approving):
        keys = {"pluginId", "id", "reviewId"}
        if (not isinstance(body, dict) or set(body) - {"additionalModes"} != keys
                or not all(isinstance(body[k], str) and 0 < len(body[k]) <= 128 for k in keys)):
            raise ExtensionError("INVALID_TARGET")
        item = self.owner._items.get((body["pluginId"], body["id"]))
        if not item or item.kind not in (SERIES_IMPORT, METHOD_USE):
            raise ExtensionError("ACTIVATION_CHANGED")
        link = self._resolve(item, snapshot)
        if not link or link.review_id != body["reviewId"]:
            raise ExtensionError("ACTIVATION_CHANGED")
        if link.details["reason"]:
            raise ExtensionError(link.details["reason"])
        if approving and body.get("additionalModes") != item.configuration.get("additionalModes"):
            raise ExtensionError("SERVICE_SCOPE")
        return link

    async def review(self, body):
        async with self.owner.review_lock:
            return await self._review(body)

    async def _review(self, body):
        approved, remember = body.get("approved"), body.get("remember", False)
        if type(approved) is not bool or type(remember) is not bool or (remember and not approved):
            raise ExtensionError("INVALID_TARGET")
        request = {k: v for k, v in body.items() if k not in ("approved", "remember")}
        group = "items" in request
        entries = request.get("items") if group else [request]
        if group and (set(request) != {"items"} or not isinstance(entries, list) or not 1 <= len(entries) <= 16):
            raise ExtensionError("INVALID_TARGET")
        snapshot = await asyncio.to_thread(self.owner._snapshot)
        links = [self._checked(entry, snapshot, approved) for entry in entries]
        if group and (len(set(links)) != len(links) or len({link.request.plugin_id for link in links}) != 1
                      or any(link.request.configuration["mode"] not in ("live", "query")
                             or bool(link.token) == approved for link in links)):
            raise ExtensionError("INVALID_TARGET")
        choices = [self._scope(link, snapshot) for link in links]
        if approved:
            if not group and links[0].token:
                return {"approved": True}
            await self.owner.persist(choices, remember, snapshot)
            fresh = await asyncio.to_thread(self.owner._snapshot)
            if [self._checked(entry, fresh, True) for entry in entries] != links:
                raise ExtensionError("ACTIVATION_CHANGED")
            for link in links:
                link.token = uuid.uuid4().hex
                link.review_id = uuid.uuid4().hex
                link.remembered = remember if link.remembered is not None else None
                self.owner._publish(compile_shared(self.owner, link))
        else:
            for link in links:
                self.owner._unpublish(link)
                link.revoke()
            jobs = [job for link in links for job in link.jobs]
            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)
            await self.owner.persist(choices, False, snapshot)
        return {"approved": approved}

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
