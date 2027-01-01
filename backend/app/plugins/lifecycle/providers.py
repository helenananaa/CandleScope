"""Symbol and market-data providers that unified packages contribute.

ADR-PLUGIN-001 P3. A ``hostApiVersion`` 2 package declares provider
contributions on a sidecar entry. They follow the provider contract of
``capabilities/provider/contract.py`` (series identity, credentials and quotas of
ADR-DATA-002 D6a/D6b) and are served by the same ``PluginProviderRuntime`` that
Platform v2 uses; only the way a call reaches the sidecar differs.

Removing a package (disable, uninstall, upgrade) first drains its providers:
other calls are refused and their host calls cancelled, while ``stream.close``
calls still run with the old activation's handles, within
``PROVIDER_REMOVAL_GRACE_SECONDS``. Only then are the entries stopped and their
handles revoked.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from typing import Any

from candlescope_plugin_sdk.platform_v2 import PlatformContractError, RequestContext
from candlescope_plugin_sdk.unified.manifest import DECLARATIVE_KINDS, INDICATOR, METHOD, SERIES_PROVIDER

from app.plugins.center.contracts import validate_network_scope
from app.plugins.center.errors import CorePluginError
from app.plugins.capabilities.provider.contract import (
    SYMBOL_PROVIDER_KINDS,
    validate_provider_configuration,
    validate_provider_credentials,
    validate_provider_credential_permissions,
    validate_provider_pairs,
)
from app.plugins.capabilities.provider.runtime import PluginProviderRuntime
from app.plugins.capabilities.series.runtime import ExtensionRuntime, MAX_CONCURRENT

from .host_capabilities import HOST_PERMISSIONS
from .store import LifecycleError

logger = logging.getLogger(__name__)
PROVIDER_REMOVAL_GRACE_SECONDS = 15.0
# The provider runtime puts its own deadline on every call (up to 30 s for a
# symbol page) and cancels it there, which sends cancel; the transport only
# stops a sidecar that outlasts every one of them.
PROVIDER_CALL_TIMEOUT_SECONDS = 120.0
# At app shutdown every drain ends within this, together: the desktop app kills
# the backend 15 s after quit, and the entries' own deactivate and shutdown
# hooks still need to run after the drains.
PROVIDER_SHUTDOWN_GRACE_SECONDS = 3.0
# PluginProviderRuntime admits at most this many symbol pages at once.
SYMBOL_PAGE_CALLS = 2
# The most calls one sidecar entry's providers may admit at once: its transport
# is sized to them, with room above for cancels and lifecycle requests.
MAX_ENTRY_CALLS = 512


def entry_calls(contributions, entry_id: str) -> int:
    """One shared scalar/indicator gate per entry, plus each symbol page
    gate and each market channel's gate per market type."""
    total = 0
    has_extensions = False
    for item in contributions:
        if item.entrypoint_id != entry_id or item.kind in DECLARATIVE_KINDS:
            continue
        if item.kind in (SERIES_PROVIDER, INDICATOR, METHOD):
            has_extensions = True
        elif item.kind in SYMBOL_PROVIDER_KINDS:
            total += SYMBOL_PAGE_CALLS
        else:
            total += sum(
                channel["maxConcurrent"] * len(channel["marketTypes"])
                for channel in item.configuration["channels"]
            )
    return max(total + (MAX_CONCURRENT if has_extensions else 0), 1)


@dataclass(frozen=True)
class ProviderContribution:
    """A provider contribution as PluginProviderRuntime reads it."""

    plugin_id: str
    id: str
    full_id: str
    kind: str
    configuration: dict[str, Any]
    entrypoint_id: str
    # The entry instance that registered it: a call is sent only to that
    # sidecar, never to one that replaced it (an upgrade, or a restart after a
    # dependency changed with the same digest and generation).
    instance: str = ""
    isolation_id: str | None = None


