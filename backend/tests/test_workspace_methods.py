"""Two independently signed projects, live invocations, approval and cleanup."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.manifest import ManifestError
from candlescope_plugin_sdk.unified.methods import negotiate
from candlescope_plugin_sdk.unified.planning import PlanError, activation_order

from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.capabilities.series.methods import call, checked_rows
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.runtime import UnifiedRuntime
from scripts.plugin_signing import SigningKey
from tests.test_extension_services import decision
from tests.test_local_publishers import independent, request, stage, _Vault
from tests.test_unified_extensions import windows
from tests.test_unified_providers import SDK, EXAMPLES

PROVIDER = "example.metrics-service"
DESK = "example.metrics-desk"
CHOICE = {"asset": "BTC", "days": 7}


def manifest(name="metrics-desk"):
    return json.loads((EXAMPLES / name / "manifest.json").read_bytes())


def install(store, tmp_path, name):
    key = SigningKey.generate()
    path = tmp_path / (name + ".cspkg")
    build_package(EXAMPLES / name, path, signer=key.bundle_signer("author." + name),
                  python_sdk=SDK if name in ("metrics-service", "research-source") else None)
    review = stage(store, path)
    store.activate(review["packageSha256"], **request(review, key))


@asynccontextmanager
async def session(tmp_path, *, late=False, pair=("metrics-desk", "metrics-service")):
    store = independent(tmp_path / "store", _Vault())
    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), store)
    try:
        install(store, tmp_path, pair[0])
        if not late:
            install(store, tmp_path, pair[1])
        await runtime.start()
        assert not runtime.errors, runtime.errors
        yield runtime, runtime.providers.extensions
    finally:
        await runtime.stop()


async def catalog(host):
    entries, services = await host.discovery()
    workspace, = entries
    assert workspace["kind"] == "workspace/1"
    return workspace, {r["request"]["service"]: r for r in services}


def invoke(workspace, link, action="query", **args):
    return {"pluginId": DESK, "workspace": workspace["id"], "viewKey": workspace["viewKey"],
            "instanceId": workspace["instanceId"], "id": link["id"], "reviewId": link["reviewId"],
            "action": action, **({"inputs": CHOICE} if action not in ("next", "close") else {}), **args}


@pytest.mark.anyio
@windows
async def test_separate_consents_protocol_interaction_teardown_and_cancellation(tmp_path, monkeypatch):
    async with session(tmp_path, late=True) as (runtime, host):
        service = host.services
        view, links = await catalog(host)
        assert all(v["reason"] == "SERVICE_UNAVAILABLE" for v in links.values())
        old = links["summary"]
        install(runtime.store, tmp_path, "metrics-service")
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        view, links = await catalog(host)
        assert all(v["protocol"] == 2 and not v["approved"] for v in links.values())
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await service.review(decision(old))
        await service.review(decision(links["summary"]))
        view, links = await catalog(host)
        result = await call(service, invoke(view, links["summary"]))
        assert result["rows"] == [{"asset": "BTC", "score": 43, "anchor": None}]
        with pytest.raises(ExtensionError, match="SERVICE_APPROVAL"):
            await call(service, invoke(view, links["pulse"], "open"))
        for method in ("pulse", "compare", "anchor"):
            await service.review(decision(links[method]))
        view, links = await catalog(host)
        assert len({link["provider"]["publisherKeyId"] for link in links.values()}) == 1
        assert links["anchor"]["consumer"]["publisherKeyId"] != links["anchor"]["provider"]["publisherKeyId"]
        for wrong in ({"asset": "OTHER", "days": 7}, {"asset": "BTC", "days": True}, dict(CHOICE, token="x")):
            with pytest.raises(ExtensionError, match="INVALID_PARAMETERS"):
                await call(service, invoke(view, links["summary"], inputs=wrong))
        button = invoke(view, links["anchor"], "command", requestId="a"*32)
        with pytest.raises(ExtensionError, match="SERVICE_SCOPE"):
            await call(service, button)
        assert (await call(service, button, command=True))["rows"][0]["anchor"] == 43
        with pytest.raises(ExtensionError, match="DUPLICATE_COMMAND"):
            await call(service, button, command=True)
        other = await call(service, invoke(view, links["summary"], inputs={"asset": "ETH", "days": 14}))
        assert other["rows"][0] == {"asset": "ETH", "score": 32, "anchor": 43}
        feed = await call(service, invoke(view, links["pulse"], "open"))
        assert feed["sequence"] == 1 and len(feed["rows"]) == 16
        lease = feed["subscription"]
        state = service.links[DESK, "use-pulse"].methods
        again = invoke(view, links["pulse"], "next", subscription=lease)
        with pytest.raises(ExtensionError, match="RATE_LIMITED"):
            await call(service, again)
        state.feeds[lease].due = 0
        second = await call(service, again)
        assert second["sequence"] == 2 and second["rows"] != feed["rows"]
        assert await call(service, {**again, "action": "close"}) == {"closed": True}
        assert not state.feeds
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await call(service, again)
        blocked = asyncio.Event()

        async def waiting(*args):
            blocked.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(host, "_invoke", waiting)
        task = asyncio.create_task(call(service, invoke(view, links["pulse"], "open")))
        await asyncio.wait_for(blocked.wait(), 3)
        await service.review(decision(links["pulse"], False))
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await task
        assert not state.feeds and not service.waiters and not host._running
        runtime.store.disable(PROVIDER, expected_revision=runtime.store.snapshot()["revision"])
        await runtime.reconcile()
        retained, missing = await catalog(host)
        assert retained["viewKey"] == view["viewKey"]
        assert not any(v["approved"] for v in missing.values())
        assert not host._running and not service.waiters


@pytest.mark.parametrize("bad", ["unit", "command", "field", "view", "control", "permissions", "optional"])
def test_invalid_uses_and_incompatible_contracts(bad):
    raw = manifest()
    client = raw["contributions"][0]["configuration"]
    widget = raw["contributions"][-1]["configuration"]["widgets"][0]
    offer = manifest("metrics-service")["contributions"][0]["configuration"]
    if bad == "unit":
        client["outputs"][1]["unit"] = "price"
        assert negotiate(DESK, client, offer) == (None, "SERVICE_SCOPE")
    elif bad == "optional":
        client["protocol"] = {"min": 5, "max": 6}
        assert negotiate(DESK, client, offer) == (None, "SERVICE_VERSION")
    else:
        if bad == "command":
            widget["view"] = "button"
        if bad == "field":
            widget["columns"] = ["balance"]
        if bad == "view":
            widget["view"] = "html"
        if bad == "control":
            client["inputs"][1]["choices"].append(0)
        if bad == "permissions":
            raw["permissions"] = ["network.connect/1"]
        with pytest.raises(ManifestError):
            Manifest.from_wire(raw)


def test_cycle_and_typed_result_refusals():
    provider = manifest("metrics-service")
    desk = manifest()
    for p in (provider, desk):
        Manifest.from_wire(p)
    for rows in ([{"asset": "BTC", "anchor": 1, "score": False}], [{}], [dict(CHOICE)] * 2,
                 [{"asset": "BTC", "score": 1, "anchor": 3, "key": "x"}]):
        with pytest.raises(ExtensionError, match="INVALID_DATA"):
            checked_rows(provider["contributions"][0]["configuration"], {"rows": rows})
    provider["dependencies"] = {DESK: "0.1.0"}
    with pytest.raises(PlanError):
        activation_order([Manifest.from_wire(p) for p in (provider, desk)])
