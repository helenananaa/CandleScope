"""Unified desired/actual coordination for backend, sidecar and remote realms."""

from __future__ import annotations

import asyncio
import collections
import hashlib
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass

from candlescope_plugin_sdk.platform_v2 import canonical_dumps, normalize_json
from candlescope_plugin_sdk.unified import ActivationIdentity, Entry
from candlescope_plugin_sdk.unified.chart import (
    validate_chart_frame,
    validate_chart_result,
)
from candlescope_plugin_sdk.unified.manifest import PRACTICE_KINDS

from app.plugins.host.errors import PlatformHostRemoteError
from app.plugins.security.sandbox import restricted_runtime_profile
from app.plugins.security.storage import security_lock

from . import restricted_node
from . import store as store_module
from .appearance import APPEARANCE_KINDS
from .composition import StartupComposition
from .executors import (
    BackendEntry,
    OwnedContext,
    SidecarEntry,
    bounded,
    default_executables,
)
from .host_capabilities import HOST_PERMISSIONS
from .paths import is_link
from .script_bundle import PINE_ENTRY, PINE_ID, SCRIPT_BUNDLES
from .store import CHART_PERMISSION, LifecycleError, PackageStore


@dataclass
class RunningEntry:
    identity: ActivationIdentity
    entry: Entry
    instance: str
    executor: object
    active: bool = True


class CommandInputError(LifecycleError):
    """The command rejected the user's input while its entry remained healthy."""


RESTORED = "package restored; approve it again to start it now, or restart the app"


