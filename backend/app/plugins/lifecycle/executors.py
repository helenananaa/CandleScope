"""Backend and process executors sharing one package activation identity."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import shutil
import sys
import tempfile
import uuid
from contextvars import ContextVar
from pathlib import Path

from app.plugins.host.errors import PlatformHostError
from app.plugins.host.process import SidecarProcessSpec
from app.plugins.host.transport import PlatformV2Transport
from app.plugins.security.sandbox import (
    SandboxPolicy,
    restricted_runtime_profile,
    sandbox_profile_name,
)

from . import restricted_node, restricted_python
from .script_bundle import SCRIPT_BUNDLES
from .store import LifecycleError

PROTOCOL = "candlescope.unified-entry/1"
# Contribution entries (hostApiVersion 2): how long a cancel may wait for its
# acknowledgement, and each lifecycle request (deactivate, shutdown) at stop.
CONTRIBUTION_CANCEL_TIMEOUT_SECONDS = 120.0
LIFECYCLE_TIMEOUT_SECONDS = 2.0
# At app shutdown the contribution entries' deactivate and shutdown hooks, and
# the provider drains before them, fit in this budget from the start of the
# stop: the desktop app kills the backend 15 s after quit.
QUIT_BUDGET_SECONDS = 10.0
# Cancels a busy sidecar may owe on top of the calls its providers admit, so
# that charts switching during a slow call do not crowd out live calls.
PENDING_CANCELS = 512
SCOPED_CHART_CALL = ContextVar("scoped_chart_call", default=False)


async def bounded(work, timeout):
    """Bound the wait even if in-process application code suppresses cancellation."""
    task = asyncio.ensure_future(work)

    def settled(done):
        if not done.cancelled():
            done.exception()

    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if done:
            return task.result()
        raise TimeoutError("plugin operation timed out; restart required")
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(settled)


class OwnedContext:
    """SDK-owned resources are revoked before cleanup; full trust is application code."""

    api_version = 1

    def __init__(self, app, identity, entry, root, current, publish):
        self.app, self.identity, self.entry, self.root = app, identity, entry, root
        self.id, self.entry_id = identity.plugin_id, entry.id
        self._current, self._publish = current, publish
        self.cleanups = []
        self.disposed = False
        self.storage = None
        self.trust = "full-trust"
        self.timeout = 10
        self.failure = lambda _error: None

    def ensure_current(self):
        if self.disposed or not self._current():
            raise LifecycleError("plugin activation was revoked")

    def publish(self, value):
        if SCOPED_CHART_CALL.get():
            raise LifecycleError("return chart results through the scoped call")
        self.ensure_current()
        self._publish(value)

    def track(self, cleanup):
        if not callable(cleanup):
            raise TypeError("cleanup must be callable")
        if self.disposed:
            value = cleanup()
            if inspect.isawaitable(value):

                async def finish():
                    await bounded(value, 5)

                asyncio.create_task(finish()).add_done_callback(
                    lambda task: None if task.cancelled() else task.exception()
                )
            raise LifecycleError("plugin activation was revoked")
        self.cleanups.append(cleanup)

    def task(self, coroutine):
        self.ensure_current()
        task = asyncio.create_task(coroutine)

        def finished(done):
            if not done.cancelled():
                error = done.exception()
                if error is not None and not self.disposed:
                    self.failure(error)

        task.add_done_callback(finished)

        async def stop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.track(stop)
        return task

    async def dispose(self):
        self.disposed = True
        errors = []
        for cleanup in reversed(self.cleanups):
            try:
                value = cleanup()
                if inspect.isawaitable(value):
                    await bounded(value, 5)
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                errors.append(str(exc))
        self.cleanups.clear()
        return errors


class BackendEntry:
    def __init__(self, context):
        self.context = context
        self.namespace = "candlescope_unified_" + uuid.uuid4().hex
        self.module = None

    def load(self):
        context = self.context
        path = context.root / context.entry.path
        spec = importlib.util.spec_from_file_location(
            self.namespace, path, submodule_search_locations=[str(path.parent)]
        )
        if spec is None or spec.loader is None:
            raise LifecycleError("backend entry cannot be imported")
        module = importlib.util.module_from_spec(spec)
        self.module = module
        sys.modules[self.namespace] = module
        spec.loader.exec_module(module)
        return module

    async def prepare(self, register):
        module = self.load()
        prepare = getattr(module, "prepare", None)
        if not callable(prepare):
            raise LifecycleError("startup entry must export prepare(context)")
        self.context.wrap_factory = register
        await self._run_hook(prepare)

    async def start(self):
        module = self.module if self.module is not None else self.load()
        activate = getattr(module, "activate", None)
        if not callable(activate):
            raise LifecycleError("backend entry must export activate(context)")
        await self._run_hook(activate)

    async def _run_hook(self, hook):
        context = self.context
        value = hook(context)
        if inspect.isawaitable(value):

            async def finish_activation():
                cleanup = await value
                if callable(cleanup):
                    context.track(cleanup)

            await bounded(finish_activation(), context.timeout)
        elif callable(value):
            context.track(value)
        context.ensure_current()

    async def invoke(self, payload):
        return await self._invoke("invoke", payload)

    async def compute_chart(self, payload):
        token = SCOPED_CHART_CALL.set(True)
        try:
            return await self._invoke("compute_chart", payload)
        finally:
            SCOPED_CHART_CALL.reset(token)

    async def _invoke(self, name, payload):
        self.context.ensure_current()
        handler = getattr(self.module, name, None)
        if not callable(handler):
            raise LifecycleError(f"entry does not export {name}(context, payload)")
        value = handler(self.context, payload)
        return (
            await bounded(value, self.context.timeout)
            if inspect.isawaitable(value)
            else value
        )

    async def stop(self):
        # Mark revoked even when arbitrary plugin cleanup fails.
        self.context.disposed = True
        deactivate = getattr(self.module, "deactivate", None)
        if callable(deactivate):
            self.context.cleanups.append(lambda: deactivate(self.context))
        errors = await self.context.dispose()
        for name in tuple(sys.modules):
            if name == self.namespace or name.startswith(self.namespace + "."):
                sys.modules.pop(name, None)
        if errors:
            raise LifecycleError("; ".join(errors))


class SidecarEntry:
    def __init__(
        self, context, instance_id, executables, capabilities=None, contribution_calls=1
    ):
        from .diagnostics import Calls

        self.calls = Calls()
        self.context, self.instance_id = context, instance_id
        # EntryCapabilities of a version 2 entry with contributions, else None.
        self.capabilities = capabilities
        # Loop time by which its lifecycle hooks must end (app shutdown).
        self.hook_deadline: float | None = None
        entry, root = context.entry, context.root
        path = root / entry.path
        self.node_copy = None
        self.python_copy = None
        isolated_node = context.trust == "restricted" and entry.runtime == "node-module"
        if isolated_node:
            # Grant RX only on a private copy, never on a system Node install.
            executable, arguments = None, restricted_node.arguments(root, path)
        elif entry.runtime == "native-executable":
            path.chmod(0o700)
            executable, arguments = path, ()
        else:
            executable = executables.get(entry.runtime)
            if not executable:
                raise LifecycleError(f"runtime unavailable: {entry.runtime}")
            arguments = (
                (
                    "-I",
                    "-X",
                    "utf8",
                    "-B",
                    "-u",
                    "-c",
                    "import runpy,sys;sys.path.insert(0,sys.argv[1]);runpy.run_path(sys.argv[2],run_name='__main__')",
                    str(root),
                    str(path),
                )
                if entry.runtime == "python-module"
                else ("-jar", str(path))
                if entry.runtime == "java-jar"
                else ("run", str(path))
                if entry.runtime == "wasm-component"
                else (str(path),)
            )
        policy = None
        if context.trust == "restricted":
            scratch = tempfile.TemporaryDirectory(prefix="candlescope-sandbox-")
            try:
                launch = Path(scratch.name)
                if isolated_node:
                    binary = launch / "bin"
                    binary.mkdir()
                    self.node_copy = executable = binary / "node.exe"
                    launch = launch / "control"
                elif entry.runtime == "python-module" and sys.platform == "win32":
                    restricted_python.verify_host(executable)
                    self.python_copy = executable = launch / "bin" / "python.exe"
                    launch = launch / "control"
                policy = restricted_policy(context, executable, launch)
            except BaseException:
                scratch.cleanup()
                raise
            if isolated_node or self.python_copy:
                context.track(lambda: restricted_node.cleanup(scratch))
            else:
                context.track(scratch.cleanup)
        script = SCRIPT_BUNDLES.get(context.id)
        max_processes = 1
        if (
            script is not None
            and context.trust == "full-trust"
            and entry.runtime == "python-module"
            and entry.id == script.entry
        ):
            max_processes = script.max_processes
        self.transport = PlatformV2Transport(
            SidecarProcessSpec(
                identity=f"{context.id}:{entry.id}",
                executable=Path(executable),
                arguments=arguments,
                working_directory=root,
                manage_process_tree=True,
                max_processes=max_processes,
                # Version 2 contribution entries speak the Platform v2 invoke
                # protocol: a cancelled call sends cancel, as Platform v2
                # sidecars do, so closing one chart does not stop the others.
                terminate_on_cancel=capabilities is None,
                trust_level="untrusted"
                if context.trust == "restricted"
                else "local-trusted",
                sandbox_policy=policy,
            ),
            plugin_id=context.id,
            entrypoint_id=entry.id,
            host_call_handler=None if capabilities is None else capabilities.handle,
            # Each contribution call has at most one host call at a time, so as
            # many as calls can be in flight; a provider's approved concurrency
            # never turns into a protocol failure.
            **(
                {}
                if capabilities is None
                else {
                    # contribution_calls: the most calls its providers' gates
                    # admit at once. Each may make one host call at a time
                    # (EntryCapabilities.handle), but a call cancelled here may
                    # still send one before the sidecar reads the cancel; that
                    # one is refused, and the slack keeps it from failing the
                    # transport. The same slack is for owed cancels.
                    "max_host_calls": contribution_calls + PENDING_CANCELS,
                    "max_in_flight": contribution_calls + PENDING_CANCELS,
                    # A synchronous SDK sidecar reads cancel only after the
                    # call it is computing returns.
                    "cancel_timeout_seconds": CONTRIBUTION_CANCEL_TIMEOUT_SECONDS,
                }
            ),
        )

        # The transport also reserves slots for in-flight cancellations.
        # Those extra frames are never additional capacity for an author.
        self.call_capacity = contribution_calls if capabilities is not None else self.transport.max_in_flight

    async def start(self):
        if self.node_copy:
            await restricted_node.provision(self.node_copy)
        if self.python_copy:
            await restricted_python.provision(self.python_copy)
        identity = {
            **self.context.identity.to_wire(),
            "entryId": self.context.entry_id,
            "instanceId": self.instance_id,
        }
        self.transport.set_active_generation(self.context.identity.generation)
        await self.transport.start()
        params = {
            "protocol": PROTOCOL,
            "identity": identity,
            "storage": str(self.context.storage),
        }
        if self.capabilities is not None:
            # hostApiVersion 2: the handles this activation was approved for.
            params["capabilities"] = self.capabilities.mint()
        result = await self.transport.request(
            "activate",
            params,
            generation=self.context.identity.generation,
            timeout=10,
        )
        if result != {"protocol": PROTOCOL, "identity": identity}:
            raise LifecycleError(
                "sidecar did not acknowledge the exact unified entry identity"
            )

    def _legacy_frames(self):
        if self.capabilities is not None:
            # A version 2 entry with contributions speaks only their protocol.
            raise LifecycleError("this entry serves contributions only")

    async def _call(self, *args, **kwargs):
        with self.calls.observe():
            return await self.transport.request(*args, **kwargs)

    async def invoke(self, payload):
        self._legacy_frames()
        return await self._call(
            "invoke",
            {"input": payload},
            generation=self.context.identity.generation,
            timeout=10,
        )

    async def invoke_contribution(
        self, contribution_id, payload, *, timeout=10, closing=False
    ):
        """Invoke one contribution; its host calls may spend this entry's handles.

        ``closing``: a stream.close sent while the package's providers drain.
        """
        if self.capabilities is None:
            raise LifecycleError("entry has no contributions")
        action = payload.get("operation") == "service.call" and payload.get("mode") == "command"
        with self.capabilities.invocation(contribution_id, closing=closing, user_action=action) as context:
            request = asyncio.ensure_future(
                self._call(
                    "invoke",
                    {
                        "contributionId": contribution_id,
                        "input": payload,
                        "requestContext": context.to_wire(),
                    },
                    generation=self.context.identity.generation,
                    timeout=timeout,
                )
            )
            self.capabilities.invoking[context] = request
            try:
                return await request
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or not request.cancelled():
                    raise
                # The package's providers drain; this call was ended for them.
                raise LifecycleError("provider is being removed") from None

    async def compute_chart(self, payload):
        self._legacy_frames()
        return await self._call(
            "chart.compute",
            payload,
            generation=self.context.identity.generation,
            timeout=10,
        )

    async def _goodbye(self):
        """Deactivate and shut down a contribution entry, as Platform v2 stops
        its sidecars, so the plugin's own lifecycle hooks run."""
        transport = self.transport
        if (
            transport.process is None
            or transport.process.returncode is not None
            or transport.fatal_error is not None
        ):
            return
        loop = asyncio.get_running_loop()

        def budget():
            if self.hook_deadline is None:
                return LIFECYCLE_TIMEOUT_SECONDS
            return min(LIFECYCLE_TIMEOUT_SECONDS, self.hook_deadline - loop.time())

        # As the Platform v2 supervisor does: a failed deactivate still shuts
        # down, with the activation's generation, if the process can take it.
        shutdown_generation = self.context.identity.generation
        if budget() <= 0:
            return
        with contextlib.suppress(PlatformHostError):
            await transport.request(
                "deactivate",
                {"reason": "unified-stop"},
                generation=shutdown_generation,
                timeout=budget(),
            )
            shutdown_generation = 0
            transport.set_active_generation(0)
        if transport.fatal_error is not None or budget() <= 0:
            return
        transport.expect_process_exit()
        with contextlib.suppress(PlatformHostError):
            await transport.request(
                "shutdown",
                {},
                generation=shutdown_generation,
                timeout=budget(),
            )
            if (self.node_copy or self.python_copy) and transport.process and budget() > 0:
                # Let the launcher reap the child before removing its runtime.
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(min(0.5, budget())):
                        await transport.process.wait()

    async def stop(self):
        self.context.disposed = True
        try:
            if self.capabilities is not None:
                # Handles die before the process: a late host call finds none.
                self.capabilities.revoke()
                await self._goodbye()
        finally:
            # Even if recording the revocation failed, the process goes.
            try:
                await self.transport.close()
            finally:
                errors = await self.context.dispose()
        if errors:
            raise LifecycleError("; ".join(errors))


