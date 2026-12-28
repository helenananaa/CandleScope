"""Unified provider packages (ADR-PLUGIN-001 P3, ADR-DATA-002 D6a/D6b).

The Platform v2 FX examples, packaged as hostApiVersion 2 unified packages, run
in real sidecars: their series identity, the user's key through the Host
gateway, draining before removal, and handles that stop working with their
activation.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import subprocess
import sys
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.plugin_signing_testkit import sign_fixture
from candlescope_plugin_sdk.platform_v2 import HostCallRequest, HostHttpRequest
from app.data_engine.ingestion.models import StreamDescriptor, StreamType, TransportRequest
from app.exchanges import get_exchange_registry
from app.plugins.capabilities.gateway.network import PinnedHttpResponse
from app.plugins.host.errors import (
    PlatformHostRemoteError,
    PlatformHostRequestError,
    PlatformHostTransportError,
)
from app.plugins.lifecycle import LifecycleError, PackageStore, build_package, grants
from app.plugins.lifecycle import capabilities as capabilities_module
from app.plugins.lifecycle import providers as providers_module
from app.plugins.lifecycle.capabilities import UnifiedCapabilities
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.audit import AuditLog
from tests.test_plugin_provider_credentials import (
    EURUSD,
    KEY,
    MINUTE_MS,
    MONDAY_MS,
    PUBLIC_IP,
    _key_store,
    _Transport,
)
from tests.test_plugin_provider_v2 import EURUSD_SERIES

pytestmark = pytest.mark.usefixtures("signed_plugin_host")

REPO = Path(__file__).resolve().parents[2]
SDK = REPO / "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk"
EXAMPLES = REPO / "examples/unified-plugins"
KEYED = "candlescope.keyed-fx-provider"


def provider_package(
    tmp_path: Path, name: str, version: str | None = None, *, entry: str | None = None
) -> Path:
    """An example provider with the plugin SDK next to its entry, as it ships."""
    source = tmp_path / f"{name}-{version or 'example'}-source"
    shutil.copytree(EXAMPLES / name, source, ignore=shutil.ignore_patterns("README*"))
    if entry is not None:
        (source / "provider.py").write_text(entry)
    if version is not None:
        manifest = json.loads((source / "manifest.json").read_text())
        manifest["version"] = version
        (source / "manifest.json").write_text(json.dumps(manifest))
    shutil.copytree(
        SDK,
        source / "candlescope_plugin_sdk",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    output = tmp_path / f"{name}-{version or 'example'}.cspkg"
    build_package(source, output, signer=sign_fixture)
    return output


def approve(store: PackageStore, source: Path):
    staged = store.stage(source)
    store.activate(
        staged.sha256,
        expected_revision=store.snapshot()["revision"],
        acknowledgement=grants.acknowledgement(staged.manifest, staged.sha256),
    )
    return staged


BARS = [
    {"t": MONDAY_MS + index * MINUTE_MS, "o": 1.08, "h": 1.09, "l": 1.07, "c": 1.085, "v": 12}
    for index in range(3)
]


def bars_response() -> PinnedHttpResponse:
    return PinnedHttpResponse(
        200, (("content-type", "application/json"),),
        json.dumps({"bars": BARS, "account": KEY}).encode(),
    )


class _Blocking(_Transport):
    """The vendor holds the first request until the test releases it."""

    def __init__(self, *responses: PinnedHttpResponse) -> None:
        super().__init__(*responses)
        self.entered = threading.Event()
        self.release = threading.Event()

    def request(self, request, **kwargs):
        if not self.entered.is_set():
            self.entered.set()
            self.release.wait(30)
        return super().request(request, **kwargs)


@asynccontextmanager
async def owner(tmp_path: Path, transport=None, clock=None, resolver=None):
    runtime = UnifiedRuntime(
        SimpleNamespace(state=SimpleNamespace()), PackageStore(tmp_path / "unified")
    )
    if transport is not None:
        runtime._capabilities = UnifiedCapabilities(
            AuditLog(tmp_path / "audit-v2" / "events"),
            current=runtime._capability_current,
            alive=runtime._capability_alive,
            snapshot=runtime.store.snapshot,
            network_resolver=resolver or (lambda host, port: (PUBLIC_IP,)),
            network_transport=transport,
            **({} if clock is None else {"clock": clock}),
        )
    registry = get_exchange_registry()
    try:
        await runtime.start()
        yield runtime
    finally:
        await runtime.stop()
        for exchange in ("mock-fx", "keyed-fx"):
            if registry.has(exchange):
                registry.unregister(exchange)


def history_request(exchange: str, identity=EURUSD) -> TransportRequest:
    return TransportRequest(
        descriptor=StreamDescriptor(
            "EURUSD", StreamType.KLINE, interval="1m", exchange=exchange,
            market_type="forex", series_identity=identity,
        ),
        limit=3, start_ms=MONDAY_MS, end_ms=MONDAY_MS + 2 * MINUTE_MS,
    )


@pytest.mark.anyio
async def test_a_unified_fx_provider_serves_its_series_and_leaves_with_its_package(tmp_path):
    registry = get_exchange_registry()
    async with owner(tmp_path) as runtime:
        staged = approve(runtime.store, provider_package(tmp_path, "mock-fx-provider"))
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        run = runtime.running[(staged.manifest.id, "provider")]
        timeouts = []
        invoke = run.executor.invoke_contribution

        async def recording(contribution_id, payload, **options):
            timeouts.append(options["timeout"])
            return await invoke(contribution_id, payload, **options)

        run.executor.invoke_contribution = recording
        # The transport carries every call the providers' gates admit at once.
        expected = providers_module.entry_calls(
            providers_module.provider_contributions(staged.manifest), "provider"
        )
        from app.plugins.lifecycle.executors import PENDING_CANCELS

        transport = run.executor.transport
        # Room above them for owed cancels, and for a host call that a call
        # cancelled here still sends before the sidecar reads its cancel.
        assert (transport.max_host_calls, transport.max_in_flight) == (
            expected + PENDING_CANCELS, expected + PENDING_CANCELS,
        )
        pages = await asyncio.gather(*(
            invoke("symbols", {"operation": "symbols.list", "marketType": "forex", "limit": 10},
                   timeout=30)
            for _ in range(expected)
        ))
        assert all(page["symbols"] for page in pages)
        # D6a: symbol rows carry their venue and asset class.
        [euro, _] = await registry.get("mock-fx").list_symbols("forex")
        assert (euro.symbol, euro.venue, euro.asset_class) == ("EURUSD", "mock-ecn", "forex")
        assert await registry.get("mock-fx").fetch_history(
            history_request("mock-fx", EURUSD_SERIES)
        )
        # The provider runtime's own deadlines (30 s for a symbol page) govern.
        assert timeouts and set(timeouts) == {providers_module.PROVIDER_CALL_TIMEOUT_SECONDS}
        runtime.store.disable(staged.manifest.id, expected_revision=1)
        await runtime.reconcile()
        assert not registry.has("mock-fx")
        assert not runtime.running


async def keyed(tmp_path: Path, runtime, version: str | None = None):
    staged = approve(runtime.store, provider_package(tmp_path, "keyed-fx-provider", version))
    await runtime.reconcile()
    assert not runtime.errors, runtime.errors
    return staged, runtime.running[(KEYED, "provider")]


def gateway_call(capabilities, context) -> HostCallRequest:
    handle = next(
        handle for handle, grant in capabilities.grants.items()
        if grant.permission_id == "network.connect"
    )
    params = HostHttpRequest(
        "GET", "https://fx.example.com/v1/bars?symbol=EURUSD", {"accept": "application/json"}
    ).to_host_params()
    return HostCallRequest(handle, "network.http.request", params, context)


@pytest.mark.anyio
async def test_a_unified_keyed_provider_reads_history_with_the_users_key(tmp_path, monkeypatch):
    bars = BARS
    transport = _Transport(bars_response(), bars_response())
    registry = get_exchange_registry()
    readers = []
    snapshot = PackageStore.snapshot

    def recording(store):
        readers.append(threading.current_thread() is threading.main_thread())
        return snapshot(store)

    monkeypatch.setattr(PackageStore, "snapshot", recording)
    async with owner(tmp_path, transport) as runtime:
        staged = approve(runtime.store, provider_package(tmp_path, "keyed-fx-provider"))
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        keys, _ = _key_store(tmp_path)
        provider = registry.get_plugin("keyed-fx")
        # Nothing saved yet: the gateway refuses and nothing reaches the vendor.
        with pytest.raises(PlatformHostRemoteError) as missing:
            await provider.fetch_history(history_request("keyed-fx"))
        assert missing.value.details["remoteCode"] == "PLUGIN_CREDENTIAL_MISSING"
        assert transport.requests == []
        keys.save(f"{KEYED}:keyed-fx", "apiKey", KEY)
        readers.clear()
        messages = await provider.fetch_history(history_request("keyed-fx"))
        # The store lock may be held by an installer: provider calls read the
        # store off the event loop.
        assert readers and not any(readers)
        assert [item.payload["payload"]["openTimeMs"] for item in messages] == [
            bar["t"] for bar in bars
        ]
        [sent] = transport.requests
        assert (sent.host, sent.headers["x-api-key"]) == ("fx.example.com", KEY)
        # The handles belong to this activation: a new generation ends them.
        lease_holder = runtime.running[(KEYED, "provider")].executor.capabilities
        assert lease_holder.grants
        runtime.store.disable(KEYED, expected_revision=1)
        assert not runtime._capability_current(
            KEYED, staged.sha256, lease_holder.identity.generation, runtime.store.snapshot()
        )
        await runtime.reconcile()
        assert not registry.has("keyed-fx")
        assert not lease_holder.grants
        events = b"".join(
            path.read_bytes() for path in (tmp_path / "audit-v2" / "events").glob("*.json")
        )
        assert KEY.encode() not in events


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["disable", "upgrade"])
async def test_removal_drains_providers_while_the_old_handles_still_work(tmp_path, change):
    registry = get_exchange_registry()
    async with owner(tmp_path, _Transport(*(
        PinnedHttpResponse(200, (), b"{}") for _ in range(3)
    ))) as runtime:
        staged, run = await keyed(tmp_path, runtime)
        generation = run.identity.generation
        market = registry.get_plugin("keyed-fx")._market_contribution
        seen = []
        clear = runtime.providers.providers.clear_plugin
        capabilities = run.executor.capabilities

        async def recording(plugin_id, *, reason):
            # The record already names the change; the old entry still runs and
            # its handles still work, so a pending stream.close can use the key.
            seen.append((
                runtime._alive(run),
                runtime._capability_current(
                    KEYED, staged.sha256, generation, runtime.store.snapshot()
                ),
                runtime._capability_alive(KEYED, staged.sha256, generation),
                bool(capabilities.grants),
            ))
            runtime.providers.providers.clear_plugin = clear  # only this removal
            # Only stream.close reaches a draining entry.
            with pytest.raises(LifecycleError, match="not running"):
                await runtime.providers._invoke(market, {"operation": "symbols.list"})
            # A read still in flight cannot spend the handles; a closing stream can.
            with capabilities.invocation("market-data") as reading:
                with pytest.raises(PlatformHostRequestError, match="only closing streams"):
                    await capabilities.handle(gateway_call(capabilities, reading))
            with capabilities.invocation("market-data", closing=True) as closing:
                result = await capabilities.handle(gateway_call(capabilities, closing))
                assert "bodyBase64" in result
            # So can one that began before the change.
            result = await capabilities.handle(gateway_call(capabilities, early))
            assert "bodyBase64" in result
            await clear(plugin_id, reason=reason)

        runtime.providers.providers.clear_plugin = recording
        opened = capabilities.invocation("market-data", closing=True)
        early = opened.__enter__()
        if change == "disable":
            runtime.store.disable(KEYED, expected_revision=1)
        else:
            approve(runtime.store, provider_package(tmp_path, "keyed-fx-provider", "0.1.1"))
        # Committed, not yet reconciled: a closing stream still has its key.
        with capabilities.invocation("market-data", closing=True) as closing:
            assert "bodyBase64" in await capabilities.handle(gateway_call(capabilities, closing))
        with capabilities.invocation("market-data") as reading:
            with pytest.raises(PlatformHostRequestError, match="only closing streams"):
                await capabilities.handle(gateway_call(capabilities, reading))
        await runtime.reconcile()
        opened.__exit__(None, None, None)
        assert seen == [(True, False, True, True)]
        assert not runtime._capability_alive(KEYED, staged.sha256, generation)
        assert not run.executor.capabilities.grants
        if change == "disable":
            assert not registry.has("keyed-fx")
        else:
            assert not runtime.errors, runtime.errors
            upgraded = runtime.running[(KEYED, "provider")]
            assert upgraded is not run and upgraded.identity.plugin_version == "0.1.1"
            assert registry.get_plugin("keyed-fx")._market_contribution is not market
        # A late stream.close of the old activation never reaches its replacement,
        # nor reaches another instance of the same activation.
        with pytest.raises(LifecycleError, match="not running"):
            await runtime.providers._invoke(market, {"operation": "stream.close", "streamId": "s"})
        if change == "upgrade":
            current = registry.get_plugin("keyed-fx")._market_contribution
            with pytest.raises(LifecycleError, match="not running"):
                await runtime.providers._invoke(
                    dataclasses.replace(current, instance="another-instance"),
                    {"operation": "symbols.list"},
                )


@pytest.mark.anyio
async def test_cancelling_one_read_keeps_the_provider_and_ends_its_gateway_call(tmp_path):
    transport = _Blocking(bars_response(), bars_response())
    registry = get_exchange_registry()
    async with owner(tmp_path, transport) as runtime:
        _, run = await keyed(tmp_path, runtime)
        _key_store(tmp_path)[0].save(f"{KEYED}:keyed-fx", "apiKey", KEY)
        provider = registry.get_plugin("keyed-fx")
        capabilities = run.executor.capabilities
        network = runtime.capabilities.network
        try:
            # A chart closes while its read waits on the vendor.
            read = asyncio.create_task(provider.fetch_history(history_request("keyed-fx")))
            for _ in range(500):
                if transport.entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert transport.entered.is_set()
            read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await read
            for _ in range(500):
                if not capabilities.in_flight and not sum(network._active.values()):
                    break
                await asyncio.sleep(0.01)
            # Its gateway call ended with it and gave back its connection slot.
            assert not capabilities.in_flight
            assert not sum(network._active.values())
            # The sidecar still runs and serves the next read.
            assert runtime._current(run)
            messages = await provider.fetch_history(history_request("keyed-fx"))
            assert [item.payload["payload"]["openTimeMs"] for item in messages] == [
                bar["t"] for bar in BARS
            ]
            assert runtime.running[(KEYED, "provider")] is run
        finally:
            transport.release.set()


@pytest.mark.anyio
async def test_an_upgrade_takes_the_exchange_when_the_old_teardown_outlives_its_grace(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(providers_module, "PROVIDER_REMOVAL_GRACE_SECONDS", 0.2)
    registry = get_exchange_registry()
    async with owner(tmp_path, _Transport()) as runtime:
        await keyed(tmp_path, runtime)
        old = registry.get_plugin("keyed-fx")

        async def stuck(reason):
            # e.g. a stream close still waiting for its channel's rate limit.
            await asyncio.Event().wait()

        old.shutdown = stuck
        _, upgraded = await keyed(tmp_path, runtime, "0.1.1")
        assert upgraded.identity.plugin_version == "0.1.1"
        assert registry.get_plugin("keyed-fx") is not old
        assert not runtime.providers.overdue


@pytest.mark.anyio
async def test_handles_are_renewed_while_their_activation_runs(tmp_path):
    now = [1_000.0]
    transport = _Transport(bars_response(), bars_response())
    registry = get_exchange_registry()
    async with owner(tmp_path, transport, clock=lambda: now[0]) as runtime:
        _, run = await keyed(tmp_path, runtime)
        _key_store(tmp_path)[0].save(f"{KEYED}:keyed-fx", "apiKey", KEY)
        provider = registry.get_plugin("keyed-fx")
        capabilities = run.executor.capabilities
        assert capabilities.renewal is not None
        now[0] += 20 * 3_600
        # The activation quota is per renewal period: a spent one comes back.
        broker = runtime.capabilities.broker
        broker._activation_calls[(
            KEYED, capabilities.instance_id, capabilities.identity.generation,
            "network.http.request",
        )] = capabilities_module.CALLS_PER_PERIOD
        with pytest.raises(PlatformHostRemoteError) as spent:
            await provider.fetch_history(history_request("keyed-fx"))
        assert spent.value.details["remoteCode"] == "CAPABILITY_CALL_QUOTA_EXCEEDED"
        capabilities.renew()
        # 40 hours after activation, past the first expiry: still working.
        now[0] += 20 * 3_600
        assert await provider.fetch_history(history_request("keyed-fx"))
        # Unrenewed, they lapse.
        now[0] += 25 * 3_600
        with pytest.raises(PlatformHostRemoteError) as lapsed:
            await provider.fetch_history(history_request("keyed-fx"))
        assert lapsed.value.details["remoteCode"] == "CAPABILITY_HANDLE_INVALID"


@pytest.mark.anyio
async def test_a_failed_revocation_still_stops_the_sidecar(tmp_path):
    async with owner(tmp_path, _Transport()) as runtime:
        _, run = await keyed(tmp_path, runtime)
        process = run.executor.transport.process

        def broken():
            raise RuntimeError("audit log unwritable")

        run.executor.capabilities.revoke = broken
        runtime.store.disable(KEYED, expected_revision=1)
        await runtime.reconcile()
        assert process.returncode is not None
        assert "cleanup failed" in runtime.errors[KEYED]


@pytest.mark.anyio
async def test_a_cancelled_removal_is_still_bounded_at_shutdown(tmp_path, monkeypatch):
    monkeypatch.setattr(providers_module, "PROVIDER_REMOVAL_GRACE_SECONDS", 1.0)
    registry = get_exchange_registry()
    async with owner(tmp_path, _Transport()) as runtime:
        await keyed(tmp_path, runtime)

        async def stuck(reason):
            await asyncio.Event().wait()

        registry.get_plugin("keyed-fx").shutdown = stuck
        removal = asyncio.create_task(runtime.providers.remove(KEYED, reason="unified-change"))
        await asyncio.sleep(0.05)
        removal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await removal
        assert KEYED in runtime.providers.overdue
        # Shutdown waits no longer than the drain's grace, then ends the teardown.
        await asyncio.wait_for(runtime.providers.stop(), 3)
        assert not registry.has("keyed-fx")


SLOW_HOOKED_ENTRY = """
import time
from pathlib import Path

