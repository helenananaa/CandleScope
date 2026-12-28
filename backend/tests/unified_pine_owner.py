"""The unified Pine package as the desktop app starts it, for indicator tests.

app.main stages the bundled Pine archive with UnifiedRuntime.prepare_startup,
starts the runtime and serves chart indicators through ScriptRuntimeHost. These
helpers do the same with the archive that prepare-desktop-plugins.py writes
beside unified-pine.json. CANDLESCOPE_TEST_QUALIFIED_PINE_DESCRIPTOR names that
descriptor; qualify_host_contracts.py and browser-suites-python.yml set it.

Each UnifiedPine owns one profile, so its Pine sessions and journal are its own.
While any is running, CANDLESCOPE_PINE_JOURNAL names a file that does not exist:
UnifiedRuntime would otherwise copy a developer's previous Pine journal from
~/.local/share/CandleScope/pine into the test profile.
"""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import signal
from types import SimpleNamespace

import pytest

from app.plugins.lifecycle.pine import PINE_ID
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.lifecycle.script_runtime import ScriptRuntimeHost, pin_script
from app.plugins.lifecycle.store import LifecycleError, PackageStore

DESCRIPTOR_ENV = "CANDLESCOPE_TEST_QUALIFIED_PINE_DESCRIPTOR"
# The sidecar puts the extracted archive first on sys.path, so these packages load
# from the archive whenever they are there. Requiring them keeps an interpreter with
# installed Pine wheels from standing in for an incomplete archive.
ARCHIVE_PACKAGES = ("pine_compat", "candlescope_plugin_pine_compat", "candlescope_plugin_sdk")
# Exit statuses the unified executor's own stop produces (app/plugins/host/process.py):
# a clean exit once stdin closes, its terminate signal, or its forced kill. Anything
# else, such as SIGSEGV, means the sidecar crashed.
OWNER_STOP_STATUSES = frozenset(
    {0, 1, 246} if os.name == "nt" else {0, -signal.SIGTERM, -signal.SIGKILL}
)
PREVIOUS_JOURNAL_ENV = "CANDLESCOPE_PINE_JOURNAL"
_isolation = {"live": 0, "saved": None}


def _isolate_previous_journal(profile: Path):
    if _isolation["live"] == 0:
        _isolation["saved"] = os.environ.get(PREVIOUS_JOURNAL_ENV)
        os.environ[PREVIOUS_JOURNAL_ENV] = str(profile / "no-previous-pine-journal.sqlite3")
    _isolation["live"] += 1


def _restore_previous_journal():
    _isolation["live"] -= 1
    if _isolation["live"] == 0:
        if _isolation["saved"] is None:
            os.environ.pop(PREVIOUS_JOURNAL_ENV, None)
        else:
            os.environ[PREVIOUS_JOURNAL_ENV] = _isolation["saved"]


def qualified_descriptor(*, required: bool = False) -> Path:
    value = os.environ.get(DESCRIPTOR_ENV)
    if not value:
        message = f"set {DESCRIPTOR_ENV} to the unified-pine.json that prepare-desktop-plugins.py writes"
        if required:
            raise SystemExit(message)
        pytest.skip(message)
    return Path(value)


class CountingScriptHost(ScriptRuntimeHost):
    """The product chart host, counting the sidecar exchanges it sends.

    ``calculations`` records each calculate exchange: how many bars it sent, the
    bars and output bases it named, and whether the sidecar answered with an
    output patch.
    """

    def __init__(self, runtime):
        super().__init__(runtime)
        self.exchanges = Counter()
        self.calculations = []

    @property
    def requests(self) -> int:
        return sum(self.exchanges.values())

    async def _send(self, run, operation, payload):
        self.exchanges[operation] += 1
        if operation != "calculate":
            return await super()._send(run, operation, payload)
        record = {
            "bars": len(payload["bars"]),
            "barsBase": (payload.get("barsPatch") or {}).get("base"),
            "outputBase": (payload.get("outputPatch") or {}).get("base"),
            "outputPatch": None,
        }
        self.calculations.append(record)
        result = await super()._send(run, operation, payload)
        record["outputPatch"] = result.get("outputPatch") is not None
        return result


