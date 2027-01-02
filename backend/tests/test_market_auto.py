"""Online signed repository and opt-in policy. No real network, profile or OS store."""
import asyncio
import json
import threading
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from tests.plugin_marketplace_testkit import MARKETPLACE_TEST_NOW, MARKETPLACE_ID, SignedMarketplaceBuilder
from tests.test_market_access import Static, _Vault, data_release, install, publish, shop
from tests.test_unified_extensions import windows
from tests.test_unified_marketplace import PLUGIN_ID

pytestmark = pytest.mark.anyio


def policy(center):
    row, = center.marketplace.status()["updatePolicies"]
    return row


async def opt(center, post, enabled=True):
    row = policy(center)
    assert row["enabled"] is not enabled
    return await post(row["pluginId"] + "/updates", {"enabled": enabled, "reviewId": row["reviewId"]})


@asynccontextmanager
async def enrolled(tmp_path, *, now=None, template=None):
    vendor = SignedMarketplaceBuilder.create()
    static = Static()
    vault = _Vault()
    package = (publish(tmp_path, vendor, static, template, "1.0.0") if template else
               data_release(tmp_path, vendor, static, "1.0.0"))
    static.append(vendor)
    async with shop(tmp_path, vendor, static, vault=vault, now=now) as (center, runtime, post):
        result = await install(post, package.manifest.id, "1.0.0")
        assert result["observation"]["healthy"]
        assert not center.marketplace.status()["automaticUpdates"]
        assert not (await post("updates/check"))["results"]
        previous = policy(center)
        assert previous["available"]
        assert (await opt(center, post))["enabled"]
        await post(previous["pluginId"] + "/updates", {"enabled": False, "reviewId": previous["reviewId"]}, ok=False)
        assert policy(center)["enabled"]
        yield center, runtime, post, vendor, static, vault


async def check(post, expect, pid=PLUGIN_ID):
    assert (await post("updates/check"))["results"] == [{"pluginId": pid, "outcome": expect}]


async def test_authorized_update_rebinds_only_after_real_observation_and_survives_restart(tmp_path):
    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        baseline = dict(vault.records)
        data_release(tmp_path, vendor, static, "1.1.0")
        static.append(vendor)
        await check(post, "updated")
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.1.0"
        assert not runtime.store.snapshot().get("marketplaceTrial")
        assert policy(center)["enabled"] and len(vault.records) == 1 and baseline != vault.records
        await check(post, "current")
    async with shop(tmp_path, vendor, static, vault=vault) as (center, runtime, post):
        assert policy(center)["enabled"]
        await opt(center, post, False)
        assert not vault.records and not policy(center)["enabled"]
        count = len(static.requests)
        assert not (await post("updates/check"))["results"] and len(static.requests) == count


async def test_health_rollback_does_not_loop_or_keep_a_generation_grant(tmp_path):
    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        data_release(tmp_path, vendor, static, "1.2.0", data="not JSON")
        static.append(vendor)
        await check(post, "rolled-back")
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.0.0"
        assert not policy(center)["enabled"]
        assert (await post("updates/check"))["results"] == []
        assert center.marketplace.status()["candidates"][0]["phase"] == "rolled-back"
        assert not vault.records and not center.marketplace.auto._path(PLUGIN_ID).exists()
    async with shop(tmp_path, vendor, static, vault=vault) as (center, runtime, post):
        assert not policy(center)["enabled"] and not vault.records
        assert not (await post("updates/check"))["results"]
        assert (await opt(center, post))["enabled"]
        center.marketplace.auto.retire_stale(PLUGIN_ID)
        assert policy(center)["enabled"] and len(vault.records) == 1


async def test_offline_expiry_and_signed_revocation_never_enable_a_cached_successor(tmp_path):
    now = [MARKETPLACE_TEST_NOW]
    async with enrolled(tmp_path, now=lambda: now[0]) as (center, runtime, post, vendor, static, vault):
        fetch = static.get
        first = runtime.store.snapshot()["plugins"][PLUGIN_ID]["packageSha256"]
        static.get = lambda *_a, **_kw: (_ for _ in ()).throw(ConnectionError())
        await check(post, "offline")
        assert runtime.packages[PLUGIN_ID]["coreReady"]
        now[0] += timedelta(days=40)
        await check(post, "offline")
        await runtime.reconcile()
        assert PLUGIN_ID not in runtime.packages
        static.get = fetch
        data_release(tmp_path, vendor, static, "1.2.0")
        static.append(vendor, generated_at=now[0], revocations=[{
            "scope": "release", "subject": first, "effectiveAt": "2026-07-22T01:30:00Z",
            "reasonCode": "MALICIOUS_RELEASE",
        }])
        await check(post, "review")
        assert PLUGIN_ID not in runtime.packages and PLUGIN_ID in runtime.marketplace_blocked