from candlescope_plugin_sdk.platform_v2.examples.mock_fx_provider import MockFxProviderPlugin
from candlescope_plugin_sdk.unified.platform import serve_unified_platform_plugin

LOG = Path({log!r})


class Plugin(MockFxProviderPlugin):
    slow = True

    def invoke(self, request):
        if request.input.get("operation") == "history.read" and Plugin.slow:
            # Busy computing: this process reads its next frame only afterwards.
            Plugin.slow = False
            time.sleep(2)
        return super().invoke(request)

    def deactivate(self, reason):
        with LOG.open("a") as log:
            log.write("deactivate " + reason + "\\n")
        super().deactivate(reason)
        if {failing!r}:
            raise RuntimeError("flush failed")

    def shutdown(self):
        with LOG.open("a") as log:
            log.write("shutdown\\n")


raise SystemExit(serve_unified_platform_plugin(Plugin()))
"""


@pytest.mark.anyio
@pytest.mark.parametrize("failing", [False, True])
async def test_a_busy_provider_survives_a_cancel_and_runs_its_hooks_at_stop(tmp_path, failing):
    log = tmp_path / "hooks.log"
    registry = get_exchange_registry()
    async with owner(tmp_path) as runtime:
        staged = approve(runtime.store, provider_package(
            tmp_path, "mock-fx-provider",
            entry=SLOW_HOOKED_ENTRY.format(log=str(log), failing=failing),
        ))
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        run = runtime.running[(staged.manifest.id, "provider")]
        provider = registry.get("mock-fx")
        read = asyncio.create_task(provider.fetch_history(history_request("mock-fx", EURUSD_SERIES)))
        await asyncio.sleep(0.5)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        # The cancel is read once the busy call returns; the sidecar stays.
        await asyncio.sleep(2.5)
        assert runtime._current(run), run.executor.transport.fatal_error
        assert await provider.fetch_history(history_request("mock-fx", EURUSD_SERIES))
        process = run.executor.transport.process
        runtime.store.disable(staged.manifest.id, expected_revision=1)
        await runtime.reconcile()
        # Stopping ran the plugin's own lifecycle hooks before the process went,
        # shutdown also after a deactivate hook failed.
        assert log.read_text().splitlines() == ["deactivate unified-stop", "shutdown"]
        assert process.returncode is not None


@pytest.mark.anyio
async def test_the_drain_stops_other_host_calls_before_they_reach_the_vendor(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def resolver(host, port):
        # The read waits on DNS when the package is disabled.
        entered.set()
        release.wait(30)
        return (PUBLIC_IP,)

    transport = _Transport(bars_response())
    registry = get_exchange_registry()
    async with owner(tmp_path, transport, resolver=resolver) as runtime:
        _, run = await keyed(tmp_path, runtime)
        _key_store(tmp_path)[0].save(f"{KEYED}:keyed-fx", "apiKey", KEY)
        provider = registry.get_plugin("keyed-fx")
        read = asyncio.create_task(provider.fetch_history(history_request("keyed-fx")))
        try:
            for _ in range(500):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set()
            clear = runtime.providers.providers.clear_plugin

            async def draining(plugin_id, *, reason):
                runtime.providers.providers.clear_plugin = clear
                # The read ended with the drain and gave back its provider slot.
                for _ in range(100):
                    if read.done():
                        break
                    await asyncio.sleep(0.01)
                assert read.done()
                # DNS answers while the providers drain: the read must not go on.
                release.set()
                await asyncio.sleep(0.3)
                assert transport.requests == []
                await clear(plugin_id, reason=reason)

            runtime.providers.providers.clear_plugin = draining
            runtime.store.disable(KEYED, expected_revision=1)
            await runtime.reconcile()
            assert not runtime.errors.get(KEYED), runtime.errors
            with pytest.raises(Exception):
                await read
        finally:
            release.set()
        assert transport.requests == []


@pytest.mark.anyio
async def test_an_abandoned_session_drops_its_queued_close_and_reports_disconnected():
    from app.data_engine.ingestion.config import IngestionConfig
    from app.data_engine.ingestion.models import SessionHealth
    from app.plugins.capabilities.provider.session import ProviderStreamSession

    sent = []

    async def invoke(payload):
        # The close waits behind the channel's rate limit.
        sent.append(payload["operation"])
        await asyncio.Event().wait()

    session = ProviderStreamSession(
        config=IngestionConfig(proxy_mode="none"),
        descriptor=history_request("keyed-fx").descriptor,
        provider_descriptor=SimpleNamespace(market_type="forex", symbol="EURUSD"),
        channel_configuration={"history": True},
        invoke=invoke,
    )
    changes = []

    async def health(state, reason):
        changes.append((state, reason))

    session.on_health_change(health)
    session._provider_stream_id = "stream-1"
    session._health = SessionHealth.CONNECTED
    # The teardown that waited for the close is cancelled after its grace.
    stopping = asyncio.create_task(session.stop())
    await asyncio.sleep(0.05)
    stopping.cancel()
    await asyncio.gather(stopping, return_exceptions=True)
    assert session.realtime_symbol == ("forex", "EURUSD")
    await asyncio.wait_for(session.abandon("provider-removal-overdue"), 5)
    assert sent == ["stream.close"]
    assert session.realtime_symbol is None
    assert changes == [(SessionHealth.DISCONNECTED, "abandoned")]

    # A chart that was stopping the same stream finishes its own teardown.
    session._provider_stream_id = "stream-2"
    session._health = SessionHealth.CONNECTED
    chart = asyncio.create_task(session.stop())
    await asyncio.sleep(0.05)
    await asyncio.wait_for(session.abandon("provider-removal-overdue"), 5)
    await asyncio.wait_for(chart, 5)
    assert session.health == SessionHealth.DISCONNECTED


@pytest.mark.anyio
async def test_a_removal_cancelled_before_its_teardown_is_retried_at_shutdown(tmp_path):
    registry = get_exchange_registry()
    async with owner(tmp_path, _Transport()) as runtime:
        _, run = await keyed(tmp_path, runtime)
        ending = asyncio.Event()

        async def slow_end():
            ending.set()
            await asyncio.Event().wait()

        run.executor.capabilities.end = slow_end
        removal = asyncio.create_task(runtime.providers.remove(KEYED, reason="unified-change"))
        await ending.wait()
        removal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await removal
        # Not yet torn down: still registered, so shutdown drains it whole.
        assert KEYED in runtime.providers.registered and registry.has("keyed-fx")
        del run.executor.capabilities.end
        await asyncio.wait_for(runtime.providers.stop(), 10)
        assert not registry.has("keyed-fx")


def test_version_1_packages_never_import_the_provider_stack():
    # The Windows candidate verifier runs the unified runtime with only FastAPI
    # and jsonschema installed.
    script = (
        "import sys\n"
        "import app.plugins.lifecycle.runtime\n"
        "loaded = [m for m in sys.modules if m.startswith(("
        "'app.data_engine', 'app.plugins.capabilities.provider', 'app.plugins.capabilities.gateway', 'app.plugins.center'))]\n"
        "assert not loaded, loaded\n"
    )
    backend = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-c", script], cwd=backend, check=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(backend), str(SDK.parent)])},
    )


def test_review_refuses_an_entry_whose_providers_admit_too_many_calls(tmp_path, monkeypatch):
    store = PackageStore(tmp_path / "unified")
    staged = store.stage(provider_package(tmp_path, "keyed-fx-provider"))
    calls = providers_module.entry_calls(
        providers_module.provider_contributions(staged.manifest), "provider"
    )
    monkeypatch.setattr(providers_module, "MAX_ENTRY_CALLS", calls - 1)
    with pytest.raises(LifecycleError, match="admit more than"):
        providers_module.provider_contributions(staged.manifest)


@pytest.mark.parametrize(("change", "error"), [
    (lambda m: m["permissions"][0]["scope"].update(ports=[[443]]), "network ports are invalid"),
    (lambda m: m["contributions"][1]["configuration"]["channels"][0].update(finality=[]),
     "declared finality"),
    # An upgrade naming a calendar nobody registered would stop the working
    # version and then fail to register: review refuses it first.
    (lambda m: m["contributions"][0]["configuration"]["marketTypes"][0].update(
        calendarId="keyed.no-such-calendar"), "unregistered trading calendars"),
    # Calls name their contribution in a v2 request context, a stricter grammar.
    (lambda m: m["contributions"][0].update(id="symbol_list"), "cannot be invoked"),
])
def test_review_reports_a_provider_manifest_it_cannot_run(tmp_path, change, error):
    source = tmp_path / "keyed-changed"
    shutil.copytree(EXAMPLES / "keyed-fx-provider", source, ignore=shutil.ignore_patterns("README*"))
    manifest = json.loads((source / "manifest.json").read_text())
    change(manifest)
    (source / "manifest.json").write_text(json.dumps(manifest))
    output = tmp_path / "keyed-changed.cspkg"
    build_package(source, output, signer=sign_fixture)
    staged = PackageStore(tmp_path / "unified").stage(output)
    with pytest.raises(LifecycleError, match=error):
        providers_module.provider_contributions(staged.manifest)


@pytest.mark.anyio
async def test_a_retried_removal_joins_the_drain_with_the_time_it_has_left(tmp_path, monkeypatch):
    monkeypatch.setattr(providers_module, "PROVIDER_REMOVAL_GRACE_SECONDS", 1.0)
    registry = get_exchange_registry()
    async with owner(tmp_path, _Transport()) as runtime:
        await keyed(tmp_path, runtime)

        async def stuck(reason):
            await asyncio.Event().wait()

        registry.get_plugin("keyed-fx").shutdown = stuck
        loop = asyncio.get_running_loop()
        started = loop.time()
        first = asyncio.create_task(runtime.providers.remove(KEYED, reason="unified-change"))
        await asyncio.sleep(0.3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert KEYED in runtime.providers.deadlines
        # The retry waits out what is left of the same grace, not more or none.
        await runtime.providers.remove(KEYED, reason="unified-change")
        elapsed = loop.time() - started
        assert 0.9 <= elapsed < 1.6, elapsed
        assert KEYED not in runtime.providers.deadlines and KEYED in runtime.providers.overdue


@pytest.mark.anyio
async def test_a_host_call_waiting_on_the_store_ends_with_its_invocation(tmp_path):
    transport = _Transport(bars_response())
    registry = get_exchange_registry()
    async with owner(tmp_path, transport) as runtime:
        _, run = await keyed(tmp_path, runtime)
        _key_store(tmp_path)[0].save(f"{KEYED}:keyed-fx", "apiKey", KEY)
        entered, release = threading.Event(), threading.Event()
        snapshot = runtime.capabilities.snapshot

        def held():
            # An installer holds the store lock while the host call checks it.
            entered.set()
            release.wait(30)
            return snapshot()

        runtime.capabilities.snapshot = held
        sidecar = run.executor.transport
        read = asyncio.create_task(
            registry.get_plugin("keyed-fx").fetch_history(history_request("keyed-fx"))
        )
        try:
            for _ in range(500):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set() and sidecar._incoming_ids
            # The chart closes: the host call ends with its invocation and gives
            # back its transport slot, though the store has not answered yet.
            read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await read
            for _ in range(200):
                if not sidecar._incoming_ids:
                    break
                await asyncio.sleep(0.01)
            assert not sidecar._incoming_ids
            assert not run.executor.capabilities.in_flight
        finally:
            release.set()
        assert transport.requests == []


@pytest.mark.anyio
async def test_an_interrupted_abandonment_still_finishes_at_shutdown(tmp_path, monkeypatch):
    monkeypatch.setattr(providers_module, "PROVIDER_REMOVAL_GRACE_SECONDS", 0.2)
    registry = get_exchange_registry()
    async with owner(tmp_path, _Transport()) as runtime:
        await keyed(tmp_path, runtime)
        provider = registry.get_plugin("keyed-fx")

        async def stuck(reason):
            await asyncio.Event().wait()

        release, finished = asyncio.Event(), []

        async def slow_abandon(reason):
            await release.wait()
            finished.append(reason)

        provider.shutdown = stuck
        provider.abandon = slow_abandon
        await runtime.providers.remove(KEYED, reason="unified-change")
        assert KEYED in runtime.providers.overdue
        # Shutdown cancels the reconcile that was abandoning the teardown.
        first = asyncio.create_task(runtime.providers.finish_removal(KEYED))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert KEYED in runtime.providers.overdue
        release.set()
        await asyncio.wait_for(runtime.providers.stop(), 3)
        # The sessions were still abandoned, once.
        assert finished == ["provider-removal-overdue"]
        assert not runtime.providers.overdue


@pytest.mark.anyio
async def test_proxy_pool_mode_reads_provider_history_without_a_route(tmp_path):
    from app.data_engine.backfill.config import BackfillConfig
    from app.data_engine.backfill.fetcher import HistoricalFetcher
    from app.data_engine.backfill.models import BackfillTask
    from app.data_engine.ingestion.config import IngestionConfig
    from app.data_engine.ingestion.transport import TransportLayer

    registry = get_exchange_registry()
    async with owner(tmp_path) as runtime:
        approve(runtime.store, provider_package(tmp_path, "mock-fx-provider"))
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        assert registry.has("mock-fx")
        # The user's routes name other exchanges: plugin providers need none,
        # since their calls go through the plugin gateway, not a route.
        config = IngestionConfig(proxy_mode="pool", proxy_routes=[{
            "id": "p3b2-route", "name": "p3b2-route", "url": "http://127.0.0.1:9",
            "enabled": True, "exchanges": ["binance"], "egress_group": "p3b2-exit",
            "max_concurrency": 2,
        }])
        transport = TransportLayer(config)
        try:
            # A chart read, the admission the scheduler inspects, a backfill's.
            request = history_request("mock-fx", EURUSD_SERIES)
            messages = await transport.http_fetch(request)
            assert len(messages) == 3 and request.proxy_route is None
            admission = await transport.http_admission(history_request("mock-fx", EURUSD_SERIES))
            assert admission.allowed
            fetcher = HistoricalFetcher(BackfillConfig(), transport, config)
            task = BackfillTask(
                symbol="EURUSD", interval="1m", start_ms=MONDAY_MS,
                end_ms=MONDAY_MS + 2 * MINUTE_MS, exchange="mock-fx", market_type="forex",
                metadata={"series_identity": EURUSD_SERIES.to_dict()},
            )
            backfill = history_request("mock-fx", EURUSD_SERIES)
            await fetcher._rate_limit_admission(task, backfill)
            assert backfill.proxy_route is None
            # A whole backfill: its reserved quota admits the page, which then
            # reaches the provider instead of being deferred by a second admission.
            [result] = await asyncio.wait_for(fetcher.fetch([task]), 30)
            assert not result.errors and len(result.bars) == 3, (result.status, result.errors)
        finally:
            await transport.stop()


def test_the_sdk_keeps_every_call_the_host_admits():
    from candlescope_plugin_sdk.unified.platform import UNIFIED_MAX_IN_FLIGHT

    assert UNIFIED_MAX_IN_FLIGHT >= providers_module.MAX_ENTRY_CALLS


@pytest.mark.anyio
async def test_review_refuses_an_upgrade_that_takes_another_providers_exchange(tmp_path):
    registry = get_exchange_registry()
    async with owner(tmp_path) as runtime:
        approve(runtime.store, provider_package(tmp_path, "mock-fx-provider"))
        await runtime.reconcile()
        assert registry.has("mock-fx")
        # Its own exchange ids stay its own across an upgrade review.
        again = tmp_path / "again"
        again.mkdir()
        staged = runtime.store.stage(provider_package(again, "mock-fx-provider"))
        runtime.validate(staged.manifest)
        # Another package naming them, or a builtin's, is refused before it commits.
        for exchange in ("mock-fx", "twelvedata"):
            source = tmp_path / f"taken-{exchange}"
            shutil.copytree(EXAMPLES / "keyed-fx-provider", source,
                            ignore=shutil.ignore_patterns("README*"))
            manifest = json.loads((source / "manifest.json").read_text())
            for item in manifest["contributions"]:
                item["configuration"]["exchange"] = exchange
            (source / "manifest.json").write_text(json.dumps(manifest))
            output = tmp_path / f"taken-{exchange}.cspkg"
            build_package(source, output, signer=sign_fixture)
            taken = runtime.store.stage(output)
            with pytest.raises(LifecycleError, match="already registered: " + exchange):
                runtime.validate(taken.manifest)


@pytest.mark.anyio
async def test_a_request_the_sidecar_stops_reading_still_times_out(tmp_path):
    async with owner(tmp_path) as runtime:
        staged = approve(runtime.store, provider_package(tmp_path, "mock-fx-provider"))
        await runtime.reconcile()
        run = runtime.running[(staged.manifest.id, "provider")]
        transport = run.executor.transport

        async def full(payload):
            # A busy synchronous sidecar stopped reading and its input pipe filled.
            await asyncio.Event().wait()

        transport._process.connection.write = full
        # A cancel then ends at its deadline and stops the sidecar, instead of
        # holding its slot (and the process) for as long as the write blocks.
        with pytest.raises(PlatformHostTransportError) as stalled:
            await asyncio.wait_for(transport.request(
                "cancel", {"requestId": "host:1"},
                generation=run.identity.generation, timeout=0.2,
            ), 5)
        assert stalled.value.code == "PLUGIN_PLATFORM_TIMEOUT"
        assert transport.fatal_error is not None and not transport._pending


@pytest.mark.anyio
async def test_app_shutdown_ends_every_drain_within_its_grace(tmp_path, monkeypatch):
    # A close waits on its channel's pace when the user quits; the desktop app
    # kills the backend 15 s later, and the plugin's own hooks still have to run.
    monkeypatch.setattr(providers_module, "PROVIDER_REMOVAL_GRACE_SECONDS", 30.0)
    monkeypatch.setattr(providers_module, "PROVIDER_SHUTDOWN_GRACE_SECONDS", 0.3)
    registry = get_exchange_registry()
    async with owner(tmp_path, _Transport()) as runtime:
        await keyed(tmp_path, runtime)

        async def stuck(reason):
            await asyncio.Event().wait()

        registry.get_plugin("keyed-fx").shutdown = stuck
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(runtime.stop(), 10)
        assert loop.time() - started < 5
        assert not registry.has("keyed-fx") and not runtime.providers.overdue


def test_the_cli_leaves_provider_activation_to_the_app(tmp_path):
    source = tmp_path / "keyed-calendar"
    shutil.copytree(EXAMPLES / "keyed-fx-provider", source, ignore=shutil.ignore_patterns("README*"))
    manifest = json.loads((source / "manifest.json").read_text())
    manifest["contributions"][0]["configuration"]["marketTypes"][0]["calendarId"] = "keyed.none"
    (source / "manifest.json").write_text(json.dumps(manifest))
    output = tmp_path / "keyed-calendar.cspkg"
    build_package(source, output, signer=sign_fixture)
    root = tmp_path / "store"
    staged = PackageStore(root).stage(output)
    script = Path(__file__).resolve().parents[1] / "scripts" / "unified_plugin.py"
    result = subprocess.run(
        [sys.executable, str(script), "activate", "--root", str(root), staged.sha256,
         "--expected-revision", "0", "--approve", f"{staged.manifest.trust}:{staged.sha256}"],
        capture_output=True, text=True, cwd=tmp_path, check=False,
    )
    # Only the app can check a provider against the ones it runs.
    assert result.returncode == 2, result.stderr
    assert "activated from the app" in result.stderr
    assert PackageStore(root).snapshot()["plugins"] == {}


SLEEPY_HOOK_ENTRY = """
import time
from pathlib import Path

