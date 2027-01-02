"""A second publisher consumes signed, versioned numeric evidence via the host."""
import json
from types import SimpleNamespace

import pytest
from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.lifecycle.runtime import UnifiedRuntime
from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.diagnostics import diagnose
from candlescope_plugin_sdk.unified.manifest import ManifestError

from tests.test_extension_decisions import install_sample, running
from tests.test_extension_history import MARKET, review, stamp
from tests.test_extension_services import decision
from tests.test_local_publishers import _Vault, independent
from tests.test_unified_extensions import windows
from tests.test_unified_providers import EXAMPLES


def install_source(store, tmp_path, language):
    if language == "python":
        return install_sample(store, tmp_path, "shared-releases")
    from app.plugins.lifecycle import build_package
    from scripts import plugin_author

    from tests.test_extension_scanners import qualify_node
    from tests.test_local_publishers import SigningKey, request, stage

    qualify_node()
    directory, path = tmp_path / "typescript", tmp_path / "typescript.cspkg"
    plugin_author.run_command(SimpleNamespace(command="scaffold", destination=directory,
                              template="shared-releases-ts", name="Public data", peer_id="example.release-desk",
                              plugin_id="example.shared-releases"))
    signer = SigningKey.generate()
    build_package(directory, path, signer=signer.bundle_signer("author.shared-releases"))
    info = stage(store, path)
    store.activate(info["packageSha256"], **request(info, signer))
    return info


def project(name):
    return json.loads((EXAMPLES / name / "manifest.json").read_bytes())


def test_extra_share_scope_needs_both_parties_and_evidence():
    source, desk = project("shared-releases"), project("release-desk")
    consumer = Manifest.from_wire(desk)
    assert diagnose([consumer, Manifest.from_wire(source)])["compatible"]
    del source["contributions"][-1]["configuration"]["additionalModes"]
    assert diagnose([consumer, Manifest.from_wire(source)])["links"][0]["reason"] == "SERVICE_SCOPE"
    source["contributions"][-1]["configuration"]["additionalModes"] = ["history"]
    del source["contributions"][0]["configuration"]["historyEntry"]
    with pytest.raises(ManifestError):
        Manifest.from_wire(source)
    for invalid in ([], ["live"], ["history", "history"], ["order"], None):
        desk["contributions"][0]["configuration"]["additionalModes"] = invalid
        with pytest.raises(ManifestError):
            Manifest.from_wire(desk)


@windows
@pytest.mark.anyio
@pytest.mark.parametrize("language", ["python", "typescript"])
async def test_shared_signal_uses_both_pins_and_three_independent_approvals(tmp_path, language):
    path, vault = tmp_path / "store", _Vault()
    store = independent(path, vault)
    install_source(store, tmp_path, language)
    install_sample(store, tmp_path, "release-desk", data=True)
    async with running(store) as host:
        items, (offer,) = await host.discovery()
        original = next(i for i in items if i["id"] == "bulletins")
        with pytest.raises(ExtensionError, match="SERVICE_SCOPE"):
            await host.services.review(decision(offer))
        modes = ["alert", "history"]
        await host.services.review({**decision(offer), "additionalModes": modes, "remember": True})
        items, (link,) = await host.discovery()
        plot = next(i for i in items if i["pluginId"] == "example.release-desk" and i["id"] == "activity")
        assert plot["modes"] == ["live", "alert"] and not host._running
        await host.review_history({**review(original), "remember": True})
        items = await host.catalog()
        outputs = {i["pluginId"]: i for i in items if i.get("id") == "activity" and "signalId" in i}
        native, shared = outputs["example.shared-releases"], outputs["example.release-desk"]
        assert shared["signalId"] != native["signalId"]
        pin = shared["history"][0]
        assert pin["approvalId"] != native["history"][0]["approvalId"]
        assert pin["snapshotId"] != native["history"][0]["snapshotId"]
        assert shared["modes"] == ["live", "alert", "replay", "backtest"]

        def prepare(ticket):
            return host.prepare(pin["snapshotId"], MARKET, stamp(1), stamp(31), approval=ticket)

        with pytest.raises(ExtensionError):
            prepare(native["history"][0]["approvalId"])
        frozen = prepare(pin["approvalId"])
        assert frozen.receipt["provider"]["packageSha256"] == original["identity"]["packageSha256"]
        assert frozen.receipt["plugin"]["pluginId"] == shared["pluginId"]
        keys = [shared["signalId"], native["signalId"]]
        for when in (stamp(3, 8), stamp(3, 9), stamp(10, 9), stamp(12, 9), stamp(13, 9)):
            now, _, _ = await host.alert_read(keys, MARKET, when, None)
            assert now[keys[0]] == now[keys[1]] == frozen.timeline.at(when, when).value
        scanner, rolling = host.scanners.catalog(items)
        curve = next(i for i in items if i["id"] == "mean-two")
        curve_pin = curve["history"][0]
        smooth = host.prepare(curve_pin["snapshotId"], MARKET, stamp(1), stamp(31),
                              approval=curve_pin["approvalId"])
        assert smooth.timeline.at(stamp(3, 9), stamp(3, 9)).value is None
        for when in (stamp(10, 9), stamp(12, 9), stamp(13, 9), stamp(21)):
            key = curve["signalId"]
            assert (await host.alert_read([key], MARKET, when, None))[0][key] == smooth.timeline.at(when, when).value
        request = {k: scanner[k] for k in ("pluginId", "id", "instanceId", "credentialRevision", "approvalId")}
        request.update(assets=["bitcoin"], operator="gte", threshold=50, mode="research",
                       fromMs=stamp(2), throughMs=stamp(13, 9))
        computed = await host.scanners.run({**request, "id": rolling["id"]})
        assert computed["rows"][0]["reading"]["value"] == smooth.timeline.at(stamp(13, 9), stamp(13, 9)).value
        report = await host.scanners.run(request)
        assert report["rows"][0]["snapshotId"] == pin["snapshotId"]
        await host.review_history({**review(original), "approved": False})
        with pytest.raises(ExtensionError):
            await host.scanners.run(request)
        with pytest.raises(ExtensionError):
            prepare(pin["approvalId"])
        assert (await host.alert_read(keys, MARKET, stamp(3, 9), None))[0][keys[0]] == 60
        await host.review_history({**review(original), "remember": True})
    async with running(independent(path, vault)) as host:
        assert keys[0] in host._live
        assert (await host.alert_read([keys[0]], MARKET, stamp(3, 9), None))[0][keys[0]] == 60
        items, (link,) = await host.discovery()
        shared_again = next(i for i in items if i.get("signalId") == keys[0])
        renewed = shared_again["history"][0]
        assert renewed["snapshotId"] == pin["snapshotId"] and renewed["approvalId"] != pin["approvalId"]
        await host.services.review(decision(link, False))
        with pytest.raises(ExtensionError):
            await host.alert_read([keys[0]], MARKET, stamp(3, 9), None)
        with pytest.raises(ExtensionError):
            host.prepare(pin["snapshotId"], MARKET, stamp(1), stamp(31), approval=renewed["approvalId"])
        assert keys[0] not in host._live and keys[1] in host._live


