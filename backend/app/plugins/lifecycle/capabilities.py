"""Capabilities a unified sidecar uses through the host (ADR-PLUGIN-001 P3).

A ``hostApiVersion`` 2 package that the user approved with its capabilities
gets capability handles when one of its sidecar entries starts. The sidecar
spends them in ``host.call`` requests, which the host accepts only while one of
the entry's contributions is being invoked, and dispatches through the same
broker policy, HTTPS gateway and credential injector that Platform v2 uses.

A handle is spent only while the activation that minted it is the package's
current one (same digest and generation, entry still running). Once a disable,
uninstall or upgrade commits, only stream.close invocations may still spend it,
while the old sidecar runs; the drain first cancels the host calls of every
other invocation, and stopping the entry revokes the handles. While the
activation runs its handles are renewed, since the sidecar receives them only
when it activates.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable
from uuid import uuid4

from candlescope_plugin_sdk.platform_v2 import (
    CapabilityGrant,
    HostCallRequest,
    RequestContext,
)
from candlescope_plugin_sdk.unified.manifest import DECLARATIVE_KINDS

from app.plugins.capabilities.gateway.adapters import (
    NETWORK_CALLS_PER_MINUTE,
    network_request_policy,
)
from app.plugins.capabilities.gateway.credentials import ProviderCredentialInjector
from app.plugins.capabilities.gateway.network import HostHttpGateway
from app.plugins.capabilities.gateway.market_socket import MarketGateway
from app.plugins.host.errors import PlatformHostRequestError
from app.plugins.security.audit import AuditLog
from app.plugins.security.capabilities import (
    CapabilityBroker,
    CapabilityHandleAuthority,
)
from app.plugins.security.errors import PlatformSecurityError
from app.plugins.security.grants import EffectiveGrant

from .host_capabilities import HOST_PERMISSIONS

# Leases record a publisher; local unified approvals have one of their own, so a
# Platform v2 grant can never satisfy a unified lease or the other way round.
PUBLISHER = "candlescope.unified-local"
# Leases last a day (the authority's limit) and are renewed every hour.
HANDLE_TTL_SECONDS = 86_400.0
RENEW_SECONDS = 3_600.0
RENEW_RETRY_SECONDS = 600.0
# Each renewal starts a new activation quota period, sized so that the
# per-minute rate, not the period's budget, bounds sustained traffic.
CALLS_PER_PERIOD = NETWORK_CALLS_PER_MINUTE * int(RENEW_SECONDS // 60)

logger = logging.getLogger(__name__)


class UnifiedCapabilities:
    """The host side of capability calls for every unified sidecar entry."""

    def __init__(
        self,
        audit_log: AuditLog,
        *,
        current: Callable[[str, str, int, dict], bool],
        alive: Callable[[str, str, int], bool],
        snapshot: Callable[[], dict],
        network_resolver=None,
        network_transport=None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # current(plugin_id, package_sha256, generation, snapshot): that
        # activation runs and is the package's current one in this store
        # snapshot. alive(...): its sidecar still runs. snapshot(): reads the
        # package store (it may wait on the store lock, so never on the loop).
        self.current = current
        self.alive = alive
        self.snapshot = snapshot
        self.authority = CapabilityHandleAuthority(
            audit_log,
            default_ttl_seconds=HANDLE_TTL_SECONDS,
            grant_store=self,
            clock=clock,
        )
        self.broker = CapabilityBroker(self.authority, audit_log)
        options = {}
        if network_resolver is not None:
            options["resolver"] = network_resolver
        if network_transport is not None:
            options["transport"] = network_transport
        self.network = HostHttpGateway(
            audit_log,
            credentials=ProviderCredentialInjector(
                sibling_lease=self.authority.sibling_lease
            ),
            **options,
        )
        self.broker.register(
            network_request_policy(
                self.network, max_calls_per_activation=CALLS_PER_PERIOD
            )
        )
        self.market = MarketGateway(resolver=network_resolver, clock=clock, audit=audit_log)
        for policy in self.market.policies(CALLS_PER_PERIOD):
            self.broker.register(policy)
        self.authority.add_revocation_listener(self._revoked)

    def _revoked(self, leases, reason) -> None:
        self.network.revoke_leases(leases, reason)
        self.market.revoke(leases)

    def is_effective_binding(
        self,
        *,
        plugin_id: str,
        permission_id: str,
        scope: dict[str, Any],
        bundle_sha256: str,
        publisher_identity: str,
        confirmation_version: int,
    ) -> bool:
        """CapabilityHandleAuthority's grant check: the minting activation still
        runs. Whether it may spend them now is EntryCapabilities.handle's check."""
        return publisher_identity == PUBLISHER and self.alive(
            plugin_id, bundle_sha256, confirmation_version
        )

    def entry(self, manifest, identity, entry_id: str, instance_id: str):
        """The capabilities of one sidecar entry, or None when it has none."""
        requests = {
            HOST_PERMISSIONS[item]: manifest.permission_scope(item) or {}
            for item in manifest.permissions
            if item in HOST_PERMISSIONS
        }
        contributions = tuple(
            item.id for item in manifest.contributions
            if item.entry_id == entry_id and item.kind not in DECLARATIVE_KINDS
        )
        # Version 2 entries with contributions get request contexts even when
        # they hold no handle; version 1 entries keep their protocol unchanged.
        if manifest.host_api_version < 2 or not contributions:
            return None
        if requests.get("network.wss", {}).get("contribution") not in contributions:
            requests.pop("network.wss", None)
        return EntryCapabilities(
            self, manifest.id, identity, entry_id, instance_id, requests, contributions
        )

    def close(self) -> None:
        self.authority.remove_revocation_listener(self._revoked)
        self.market.close()
        self.network.close()