def provider_contributions(manifest) -> tuple[ProviderContribution, ...]:
    """The validated provider contributions of a version 2 manifest."""
    values = []
    try:
        from candlescope_plugin_sdk.unified.outputs import expand_outputs

        for item in expand_outputs(manifest.contributions):
            try:
                # Every call names its contribution in a v2 request context,
                # whose identifier grammar is stricter than the manifest's.
                RequestContext(
                    contribution_id=item.id, user_action=False, generation=1, trace_id="review"
                )
            except PlatformContractError as exc:
                raise LifecycleError(
                    f"contribution {item.id} cannot be invoked: {exc.message}"
                ) from exc
            if item.kind in DECLARATIVE_KINDS:
                # No executable request, gateway grant or provider pair for this UI.
                configuration = item.configuration
            elif item.kind in (SERIES_PROVIDER, INDICATOR, METHOD):
                # The SDK checks the series contract and local dependencies
                # before any entry starts. Credential policy stays host-owned.
                configuration = item.configuration
                if "credentials" in configuration:
                    configuration["credentials"] = validate_provider_credentials(
                        configuration["credentials"], plugin_id=manifest.id, contribution_id=item.id
                    )
            else:
                configuration = validate_provider_configuration(
                    item.kind, item.configuration, plugin_id=manifest.id, contribution_id=item.id,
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
        if any(item.kind in SYMBOL_PROVIDER_KINDS for item in contributions):
            # Checked before an upgrade commits: registration would refuse it
            # only after the working version stopped.
            from app.plugins.capabilities.provider.runtime import unregistered_provider_calendars

            unknown = unregistered_provider_calendars(contributions)
            if unknown:
                raise LifecycleError(
                    "provider markets name unregistered trading calendars: "
                    + ", ".join(unknown)
                )
        for entry_id in {item.entrypoint_id for item in contributions}:
            if entry_calls(contributions, entry_id) > MAX_ENTRY_CALLS:
                raise LifecycleError(
                    f"providers on entry {entry_id} admit more than "
                    f"{MAX_ENTRY_CALLS} calls at once"
                )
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
        self.extensions = ExtensionRuntime(
            self._invoke, self._current_extension, runtime.store.snapshot, self._dependency_current,
            data_clock=getattr(runtime, "series_clock", None),
            decisions=getattr(runtime.store, "read_decisions", None),
        )
        self.registered: set[str] = set()
        # Removals that outlived the grace; they end once the entries stop.
        self.overdue: set[str] = set()
        # Drains under way: when each one's grace ends (loop time), so a retry
        # after a cancelled reconcile joins it with the time it has left.
        self.deadlines: dict[str, float] = {}
        # Set at app shutdown: no drain runs past it.
        self.shutdown_deadline: float | None = None
        self.refreshes: set[asyncio.Task] = set()

    def bind_symbol_refresher(self, refresher, *, evictor=None) -> None:
        self.providers.bind_symbol_refresher(refresher, evictor=evictor)

    def _run(self, contribution):
        run = self.runtime.running.get(
            (contribution.plugin_id, contribution.entrypoint_id)
        )
        if run is None or run.instance != contribution.instance:
            return None
        return run

    def _instance(self, contribution):
        # The sidecar that holds the provider's streams, current or not.
        run = self._run(contribution)
        return run.instance if run is not None and self.runtime._alive(run) else None

    def _current_extension(self, contribution, snapshot):
        package = self.runtime.packages.get(contribution.plugin_id)
        if (not self.runtime.safe_mode and package and contribution.kind in DECLARATIVE_KINDS | {INDICATOR}
                and contribution.instance
                and package.get("dataInstances", {}).get(contribution.entrypoint_id) == contribution.instance
                and self._dependency_current(package["identity"], snapshot)):
            return package["identity"].to_wire()
        run = self._run(contribution)
        if (not self.runtime.safe_mode and package and package["coreReady"]
                and run and self.runtime._current(run, snapshot=snapshot)):
            return run.identity.to_wire()
        return None

    def _dependency_current(self, identity, snapshot):
        plugin = identity.plugin_id
        package = self.runtime.packages.get(plugin)
        record = snapshot["plugins"].get(plugin)
        return bool(package and package["coreReady"] and package["identity"] == identity
                    and plugin not in self.runtime.errors and record and record["enabled"]
                    and record["generation"] == identity.generation
                    and record["packageSha256"] == identity.package_sha256
                    and self.runtime._marketplace_allowed(plugin, record, snapshot)
                    and self.runtime._local_allowed(plugin, record))

    async def _invoke(self, contribution, payload: dict[str, Any]) -> dict[str, Any]:
        run = self._run(contribution)
        closing = payload.get("operation") == "stream.close"

        async def allowed() -> bool:
            if run is None:
                return False
            # A package being removed still takes stream.close while its
            # sidecar runs, from the commit until its entries stop.
            if closing and self.runtime._alive(run):
                return True
            # The store lock may be held by an installer: read it off the loop.
            snapshot = await asyncio.to_thread(self.runtime.store.snapshot)
            return self.runtime._current(run, snapshot=snapshot)

        if not await allowed():
            raise LifecycleError("provider activation is not running")
        result = await run.executor.invoke_contribution(
            contribution.id,
            payload,
            closing=closing,
            timeout=PROVIDER_CALL_TIMEOUT_SECONDS,
        )
        if not await allowed():
            raise LifecycleError("provider activation changed; result revoked")
        return result

    async def register(self, manifest) -> None:
        isolation = self.runtime.packages.get(manifest.id, {}).get("isolationId")
        data_instances = self.runtime.packages[manifest.id].get("dataInstances", {})
        contributions = tuple(
            replace(
                item,
                instance=data_instances.get(item.entrypoint_id)
                or self.runtime.running[(manifest.id, item.entrypoint_id)].instance,
                isolation_id=isolation,
            )
            for item in provider_contributions(manifest)
        )
        if not contributions:
            return
        self.providers.register_plugin(contributions)
        self.registered.add(manifest.id)
        self.extensions.register(contributions, package=self.runtime.packages[manifest.id],
                                 packages=self.runtime.packages)
        if not self.providers.has_providers(manifest.id):
            return
        task = asyncio.create_task(self._refresh(manifest.id))
        self.refreshes.add(task)
        task.add_done_callback(self.refreshes.discard)

    async def _refresh(self, plugin_id: str) -> None:
        try:
            await self.providers.refresh_plugin_symbols(plugin_id)
        except Exception as exc:  # noqa: BLE001 -- symbols stay empty until the next refresh
            logger.warning("Symbol refresh failed for %s: %s", plugin_id, exc)

    def begin_shutdown(self) -> None:
        """Every drain from now on, and every one under way, ends together
        within the shutdown grace."""
        if self.shutdown_deadline is None:
            self.shutdown_deadline = (
                asyncio.get_running_loop().time() + PROVIDER_SHUTDOWN_GRACE_SECONDS
            )

    async def remove(self, plugin_id: str, *, reason: str) -> None:
        """Drain then unregister a package's providers; never longer than the grace."""
        loop = asyncio.get_running_loop()
        if plugin_id in self.registered:
            await self.extensions.remove(plugin_id)
            # Overdue until the teardown finishes, also if this wait is cancelled.
            self.overdue.add(plugin_id)
            # Only stream closes still need the network: end every other call.
            for (owner, _), run in list(self.runtime.running.items()):
                capabilities = getattr(run.executor, "capabilities", None)
                if owner == plugin_id and capabilities is not None:
                    await capabilities.end()
            # Still registered until here, so a cancelled removal is retried whole.
            self.registered.discard(plugin_id)
            self.deadlines[plugin_id] = loop.time() + PROVIDER_REMOVAL_GRACE_SECONDS
        elif plugin_id not in self.deadlines:
            return
        deadline = self.deadlines[plugin_id]
        if self.shutdown_deadline is not None:
            deadline = min(deadline, self.shutdown_deadline)
        remaining = max(0.0, deadline - loop.time())
        try:
            # clear_plugin joins a teardown already under way.
            await asyncio.wait_for(
                asyncio.shield(self.providers.clear_plugin(plugin_id, reason=reason)),
                remaining,
            )
        except TimeoutError:
            logger.warning("Provider removal for %s exceeded its grace", plugin_id)
            self.deadlines.pop(plugin_id, None)
        else:
            self.deadlines.pop(plugin_id, None)
            self.overdue.discard(plugin_id)

    async def finish_removal(self, plugin_id: str) -> None:
        """After the entries stopped: end a removal that outlived the grace.

        Nothing it still waits for can reach the stopped entries, and its
        exchange ids must be free before an upgrade registers them again.
        """
        if plugin_id in self.overdue:
            # Still overdue until abandoned, so a cancelled stop retries it.
            await self.providers.abandon_teardown(plugin_id)
            self.overdue.discard(plugin_id)

    async def stop(self) -> None:
        self.begin_shutdown()
        try:
            for task in tuple(self.refreshes):
                task.cancel()
            await asyncio.gather(*self.refreshes, return_exceptions=True)
            for plugin_id in tuple(self.registered | set(self.deadlines)):
                await self.remove(plugin_id, reason="unified-stop")
            for plugin_id in tuple(self.overdue):
                await self.finish_removal(plugin_id)
            await self.providers.stop()
        finally:
            # A runtime started again drains with the full grace.
            self.shutdown_deadline = None
