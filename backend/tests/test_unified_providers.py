"""Unified provider packages (ADR-PLUGIN-001 P3, ADR-DATA-002 D6a/D6b).

The Platform v2 FX examples, packaged as hostApiVersion 2 unified packages, run
in real sidecars: their series identity, the user's key through the Host
gateway, draining before removal, and handles that stop working with their
activation.
"""

from __future__ import annotations

import json
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.data_engine.ingestion.models import StreamDescriptor, StreamType, TransportRequest
from app.exchanges import get_exchange_registry
from app.plugin_gateway_v2.network import PinnedHttpResponse
from app.plugin_host.errors import PlatformHostRemoteError
from app.plugin_lifecycle import LifecycleError, PackageStore, build_package, grants
from app.plugin_lifecycle.capabilities import UnifiedCapabilities
from app.plugin_lifecycle.runtime import UnifiedRuntime
from app.plugin_security_v2.audit import AuditLog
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

REPO = Path(__file__).resolve().parents[2]
SDK = REPO / "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk"
EXAMPLES = REPO / "examples/unified-plugins"
KEYED = "candlescope.keyed-fx-provider"


def provider_package(tmp_path: Path, name: str, version: str | None = None) -> Path:
    """An example provider with the plugin SDK next to its entry, as it ships."""
    source = tmp_path / f"{name}-{version or 'example'}-source"
    shutil.copytree(EXAMPLES / name, source, ignore=shutil.ignore_patterns("README*"))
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
    build_package(source, output)
    return output


def approve(store: PackageStore, source: Path):
    staged = store.stage(source)
    store.activate(
        staged.sha256,
        expected_revision=store.snapshot()["revision"],
        acknowledgement=grants.acknowledgement(staged.manifest, staged.sha256),
    )
    return staged


@asynccontextmanager
async def owner(tmp_path: Path, transport=None):
    runtime = UnifiedRuntime(
        SimpleNamespace(state=SimpleNamespace()), PackageStore(tmp_path / "unified")
    )
    if transport is not None:
        runtime._capabilities = UnifiedCapabilities(
            AuditLog(tmp_path / "audit-v2" / "events"),
            runtime._capability_current,
            network_resolver=lambda host, port: (PUBLIC_IP,),
            network_transport=transport,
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
        # D6a: symbol rows carry their venue and asset class.
        [euro, _] = await registry.get("mock-fx").list_symbols("forex")
        assert (euro.symbol, euro.venue, euro.asset_class) == ("EURUSD", "mock-ecn", "forex")
        assert await registry.get("mock-fx").fetch_history(
            history_request("mock-fx", EURUSD_SERIES)
        )
        runtime.store.disable(staged.manifest.id, expected_revision=1)
        await runtime.reconcile()
        assert not registry.has("mock-fx")
        assert not runtime.running


@pytest.mark.anyio
async def test_a_unified_keyed_provider_reads_history_with_the_users_key(tmp_path):
    bars = [
        {"t": MONDAY_MS + index * MINUTE_MS, "o": 1.08, "h": 1.09, "l": 1.07, "c": 1.085, "v": 12}
        for index in range(3)
    ]
    transport = _Transport(*(
        PinnedHttpResponse(200, (("content-type", "application/json"),),
                           json.dumps({"bars": bars, "account": KEY}).encode())
        for _ in range(2)
    ))
    registry = get_exchange_registry()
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
        messages = await provider.fetch_history(history_request("keyed-fx"))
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
            KEYED, staged.sha256, lease_holder.identity.generation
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
    async with owner(tmp_path, _Transport()) as runtime:
        staged = approve(runtime.store, provider_package(tmp_path, "keyed-fx-provider"))
        await runtime.reconcile()
        run = runtime.running[(KEYED, "provider")]
        generation = run.identity.generation
        market = registry.get_plugin("keyed-fx")._market_contribution
        seen = []
        clear = runtime.providers.providers.clear_plugin

        async def recording(plugin_id, *, reason):
            # The record already names the change; the old entry still runs and
            # its handles still work, so a pending stream.close can use the key.
            seen.append((
                runtime._alive(run),
                runtime._capability_current(KEYED, staged.sha256, generation),
                bool(run.executor.capabilities.grants),
            ))
            runtime.providers.providers.clear_plugin = clear  # only this removal
            # Only stream.close reaches a draining entry.
            with pytest.raises(LifecycleError, match="not running"):
                await runtime.providers._invoke(market, {"operation": "symbols.list"})
            await clear(plugin_id, reason=reason)

        runtime.providers.providers.clear_plugin = recording
        if change == "disable":
            runtime.store.disable(KEYED, expected_revision=1)
        else:
            approve(runtime.store, provider_package(tmp_path, "keyed-fx-provider", "0.1.1"))
        await runtime.reconcile()
        assert seen == [(True, True, True)]
        assert not runtime._capability_current(KEYED, staged.sha256, generation)
        assert not run.executor.capabilities.grants
        if change == "disable":
            assert not registry.has("keyed-fx")
        else:
            assert not runtime.errors, runtime.errors
            upgraded = runtime.running[(KEYED, "provider")]
            assert upgraded is not run and upgraded.identity.plugin_version == "0.1.1"
            assert registry.get_plugin("keyed-fx")._market_contribution is not market