from candlescope_plugin_sdk.platform_v2.examples.mock_fx_provider import MockFxProviderPlugin
from candlescope_plugin_sdk.unified.platform import serve_unified_platform_plugin

LOG = Path({log!r})


class Plugin(MockFxProviderPlugin):
    def deactivate(self, reason):
        with LOG.open("a") as log:
            log.write("deactivate\\n")
        time.sleep(1.5)
        super().deactivate(reason)


raise SystemExit(serve_unified_platform_plugin(Plugin()))
"""


@pytest.mark.anyio
async def test_app_shutdown_bounds_the_entries_hooks_together(tmp_path, monkeypatch):
    from app.plugins.lifecycle import executors as executors_module

    monkeypatch.setattr(executors_module, "QUIT_BUDGET_SECONDS", 0.4)
    log = tmp_path / "hooks.log"
    async with owner(tmp_path) as runtime:
        staged = approve(runtime.store, provider_package(
            tmp_path, "mock-fx-provider", entry=SLEEPY_HOOK_ENTRY.format(log=str(log)),
        ))
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        process = runtime.running[(staged.manifest.id, "provider")].executor.transport.process
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(runtime.stop(), 10)
        # The hook started, and the quit budget ended it instead of waiting.
        assert loop.time() - started < 1.3
        assert log.read_text().splitlines() == ["deactivate"]
        assert process.returncode is not None