async def test_tampered_opt_in_and_manual_candidate_cannot_be_used(tmp_path):
    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        data_release(tmp_path, vendor, static, "1.1.0")
        static.append(vendor)
        await post(MARKETPLACE_ID + "/refresh")
        await post(PLUGIN_ID + "/prepare", {"version": "1.1.0"})
        await check(post, "pending")
        pointer = center.marketplace.auto._path(PLUGIN_ID)
        record = json.loads(pointer.read_bytes())
        pointer.write_text(json.dumps(dict(record, id="f"*32)))
        assert not policy(center)["enabled"] and not (await post("updates/check"))["results"]
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.0.0"


@pytest.mark.parametrize("interruption", ["revoke", "pause", "change"])
async def test_revocation_or_manual_update_during_artifact_download(tmp_path, interruption):
    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        package = data_release(tmp_path, vendor, static, "1.1.0")
        static.append(vendor)
        entered, release = threading.Event(), threading.Event()
        original = static.get

        def delayed(url, *, maximum):
            if url.endswith(".cspkg"):
                entered.set()
                assert release.wait(12)
            return original(url, maximum=maximum)

        static.get = delayed
        work = asyncio.create_task(post("updates/check"))
        try:
            assert await asyncio.to_thread(entered.wait, 8)
            await post("updates/check", ok=False)
            if interruption == "revoke":
                await opt(center, post, False)
            elif interruption == "pause":
                await post("session", {"enabled": False, "accessId": center.marketplace.status()["accessId"]})
            else:
                center.marketplace.prepare(PLUGIN_ID, version="1.1.0", artifact_bytes=static.files[vendor.releases[-1]["artifact"]["url"]])
        finally:
            release.set()
        assert (await work)["results"][0]["outcome"] != "updated"
        assert runtime.store.snapshot()["plugins"][PLUGIN_ID]["packageSha256"] != package.sha256


async def test_scheduler_only_fetches_approved_sources_and_stops(tmp_path):
    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        data_release(tmp_path, vendor, static, "1.0.1")
        static.append(vendor)
        await center.start()
        async with asyncio.timeout(14):
            while policy(center)["outcome"] != "updated":
                await asyncio.sleep(0.05)
        await center.stop()
        assert center.marketplace.auto._worker is None
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.0.1"


@windows
async def test_scope_change_refused_before_staging_a_new_chart_field(tmp_path):
    async with enrolled(tmp_path, template="range-channel") as (center, runtime, post, vendor, static, vault):
        pid = "example.range-channel"

        def change(manifest):
            manifest["permissions"][0]["scope"]["fields"].insert(0, "open")
            manifest["contributions"][0]["configuration"]["input"]["fields"].insert(0, "open")

        publish(tmp_path, vendor, static, "range-channel", "1.0.1", change)
        static.append(vendor)
        await check(post, "review", pid)
        assert runtime.packages[pid]["identity"].plugin_version == "1.0.0"
        assert center.marketplace.status()["candidates"][0]["phase"] == "active"
        manual = (await post(pid + "/prepare", {"version": "1.0.1"}))["candidate"]
        assert manual["permissionDiff"]["permissions"][0]["change"] == "changed"
        assert manual["unifiedApproval"]["scopes"]["indicator.input/1"]["fields"][0] == "open"

async def test_interrupted_trial_recovers_previous_package_and_requires_new_consent(tmp_path):
    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        data_release(tmp_path, vendor, static, "1.1.0")
        static.append(vendor)
        market = center.marketplace
        row = policy(center)
        market.refresh(MARKETPLACE_ID)
        approval = market.auto._candidate(PLUGIN_ID, row["reviewId"])
        market.auto.stage(PLUGIN_ID, row["reviewId"], approval)
        market.begin_unified_activation(PLUGIN_ID, approval)
        assert runtime.store.snapshot()["marketplaceTrial"]["previous"]["version"] == "1.0.0"
        market.auto.retire_stale(PLUGIN_ID)
        assert len(vault.records) == 1
    async with shop(tmp_path, vendor, static, vault=vault) as (center, runtime, post):
        assert not runtime.store.snapshot().get("marketplaceTrial")
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.0.0"
        assert not policy(center)["enabled"]
        assert not vault.records and not center.marketplace.auto._path(PLUGIN_ID).exists()
        assert not (await post("updates/check"))["results"]


