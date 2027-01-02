"""Regressions spanning the unified store, execution owner and signed updates."""
import pytest
from app.plugins.lifecycle import LifecycleError

from tests.test_unified_plugin_runtime import bundle, install, owner

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("signed_plugin_host")]


async def test_expired_windows_do_not_use_live_capacity(tmp_path):
    async with owner(tmp_path) as (runtime, _):
        entries = [{"id": f"ui{i}", "kind": "frontend", "path": f"ui{i}.mjs"} for i in range(4)]
        install(runtime.store, bundle(tmp_path, entries=entries,
                                      assets={e["path"]: "export function activate() {}" for e in entries}))
        for i in range(66):
            plan = await runtime.realm_plan(str(i), "frontend")
            runtime.sessions["frontend", str(i)]["seen"] -= 121
        current = await runtime.realm_plan("now", "frontend")
        assert len(runtime.expired) <= 256
        runtime.report(current["sessionId"], current["entries"][0]["instanceId"], "running")
        observed = runtime.catalog()["plugins"][0]["entries"][0]["observed"]
        assert [obs["state"] for obs in observed] == ["running"]
        with pytest.raises(LifecycleError):
            runtime.check_remote(plan["sessionId"], plan["entries"][0]["instanceId"])
        runtime.end_session(current["sessionId"])
        assert not runtime.tickets
        assert ("frontend", "now") not in runtime.sessions
        await runtime.realm_plan("desktop", "desktop")


async def test_failed_dependency_recovers_without_retrying_failing_code(tmp_path):
    async with owner(tmp_path) as (rt, _):
        def data(pid, value="{}", dep=None):
            install(rt.store, bundle(tmp_path, plugin_id=pid,
                entries=[{"id": "info", "kind": "data", "path": "info.json"}],
                dependencies={dep: "1.0.0"} if dep else {}, assets={"info.json": value}))

        data("example.dep", "not json")
        data("example.child", dep="example.dep")
        data("example.other", dep="example.child")
        await rt.reconcile()
        assert "dependency" in rt.errors["example.child"]
        data("example.dep")
        await rt.reconcile()
        assert set(rt.packages) == {"example.dep", "example.child", "example.other"}
        assert not rt.errors


async def test_explicit_cleanup_rechecks_leases_installs_history_and_unknown_bytes(tmp_path, monkeypatch):
    from app.plugins.lifecycle import store as module

    monkeypatch.setattr(module, "MAX_RETAINED_PACKAGES", 2)
    async with owner(tmp_path) as (rt, _):
        store = rt.store
        old = install(store, bundle(tmp_path))
        new = install(store, bundle(tmp_path, version="1.0.1"))
        assert store.archive_action({})["items"] == []
        history, = store.archive_action({"history": "example.multi", "revision": 2})["history"]
        assert history["digest"] == old.sha256 and history["version"] == old.manifest.version
        assert history["diff"]["from"] == "1.0.1" and history["diff"]["to"] == old.manifest.version
        with pytest.raises(ValueError, match="CHANGED"):
            store.archive_action({"history": "example.multi", "revision": 1})
        store.uninstall("example.multi", expected_revision=2)
        with pytest.raises(LifecycleError, match="budget exhausted"):
            store.stage(bundle(tmp_path, plugin_id="example.good"))
        preview = store.archive_action({})
        deletion = {"token": preview["token"], "digest": old.sha256}
        review = store.review_package(old, reserve=True)
        other = store.review_package(old, reserve=True)
        store.archive_action({"release": review["lease"]})
        with pytest.raises(ValueError, match="CHANGED"):
            store.archive_action(deletion)
        store.archive_action({"release": other["lease"]})
        assert store.archive_action(deletion)["releasedBytes"] == old.size
        store.stage(bundle(tmp_path, plugin_id="example.good"))
        preview = store.archive_action({})
        path = store._archive(new.sha256)
        path.write_bytes(b"damaged")
        with pytest.raises(ValueError):
            store.archive_action({"token": preview["token"], "digest": new.sha256})
        assert path.read_bytes() == b"damaged"
        assert new.sha256 not in {row["digest"] for row in store.archive_action({})["items"]}


async def test_cleanup_entire_selection_validated_before_removing_any_member(tmp_path):
    async with owner(tmp_path) as (runtime, _):
        store = runtime.store
        a = store.stage(bundle(tmp_path, plugin_id="example.good"))
        b = store.stage(bundle(tmp_path, plugin_id="example.multi"))
        preview = store.archive_action({})
        request = {"token": preview["token"], "digests": [a.sha256, b.sha256]}
        hold = store.review_package(b, reserve=True)["lease"]
        with pytest.raises(ValueError, match="LOCAL_REVIEW_CHANGED"):
            store.archive_action(request)
        assert all(store._archive(i).exists() for i in request["digests"])
        store.archive_action({"release": hold})
        with pytest.raises(ValueError, match="LOCAL_REVIEW_CHANGED"):
            store.archive_action({**request, "digests": [a.sha256, a.sha256]})
        assert store.archive_action(request) == {"releasedBytes": a.size + b.size}
        assert not store.archive_action({})["items"]
        with pytest.raises(ValueError, match="LOCAL_REVIEW_CHANGED"):
            store.archive_action(request)
