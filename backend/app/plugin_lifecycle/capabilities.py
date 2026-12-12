"""Capabilities a unified sidecar uses through the host (ADR-PLUGIN-001 P3).

A ``hostApiVersion`` 2 package that the user approved with its capabilities
gets capability handles when one of its sidecar entries starts. The sidecar
spends them in ``host.call`` requests, which the host accepts only while one of
the entry's contributions is being invoked, and dispatches through the same
broker policy, HTTPS gateway and credential injector that Platform v2 uses.

A handle is effective only while the activation that minted it still runs:
the same package digest and generation, the entry still current. Disabling,
uninstalling or upgrading writes a new generation, so every handle it minted
stops working; stopping the entry also revokes them.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable
from uuid import uuid4

from candlescope_plugin_sdk.platform_v2 import (
    CapabilityGrant,
    HostCallRequest,
    RequestContext,
)

from app.plugin_gateway_v2.adapters import network_request_policy
from app.plugin_gateway_v2.credentials import ProviderCredentialInjector
from app.plugin_gateway_v2.network import HostHttpGateway
from app.plugin_host.errors import PlatformHostRequestError
from app.plugin_security_v2.audit import AuditLog
from app.plugin_security_v2.capabilities import (
    CapabilityBroker,
    CapabilityHandleAuthority,
)
from app.plugin_security_v2.errors import PlatformSecurityError
from app.plugin_security_v2.grants import EffectiveGrant

# Unified permission ids and the broker permissions they grant.
HOST_PERMISSIONS = {"network.connect/1": "network.connect", "secrets.use/1": "secrets.use"}
# Leases record a publisher; local unified approvals have one of their own, so a
# Platform v2 grant can never satisfy a unified lease or the other way round.
PUBLISHER = "candlescope.unified-local"


class UnifiedCapabilities:
    """The host side of capability calls for every unified sidecar entry."""

    def __init__(
        self,
        audit_log: AuditLog,
        current: Callable[[str, str, int], bool],
        *,
        network_resolver=None,
        network_transport=None,
    ) -> None:
        # current(plugin_id, package_sha256, generation): that activation runs.
        self.current = current
        self.authority = CapabilityHandleAuthority(
            audit_log, default_ttl_seconds=86_400.0, grant_store=self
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
        self.broker.register(network_request_policy(self.network))
        self.authority.add_revocation_listener(self._revoked)

    def _revoked(self, leases, reason) -> None:
        self.network.revoke_leases(leases, reason)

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
        """CapabilityHandleAuthority's grant check: the minting activation runs."""
        return publisher_identity == PUBLISHER and self.current(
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
            item.id for item in manifest.contributions if item.entry_id == entry_id
        )
        # Version 2 entries with contributions get request contexts even when
        # they hold no handle; version 1 entries keep their protocol unchanged.
        if manifest.host_api_version < 2 or not contributions:
            return None
        return EntryCapabilities(
            self, manifest.id, identity, entry_id, instance_id, requests, contributions
        )

    def close(self) -> None:
        self.authority.remove_revocation_listener(self._revoked)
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
        self.contexts: set[RequestContext] = set()
        self.in_flight: set[RequestContext] = set()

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
        return [item.to_wire() for item in grants]

    @contextmanager
    def invocation(self, contribution_id: str):
        """A request context that host calls must carry while it lasts."""
        context = RequestContext(
            contribution_id=contribution_id,
            user_action=False,
            generation=self.identity.generation,
            trace_id=f"unified:{uuid4().hex}",
        )
        self.contexts.add(context)
        try:
            yield context
        finally:
            self.contexts.discard(context)

    async def handle(self, call: HostCallRequest) -> dict[str, Any]:
        context = call.request_context
        if context not in self.contexts:
            raise PlatformHostRequestError(
                "CAPABILITY_HANDLE_INVALID",
                "host calls are accepted only during a contribution invocation",
            )
        if context in self.in_flight:
            raise PlatformHostRequestError(
                "CAPABILITY_HANDLE_INVALID",
                "one host call at a time per invocation",
            )
        grant = self.grants.get(call.capability_handle)
        if grant is None:
            raise PlatformHostRequestError(
                "CAPABILITY_HANDLE_INVALID", "unknown capability handle"
            )
        self.in_flight.add(context)
        try:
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
            self.in_flight.discard(context)

    def revoke(self) -> None:
        self.contexts.clear()
        self.grants = {}
        self.owner.authority.revoke_instance(
            self.plugin_id, self.entry_id, self.instance_id, self.identity.generation
        )