async def test_disconnect_after_commit_waits_for_health_instead_of_orphaning_trial(tmp_path, monkeypatch):
    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        data_release(tmp_path, vendor, static, "1.1.0")
        static.append(vendor)
        started, release = asyncio.Event(), asyncio.Event()
        observe = runtime.observe_marketplace

        async def delayed(*args):
            started.set()
            await release.wait()
            return await observe(*args)

        monkeypatch.setattr(runtime, "observe_marketplace", delayed)
        check_task = asyncio.create_task(center.marketplace.auto.check(center))
        try:
            await asyncio.wait_for(started.wait(), 8)
            check_task.cancel()
            await asyncio.sleep(0)
            assert not check_task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await check_task
        assert not runtime.store.snapshot().get("marketplaceTrial") and policy(center)["enabled"]
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.1.0"
        assert not center.marketplace.cutover_lock.locked()


async def test_new_market_root_or_publisher_cannot_reuse_bound_approval(tmp_path):
    from dataclasses import replace
    from app.plugins.marketplace.updates import _permission

    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        original = runtime.store.snapshot()["plugins"][PLUGIN_ID]
        modified = {**original, "marketplace": {**original["marketplace"], "publisherKeyId": "hybrid1:" + "e"*64}}
        assert _permission(PLUGIN_ID, modified, vendor.root) != _permission(PLUGIN_ID, original, vendor.root)
        center.marketplace.roots[MARKETPLACE_ID] = replace(vendor.root, index_url=vendor.root.index_url + ".new")
        assert not policy(center)["enabled"] and not (await post("updates/check"))["results"]


@windows
async def test_patch_does_not_break_funding_board(tmp_path):
    vendor, remote = SignedMarketplaceBuilder.create(), Static()
    src = publish(tmp_path, vendor, remote, "funding-rates", "0.1.0").manifest.id
    dst = publish(tmp_path, vendor, remote, "funding-board", "0.1.0").manifest.id
    remote.append(vendor)
    async with shop(tmp_path, vendor, remote) as (center, runtime, post):
        for pid in (src, dst):
            await install(post, pid, "0.1.0")
        ext = runtime.providers.extensions
        _, (link,) = await ext.discovery()
        await ext.services.review({k: link[k] for k in ("id", "pluginId", "reviewId")} | {"approved": True})
        row = next(r for r in center.marketplace.status()["updatePolicies"] if r["pluginId"] == src)
        await post(src + "/updates", {"enabled": True, "reviewId": row["reviewId"]})
        publish(tmp_path, vendor, remote, "funding-rates", "0.1.1")
        remote.append(vendor)
        await check(post, "review", src)
        items, (link,) = await ext.discovery()
        assert link["approved"] and len([i for i in items if i["pluginId"] == dst]) == 4
        assert runtime.packages[src]["identity"].plugin_version == "0.1.0"


@windows
async def test_saved_alert_prevents_automatic_signal_replacement(tmp_path):
    from tests.test_extension_consumers import AlertFacade, _real_alert, _rule
    async with enrolled(tmp_path, template="public-releases") as (center, rt, post, vendor, remote, _):
        ext = rt.providers.extensions
        item = next(i for i in await ext.catalog() if i["id"] == "activity")
        facade = rt.app.state.alert_facade = AlertFacade(store_path=tmp_path / "rules.json")
        rule = facade.save_rule(_rule(item["signalId"]))
        publish(tmp_path, vendor, remote, "public-releases", "1.0.1")
        remote.append(vendor)
        await check(post, "review", item["pluginId"])
        assert policy(center)["impact"]["alerts"] == [rule["id"]]
        await _real_alert(tmp_path / "other.json", ext, item)


async def test_auto_update_waits_for_complete_history_without_using_stale_candidates(tmp_path, monkeypatch):
    from app.plugins.marketplace import history

    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, _):
        data_release(tmp_path, vendor, static, "1.1.0")
        installed = center.marketplace.status()["candidates"]
        for _ in range(3):
            static.append(vendor)
        monkeypatch.setattr(history, "MAX_HISTORY_FILES", 1)
        await check(post, "verifying")
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.0.0"
        assert policy(center)["outcome"] == "verifying" and center.marketplace.status()["candidates"] == installed
        await check(post, "updated")
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.1.0"


@windows
async def test_optional_compatible_link_can_update_until_it_has_an_approval(tmp_path):
    def pin_range(raw):
        raw["contributions"][0]["configuration"]["beforeVersion"] = "0.2.0"

    vendor, remote = SignedMarketplaceBuilder.create(), Static()
    src = publish(tmp_path, vendor, remote, "funding-rates", "0.1.0").manifest.id
    dst = publish(tmp_path, vendor, remote, "funding-board", "0.1.0", pin_range).manifest.id
    remote.append(vendor)
    async with shop(tmp_path, vendor, remote) as (center, runtime, post):
        for pid in (src, dst):
            await install(post, pid, "0.1.0")
        ext = runtime.providers.extensions
        _, (link,) = await ext.discovery()
        row = next(r for r in center.marketplace.status()["updatePolicies"] if r["pluginId"] == src)
        await post(src + "/updates", {"enabled": True, "reviewId": row["reviewId"]})
        publish(tmp_path, vendor, remote, "funding-rates", "0.1.1")
        remote.append(vendor)
        await check(post, "updated", src)
        _, (new,) = await ext.discovery()
        assert new["reviewId"] != link["reviewId"] and not new["approved"] and not new["reason"]
        assert new["provider"]["version"] == "0.1.1"
        await ext.services.review({k: new[k] for k in ("id", "pluginId", "reviewId")} | {"approved": True})
        publish(tmp_path, vendor, remote, "funding-rates", "0.1.2")
        remote.append(vendor)
        await check(post, "review", src)
        _, (unchanged,) = await ext.discovery()
        assert unchanged["approved"] and unchanged["provider"]["version"] == "0.1.1"