class EntryCapabilities:
    """Handles of one running sidecar entry and the invocations that may spend them."""

    def __init__(
        self, owner, plugin_id, identity, entry_id, instance_id, requests, contributions
    ):
        self.owner = owner
        self.plugin_id = plugin_id
        self.identity = identity
        self.entry_id = entry_id
        self.instance_id = instance_id
        self.requests = requests
        self.contributions = contributions
        self.grants: dict[str, CapabilityGrant] = {}
        # Open invocations, and whether each is a stream.close that drains.
        self.contexts: dict[RequestContext, bool] = {}
        # The host call each invocation is waiting on; it ends with the invocation.
        self.in_flight: dict[RequestContext, asyncio.Task] = {}
        # The request each invocation sent to the sidecar.
        self.invoking: dict[RequestContext, asyncio.Future] = {}
        self.renewal: asyncio.TimerHandle | None = None
        # Set when the package's providers start to drain.
        self.ending = False
        self.require_current_on_close = False

    def mint(self) -> list[dict[str, Any]]:
        """Handles for the activate request; they name only this entry's contributions."""
        if not self.requests:
            return []
        permissions = tuple(
            SimpleNamespace(id=permission, scope=scope)
            for permission, scope in sorted(self.requests.items())
        )
        grants = self.owner.authority.mint_grants(
            manifest=SimpleNamespace(
                plugin=SimpleNamespace(id=self.plugin_id),
                permissions=SimpleNamespace(required=permissions, optional=()),
            ),
            descriptor=SimpleNamespace(
                required_permissions=tuple(item.id for item in permissions),
                contributions=tuple(SimpleNamespace(id=item) for item in self.contributions),
            ),
            entrypoint_id=self.entry_id,
            instance_id=self.instance_id,
            generation=self.identity.generation,
            effective_grants=tuple(
                EffectiveGrant(
                    plugin_id=self.plugin_id,
                    permission_id=item.id,
                    kind="required",
                    scope=item.scope,
                    store_revision=self.identity.generation,
                    bundle_sha256=self.identity.package_sha256,
                    publisher_identity=PUBLISHER,
                    confirmation_version=self.identity.generation,
                )
                for item in permissions
            ),
        )
        self.grants = {item.handle: item for item in grants}
        if self.grants:
            self._schedule_renewal(RENEW_SECONDS)
        return [item.to_wire() for item in grants]

    def _schedule_renewal(self, delay: float) -> None:
        self.renewal = asyncio.get_running_loop().call_later(delay, self.renew)

    def renew(self) -> None:
        """Keep this activation's handles from lapsing while it runs."""
        self.renewal = None
        if not self.grants:
            return
        try:
            if self.owner.authority.renew_instance(
                self.plugin_id,
                self.entry_id,
                self.instance_id,
                self.identity.generation,
            ):
                # The activation quota counts per renewal period, as it counts
                # per handle lifetime in Platform v2.
                self.owner.broker.renew_instance(self.plugin_id, self.instance_id)
        except Exception as exc:  # noqa: BLE001 -- e.g. the audit log is unwritable; try again
            logger.warning("Renewing handles of %s failed: %s", self.plugin_id, exc)
            self._schedule_renewal(RENEW_RETRY_SECONDS)
            return
        self._schedule_renewal(RENEW_SECONDS)

    def _active(self, snapshot) -> bool:
        return self.owner.current(
            self.plugin_id,
            self.identity.package_sha256,
            self.identity.generation,
            snapshot,
        )

    async def end(self) -> None:
        """The package's providers drain: invocations that are not stream closes
        end now, with their host calls, before they reach the network, and give
        back the provider slots stream closes need."""
        self.ending = True
        self.owner.market.end(self.instance_id)
        current = asyncio.current_task()
        tasks = [
            task
            for waiting in (self.in_flight, self.invoking)
            for context, task in waiting.items()
            if not self.contexts.get(context, False) and task is not current
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)

    @contextmanager
    def invocation(self, contribution_id: str, *, closing: bool = False, user_action: bool = False):
        """A request context that host calls must carry while it lasts.

        ``closing`` marks a stream.close: once the activation is no longer the
        package's current one, only such an invocation may still spend the
        handles, while the old sidecar runs.
        """
        context = RequestContext(
            contribution_id=contribution_id,
            user_action=user_action,
            generation=self.identity.generation,
            trace_id=f"unified:{uuid4().hex}",
        )
        self.contexts[context] = closing

        async def active():
            snapshot = await asyncio.to_thread(self.owner.snapshot)
            return context in self.contexts and not self.ending and self._active(snapshot)

        if "network.wss" in self.requests:
            self.owner.market.begin(context, active)
        try:
            yield context
        finally:
            self.owner.market.finish(context)
            self.contexts.pop(context, None)
            self.invoking.pop(context, None)
            task = self.in_flight.pop(context, None)
            if task is not None and task is not asyncio.current_task():
                # The invocation is over: its gateway work is not needed.
                task.cancel()

    async def handle(self, call: HostCallRequest) -> dict[str, Any]:
        context = call.request_context
        if context not in self.contexts:
            raise PlatformHostRequestError(
                "CAPABILITY_HANDLE_INVALID",
                "host calls are accepted only during a contribution invocation",
            )
        task = asyncio.current_task()
        if task is None or context in self.in_flight:
            raise PlatformHostRequestError(
                "CAPABILITY_HANDLE_INVALID",
                "one host call at a time per invocation",
            )
        # Tracked before the first await: an invocation that ends meanwhile
        # cancels this call, which gives back its transport slot.
        self.in_flight[context] = task
        try:
            # The store lock may be held by an installer: read it off the loop.
            snapshot = await asyncio.to_thread(self.owner.snapshot)
            if context not in self.contexts:
                raise PlatformHostRequestError(
                    "CAPABILITY_HANDLE_INVALID",
                    "host calls are accepted only during a contribution invocation",
                )
            if (not self.contexts[context] or self.require_current_on_close) and (
                self.ending or not self._active(snapshot)
            ):
                raise PlatformHostRequestError(
                    "CAPABILITY_HANDLE_INVALID",
                    "the activation changed; only closing streams may use its handles",
                )
            grant = self.grants.get(call.capability_handle)
            if grant is None:
                raise PlatformHostRequestError(
                    "CAPABILITY_HANDLE_INVALID", "unknown capability handle"
                )
            lease = self.owner.authority.validate(
                call,
                grant,
                plugin_id=self.plugin_id,
                entrypoint_id=self.entry_id,
                instance_id=self.instance_id,
                generation=self.identity.generation,
            )
            return await self.owner.broker.handle(call, grant, lease)
        except PlatformSecurityError as exc:
            raise PlatformHostRequestError(
                exc.code,
                exc.message,
                plugin_id=self.plugin_id,
                entrypoint_id=self.entry_id,
                details=dict(exc.details),
            ) from exc
        finally:
            if self.in_flight.get(context) is task:
                del self.in_flight[context]

    def revoke(self) -> None:
        if self.renewal is not None:
            self.renewal.cancel()
            self.renewal = None
        self.contexts.clear()
        current = asyncio.current_task()
        for task in self.in_flight.values():
            if task is not current:
                task.cancel()
        self.in_flight.clear()
        self.grants = {}
        self.owner.broker.revoke_instance(
            SimpleNamespace(plugin_id=self.plugin_id, instance_id=self.instance_id)
        )
        self.owner.authority.revoke_instance(
            self.plugin_id, self.entry_id, self.instance_id, self.identity.generation
        )
