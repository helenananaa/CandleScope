"""Release history at the public package, activation and consumer boundaries."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from candlescope_plugin_sdk.unified.history import validate_history
from candlescope_plugin_sdk.unified.manifest import Manifest, ManifestError

from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.capabilities.series.projection import Timeline
from app.plugins.lifecycle import grants
from tests.test_unified_extensions import MARKET, target, windows
from tests.test_unified_providers import EXAMPLES, approve, owner, provider_package

DEMO = EXAMPLES / "public-releases"
NAME = "example.public-releases"


def stamp(day, hour=0, minute=0):
    return int(datetime(2025, 1, day, hour, minute, tzinfo=timezone.utc).timestamp()) * 1000


def example():
    manifest = Manifest.from_json((DEMO / "manifest.json").read_bytes())
    data = json.loads((DEMO / "releases.json").read_bytes())[0]
    source, indicator = manifest.contributions
    return data, source.configuration, indicator.configuration["input"]


def test_release_correction_rewind_zero_withdrawal_and_open_time():
    data, source, spec = example()
    validate_history(data, "bulletins", source)
    index = Timeline.build(data["revisions"], spec, archive=data)
    published = stamp(3, 8, 30)
    corrected = stamp(10, 8, 30)
    assert index.at(published - 1, corrected).state == "unreleased"
    assert index.at(published, published).value == 60
    assert index.at(corrected, corrected - 1).value == 60
    assert index.at(corrected, corrected).value == 54
    assert index.at(corrected, stamp(5)).value == 60
    assert index.at(stamp(3, 8), corrected).value is None
    assert index.at(stamp(3, 9), corrected).value == 60
    assert index.at(stamp(12, 9), stamp(13)).value == 0
    assert index.at(stamp(13, 9), stamp(14)).state == "missing"
    assert index.at(stamp(16, 9), stamp(18)).state == "withdrawn"
    assert index.at(data["throughMs"], data["throughMs"]).value == 59
    with pytest.raises(ExtensionError, match="NO_COVERAGE"):
        index.at(data["throughMs"] + 1, data["throughMs"] + 1)
    short = Timeline.build(data["revisions"], {**spec, "maxAgeMs": stamp(4) - stamp(1)}, archive=data)
    assert short.at(stamp(4), stamp(4)).state == "expired"


def test_observations_cannot_backdate_or_supersede_newer_receipts():
    data, source, spec = example()
    data["basis"] = "observation"
    first = data["revisions"][0]
    first["observedAtMs"] = stamp(14)
    validate_history(data, "bulletins", source)
    index = Timeline.build(data["revisions"], spec, archive=data)
    assert index.at(stamp(5), stamp(5)).state == "unreleased"
    assert index.at(stamp(10, 8, 30), stamp(11)).state == "unreleased"
    assert index.at(stamp(10, 8, 31), stamp(11)).value == 54
    assert index.at(stamp(14), stamp(14)).state == "missing"
    rows = [*data["revisions"], {**first, "revision": 3, "evidenceId": "late",
            "availableAtMs": stamp(19), "observedAtMs": stamp(20)}]
    data["revisions"] = rows
    validate_history(data, "bulletins", source)
    assert Timeline.build(rows, spec, archive=data).at(stamp(21), stamp(21)).value == 59


@pytest.mark.parametrize("change", [
    lambda d: d.update(basis="latest"),
    lambda d: d.update(tier="unverified"),
    lambda d: d.update(asset="another"),
    lambda d: d.update(license="private"),
    lambda d: d.update(throughMs=stamp(1)),
    lambda d: d["revisions"][0].pop("observedAtMs"),
    lambda d: d["revisions"][0].update(availableAtMs=None),
    lambda d: d["revisions"][0].update(availableAtMs=stamp(4)),
    lambda d: d["revisions"][0].update(evidenceId=""),
    lambda d: d["revisions"][1].update(evidenceId=d["revisions"][0]["evidenceId"]),
    lambda d: d["revisions"][1].update(revision=1),
    lambda d: d["revisions"][0].update(status="withdrawn"),
    lambda d: d["revisions"][0].update(values={"activity": True}),
    lambda d: d["revisions"][0].update(values={"activity": float("nan")}),
    lambda d: d["revisions"][0].update(values={}),
    lambda d: d["revisions"].reverse(),
])
def test_no_silent_inference_or_sort_repair(change):
    data, source, _ = example()
    change(data)
    with pytest.raises(ManifestError):
        validate_history(data, "bulletins", source)


def test_requires_published_and_real_data_entry():
    data, source, _ = example()
    with pytest.raises(ManifestError):
        validate_history(data, "bulletins", source, now_ms=stamp(19))
    for override in ({"historyEntry": "source"}, {"timing": "period-end"}):
        manifest = json.loads((DEMO / "manifest.json").read_bytes())
        manifest["contributions"][0]["configuration"].update(override)
        with pytest.raises(ManifestError):
            Manifest.from_wire(manifest)


def test_public_history_is_scoped_by_asset_separately_from_live_account_access():
    btc, source, _ = example()
    documents = json.loads((DEMO / "releases.json").read_bytes())
    # Authenticated live access is not evidence. Reviewed, public documents
    # can coexist with it, but cannot declare a paid subscription scope.
    live = {**source, "credentials": {"id": "key"}}
    assert set(validate_history(documents, "bulletins", live)) == {"bitcoin", "ethereum"}
    assert set(validate_history(btc, "bulletins", live)) == {"bitcoin"}
    for malformed in ([], [btc, btc], [btc, {**documents[1], "tier": "pro"}],
                      [btc, {**documents[1], "asset": "not-mapped"}]):
        with pytest.raises(ManifestError):
            validate_history(malformed, "bulletins", live)


def review(source):
    return {**{k: source[k] for k in ("pluginId", "id", "instanceId")},
            "sha256": source["archive"]["sha256"], "approved": True}


@windows
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
async def test_signed_history_is_reviewed_separately_and_live_values_match(tmp_path):
    async with owner(tmp_path) as runtime:
        approve(runtime.store, provider_package(tmp_path, "public-releases"))
        await runtime.reconcile()
        assert not runtime.errors
        ext = runtime.providers.extensions
        source, indicator = await ext.catalog()
        assert not source["archive"]["approved"]
        assert indicator["modes"] == ["live", "alert"]
        assert "history" not in indicator
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            await ext.review_history({**review(source), "sha256": "0" * 64})
        assert await ext.review_history(review(source)) == {"approved": True}
        source, indicator = await ext.catalog()
        assert indicator["modes"] == ["live", "alert", "replay", "backtest"]
        pin = indicator["history"][0]["snapshotId"]
        commit = ext.prepare(pin, MARKET, stamp(1), stamp(31))
        assert commit.receipt["plugin"]["pluginId"] == NAME
        assert commit.receipt["archive"]["sha256"] == source["archive"]["sha256"]
        live = await ext.query({**target(source), "market": MARKET})
        assert live["result"]["observations"][0]["values"]["activity"] == 60
        for when in (stamp(3, 8), stamp(3, 9), stamp(10, 9), stamp(12, 9), stamp(13, 9)):
            alert, _, _ = await ext.alert_read([indicator["signalId"]], MARKET, when, None)
            assert alert[indicator["signalId"]] == commit.timeline.at(when, when).value
        ether = {**MARKET, "symbol": "ETHUSDT"}
        second = indicator["history"][1]["snapshotId"]
        assert second != pin
        assert ext.prepare(second, ether, stamp(5), stamp(6)).timeline.at(stamp(5), stamp(5)).value == 37
        with pytest.raises(ExtensionError, match="NO_COVERAGE"):
            ext.prepare(pin, ether, stamp(5), stamp(6))
        with pytest.raises(ExtensionError, match="NO_COVERAGE"):
            ext.prepare(second, ether, stamp(11), stamp(12))
        await ext.review_history({**review(source), "approved": False})
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            ext.prepare(pin, MARKET, stamp(5), stamp(6))
        await ext.review_history(review(source))
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            ext.prepare(pin, MARKET, stamp(5), stamp(6), approval=indicator["history"][0]["approvalId"])
        await ext.remove(NAME)
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            ext.prepare(pin, MARKET, stamp(5), stamp(6))


@windows
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
async def test_approved_content_is_repeatable_but_approval_never_survives_restart_or_upgrade(tmp_path):
    async def accept(ext):
        source, indicator = await ext.catalog()
        assert "history" not in indicator and not source["archive"]["approved"]
        await ext.review_history(review(source))
        return (await ext.catalog())[1]

    async with owner(tmp_path) as runtime:
        original = approve(runtime.store, provider_package(tmp_path, "public-releases"))
        await runtime.reconcile()
        ext = runtime.providers.extensions
        first = await accept(ext)
        pin = first["history"][0]["snapshotId"]
        approve(runtime.store, provider_package(tmp_path, "public-releases", "1.1.0"))
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            ext.prepare(pin, MARKET, stamp(5), stamp(6))
        await runtime.reconcile()
        next_version = await accept(ext)
        assert first["signalId"] != next_version["signalId"]
        assert pin != next_version["history"][0]["snapshotId"]
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            ext.prepare(pin, MARKET, stamp(5), stamp(6))
        runtime.store.activate(
            original.sha256, expected_revision=runtime.store.snapshot()["revision"],
            acknowledgement=grants.acknowledgement(original.manifest, original.sha256),
        )
        await runtime.reconcile()
        restored = await accept(ext)
        assert restored["history"][0]["snapshotId"] == pin
        assert restored["history"][0]["approvalId"] != first["history"][0]["approvalId"]
    async with owner(tmp_path) as runtime:
        ext = runtime.providers.extensions
        restored = await accept(ext)
        assert restored["history"][0]["snapshotId"] == pin
        assert ext.prepare(pin, MARKET, stamp(1), stamp(6)).timeline.at(stamp(5), stamp(5)).value == 60
        runtime.store.disable(NAME, expected_revision=runtime.store.snapshot()["revision"])
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            ext.prepare(pin, MARKET, stamp(5), stamp(6))
        await runtime.reconcile()
        assert not (ext._signals or ext._archives or ext._pins or ext._approved or ext._live)


@windows
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
async def test_layered_projections_reuse_the_same_live_and_historical_fields(tmp_path):
    async with owner(tmp_path) as rt:
        approve(rt.store, provider_package(tmp_path, "layered-releases"))
        await rt.reconcile()
        assert not rt.errors
        ext = rt.providers.extensions
        entries = {row["id"]: row for row in await ext.catalog()}
        assert set(entries) == {"bulletins", "activity", "score", "mentions"}
        assert "history" not in entries["mentions"]
        await ext.review_history(review(entries["bulletins"]))
        entries = {row["id"]: row for row in await ext.catalog()}
        ids = [entries[key]["signalId"] for key in ("score", "mentions")]
        at, prior = stamp(10, 9), stamp(3, 9)
        values, previous, _ = await ext.alert_read(ids, MARKET, at, prior)
        assert [values[k] for k in ids] == [54, 162]
        assert [previous[k] for k in ids] == [60, 180]
        assert len(ext._cache) == 1
        pin = next(h for h in entries["mentions"]["history"] if h["asset"] == "bitcoin")
        frozen = ext.prepare(pin["snapshotId"], MARKET, prior, at, approval=pin["approvalId"])
        assert frozen.timeline.at(at, at).value == 162
        assert frozen.timeline.at(at, prior).value == 180
        screen, = ext.scanners.catalog(list(entries.values()))
        query = {**target(screen), "mode": "research", "assets": ["bitcoin"], "operator": "gte",
                 "threshold": 170, "fromMs": prior, "throughMs": at, "approvalId": pin["approvalId"]}
        report = await ext.scanners.run(query)
        assert report["rows"][0]["samples"][0] == 180
        assert report["rows"][0]["samples"][-1] == 162
        await ext.review_history({**review(entries["bulletins"]), "approved": False})
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            ext.prepare(pin["snapshotId"], MARKET, prior, at)