async def test_saved_panel_pins_are_not_inherited_or_silently_discarded(tmp_path):
    from app.plugins.lifecycle.impact import view_references

    async with enrolled(tmp_path, template="economic-calendar") as (center, rt, post, vendor, remote, _):
        schedule = next(item for item in await rt.providers.extensions.catalog() if item["id"] == "schedule")
        pid = schedule["pluginId"]
        publish(tmp_path, vendor, remote, "economic-calendar", "1.0.1")
        remote.append(vendor)
        await check(post, "review", pid)  # renderer still starting
        await rt.realm_plan("chart", "frontend", references=view_references([schedule["viewKey"]]))
        await rt.realm_plan("other", "frontend", references=view_references([]))
        await check(post, "review", pid)
        assert policy(center)["impact"]["views"] == [pid + "/schedule"]
        await rt.realm_plan("chart", "frontend", references=view_references([]))
        await check(post, "updated", pid)
        replaced = next(item for item in await rt.providers.extensions.catalog() if item["id"] == "schedule")
        assert schedule["viewKey"] != replaced["viewKey"]
        with pytest.raises(ValueError):
            view_references([{"query": "must never reach the host"}])


async def test_marketplace_can_release_uninstalled_bytes_but_not_a_staged_release_or_ownership(tmp_path):
    async with enrolled(tmp_path) as (center, rt, post, vendor, static, _):
        market, store = center.marketplace, rt.store
        original = store.snapshot()["plugins"][PLUGIN_ID]["packageSha256"]
        data_release(tmp_path, vendor, static, "1.1.0")
        static.append(vendor)
        await post(MARKETPLACE_ID + "/refresh")
        await post(PLUGIN_ID + "/prepare", {"version": "1.1.0"})
        await post(PLUGIN_ID + "/apply")
        assert market.archive_action({})["items"] == []
        store.uninstall(PLUGIN_ID, expected_revision=store.snapshot()["revision"])
        await rt.reconcile()
        assert not store.archive_action({})["items"]
        preview = market.archive_action({})
        assert [item["digest"] for item in preview["items"]] == [original]
        market.archive_action({"token": preview["token"], "digest": original})
        assert not store._archive(original).exists()
        assert original in store.snapshot()["marketplacePackages"]
        assert not market.archive_action({})["items"]


@windows
async def test_rule_created_during_staging_keeps_the_authorized_activation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.api.v1.alerts import AlertRulePayload, create_alert_rule
    from fastapi import HTTPException

    from tests.test_extension_consumers import AlertFacade, _rule

    async with enrolled(tmp_path, template="public-releases") as (center, rt, post, vendor, remote, _):
        rt.app.state.unified_plugin_runtime = rt
        rt.app.state.alert_facade = AlertFacade(store_path=tmp_path / "race.json")
        request = SimpleNamespace(app=rt.app)
        item = next(i for i in await rt.providers.extensions.catalog() if i["id"] == "activity")
        pid = item["pluginId"]
        published = publish(tmp_path, vendor, remote, "public-releases", "1.0.1")
        remote.append(vendor)
        auto = center.marketplace.auto
        stage = auto.stage
        entered, release = threading.Event(), threading.Event()

        def hold(*args):
            stage(*args)
            entered.set()
            assert release.wait(15)

        monkeypatch.setattr(auto, "stage", hold)
        task = asyncio.create_task(post("updates/check"))
        try:
            assert await asyncio.to_thread(entered.wait, 12)
            rule = await create_alert_rule(request, AlertRulePayload(**_rule(item["signalId"])))
        finally:
            release.set()
            result = await task
        assert result["results"] == [{"pluginId": pid, "outcome": "review"}]
        assert policy(center)["impact"]["alerts"] == [rule["id"]]
        assert rt.packages[pid]["identity"].package_sha256 != published.sha256
        with pytest.raises(HTTPException) as error:
            await create_alert_rule(request, AlertRulePayload(**_rule("f" * 64)))
        assert error.value.status_code == 400 and error.value.detail == "ACTIVATION_CHANGED"
        assert len(rt.app.state.alert_facade.list_rules()) == 1
