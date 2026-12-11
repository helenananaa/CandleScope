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

from app.plugin_lifecycle.pine import PINE_ID
from app.plugin_lifecycle.runtime import UnifiedRuntime
from app.plugin_lifecycle.script_runtime import ScriptRuntimeHost, pin_script
from app.plugin_lifecycle.store import PackageStore

DESCRIPTOR_ENV = "CANDLESCOPE_TEST_QUALIFIED_PINE_DESCRIPTOR"
# Exit statuses the unified executor's own stop produces (app/plugin_host/process.py):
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
    """The product chart host, counting the sidecar exchanges it sends."""

    def __init__(self, runtime):
        super().__init__(runtime)
        self.exchanges = Counter()

    @property
    def requests(self) -> int:
        return sum(self.exchanges.values())

    async def _call(self, run, operation, payload):
        self.exchanges[operation] += 1
        return await super()._call(run, operation, payload)


class UnifiedPine:
    """One profile's unified Pine activation and the chart host bound to it."""

    def __init__(self, profile: Path, *, app=None, descriptor: Path | None = None):
        self.descriptor = descriptor or qualified_descriptor()
        self.app = app if app is not None else SimpleNamespace(state=SimpleNamespace())
        self.profile = Path(profile)
        self.store = PackageStore(self.profile)
        self.isolated = False
        self.runtime = UnifiedRuntime(self.app, self.store)
        self.host = CountingScriptHost(self.runtime)
        # Every Pine sidecar process this profile started, oldest first.
        self.processes = []

    @property
    def run(self):
        return pin_script(self.runtime, PINE_ID)

    @property
    def starts(self) -> int:
        return len(self.processes)

    @property
    def journal(self) -> Path:
        """The running package's durable Pine session journal."""
        return Path(self.run.executor.context.storage) / "observations-v1.sqlite3"

    def _record(self):
        process = self.run.executor.transport.process
        if all(process is not known for known in self.processes):
            self.processes.append(process)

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

    async def reactivate(self, *, while_disabled=None):
        """Disable and enable the package again, as Settings does: a new sidecar and instance.

        while_disabled runs once the old sidecar has stopped, before the new one starts.
        """
        snapshot = self.store.snapshot()
        digest = snapshot["plugins"][PINE_ID]["packageSha256"]
        self.store.disable(PINE_ID, expected_revision=snapshot["revision"])
        await self.runtime.reconcile()
        if while_disabled is not None:
            while_disabled()
        self.store.activate(
            digest,
            expected_revision=self.store.snapshot()["revision"],
            acknowledgement=f"full-trust:{digest}",
        )
        await self.runtime.reconcile()
        if self.runtime.errors:
            raise RuntimeError(f"unified Pine did not restart: {self.runtime.errors}")
        self._record()

    async def stop(self):
        try:
            await self.runtime.stop()
        finally:
            if self.isolated:
                self.isolated = False
                _restore_previous_journal()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_exc):
        await self.stop()