def restricted_policy(context, executable, launch_directory):
    profile = restricted_runtime_profile(context.entry.runtime)
    if not profile.supported():
        raise LifecycleError(
            "restricted sidecar requires a qualified isolated runtime; unavailable"
        )
    if context.entry.runtime == "python-module":
        if launch_directory.name != "control" or executable != launch_directory.parent / "bin" / "python.exe":
            raise LifecycleError("unverified isolated Python runtime")
        extras = (executable.parent,)
    elif context.entry.runtime == "node-module":
        # Only accept the specific sibling directory created by SidecarEntry.
        if launch_directory.name != "control" or executable != launch_directory.parent / "bin" / "node.exe":
            raise LifecycleError(restricted_node.UNAVAILABLE)
        extras = (executable.parent,)
    else:
        extras = ()
    return SandboxPolicy(
        profile_name=sandbox_profile_name(
            context.id,
            context.identity.package_sha256,
            int(context.identity.plugin_version.split(".")[0]),
        ),
        installation_directory=context.root,
        private_directory=context.storage,
        runtime_directory=launch_directory,
        additional_read_only_paths=extras,
        memory_limit_bytes=profile.memory_limit_bytes,
        cpu_rate_percent=profile.cpu_rate_percent,
        cpu_time_seconds=profile.runtime_cpu_time_seconds,
        disk_limit_bytes=profile.disk_limit_bytes,
        max_processes=profile.max_processes,
        max_wall_seconds=profile.runtime_wall_seconds,
    )


def default_executables():
    # Windows venv python.exe is a redirector: it would consume the only
    # allowed job slot before the verified plugin interpreter can start.
    python = sys.executable
    if sys.platform == "win32" and sys.prefix != sys.base_prefix:
        python = sys._base_executable
    return {
        "python-module": python,
        "node-module": shutil.which("node"),
        "java-jar": shutil.which("java"),
        "wasm-component": shutil.which("wasmtime"),
    }
