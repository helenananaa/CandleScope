"""Symbol and market-data providers that unified packages contribute.

ADR-PLUGIN-001 P3. A ``hostApiVersion`` 2 package declares provider
contributions on a sidecar entry. They follow the provider contract of
``plugin_provider_v2/contract.py`` (series identity, credentials and quotas of
ADR-DATA-002 D6a/D6b) and are served by the same ``PluginProviderRuntime`` that
Platform v2 uses; only the way a call reaches the sidecar differs.

Removing a package (disable, uninstall, upgrade) first drains its providers:
new calls are refused, pending ``stream.close`` calls still run with the old
activation's handles, within ``PROVIDER_REMOVAL_GRACE_SECONDS``. Only then are
the entries stopped and their handles revoked.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from app.plugin_core_v2.contracts import validate_network_scope
from app.plugin_core_v2.errors import CorePluginError
from app.plugin_provider_v2.contract import (
    MARKET_PROVIDER_KINDS,
    SYMBOL_PROVIDER_KINDS,
    validate_provider_configuration,
    validate_provider_credential_permissions,
    validate_provider_pairs,
)
from app.plugin_provider_v2.runtime import PluginProviderRuntime

from .capabilities import HOST_PERMISSIONS
from .store import LifecycleError

logger = logging.getLogger(__name__)
PROVIDER_REMOVAL_GRACE_SECONDS = 15.0


@dataclass(frozen=True)
class ProviderContribution:
    """A provider contribution as PluginProviderRuntime reads it."""

    plugin_id: str
    id: str
    full_id: str
    kind: str
    configuration: dict[str, Any]
    entrypoint_id: str


def provider_contributions(manifest) -> tuple[ProviderContribution, ...]:
    """The validated provider contributions of a version 2 manifest."""
    values = []
    try:
        for item in manifest.contributions:
            if item.kind not in SYMBOL_PROVIDER_KINDS and item.kind not in MARKET_PROVIDER_KINDS:
                raise LifecycleError(f"unsupported contribution kind: {item.kind}")
            configuration = validate_provider_configuration(
                item.kind,
                item.configuration,
                plugin_id=manifest.id,
                contribution_id=item.id,
            )
            values.append(
                ProviderContribution(
                    manifest.id,
                    item.id,
                    f"{manifest.id}.{item.id}",
                    item.kind,
                    configuration,
                    item.entry_id,
                )
            )
        contributions = tuple(values)
        validate_provider_pairs(contributions, plugin_id=manifest.id)
        requests = {
            HOST_PERMISSIONS[item]: manifest.permission_scope(item) or {}
            for item in manifest.permissions
            if item in HOST_PERMISSIONS
        }
        fallback = contributions[0].id if contributions else "permissions"
        if "network.connect" in requests:
            validate_network_scope(
                requests["network.connect"],
                plugin_id=manifest.id,
                contribution_id=fallback,
            )
        validate_provider_credential_permissions(
            requests, contributions, plugin_id=manifest.id
        )
    except CorePluginError as exc:
        raise LifecycleError(str(exc)) from exc
    return contributions


class UnifiedProviders:
    """Provider contributions of running unified packages."""

    def __init__(self, runtime) -> None:
        self.runtime = runtime
        self.providers = PluginProviderRuntime(
            invoke=self._invoke, instance=self._instance, registry_source="unified"
        )
        self.registered: set[str] = set()
        # Packages whose providers are being removed: their pending
        # stream.close calls still reach the old activation.
        self.draining: set[str] = set()
        # Removals that outlived the grace; they end once the entries stop.
        self.overdue: set[str] = set()
        self.refreshes: set[asyncio.Task] = set()

    def bind_symbol_refresher(self, refresher, *, evictor=None) -> None:
        self.providers.bind_symbol_refresher(refresher, evictor=evictor)

    def _run(self, contribution):
        return self.runtime.running.get(
            (contribution.plugin_id, contribution.entrypoint_id)
        )

    def _instance(self, contribution):
        run = self._run(contribution)
        return run.instance if run is not None and self.runtime._current(run) else None

    async def _invoke(self, contribution, payload: dict[str, Any]) -> dict[str, Any]:
        run = self._run(contribution)
        closing = (
            payload.get("operation") == "stream.close"
            and contribution.plugin_id in self.draining
        )
        if run is None or not (
            self.runtime._current(run) or closing and self.runtime._alive(run)
        ):
            raise LifecycleError("provider activation is not running")
        result = await run.executor.invoke_contribution(
            contribution.id, payload, closing=closing
        )
        if not (self.runtime._current(run) or closing and self.runtime._alive(run)):
            raise LifecycleError("provider activation changed; result revoked")
        return result

    async def register(self, manifest) -> None:
        contributions = provider_contributions(manifest)
        if not contributions:
            return
        self.providers.register_plugin(contributions)
        self.registered.add(manifest.id)
        task = asyncio.create_task(self._refresh(manifest.id))
        self.refreshes.add(task)
        task.add_done_callback(self.refreshes.discard)

    async def _refresh(self, plugin_id: str) -> None:
        try:
            await self.providers.refresh_plugin_symbols(plugin_id)
        except Exception as exc:  # noqa: BLE001 -- symbols stay empty until the next refresh
            logger.warning("Symbol refresh failed for %s: %s", plugin_id, exc)

    async def remove(self, plugin_id: str, *, reason: str) -> None:
        """Drain then unregister a package's providers; never longer than the grace."""
        if plugin_id not in self.registered:
            return
        self.registered.discard(plugin_id)
        self.draining.add(plugin_id)
        try:
            await asyncio.wait_for(
                asyncio.shield(self.providers.clear_plugin(plugin_id, reason=reason)),
                PROVIDER_REMOVAL_GRACE_SECONDS,
            )
        except TimeoutError:
            logger.warning("Provider removal for %s exceeded its grace", plugin_id)
            self.overdue.add(plugin_id)
        finally:
            self.draining.discard(plugin_id)

    async def finish_removal(self, plugin_id: str) -> None:
        """After the entries stopped: end a removal that outlived the grace.

        Nothing it still waits for can reach the stopped entries, and its
        exchange ids must be free before an upgrade registers them again.
        """
        if plugin_id in self.overdue:
            self.overdue.discard(plugin_id)
            await self.providers.abandon_teardown(plugin_id)

    async def stop(self) -> None:
        for task in tuple(self.refreshes):
            task.cancel()
        await asyncio.gather(*self.refreshes, return_exceptions=True)
        for plugin_id in tuple(self.registered):
            await self.remove(plugin_id, reason="unified-stop")
        for plugin_id in tuple(self.overdue):
            await self.finish_removal(plugin_id)
        await self.providers.stop()