@windows
@pytest.mark.anyio
@pytest.mark.parametrize("language", ["python", "typescript"])
async def test_cross_author_alert_replay_and_strategy_seal_the_same_releases(tmp_path, monkeypatch, language):
    from tests.test_extension_consumers import (
        _real_alert,
        _repeat_backtest,
        _replay_product,
    )

    store = independent(tmp_path / "store", _Vault())
    install_sample(store, tmp_path, "release-desk", data=True)
    install_source(store, tmp_path, language)
    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), store)
    try:
        await runtime.start()
        host = runtime.providers.extensions
        items, (link,) = await host.discovery()
        await host.services.review({**decision(link), "additionalModes": ["alert", "history"]})
        target = next(i for i in await host.catalog() if i["pluginId"] == "example.release-desk" and i.get("signalId"))
        await _real_alert(tmp_path / "alerts.json", host, target)

        async def forbidden(*args, **kwargs):
            pytest.fail("A historical read called a live plugin")
        host._cache.clear()
        monkeypatch.setattr(host, "_invoke", forbidden)
        source = next(row for row in items if row["id"] == "bulletins")
        approved = await _replay_product(tmp_path / "replay.sqlite", runtime, source, monkeypatch,
                                         consumer="example.release-desk")
        await _repeat_backtest(tmp_path, host, approved)
    finally:
        await runtime.stop()


@windows
@pytest.mark.anyio
async def test_requesting_history_does_not_enable_an_alert(tmp_path):
    from app.plugins.lifecycle import build_package
    from scripts.plugin_signing import SigningKey

    from tests.test_local_publishers import request, stage

    store = independent(tmp_path / "store", _Vault())
    install_sample(store, tmp_path, "shared-releases")
    consumer = project("release-desk")
    consumer["contributions"][0]["configuration"]["additionalModes"] = ["history"]
    folder = tmp_path / "desk"
    folder.mkdir()
    (folder / "data.json").write_text("{}")
    (folder / "manifest.json").write_text(json.dumps(consumer))
    key = SigningKey.generate()
    path = tmp_path / "desk.cspkg"
    build_package(folder, path, signer=key.bundle_signer("sample.desk"))
    staged = stage(store, path)
    store.activate(staged["packageSha256"], **request(staged, key))
    async with running(store) as host:
        items, (row,) = await host.discovery()
        await host.services.review({**decision(row), "additionalModes": ["history"]})
        await host.review_history(review(next(i for i in items if i["id"] == "bulletins")))
        shared = next(i for i in await host.catalog() if i["pluginId"] == consumer["id"] and i.get("signalId"))
        assert shared["modes"] == ["live", "replay", "backtest"]
        with pytest.raises(ExtensionError):
            await host.alert_read([shared["signalId"]], MARKET, stamp(3), None)
        with pytest.raises(ExtensionError):
            await host.validate_alert_pins(["ext:" + shared["signalId"]])