class UnifiedPine:
    """One profile's unified Pine activation and the chart host bound to it."""

    def __init__(self, profile: Path, *, app=None, descriptor: Path | None = None):
        self.descriptor = descriptor or qualified_descriptor()
        self.app = app if app is not None else SimpleNamespace(state=SimpleNamespace())
        self.profile = Path(profile)
        from tests.plugin_signing_testkit import qualified_trust
        self.store = PackageStore(self.profile, trust=qualified_trust(self.descriptor))
        self.isolated = False
        self.runtime = UnifiedRuntime(self.app, self.store)
        self.host = CountingScriptHost(self.runtime)
        # Every Pine sidecar process this profile started, oldest first; those the
        # runtime stopped because the fixture disabled or stopped it; those a test
        # killed on purpose; and those that exited on their own before that.
        self.processes = []
        self.retired = []
        self.killed = []
        self.crashed = []

    @property
    def run(self):
        return pin_script(self.runtime, PINE_ID)

    @property
    def starts(self) -> int:
        """Pine sidecars started so far, including any a request itself started."""
        try:
            self._record()
        except LifecycleError:
            pass
        return len(self.processes)

    @property
    def journal(self) -> Path:
        """The running package's durable Pine session journal."""
        return Path(self.run.executor.context.storage) / "observations-v1.sqlite3"

    def _require_self_contained(self):
        root = Path(self.run.executor.context.root)
        missing = [name for name in ARCHIVE_PACKAGES if not (root / name / "__init__.py").is_file()]
        if not any((root / "pine_compat").glob("pine_compat*.so")) and not any(
                (root / "pine_compat").glob("pine_compat*.pyd")):
            missing.append("pine_compat engine extension")
        if missing:
            raise RuntimeError(f"the unified Pine archive lacks {', '.join(missing)}: {root}")

    def _record(self):
        self._require_self_contained()
        process = self.run.executor.transport.process
        if not _among(process, self.processes):
            self.processes.append(process)

    def _note_exits(self):
        for process in self.processes:
            if (process.returncode is not None
                    and not any(_among(process, group) for group in (self.retired, self.killed, self.crashed))):
                self.crashed.append(process)

    def _running(self):
        return [process for process in self.processes if process.returncode is None]

    async def start(self):
        _isolate_previous_journal(self.profile)
        self.isolated = True
        try:
            await self.runtime.prepare_startup(bundled={PINE_ID: self.descriptor})
            await self.runtime.start()
            if self.runtime.errors:
                raise RuntimeError(f"unified Pine did not start: {self.runtime.errors}")
            self._record()
        except BaseException:
            await self.stop()
            raise

    async def kill_sidecar(self):
        """Kill the current Pine sidecar, as a crash would; teardown expects its exit."""
        process = self.run.executor.transport.process
        self.killed.append(process)
        process.kill()
        await process.wait()

    async def disable(self):
        """Disable the package, as Settings does: the runtime stops its sidecar."""
        self._note_exits()
        running = self._running()
        snapshot = self.store.snapshot()
        self.digest = snapshot["plugins"][PINE_ID]["packageSha256"]
        self.store.disable(PINE_ID, expected_revision=snapshot["revision"])
        await self.runtime.reconcile()
        self.retired.extend(running)

    async def enable(self):
        """Enable the disabled package again: a new sidecar and instance."""
        self.store.activate(
            self.digest,
            expected_revision=self.store.snapshot()["revision"],
            acknowledgement=f"full-trust:{self.digest}",
        )
        await self.runtime.reconcile()
        if self.runtime.errors:
            raise RuntimeError(f"unified Pine did not restart: {self.runtime.errors}")
        self._record()

    async def reactivate(self, *, while_disabled=None):
        """Disable and enable the package again, as Settings does: a new sidecar and instance.

        while_disabled runs once the old sidecar has stopped, before the new one starts.
        """
        await self.disable()
        if while_disabled is not None:
            while_disabled()
        await self.enable()

    async def stop(self):
        self._note_exits()
        running = self._running()
        try:
            await self.runtime.stop()
        finally:
            self.retired.extend(running)
            if self.isolated:
                self.isolated = False
                _restore_previous_journal()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_exc):
        await self.stop()


def _among(process, processes):
    return any(process is known for known in processes)