class UnifiedRuntime:
    def __init__(
        self,
        app,
        store: PackageStore,
        *,
        safe_mode=False,
        executables=None,
        execution_timeout=10,
        practice_key=None,
        series_clock=None,
    ):
        if not 0 < execution_timeout <= 10:
            raise ValueError(
                "execution timeout must be positive and at most 10 seconds"
            )
        self.execution_timeout = execution_timeout
        self.series_clock = series_clock
        self.app, self.store, self.safe_mode = app, store, bool(safe_mode)
        self.practice = None
        if practice_key and not safe_mode and getattr(store, "local_publishers", None):
            from app.plugins.capabilities.practice.desk import PracticeDesk
            self.practice = PracticeDesk(self, practice_key)
        self.executables = default_executables() if executables is None else executables
        self.instance = uuid.uuid4().hex
        self.packages = {}
        self.running = {}
        self.errors = {}
        # Enabled packages the store cannot run, with the reason it gave.
        self.unavailable = {}
        # Copies restored by reinstalling wait for approval in this session.
        self.held = {}
        self.dirty_backend = set()
        self.quarantined = set()
        self.attempted = {}
        self.waiting_dependencies = set()
        self.sessions = {}
        self.expired = {}
        self.tickets = {}
        self.outputs = collections.deque(maxlen=128)
        self.calls = {}
        self.lock = asyncio.Lock()
        self.ready = False
        self.revision = -1
        self.changed = False
        self.owner_lock = None
        self.watcher = None
        self.metadata = {}
        self.composition = StartupComposition(store)
        self.prepared = {}
        self.retained = {}
        self.script_host_disabled = False
        self.bundled_pine = False
        self.marketplace_policy = None
        self.marketplace_blocked = frozenset()
        self.local_statuses: dict[str, str] = {}
        # ADR-PLUGIN-001 P3: capability calls and providers of version 2
        # packages, built on first use: they import the HTTPS gateway and the
        # market data stack, which version 1 packages never need.
        self._capabilities = None
        self._providers = None

    @property
    def providers(self):
        if self._providers is None:
            from .providers import UnifiedProviders

            self._providers = UnifiedProviders(self)
        return self._providers

    @property
    def capabilities(self):
        if self._capabilities is None:
            from app.plugins.security.audit import AuditLog

            from .capabilities import UnifiedCapabilities

            self._capabilities = UnifiedCapabilities(
                AuditLog(self.store.root.parent / "audit-v2" / "events"),
                current=self._capability_current,
                alive=self._capability_alive,
                snapshot=self.store.snapshot,
            )
        return self._capabilities

    def _check_exchange_owners(self, plugin_id, contributions):
        """The exchange ids a package declares must be free or its own already:
        registration refuses others only after an upgrade stopped the working
        version."""
        exchanges = {item.configuration["exchange"] for item in contributions
                     if item.kind == "symbol-provider/2"}
        if not exchanges:
            return
        from app.exchanges.registry import bootstrap_default_adapters

        registry = bootstrap_default_adapters()
        owned = set()
        if self._providers is not None:
            runtime = self._providers.providers
            for provider in (
                *runtime._plugins.get(plugin_id, ()), *runtime._tearing.get(plugin_id, ())
            ):
                owned.add(provider.id)
        taken = sorted(
            exchange
            for exchange in exchanges
            if exchange not in owned and registry.has(exchange)
        )
        if taken:
            raise LifecycleError(
                "provider exchange IDs are already registered: " + ", ".join(taken)
            )

    def _contribution_entry(self, manifest, identity, entry_id, instance):
        """(capabilities, call capacity) of a version 2 entry with contributions."""
        if manifest.host_api_version < 2:
            return None, 1
        capabilities = self.capabilities.entry(manifest, identity, entry_id, instance)
        if capabilities is None:
            return None, 1
        if self.packages.get(manifest.id, {}).get("isolationId"):
            capabilities.require_current_on_close = True
        from .providers import entry_calls, provider_contributions

        return capabilities, entry_calls(provider_contributions(manifest), entry_id)

    def _alive(self, run):
        """The entry still runs, whether or not its activation is still current."""
        if (
            not run.active
            or self.running.get((run.identity.plugin_id, run.entry.id)) is not run
        ):
            return False
        transport = getattr(run.executor, "transport", None)
        return transport is None or (
            transport.process is not None
            and transport.process.returncode is None
            and not transport.fatal_error
        )

    def _capability_runs(self, plugin_id, package_sha256, generation):
        return [
            run
            for (owner, _), run in list(self.running.items())
            if owner == plugin_id
            and run.identity.package_sha256 == package_sha256
            and run.identity.generation == generation
        ]

    def _capability_current(self, plugin_id, package_sha256, generation, snapshot):
        """The activation runs and is the package's current one in ``snapshot``."""
        return any(
            self._current(run, snapshot=snapshot)
            for run in self._capability_runs(plugin_id, package_sha256, generation)
        )

    def _capability_alive(self, plugin_id, package_sha256, generation):
        """The activation's sidecar still runs, current or not."""
        return any(
            self._alive(run)
            for run in self._capability_runs(plugin_id, package_sha256, generation)
        )

    def _current(self, run, *, permission=None, snapshot=None):
        if (
            not run.active
            or self.running.get((run.identity.plugin_id, run.entry.id)) is not run
        ):
            return False
        if run.entry.kind == "sidecar":
            transport = run.executor.transport
            if (
                transport.process is None
                or transport.process.returncode is not None
                or transport.fatal_error
            ):
                return False
        if snapshot is None:
            snapshot = self.store.snapshot()
        record = snapshot["plugins"].get(run.identity.plugin_id)
        return bool(
            record
            and record["enabled"]
            and self._marketplace_allowed(run.identity.plugin_id, record, snapshot)
            and self._local_allowed(run.identity.plugin_id, record)
            and (
                permission is None
                or "marketplace" not in record
                or permission in record["marketplace"]["permissions"]
            )
            and record["generation"] == run.identity.generation
            and record["packageSha256"] == run.identity.package_sha256
            and run.identity.plugin_id not in self.errors
        )

    def _local_allowed(self, plugin_id, record):
        # An old instance cannot spend the new approval. The owner also polls
        # the OS receipt independently of changes in the registry revision.
        grant = record.get("localPublisher")
        if grant != self.packages.get(plugin_id, {}).get("localPublisher"):
            return False
        return not grant or (
            self.local_statuses.get(plugin_id) == "active"
            and self.store.local_publishers is not None
            and self.store.local_publishers.in_time(grant)
        )

    def _marketplace_allowed(self, plugin_id, record, snapshot):
        return "marketplace" not in record or (
            self.marketplace_policy is not None
            and self.marketplace_policy(plugin_id, record, snapshot=snapshot)
        )

    @staticmethod
    def validate_marketplace_scope(manifest):
        from candlescope_plugin_sdk.unified.manifest import (
            DECLARATIVE_KINDS, INDICATOR, METHOD, SERIES_PROVIDER,
        )

        if manifest.trust != "restricted" or any(
            entry.kind not in {"data", "sidecar"} for entry in manifest.entries
        ):
            raise LifecycleError(
                "marketplace observation requires restricted data or sidecar entries"
            )
        if any(entry.runtime == "node-module" for entry in manifest.entries):
            raise LifecycleError(restricted_node.SCOPE)
        if manifest.contributions:
            from .market_access import SCOPED

            allowed = (DECLARATIVE_KINDS - PRACTICE_KINDS) | {
                SERIES_PROVIDER, INDICATOR, METHOD, "symbol-provider/2", "market-data-provider/2",
            }
            if (manifest.commands or set(manifest.permissions) - SCOPED
                    or any(not manifest.permission_scope(k) for k in manifest.permissions)
                    or any(item.kind not in allowed for item in manifest.contributions)):
                raise LifecycleError("marketplace extensions require restricted, explicitly scoped contributions")
        elif (manifest.permissions and (
            manifest.permissions != (CHART_PERMISSION,)
            or not any(entry.kind == "sidecar" for entry in manifest.entries)
        )) or manifest.permission_scopes:
            raise LifecycleError(
                "marketplace package requests an unsupported capability"
            )

    def validate_marketplace(self, manifest):
        self.validate_marketplace_scope(manifest)
        self.validate(manifest, marketplace=True)

    def validate(self, manifest, *, marketplace=False):
        if error := manifest.missing_capabilities():
            raise LifecycleError(error)
        if any(c.kind in PRACTICE_KINDS for c in manifest.contributions):
            if self.practice is None or self.safe_mode or marketplace:
                raise LifecycleError("PRACTICE_DISABLED")
        if manifest.host_api_version not in store_module.ACTIVATED_API_VERSIONS:
            raise LifecycleError(
                f"this version cannot run hostApiVersion "
                f"{manifest.host_api_version} plugin packages yet"
            )
        host_grants = set()
        if manifest.host_api_version >= 2:
            from candlescope_plugin_sdk.unified.series import CLOSE_PERMISSION

            # ADR-PLUGIN-001 P3: provider contributions and the capabilities
            # they spend through the host (network, keys).
            host_grants = set(manifest.permissions) & set(HOST_PERMISSIONS)
            # This scope authorizes only input to the bounded indicator call.
            # It is never minted as a general-purpose host.call handle.
            if CLOSE_PERMISSION in manifest.permissions:
                host_grants.add(CLOSE_PERMISSION)
            unsupported = set(manifest.permissions) - host_grants - {CHART_PERMISSION}
            if unsupported:
                raise LifecycleError(
                    f"unsupported unified capability: {sorted(unsupported)[0]}"
                )
            if host_grants and not manifest.contributions:
                raise LifecycleError(
                    "host capabilities are spent by contributions; none are declared"
                )
            served = {item.entry_id for item in manifest.contributions}
            if any(command.entry_id in served for command in manifest.commands):
                # Such an entry speaks the contribution protocol only.
                raise LifecycleError(
                    "an entry with contributions cannot also serve commands"
                )
            from .providers import provider_contributions

            self._check_exchange_owners(manifest.id, provider_contributions(manifest))
        # Host-mediated capabilities need no isolation exemption; others do.
        if (
            manifest.trust == "restricted"
            and set(manifest.permissions) - host_grants
            and not marketplace
        ):
            raise LifecycleError(
                "restricted capability grants are not wired for unified entries"
            )
        for entry in manifest.entries:
            if entry.kind == "sidecar":
                if (
                    manifest.trust == "restricted"
                    and not restricted_runtime_profile(entry.runtime).supported()
                ):
                    raise LifecycleError(
                        "restricted sidecar requires a qualified isolated runtime; unavailable"
                    )
                if manifest.trust == "restricted" and entry.runtime == "node-module":
                    restricted_node.validate_scope(manifest)
                    if restricted_node.host_executable() is None:
                        raise LifecycleError(restricted_node.UNAVAILABLE)
                    continue
                if entry.runtime != "native-executable" and not self.executables.get(
                    entry.runtime
                ):
                    raise LifecycleError(f"runtime unavailable: {entry.runtime}")

    @asynccontextmanager
    async def pin_alert_fields(self, fields):
        """Serialize saving new signal references with the final update decision."""
        async with self.lock:
            if self._providers is None:
                raise LifecycleError("ACTIVATION_CHANGED")
            await self.providers.extensions.validate_alert_pins(fields)
            yield

    def validate_activation(self, manifest):
        # The store refuses a commit whose plan would exceed the entry budget.
        self.validate(manifest)
        if manifest.trust == "restricted" and any(e.runtime == "node-module" for e in manifest.entries):
            restricted_node.verify_executable()

    def publish(self, run, value):
        result = {
            "identity": run.identity.to_wire(),
            "entryId": run.entry.id,
            "instanceId": run.instance,
            "value": normalize_json(value),
        }
        if len(canonical_dumps(result).encode()) > 64 * 1024:
            raise LifecycleError("published result exceeds its byte budget")
        package = self.packages[run.identity.plugin_id]
        if package["coreReady"]:
            self.outputs.append(result)
        else:
            package["pendingOutputs"].append(result)

    def _record_unavailable(self, unavailable):
        """Show why stored packages cannot run, keeping restart-required errors."""
        for plugin_id, reason in self.unavailable.items():
            if self.errors.get(plugin_id) == reason:
                del self.errors[plugin_id]
        for plugin_id, reason in unavailable.items():
            self.errors.setdefault(plugin_id, reason)
        self.unavailable = dict(unavailable)

    def restored(self, plugin_id, digest, snapshot):
        """An upload wrote back the copy of an installed package.

        A local package that is not running stays off until the user approves
        the review the upload opened: starting it now would restart it, and lose
        a backend entry, on that approval. Its earlier approval still holds, so
        the next launch starts it. Marketplace releases are approved there and
        have no backend entry, so they start as soon as they can.
        """
        record = snapshot["plugins"].get(plugin_id)
        if (
            plugin_id not in self.packages
            # Approval cannot lift a restart requirement; keep showing that.
            and plugin_id not in self.dirty_backend
            and plugin_id not in self.quarantined
            and record is not None
            and record["enabled"]
            and record["packageSha256"] == digest
            and "marketplace" not in record
        ):
            self.held[plugin_id] = (digest, record["generation"])
        self.changed = True

    def entry_failed(self, plugin_id, error):
        self.errors[plugin_id] = str(error)
        self.changed = True

    async def _stop_package(self, plugin_id, *, shutdown=False):
        if self.practice:
            self.practice.forget(plugin_id)
        # Providers drain first: pending stream.close calls still reach the old
        # activation and its handles (ADR-PLUGIN-001 P3).
        if self._providers is not None:
            await self._providers.remove(
                plugin_id, reason="unified-shutdown" if shutdown else "unified-change"
            )
        # Revoke all remote assets/results before waiting on arbitrary cleanup.
        self.tickets = {
            key: value for key, value in self.tickets.items() if value[0] != plugin_id
        }
        for session in self.sessions.values():
            for key, value in list(session["entries"].items()):
                if value["pluginId"] == plugin_id:
                    value["state"] = (
                        "pending-restart"
                        if value["state"] == "failed"
                        else "pending-stop"
                    )
                    session["retired"][value["instanceId"]] = value
                    del session["entries"][key]
        runs = [
            run for run in self.running.values() if run.identity.plugin_id == plugin_id
        ]
        for run in runs:
            run.active = False
            if run.entry.kind == "backend":
                self.dirty_backend.add(plugin_id)
        if plugin_id == PINE_ID:
            from .pine import revoke_strategy_processes

            for run in runs:
                if run.entry.id == PINE_ENTRY:
                    await asyncio.to_thread(revoke_strategy_processes, run.instance)
        for task, owner in list(self.calls.items()):
            if owner == plugin_id and task is not asyncio.current_task():
                task.cancel()
        for run in reversed(runs):
            self.running.pop((plugin_id, run.entry.id), None)
            if not shutdown and run.entry.startup and plugin_id in self.prepared:
                self.retained[(plugin_id, run.entry.id)] = run
                continue
            try:
                await bounded(run.executor.stop(), 10)
            except Exception as exc:  # noqa: BLE001 -- arbitrary plugin cleanup is isolated
                self.quarantined.add(plugin_id)
                self.errors[plugin_id] = f"cleanup failed; restart required: {exc}"
        # A provider removal that outlived its grace ends now that nothing it
        # waits for can reach the entries; an upgrade can take its exchange ids.
        if self._providers is not None:
            await self._providers.finish_removal(plugin_id)
        package = self.packages.pop(plugin_id, None)
        if package and not shutdown and plugin_id in self.prepared:
            self.retained[(plugin_id, None)] = package
        elif package:
            try:
                await asyncio.to_thread(
                    self.store.release_materialization,
                    package["root"],
                    package["files"],
                )
            except (ValueError, OSError) as exc:
                self.errors[plugin_id] = f"execution files retained for recovery: {exc}"

    async def reconcile(self, *, start_only=None):
        async with self.lock:
            previous_scripts = {
                runtime_id: self.running.get((runtime_id, spec.entry))
                for runtime_id, spec in SCRIPT_BUNDLES.items()
            }
            snapshot = await asyncio.to_thread(self.store.snapshot)
            self.local_statuses = (
                await asyncio.to_thread(self.store.local_statuses, snapshot)
                if any("localPublisher" in rec for rec in snapshot["plugins"].values()) else {}
            )
            for run in self.running.values():
                if run.entry.kind == "sidecar" and not self._current(run, snapshot=snapshot):
                    self.errors[run.identity.plugin_id] = (
                        "sidecar exited or lost its activation"
                    )
                    self.changed = True
            blocked = frozenset(
                plugin_id
                for plugin_id, record in snapshot["plugins"].items()
                if record["enabled"]
                and (not self._marketplace_allowed(plugin_id, record, snapshot)
                     or self.local_statuses.get(plugin_id, "active") != "active")
            )
            if (
                start_only is None
                and snapshot["revision"] == self.revision
                and blocked == self.marketplace_blocked
                and not self.changed
            ):
                return
            self.changed = False
            revision, plan, unavailable = await asyncio.to_thread(
                self.store.execution_plan
            )
            # Use the same desired revision for policy and for the execution plan.
            if revision != snapshot["revision"]:
                self.changed = True
                return
            self.marketplace_blocked = blocked
            for key, held in list(self.held.items()):
                record = snapshot["plugins"].get(key)
                if (
                    record is None
                    or not record["enabled"]
                    or held != (record["packageSha256"], record["generation"])
                ):
                    # Approved again, disabled or removed: the hold is over.
                    del self.held[key]
                    if self.errors.get(key) == RESTORED:
                        del self.errors[key]
            desired = {}
            if not self.safe_mode:
                for manifest, identity in plan:
                    # A held package and what depends on it wait, like blocked ones.
                    if (
                        manifest.id not in blocked
                        and manifest.id not in self.held
                        and all(
                            dependency in desired
                            for dependency, _ in manifest.dependencies
                        )
                    ):
                        desired[manifest.id] = (manifest, identity)
            if self.script_host_disabled:
                for runtime_id in SCRIPT_BUNDLES:
                    desired.pop(runtime_id, None)
            for key in set(self.attempted) - desired.keys():
                self.attempted.pop(key, None)
                self.waiting_dependencies.discard(key)
                if key not in self.dirty_backend and key not in self.quarantined:
                    self.errors.pop(key, None)
            changed = {
                key
                for key, package in self.packages.items()
                if key not in desired
                or package["identity"] != desired[key][1]
                or key in self.errors
            }
            # Existing consumers must release references to a changed provider too.
            while True:
                expanded = changed | {
                    key
                    for key, value in self.packages.items()
                    if any(dep in changed for dep, _ in value["manifest"].dependencies)
                }
                if expanded == changed:
                    break
                changed = expanded
            for plugin_id in reversed(list(self.packages)):
                if plugin_id in changed:
                    await self._stop_package(plugin_id)
                    if (
                        self.attempted.get(plugin_id)
                        != desired.get(plugin_id, (None, None))[1]
                    ):
                        self.errors.pop(plugin_id, None)
            self._record_unavailable(unavailable)
            for key in self.held:
                # Still waiting on something else, e.g. a provider: say what.
                self.errors[key] = unavailable.get(key, RESTORED)
            if not self.ready and start_only is None:
                return
            for plugin_id, (manifest, identity) in desired.items():
                if start_only is not None and plugin_id not in start_only:
                    continue
                if self.packages.get(plugin_id, {}).get("coreReady"):
                    continue
                if (
                    self.attempted.get(plugin_id) == identity
                    and plugin_id in self.errors
                    and plugin_id not in self.waiting_dependencies
                ):
                    continue
                self.waiting_dependencies.discard(plugin_id)
                self.attempted[plugin_id] = identity
                self.errors.pop(plugin_id, None)
                try:
                    record = snapshot["plugins"][plugin_id]
                    if any(c.kind in PRACTICE_KINDS for c in manifest.contributions) and "localPublisher" not in record:
                        raise LifecycleError("PRACTICE_DISABLED")
                    if not self._marketplace_allowed(plugin_id, record, snapshot):
                        raise LifecycleError(
                            "signed marketplace release is unavailable"
                        )
                    if "marketplace" in record:
                        self.validate_marketplace(manifest)
                    else:
                        self.validate(manifest)
                    if any(
                        entry.kind == "backend" for entry in manifest.entries
                    ) and self.composition.interrupted(identity):
                        raise LifecycleError(
                            "previous startup failed; disable or reapprove this activation"
                        )
                    if plugin_id in self.quarantined:
                        raise LifecycleError(
                            "previous cleanup incomplete; restart required"
                        )
                    if any(dep in self.errors for dep, _ in manifest.dependencies):
                        self.waiting_dependencies.add(plugin_id)
                        raise LifecycleError("dependency failed or requires restart")
                    if plugin_id in self.dirty_backend and any(
                        e.kind == "backend" for e in manifest.entries
                    ):
                        raise LifecycleError("backend code changed; restart required")
                    package = self.packages.get(plugin_id)
                    if package is None:
                        if any(
                            entry.kind == "backend" and entry.startup
                            for entry in manifest.entries
                        ):
                            raise LifecycleError(
                                "startup factory changed; restart required"
                            )
                        migration = snapshot.get("marketplaceMigrations", {}).get(
                            plugin_id
                        )
                        package = await self._materialize(
                            manifest, identity, migration=migration, local=record.get("localPublisher"),
                            marketplace=record.get("marketplace"),
                        )
                    root = package["root"]
                    for entry in manifest.entries:
                        if entry.kind not in {"backend", "sidecar", "data"}:
                            continue
                        if entry.kind == "data":
                            from .preflight import LIMIT, parse_data

                            with (root / entry.path).open("rb") as content:
                                package["data"][entry.id] = parse_data(
                                    manifest, entry, content.read(LIMIT + 1), package["files"][entry.path]
                                )
                            package["dataInstances"][entry.id] = uuid.uuid4().hex
                            continue
                        run = self.running.get((plugin_id, entry.id))
                        if run is None:
                            run = self._entry(package, entry)
                        if entry.kind == "backend":
                            with self.composition.executing(identity):
                                await run.executor.start()
                        else:
                            await run.executor.start()
                        if not self._current(run):
                            raise LifecycleError("activation changed while starting")
                    if manifest.host_api_version >= 2:
                        await self.providers.register(manifest)
                    self.packages[plugin_id]["coreReady"] = True
                    self.outputs.extend(self.packages[plugin_id]["pendingOutputs"])
                    self.packages[plugin_id]["pendingOutputs"].clear()
                except asyncio.CancelledError:
                    await self._stop_package(plugin_id)
                    raise
                except Exception as exc:  # noqa: BLE001 -- arbitrary plugin activation is isolated
                    await self._stop_package(plugin_id)
                    self.errors[plugin_id] = str(exc)
            if start_only is None:
                self.revision = revision
            indicators = getattr(self.app.state, "indicator_runtime_service", None)
            if indicators is not None:
                for runtime_id, spec in SCRIPT_BUNDLES.items():
                    current = self.running.get((runtime_id, spec.entry))
                    if current is not previous_scripts[runtime_id]:
                        await indicators.refresh_runtime(runtime_id)

    async def _materialize(self, manifest, identity, *, migration=None, local=None, marketplace=None):
        root, files = await asyncio.to_thread(
            self.store.materialize, identity.package_sha256, **({"expected_local": local} if local else {})
        )
        namespace = (local or marketplace or {}).get("isolationId")
        package = {
            "manifest": manifest,
            "identity": identity,
            "root": root,
            "files": files,
            "localPublisher": local,
            "isolationId": namespace,
            "storage": self.store.private_directory(
                manifest.id,
                migration_generation=migration["generation"] if migration else None,
                isolation_id=namespace,
            ),
            "data": {},
            "dataInstances": {},
            "coreReady": False,
            "pendingOutputs": collections.deque(maxlen=32),
        }
        self.packages[manifest.id] = package
        if self.bundled_pine and manifest.id == PINE_ID:
            from .pine import import_pine_observations

            await asyncio.to_thread(
                import_pine_observations, package["storage"], os.environ
            )
        self.metadata[identity.package_sha256] = (manifest.to_wire(), None)
        return package

    def _entry(self, package, entry):
        identity = package["identity"]
        plugin_id = identity.plugin_id
        run = RunningEntry(identity, entry, uuid.uuid4().hex, None)
        context = OwnedContext(
            self.app,
            identity,
            entry,
            package["root"],
            lambda: self._current(run),
            lambda value: self.publish(run, value),
        )
        context.storage = package["storage"]
        context.trust = package["manifest"].trust
        context.timeout = self.execution_timeout
        context.failure = lambda error: self.entry_failed(plugin_id, error)
        run.executor = (
            BackendEntry(context)
            if entry.kind == "backend"
            else SidecarEntry(
                context,
                run.instance,
                self.executables,
                *self._contribution_entry(package["manifest"], identity, entry.id, run.instance),
            )
        )
        self.running[(plugin_id, entry.id)] = run
        return run

    def _lock_owner(self):
        if self.owner_lock is not None:
            return
        self.store.snapshot()
        path = self.store.root / "execution.lock"
        self.store._check_path(path)
        lock = security_lock(path, timeout_seconds=0)
        lock.__enter__()
        self.owner_lock = lock

    async def prepare_startup(self, *, recovery_target=None, bundled=None):
        """Load only declared trusted startup hooks before the app builds services."""
        first = self.owner_lock is None
        self._lock_owner()
        await asyncio.to_thread(self.store.recover_local)
        await asyncio.to_thread(self.store.recover_marketplace)
        if recovery_target is not None:
            self.safe_mode = True
            disabled = await asyncio.to_thread(
                self.store.recover_disable, recovery_target
            )
            print(
                f"[startup] Unified recovery disabled: {', '.join(disabled) or 'already disabled'}"
            )
        if first:
            # Listed under the lock: a cancelled startup releases it while the
            # thread still runs, and must not remove a newer backend's code.
            await asyncio.to_thread(
                self.store.remove_interrupted_runs, self.store.run_trees()
            )
        bundled = bundled or {}
        self.bundled_pine = PINE_ID in bundled
        if bundled and not self.safe_mode and not self.script_host_disabled:
            from app.plugins.security.errors import PlatformSecurityError

            from .script_runtime import stage_bundled_script

            for runtime_id, descriptor in bundled.items():
                try:
                    await asyncio.to_thread(
                        stage_bundled_script, self, runtime_id, descriptor
                    )
                except (OSError, ValueError, PlatformSecurityError) as exc:
                    self.errors[runtime_id] = str(exc)
        if not self.safe_mode:
            snapshot = await asyncio.to_thread(self.store.snapshot)
            _, plan, unavailable = await asyncio.to_thread(self.store.execution_plan)
            self._record_unavailable(unavailable)
            deferred = set()
            for manifest, identity in plan:
                if "marketplace" in snapshot["plugins"].get(manifest.id, {}) or any(
                    dependency in deferred for dependency, _ in manifest.dependencies
                ):
                    deferred.add(manifest.id)
                    continue
                entries = [
                    entry
                    for entry in manifest.entries
                    if entry.kind == "backend" and entry.startup
                ]
                if not entries:
                    continue
                try:
                    self.validate(manifest)
                    if self.composition.interrupted(identity):
                        raise LifecycleError(
                            "previous startup failed; disable or reapprove this activation"
                        )
                    if any(dep in self.errors for dep, _ in manifest.dependencies):
                        raise LifecycleError("startup dependency failed")
                    package = await self._materialize(manifest, identity)
                    for entry in entries:
                        run = self._entry(package, entry)
                        with self.composition.executing(identity):
                            await run.executor.prepare(
                                lambda target, wrapper, run=run: (
                                    self.composition.register(run, target, wrapper)
                                )
                            )
                            if any(
                                target not in self.composition.factories
                                for target in entry.startup
                            ):
                                raise LifecycleError(
                                    "prepare did not register all declared startup factories"
                                )
                    self.prepared[manifest.id] = identity
                except Exception as exc:  # noqa: BLE001 -- use built-ins on prepare failure
                    self.composition.discard(identity)
                    await self._stop_package(manifest.id, shutdown=True)
                    self.attempted[manifest.id] = identity
                    self.errors[manifest.id] = str(exc)
        self.composition.frozen = True
        if not self.safe_mode and not self.script_host_disabled:
            await self.reconcile(start_only=SCRIPT_BUNDLES.keys())

    async def observe_marketplace(self, plugin_id, digest, generation):
        # Data is parsed by the host and sidecars must complete their real
        # activation handshake and remain alive through the observation window.
        async with asyncio.timeout(20):
            await self.reconcile()
            await asyncio.sleep(0.5)
            await self.reconcile()
            async with self.lock:
                package = self.packages.get(plugin_id)
                snapshot = await asyncio.to_thread(self.store.snapshot)
                record = snapshot["plugins"].get(plugin_id)
                if (
                    package is None
                    or not package["coreReady"]
                    or package["identity"].package_sha256 != digest
                    or package["identity"].generation != generation
                    or not record
                    or not record["enabled"]
                    or record["generation"] != generation
                    or not self._marketplace_allowed(plugin_id, record, snapshot)
                    or plugin_id in self.errors
                ):
                    raise LifecycleError(
                        self.errors.get(
                            plugin_id, "marketplace activation is unavailable"
                        )
                    )
                evidence = []
                for entry in package["manifest"].entries:
                    if entry.kind == "sidecar":
                        run = self.running.get((plugin_id, entry.id))
                        if run is None or not self._current(run, snapshot=snapshot):
                            raise LifecycleError(
                                f"sidecar failed observation: {entry.id}"
                            )
                    elif entry.id not in package["data"]:
                        raise LifecycleError(
                            f"data entry failed observation: {entry.id}"
                        )
                    evidence.append({"entryId": entry.id, "kind": entry.kind})
                return evidence

    async def start(self):
        self._lock_owner()
        await asyncio.to_thread(self.store.recover_local)
        self.ready = True
        self.revision = -1
        await self.reconcile()
        # Recreate previously reviewed read scopes before a headless alert tick.
        # Discovery is inert and never starts a request, command or subscription.
        if (self._providers is not None and self.providers.extensions.decisions
                and self.providers.extensions.decisions.path.exists() and not self.safe_mode):
            await self.providers.extensions.discovery()

        async def watch():
            while self.ready:
                await asyncio.sleep(2)
                try:
                    await self.reconcile()
                except Exception as exc:  # noqa: BLE001 -- preserve management after owner errors
                    self.errors["runtime"] = str(exc)

        self.watcher = asyncio.create_task(watch(), name="unified-plugin-owner")

    async def stop(self):
        if self.watcher:
            self.watcher.cancel()
            await asyncio.gather(self.watcher, return_exceptions=True)
            self.watcher = None
        async with self.lock:
            self.ready = False
            if self.practice:
                await asyncio.to_thread(self.practice.close)
            # The contribution entries' hooks share one quit budget.
            from .executors import QUIT_BUDGET_SECONDS

            quit_deadline = asyncio.get_running_loop().time() + QUIT_BUDGET_SECONDS
            for run in self.running.values():
                if getattr(run.executor, "capabilities", None) is not None:
                    run.executor.hook_deadline = quit_deadline
            if self._providers is not None:
                # The provider drains share one short deadline at shutdown.
                self._providers.begin_shutdown()
            for plugin_id in reversed(list(self.packages)):
                await self._stop_package(plugin_id, shutdown=True)
            for (plugin_id, entry_id), value in reversed(list(self.retained.items())):
                try:
                    if entry_id is not None:
                        await bounded(value.executor.stop(), 10)
                except Exception as exc:  # noqa: BLE001 -- continue releasing other entries
                    self.errors[plugin_id] = str(exc)
            for (plugin_id, entry_id), value in self.retained.items():
                if entry_id is None:
                    try:
                        await asyncio.to_thread(
                            self.store.release_materialization,
                            value["root"],
                            value["files"],
                        )
                    except (ValueError, OSError) as exc:
                        self.errors[plugin_id] = str(exc)
            self.retained.clear()
            self.prepared.clear()
            self.composition.factories.clear()
            self.sessions.clear()
            self.expired.clear()
            self.tickets.clear()
            if self._providers is not None:
                await self._providers.stop()
            if self._capabilities is not None:
                self._capabilities.close()
                self._capabilities = None
            if self.owner_lock:
                self.owner_lock.__exit__(None, None, None)
                self.owner_lock = None

    def command_catalog(self):
        if self.safe_mode:
            return []
        snapshot = self.store.snapshot()
        commands = []
        for plugin_id, package in self.packages.items():
            if not package["coreReady"]:
                continue
            for command in package["manifest"].commands:
                run = self.running.get((plugin_id, command.entry_id))
                if run is not None and self._current(run, snapshot=snapshot):
                    commands.append(
                        {
                            **command.to_wire(),
                            "pluginId": plugin_id,
                            "identity": run.identity.to_wire(),
                            "instanceId": run.instance,
                        }
                    )
        return commands

    async def invoke_command(
        self, plugin_id, command_id, identity, instance_id, payload
    ):
        if not isinstance(plugin_id, str) or not isinstance(command_id, str):
            raise LifecycleError("invalid command target")
        if not isinstance(payload, dict):
            raise CommandInputError("command input must be a JSON object")
        package = self.packages.get(plugin_id)
        if self.safe_mode or package is None:
            raise LifecycleError("unified command is unavailable")
        declared = package["manifest"].commands
        command = next((item for item in declared if item.id == command_id), None)
        if command is None:
            raise LifecycleError("unified command is unavailable")
        return await self.invoke(
            plugin_id, command.entry_id, identity, instance_id, payload, command=True
        )

    async def invoke(
        self,
        plugin_id,
        entry_id,
        identity,
        instance_id,
        payload,
        *,
        chart=False,
        command=False,
    ):
        if (
            not all(
                isinstance(value, str) for value in (plugin_id, entry_id, instance_id)
            )
            or not isinstance(identity, dict)
            or type(identity.get("generation")) is not int
        ):
            raise LifecycleError("invalid invocation identity")
        run = self.running.get((plugin_id, entry_id))
        if (
            run is None
            or not self.packages.get(plugin_id, {}).get("coreReady")
            or run.identity.to_wire() != identity
            or run.instance != instance_id
            or not self._current(run, permission=CHART_PERMISSION if chart else None)
        ):
            raise LifecycleError("entry activation or instance is no longer current")
        task = asyncio.current_task()
        if len(self.calls) >= 128:
            raise LifecycleError("plugin call budget exhausted")
        self.calls[task] = plugin_id
        try:
            execute = run.executor.compute_chart if chart else run.executor.invoke
            result = await execute(normalize_json(payload))
            if not self._current(run):
                raise LifecycleError("late result from a revoked entry")
            return normalize_json(result)
        except Exception as exc:
            if (
                command
                and isinstance(exc, PlatformHostRemoteError)
                and exc.details.get("rpcCode") == -32602
                and self._current(run)
            ):
                raise CommandInputError(str(exc)) from exc
            if not chart and self._current(run):
                self.entry_failed(plugin_id, exc)
            raise LifecycleError(f"entry invocation failed: {exc}") from exc
        finally:
            self.calls.pop(task, None)

    async def compute_chart(self, target, scope, bars, payload):
        validate_chart_frame(scope, bars)
        if not isinstance(target, dict) or not isinstance(target.get("entryId"), str):
            raise LifecycleError("invalid chart computation target")
        if set(target) == {"sessionId", "frontendInstanceId", "entryId"}:
            origin = self.check_remote(
                target["sessionId"], target["frontendInstanceId"]
            )
            if origin["entry"]["kind"] != "frontend" or origin["state"] != "running":
                raise LifecycleError("chart caller must be an active frontend entry")
            plugin_id, identity = origin["pluginId"], origin["identity"]
            run = self.running.get((plugin_id, target["entryId"]))
            if run is None:
                raise LifecycleError("chart entry is unavailable")
            instance = run.instance
        elif set(target) == {
            "sessionId",
            "pluginId",
            "identity",
            "instanceId",
            "entryId",
        }:
            plugin_id, identity, instance = (
                target["pluginId"],
                target["identity"],
                target["instanceId"],
            )
        else:
            raise LifecycleError("invalid chart computation target")
        if not self._frontend_owns_document(target["sessionId"], scope["documentId"]):
            raise LifecycleError("chart belongs to another window")
        times = {bar["openTimeMs"] for bar in bars}
        result = await self.invoke(
            plugin_id,
            target["entryId"],
            identity,
            instance,
            {"scope": scope, "bars": bars, "input": payload},
            chart=True,
        )
        if "frontendInstanceId" in target:
            self.check_remote(target["sessionId"], target["frontendInstanceId"])
        if not self._frontend_owns_document(target["sessionId"], scope["documentId"]):
            raise LifecycleError("chart document is unavailable")
        validate_chart_result(result, times)
        return {
            "scope": scope,
            "identity": identity,
            "instanceId": instance,
            "result": result,
        }

    def _frontend_owns_document(self, session_id, document_id):
        session = self.sessions.get(("frontend", document_id))
        return bool(
            session
            and session["id"] == session_id
            and time.monotonic() - session["seen"] <= 120
        )

    def end_session(self, session_id, *, expired=False):
        for key, session in list(self.sessions.items()):
            if session["id"] != session_id:
                continue
            if expired:
                # Keep diagnostic evidence, never live authority or an asset ticket.
                for item in (*session["entries"].values(), *session["retired"].values()):
                    self.expired[item["instanceId"]] = {
                        k: item[k] for k in ("instanceId", "pluginId", "entry", "identity")
                    }
                while len(self.expired) > 256:
                    del self.expired[next(iter(self.expired))]
            del self.sessions[key]
            self.tickets = {t: binding for t, binding in self.tickets.items() if binding[1] is not session}
            return

    def _session(self, client_id, realm):
        if (
            not isinstance(realm, str)
            or realm not in {"frontend", "desktop"}
            or not isinstance(client_id, str)
            or not 1 <= len(client_id) <= 128
        ):
            raise LifecycleError("invalid execution realm or client identity")
        now = time.monotonic()
        for key, value in list(self.sessions.items()):
            if now - value["seen"] > 120:
                self.end_session(value["id"], expired=True)
        key = (realm, client_id)
        if key not in self.sessions:
            if len(self.sessions) >= 32:
                raise LifecycleError("execution session budget exhausted")
            self.sessions[key] = {
                "id": secrets.token_urlsafe(32),
                "entries": {},
                "retired": {},
                "seen": now,
            }
        session = self.sessions[key]
        if len(session["retired"]) >= 256:
            raise LifecycleError(
                "retired entry budget exhausted; restart this execution realm"
            )
        session["seen"] = now
        return session

    def _session_current(self, session, value):
        package = self.packages.get(value["pluginId"])
        if not package or value["pluginId"] in self.errors or self.safe_mode:
            return False
        record = self.store.snapshot()["plugins"].get(value["pluginId"])
        return bool(
            time.monotonic() - session["seen"] <= 120
            and record
            and record["enabled"]
            and self._local_allowed(value["pluginId"], record)
            and record["generation"] == value["identity"]["generation"]
            and record["packageSha256"] == value["identity"]["packageSha256"]
        )

    def active_appearance(self):
        snapshot = self.store.snapshot()
        selections = snapshot.get("appearance", {})
        result = dict.fromkeys(APPEARANCE_KINDS)
        for kind in APPEARANCE_KINDS:
            plugin_id = selections.get(kind)
            package = self.packages.get(plugin_id)
            if (
                self.safe_mode
                or not package
                or not package["coreReady"]
                or plugin_id in self.errors
            ):
                continue
            record = snapshot["plugins"][plugin_id]
            identity = package["identity"]
            if (
                record["enabled"]
                and self._marketplace_allowed(plugin_id, record, snapshot)
                and self._local_allowed(plugin_id, record)
                and record["generation"] == identity.generation
                and record["packageSha256"] == identity.package_sha256
            ):
                result[kind] = package["data"].get(kind)
        return result

    async def realm_plan(self, client_id, realm, *, references=None):
        await self.reconcile()
        session = self._session(client_id, realm)
        if references is not None:
            session["references"] = references
        else:
            session.pop("references", None)
        entries = []
        for plugin_id, package in self.packages.items():
            if plugin_id in self.errors:
                continue
            manifest, identity = package["manifest"], package["identity"]
            for entry in manifest.entries:
                if entry.kind != realm and not (
                    realm == "frontend" and entry.kind == "sandbox-view"
                ):
                    continue
                key = f"{plugin_id}/{entry.id}"
                value = session["entries"].get(key)
                if value is None or value["identity"] != identity.to_wire():
                    ticket = secrets.token_urlsafe(32)
                    value = {
                        "pluginId": plugin_id,
                        "entry": entry.to_wire(),
                        "identity": identity.to_wire(),
                        "instanceId": uuid.uuid4().hex,
                        "state": "pending-start",
                        "ticket": ticket,
                    }
                    session["entries"][key] = value
                    self.tickets[ticket] = (plugin_id, session, value)
                item = {
                    **value,
                    "manifest": manifest.to_wire(),
                    "assetBase": f"/api/v2/plugins/unified-assets/{value['ticket']}/",
                }
                item.pop("ticket")
                if realm == "desktop":
                    item.update(
                        root=str(package["root"]),
                        files=package["files"],
                        storage=str(package["storage"]),
                    )
                entries.append(item)
        return {
            "sessionId": session["id"],
            "hostInstance": self.instance,
            "safeMode": self.safe_mode,
            "entries": entries,
            **({"appearance": self.active_appearance()} if realm == "frontend" else {}),
            "errors": dict(self.errors),
        }

    def check_remote(self, session_id, instance_id):
        for session in self.sessions.values():
            if session["id"] == session_id:
                for value in session["entries"].values():
                    if value["instanceId"] == instance_id and self._session_current(
                        session, value
                    ):
                        return value
        raise LifecycleError("entry activation or session is no longer current")

    def report(self, session_id, instance_id, state, error=None):
        if not all(
            isinstance(value, str) for value in (session_id, instance_id, state)
        ) or state not in {"running", "ready", "failed", "pending-restart", "stopped"}:
            raise LifecycleError("invalid entry status")
        for session in self.sessions.values():
            if session["id"] != session_id:
                continue
            for value in session["entries"].values():
                if value["instanceId"] == instance_id and self._session_current(
                    session, value
                ):
                    value["state"] = state
                    value["error"] = str(error or "")[:2048]
                    if state == "failed":
                        self.errors[value["pluginId"]] = (
                            "remote entry failed: " + value["error"]
                        )
                        self.changed = True
                    return
            retired = session["retired"].get(instance_id)
            if retired is not None and state in {"stopped", "pending-restart"}:
                retired["state"] = state
                if state == "stopped":
                    del session["retired"][instance_id]
                return
        raise LifecycleError("entry report belongs to a revoked session or instance")

    def asset(self, ticket, name):
        from candlescope_plugin_sdk.unified.manifest import package_path

        package_path(name)
        binding = self.tickets.get(ticket)
        if binding is None or not self._session_current(binding[1], binding[2]):
            raise LifecycleError("asset activation revoked")
        package = self.packages[binding[0]]
        if name not in package["files"]:
            raise LifecycleError("asset not pinned")
        target = package["root"]
        for part in name.split("/"):
            target = target / part
            if is_link(target):
                raise LifecycleError("asset path was replaced by a link")
        with target.open("rb") as source:
            data = source.read(8 * 1024 * 1024 + 1)
        if (
            len(data) > 8 * 1024 * 1024
            or hashlib.sha256(data).hexdigest() != package["files"][name]
        ):
            raise LifecycleError("asset bytes no longer match approved package")
        return data, binding[2]["entry"]["kind"] == "sandbox-view"

    def catalog(self):
        snapshot = self.store.snapshot()
        plugins = []
        for plugin_id, desired in snapshot["plugins"].items():
            local = desired.get("localPublisher")
            if local:
                # No vault locator or storage identity is needed by a renderer.
                desired = {**desired, "localPublisher": {
                    "publisherId": local["publisherId"], "publisherKeyId": local["publisherKeyId"],
                    "expiresAtMs": local["expiresAtMs"],
                    "status": self.local_statuses.get(plugin_id, "disabled"),
                }}
            try:
                digest = desired["packageSha256"]
                if digest not in self.metadata:
                    self.metadata[digest] = self.store.installed_metadata(snapshot["plugins"][plugin_id])
                manifest, blocked = self.metadata[digest]
                if local:
                    status = desired["localPublisher"]["status"]
                    blocked = f"LOCAL_APPROVAL_{status.upper()}" if status != "active" else None
            except Exception as exc:  # noqa: BLE001 -- a corrupt package stays individually inspectable
                plugins.append(
                    {
                        "id": plugin_id,
                        "desired": desired,
                        "error": str(exc),
                        "entries": [],
                    }
                )
                continue
            entries = []
            for entry in manifest["entries"]:
                runs = [
                    run
                    for (pid, eid), run in self.running.items()
                    if pid == plugin_id and eid == entry["id"]
                ]
                observed = [
                    {
                        "state": "running",
                        "instanceId": run.instance,
                        "identity": run.identity.to_wire(),
                    }
                    for run in runs
                    if self._current(run) and self.packages[plugin_id]["coreReady"]
                ]
                retained = self.retained.get((plugin_id, entry["id"]))
                if retained is not None:
                    observed.append(
                        {
                            "state": "pending-restart",
                            "instanceId": retained.instance,
                            "identity": retained.identity.to_wire(),
                        }
                    )
                if (
                    entry["kind"] == "data"
                    and plugin_id in self.packages
                    and entry["id"] in self.packages[plugin_id]["data"]
                ):
                    observed.append(
                        {
                            "state": "ready",
                            "identity": self.packages[plugin_id]["identity"].to_wire(),
                            "instanceId": "",
                        }
                    )
                observed += [
                    {key: value[key] for key in ("state", "instanceId", "identity")}
                    for session in self.sessions.values()
                    for value in session["entries"].values()
                    if value["pluginId"] == plugin_id
                    and value["entry"]["id"] == entry["id"]
                    and self._session_current(session, value)
                ]
                observed += [
                    {key: value[key] for key in ("state", "instanceId", "identity")}
                    for session in self.sessions.values()
                    for value in session["retired"].values()
                    if value["pluginId"] == plugin_id
                    and value["entry"]["id"] == entry["id"]
                ]
                if (
                    not observed
                    and desired["enabled"]
                    and "restart required" in self.errors.get(plugin_id, "")
                ):
                    observed = [
                        {
                            "state": "pending-restart",
                            "identity": ActivationIdentity(
                                plugin_id,
                                desired["version"],
                                desired["packageSha256"],
                                desired["generation"],
                            ).to_wire(),
                            "instanceId": "",
                        }
                    ]
                observed += [
                    {
                        "state": "unavailable",
                        "instanceId": value["instanceId"],
                        "identity": value["identity"],
                    }
                    for value in self.expired.values()
                    if not observed and value["pluginId"] == plugin_id
                    and value["identity"]["generation"] == desired["generation"]
                    and value["entry"]["id"] == entry["id"]
                ]
                observed += [
                    {
                        "state": "unavailable",
                        "instanceId": value["instanceId"],
                        "identity": value["identity"],
                    }
                    for session in self.sessions.values()
                    if time.monotonic() - session["seen"] > 120
                    for value in session["entries"].values()
                    if value["pluginId"] == plugin_id
                    and value["entry"]["id"] == entry["id"]
                ]
                entries.append({**entry, "observed": observed})
            plugins.append(
                {
                    "id": plugin_id,
                    "manifest": manifest,
                    "desired": desired,
                    "entries": entries,
                    "error": blocked or (
                        "signed marketplace release is unavailable or revoked"
                        if desired["enabled"]
                        and not self._marketplace_allowed(plugin_id, desired, snapshot)
                        else self.errors.get(plugin_id)
                    ),
                }
            )
        wanted = {record["packageSha256"] for record in snapshot["plugins"].values()}
        self.metadata = {
            key: value for key, value in self.metadata.items() if key in wanted
        }
        orphaned = [
            {
                "pluginId": value["pluginId"],
                "entryId": value["entry"]["id"],
                "state": value["state"],
                "identity": value["identity"],
            }
            for session in self.sessions.values()
            for value in session["retired"].values()
            if value["pluginId"] not in snapshot["plugins"]
        ]
        orphaned.extend(
            {
                "pluginId": plugin_id,
                "entryId": entry_id,
                "state": "pending-restart",
                "identity": run.identity.to_wire(),
            }
            for (plugin_id, entry_id), run in self.retained.items()
            if entry_id is not None and plugin_id not in snapshot["plugins"]
        )
        return {
            "revision": snapshot["revision"],
            "hostInstance": self.instance,
            "localPublisherPreview": getattr(self.store, "local_publishers", None) is not None,
            **({"practicePreview": True} if self.practice and self.ready and not self.safe_mode else {}),
            "safeMode": self.safe_mode,
            "executorsAttached": self.ready,
            "plugins": plugins,
            "orphaned": orphaned,
            "expiredInstances": len(self.expired),
            "appearance": snapshot.get("appearance", {}),
            "errors": dict(self.errors),
        }
