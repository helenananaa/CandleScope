"""One missing or damaged unified package fails on its own (#808).

Startup, the plugin list and management keep working for every other package,
the bundled script runtimes included, and the session recovers once the user
disables, removes or reinstalls the broken one. Damaged bytes never run.
"""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import httpx
import pytest
from tests.plugin_signing_testkit import KEY, PUBLISHER
from candlescope_plugin_sdk.unified import PlanError
from fastapi import FastAPI

from app.plugins.lifecycle import LifecycleError, PackageError, PackageStore
from app.plugins.lifecycle import store as store_module
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.bootstrap import (
    activate_unified,
    prepare_unified,
    prepare_unified_startup,
    stop_unified,
)
from app.plugins.lifecycle import bundle as bundle_module
from app.plugins.lifecycle.runtime import RESTORED, UnifiedRuntime
from app.plugins.lifecycle.script_bundle import PYTHON_ID, SCRIPT_BUNDLES
from app.plugins.security.management import LocalManagementGuard
from tests.test_unified_plugin_runtime import WORKER, bundle, install

pytestmark = pytest.mark.usefixtures("signed_plugin_host")

GOOD, BAD, CHILD = "example.good", "example.bad", "example.child"
LOGGING = """def activate(ctx):
    ctx.app.state.log.append(('start', ctx.id))
"""
TAMPERED = """def activate(ctx):
    ctx.app.state.log.append(('tampered', ctx.id))
"""


def damage(store, digest, mode):
    archive = store._archive(digest)
    if mode == "missing":
        archive.unlink()
    elif mode == "truncated":
        archive.write_bytes(archive.read_bytes()[:-5])
    else:
        raise AssertionError(mode)


def three(store, tmp_path):
    """A healthy package, the one that gets damaged and a package that needs it."""
    good = install(
        store, bundle(tmp_path, plugin_id=GOOD, assets={"backend.py": LOGGING})
    )
    source = bundle(tmp_path, plugin_id=BAD, assets={"backend.py": LOGGING})
    bad = install(store, source)
    child = install(
        store,
        bundle(
            tmp_path,
            plugin_id=CHILD,
            dependencies={BAD: "1.0.0"},
            assets={"backend.py": LOGGING},
        ),
    )
    return good, bad, child, source


REASONS = {"missing": "package file is missing", "truncated": "ZIP directory"}


@pytest.mark.parametrize("mode", ["missing", "truncated"])
def test_plan_leaves_out_only_the_broken_package_and_its_dependants(tmp_path, mode):
    store = PackageStore(tmp_path / "store")
    good, bad, child, _ = three(store, tmp_path)
    damage(store, bad.sha256, mode)

    revision, plan, failed = store.execution_plan()
    assert revision == 3
    assert [manifest.id for manifest, _ in plan] == [GOOD]
    assert REASONS[mode] in failed[BAD]
    assert failed[CHILD] == f"{CHILD} requires {BAD}@1.0.0, which cannot run"
    assert store.identity(GOOD).package_sha256 == good.sha256
    with pytest.raises(PackageError, match=REASONS[mode]):
        store.identity(BAD)

    # Other packages can still change while the broken one is installed.
    store.disable(GOOD, expected_revision=3)
    store.activate(
        good.sha256, expected_revision=4, acknowledgement=f"full-trust:{good.sha256}"
    )
    # Removing a provider still refuses to strand an enabled dependant...
    before = store.snapshot()
    for mutation in (store.disable, store.uninstall):
        with pytest.raises(PlanError, match="missing dependency"):
            mutation(BAD, expected_revision=5)
    assert store.snapshot() == before
    # ...so the dependant goes first, then the broken package itself.
    store.disable(CHILD, expected_revision=5)
    store.uninstall(BAD, expected_revision=6)
    _, plan, failed = store.execution_plan()
    assert [manifest.id for manifest, _ in plan] == [GOOD]
    assert failed == {}
    assert store.review(child.sha256)["packageSha256"] == child.sha256


@pytest.mark.parametrize("mode", ["missing", "truncated", "tampered"])
def test_reinstall_restores_the_package_and_damaged_bytes_never_count(tmp_path, mode):
    store = PackageStore(tmp_path / "store")
    _, bad, _, source = three(store, tmp_path)
    archive = store._archive(bad.sha256)
    if mode == "tampered":
        # A valid package that is not the approved one, under the approved name.
        other = bundle(tmp_path, plugin_id=BAD, assets={"backend.py": TAMPERED})
        shutil.copyfile(other, archive)
    else:
        damage(store, bad.sha256, mode)
    _, _, failed = store.execution_plan()
    assert set(failed) == {BAD, CHILD}
    if mode == "tampered":
        assert "approved digest" in failed[BAD]
        with pytest.raises(LifecycleError, match="approved digest"):
            store.materialize(bad.sha256)
        # Activating the tampered copy is refused like any unverifiable one.
        with pytest.raises(LifecycleError, match="approved digest"):
            store.activate(
                bad.sha256,
                expected_revision=3,
                acknowledgement=f"full-trust:{bad.sha256}",
            )

    restaged = store.stage(source)
    assert restaged.sha256 == bad.sha256
    assert archive.read_bytes() == source.read_bytes()
    install(store, source)
    _, plan, failed = store.execution_plan()
    assert [manifest.id for manifest, _ in plan] == [BAD, CHILD, GOOD]
    assert failed == {}


def test_new_versions_and_appearance_cannot_lean_on_a_broken_package(tmp_path):
    store = PackageStore(tmp_path / "store")
    _, bad, _, _ = three(store, tmp_path)
    theme = {
        "schema": "candlescope.theme/1",
        "base": "light",
        "tokens": {"bg-primary": "#faf8f2"},
    }
    install(
        store,
        bundle(
            tmp_path,
            plugin_id="example.theme",
            dependencies={BAD: "1.0.0"},
            entries=[{"id": "theme", "kind": "data", "path": "theme.json"}],
            assets={"theme.json": json.dumps(theme)},
        ),
    )
    store.select_appearance("theme", "example.theme", expected_revision=4)
    damage(store, bad.sha256, "truncated")
    # The selection survives the damage, but cannot be made again while it cannot run.
    store.disable(GOOD, expected_revision=5)
    assert store.snapshot()["appearance"]["theme"] == "example.theme"
    store.select_appearance("theme", None, expected_revision=6)
    with pytest.raises(LifecycleError, match="enabled contribution"):
        store.select_appearance("theme", "example.theme", expected_revision=7)
    second_child = store.stage(
        bundle(tmp_path, plugin_id="example.second", dependencies={BAD: "1.0.0"})
    )
    with pytest.raises(PlanError, match="which cannot run"):
        store.activate(
            second_child.sha256,
            expected_revision=7,
            acknowledgement=f"full-trust:{second_child.sha256}",
        )
    # Approving a dependant again does not pretend it can start.
    child = store.snapshot()["plugins"][CHILD]
    with pytest.raises(PlanError, match="which cannot run"):
        store.activate(
            child["packageSha256"],
            expected_revision=7,
            acknowledgement=f"full-trust:{child['packageSha256']}",
        )
    assert store.snapshot()["revision"] == 7


def test_every_broken_pin_of_a_dependant_counts(tmp_path):
    store = PackageStore(tmp_path / "store")
    _, bad, _, _ = three(store, tmp_path)
    install(
        store,
        bundle(
            tmp_path,
            plugin_id="example.both",
            dependencies={BAD: "1.0.0", GOOD: "1.0.0"},
        ),
    )
    damage(store, bad.sha256, "missing")
    # Already failing because of BAD, it must not lose GOOD unnoticed as well.
    with pytest.raises(PlanError, match=f"missing dependency {GOOD}@1.0.0"):
        store.disable(GOOD, expected_revision=4)
    # Mending one of two broken pins is no new failure.
    damage(store, store.identity(GOOD).package_sha256, "missing")
    install(store, bundle(tmp_path, plugin_id=GOOD, assets={"backend.py": TAMPERED}))
    _, _, failed = store.execution_plan()
    assert failed["example.both"] == (
        f"example.both requires {BAD}@1.0.0, which cannot run"
    )


def test_restoring_a_copy_never_displaces_what_replaced_it(tmp_path):
    store = PackageStore(tmp_path / "store")
    entries = [
        {
            "id": "service",
            "kind": "backend",
            "path": "backend.py",
            "startup": ["replay"],
        }
    ]
    source = bundle(tmp_path, plugin_id="example.first", entries=entries)
    first = install(store, source)
    damage(store, first.sha256, "missing")
    # While the first claimant cannot run, another one takes the startup target.
    install(store, bundle(tmp_path, plugin_id="example.second", entries=entries))
    with pytest.raises(LifecycleError, match="would stop example.second"):
        store.stage(source)
    assert not store._archive(first.sha256).exists()
    store.disable("example.first", expected_revision=2)
    assert store.stage(source).sha256 == first.sha256
    with pytest.raises(PlanError, match="startup target replay claimed"):
        store.activate(
            first.sha256,
            expected_revision=3,
            acknowledgement=f"full-trust:{first.sha256}",
        )


def test_entry_budget_fails_packages_on_their_own(tmp_path, monkeypatch):
    store = PackageStore(tmp_path / "store")
    _, bad, _, source = three(store, tmp_path)
    monkeypatch.setattr(store_module, "MAX_PLAN_ENTRIES", 3)
    damage(store, bad.sha256, "missing")
    install(store, bundle(tmp_path, plugin_id="example.extra"))
    # Bringing the provider and its dependant back would push a running package out.
    with pytest.raises(LifecycleError, match="would stop example.good"):
        store.stage(source)
    install(store, bundle(tmp_path, plugin_id="example.more"))
    with pytest.raises(LifecycleError, match="exceeds 3 entries"):
        install(store, bundle(tmp_path, plugin_id="example.most"))
    # A copy restored outside the app cannot take the whole plan down either.
    shutil.copyfile(source, store._archive(bad.sha256))
    _, plan, failed = store.execution_plan()
    assert [manifest.id for manifest, _ in plan] == [BAD, CHILD, "example.extra"]
    assert failed == {
        GOOD: "active execution plan exceeds 3 entries",
        "example.more": "active execution plan exceeds 3 entries",
    }


def descriptor(tmp_path):
    """A bundled Python indicator runtime as the desktop build would ship it."""
    entry = {
        "id": SCRIPT_BUNDLES[PYTHON_ID].entry,
        "kind": "sidecar",
        "path": "worker.py",
        "runtime": "python-module",
    }
    archive = bundle(
        tmp_path, plugin_id=PYTHON_ID, entries=[entry], assets={"worker.py": WORKER}
    )
    data = archive.read_bytes()
    from app.plugins.lifecycle import verify_package

    path = tmp_path / "bundled-python.json"
    path.write_text(
        json.dumps(
            {
                "schema": "candlescope.bundled-unified-python/1",
                "filename": archive.name,
                "sha256": verify_package(archive).sha256,
                "size": len(data),
            }
        )
    )
    return path


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["missing", "truncated"])
async def test_startup_runs_everything_else_and_recovers_in_the_same_session(
    tmp_path, monkeypatch, mode
):
    monkeypatch.delenv("CANDLESCOPE_DISABLE_UNIFIED_PLUGIN", raising=False)
    monkeypatch.setenv(
        SCRIPT_BUNDLES[PYTHON_ID].environment, str(descriptor(tmp_path))
    )
    store = PackageStore(tmp_path / "store")
    good, bad, child, source = three(store, tmp_path)
    damage(store, bad.sha256, mode)

    app = SimpleNamespace(state=SimpleNamespace(log=[]))
    runtime = UnifiedRuntime(app, PackageStore(store.root))
    app.state.unified_plugin_runtime = runtime
    try:
        await prepare_unified_startup(app)
        # The bundled runtime is staged, approved and started next to the damage.
        assert (PYTHON_ID, "python") in runtime.running
        await activate_unified(app)
        assert runtime.ready and not runtime.safe_mode
        assert set(runtime.running) == {(GOOD, "service"), (PYTHON_ID, "python")}
        assert app.state.log == [("start", GOOD)]
        assert REASONS[mode] in runtime.errors[BAD]
        assert "cannot run" in runtime.errors[CHILD]
        assert "runtime" not in runtime.errors
        listed = {item["id"]: item for item in runtime.catalog()["plugins"]}
        assert REASONS[mode] in listed[BAD]["error"]
        assert "cannot run" in listed[CHILD]["error"]
        assert listed[GOOD]["error"] is None
        healthy = runtime.running[(GOOD, "service")].instance

        store.disable(CHILD, expected_revision=4)
        store.disable(BAD, expected_revision=5)
        await runtime.reconcile()
        assert BAD not in runtime.errors and CHILD not in runtime.errors
        assert runtime.running[(GOOD, "service")].instance == healthy

        install(store, source)
        store.activate(
            child.sha256,
            expected_revision=7,
            acknowledgement=f"full-trust:{child.sha256}",
        )
        await runtime.reconcile()
        assert {BAD, CHILD} <= {plugin_id for plugin_id, _ in runtime.running}
        assert runtime.errors == {}
        assert runtime.running[(GOOD, "service")].instance == healthy
    finally:
        await stop_unified(app)


@pytest.mark.anyio
async def test_tampered_archive_never_runs_while_the_rest_starts(tmp_path):
    store = PackageStore(tmp_path / "store")
    good, bad, _, _ = three(store, tmp_path)
    other = bundle(tmp_path, plugin_id=BAD, assets={"backend.py": TAMPERED})
    shutil.copyfile(other, store._archive(bad.sha256))
    app = SimpleNamespace(state=SimpleNamespace(log=[]))
    runtime = UnifiedRuntime(app, store)
    try:
        await runtime.prepare_startup()
        await runtime.start()
        assert app.state.log == [("start", GOOD)]
        assert "approved digest" in runtime.errors[BAD]
        assert not list((store.root / "runs").glob(bad.sha256[7:23] + "-*"))
    finally:
        await runtime.stop()


@pytest.mark.anyio
async def test_startup_hooks_and_recovery_target_ignore_an_unrelated_broken_package(
    tmp_path,
):
    store = PackageStore(tmp_path / "store")
    entries = [
        {
            "id": "service",
            "kind": "backend",
            "path": "backend.py",
            "startup": ["replay"],
        }
    ]
    hook = """def prepare(ctx):
    ctx.wrap_factory('replay', lambda default: default())
def activate(ctx):
    pass
"""
    install(
        store,
        bundle(tmp_path, plugin_id=GOOD, entries=entries, assets={"backend.py": hook}),
    )
    bad = install(store, bundle(tmp_path, plugin_id=BAD))
    damage(store, bad.sha256, "truncated")
    app = SimpleNamespace(state=SimpleNamespace(log=[]))
    runtime = UnifiedRuntime(app, store)
    app.state.unified_plugin_runtime = runtime
    try:
        await runtime.prepare_startup()
        assert GOOD in runtime.prepared and BAD in runtime.errors
    finally:
        await runtime.stop()

    recovery = UnifiedRuntime(app, store)
    try:
        await recovery.prepare_startup(recovery_target=GOOD)
        assert recovery.safe_mode
        plugins = store.snapshot()["plugins"]
        assert not plugins[GOOD]["enabled"] and plugins[BAD]["enabled"]
    finally:
        await recovery.stop()


@pytest.mark.anyio
async def test_plugin_list_opens_and_disables_a_broken_package_over_http(
    tmp_path, monkeypatch
):
    app = FastAPI()
    app.state.log = []
    app.include_router(create_unified_router())
    store = PackageStore(tmp_path / "store")
    good, bad, child, source = three(store, tmp_path)
    damage(store, bad.sha256, "missing")
    prepare_unified(app, store=store)
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard
    runtime = app.state.unified_plugin_runtime
    await prepare_unified_startup(app)
    await activate_unified(app)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://127.0.0.1:18080",
        ) as client:
            base = "/api/v2/plugins/manage/unified"
            headers = guard.trusted_headers(user_action="unified-test")
            response = await client.get(base, headers=headers)
            assert response.status_code == 200
            listed = {item["id"]: item for item in response.json()["plugins"]}
            assert "missing" in listed[BAD]["error"] and "manifest" not in listed[BAD]
            assert listed[GOOD]["entries"][0]["observed"][0]["state"] == "running"
            # Reinstalling restores the copy. In this session it waits for the
            # approval the upload asks for, even across unrelated changes, so a
            # backend entry starts once.
            response = await client.post(
                base + "/stage", content=source.read_bytes(), headers=headers
            )
            assert response.status_code == 200, response.text
            assert response.json()["packageSha256"] == bad.sha256
            assert (await client.get(base, headers=headers)).json()["errors"] == {
                BAD: RESTORED
            }
            # An unrelated change starts neither it nor its dependant.
            response = await client.post(
                base + "/change",
                json={"action": "disable", "id": GOOD, "revision": 3},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert response.json()["catalog"]["errors"] == {BAD: RESTORED}
            assert ("start", BAD) not in app.state.log
            assert ("start", CHILD) not in app.state.log
            response = await client.post(
                base + "/change",
                json={
                    "action": "activate",
                    "digest": bad.sha256,
                    "revision": 4,
                    "acknowledgement": f"full-trust:{bad.sha256}",
                },
                headers=headers,
            )
            assert response.status_code == 200, response.text
            catalog = response.json()["catalog"]
            assert catalog["errors"] == {}
            listed = {item["id"]: item for item in catalog["plugins"]}
            for plugin_id in (BAD, CHILD):
                observed = listed[plugin_id]["entries"][0]["observed"]
                assert observed[0]["state"] == "running"
                assert app.state.log.count(("start", plugin_id)) == 1
            for plugin_id, revision in ((CHILD, 5), (BAD, 6)):
                response = await client.post(
                    base + "/change",
                    json={"action": "disable", "id": plugin_id, "revision": revision},
                    headers=headers,
                )
                assert response.status_code == 200, response.text
            catalog = response.json()["catalog"]
            assert catalog["errors"] == {} and not catalog["safeMode"]
            response = await client.post(
                base + "/change",
                json={"action": "uninstall", "id": BAD, "revision": 7},
                headers=headers,
            )
            assert response.status_code == 200, response.text

            async def broken_owner(**_):
                raise LifecycleError("simulated owner failure")

            monkeypatch.setattr(runtime, "reconcile", broken_owner)
            response = await client.get(base, headers=headers)
            assert response.status_code == 200
            assert response.json()["errors"]["runtime"] == "simulated owner failure"
            assert {item["id"] for item in response.json()["plugins"]} == {GOOD, CHILD}
    finally:
        await stop_unified(app)


def test_dependants_of_an_over_budget_package_take_no_entries(tmp_path, monkeypatch):
    store = PackageStore(tmp_path / "store")
    install(store, bundle(tmp_path, plugin_id="example.aaa"))
    two = [
        {"id": "first", "kind": "backend", "path": "backend.py"},
        {"id": "second", "kind": "backend", "path": "backend.py"},
    ]
    install(store, bundle(tmp_path, plugin_id=BAD, entries=two))
    install(store, bundle(tmp_path, plugin_id=CHILD, dependencies={BAD: "1.0.0"}))
    install(store, bundle(tmp_path, plugin_id=GOOD))
    monkeypatch.setattr(store_module, "MAX_PLAN_ENTRIES", 2)
    _, plan, failed = store.execution_plan()
    assert [manifest.id for manifest, _ in plan] == ["example.aaa", GOOD]
    assert set(failed) == {BAD, CHILD}


def test_restore_is_checked_against_a_pending_marketplace_rollback(
    tmp_path, monkeypatch
):
    from app.plugins.lifecycle import verify_package

    store = PackageStore(tmp_path / "store")
    grant = {
        "marketplaceId": "market",
        "publisherId": PUBLISHER,
        "publisherKeyId": KEY.pin()["keyId"],
        "permissions": [],
    }

    def release(version, count):
        entries = [
            {"id": f"d{index}", "kind": "data", "path": f"d{index}.json"}
            for index in range(count)
        ]
        assets = {f"d{index}.json": "{}" for index in range(count)}
        source = bundle(
            tmp_path,
            plugin_id="example.market",
            version=version,
            trust="restricted",
            entries=entries,
            assets=assets,
        )
        digest = verify_package(source).sha256
        store.stage(source, marketplace_digest=digest, marketplace_publisher=grant)
        return source, digest

    install(store, bundle(tmp_path, plugin_id="example.zz"))
    first, first_digest = release("1.0.0", 2)
    generation = store.begin_marketplace(first_digest, grant, previous_generation=None)
    store.finish_marketplace("example.market", generation, healthy=True)
    _, second_digest = release("2.0.0", 1)
    store.begin_marketplace(second_digest, grant, previous_generation=generation)
    monkeypatch.setattr(store_module, "MAX_PLAN_ENTRIES", 2)
    damage(store, first_digest, "missing")
    # Rolling back to the restored release would push example.zz out of the plan.
    with pytest.raises(LifecycleError, match="would stop example.zz"):
        store.stage(first)
    assert not store._archive(first_digest).exists()


def test_a_provider_claims_its_startup_target_before_its_dependants(tmp_path):
    store = PackageStore(tmp_path / "store")
    claim = [
        {
            "id": "service",
            "kind": "backend",
            "path": "backend.py",
            "startup": ["replay"],
        }
    ]
    install(store, bundle(tmp_path, plugin_id="example.provider"))
    source = bundle(
        tmp_path,
        plugin_id="example.client",
        entries=claim,
        dependencies={"example.provider": "1.0.0"},
    )
    client = install(store, source)
    damage(store, client.sha256, "missing")
    # While the client cannot run, a rebuilt provider takes the target over.
    install(store, bundle(tmp_path, plugin_id="example.provider", entries=claim))
    shutil.copyfile(source, store._archive(client.sha256))
    _, plan, failed = store.execution_plan()
    assert [manifest.id for manifest, _ in plan] == ["example.provider"]
    assert "startup target replay claimed" in failed["example.client"]


def test_pins_are_compared_after_failures_spread(tmp_path):
    store = PackageStore(tmp_path / "store")
    a = install(store, bundle(tmp_path, plugin_id="example.a"))
    c = install(store, bundle(tmp_path, plugin_id="example.c"))
    install(
        store,
        bundle(tmp_path, plugin_id="example.b", dependencies={"example.c": "1.0.0"}),
    )
    install(
        store,
        bundle(
            tmp_path,
            plugin_id="example.x",
            dependencies={"example.a": "1.0.0", "example.b": "1.0.0"},
        ),
    )
    damage(store, a.sha256, "missing")
    damage(store, c.sha256, "missing")
    _, _, failed = store.execution_plan()
    assert failed["example.x"] == (
        "example.x requires example.a@1.0.0, which cannot run; "
        "example.x requires example.b@1.0.0, which cannot run"
    )
    # Either archive can be replaced first.
    install(
        store, bundle(tmp_path, plugin_id="example.a", assets={"backend.py": TAMPERED})
    )
    _, _, failed = store.execution_plan()
    assert set(failed) == {"example.b", "example.c", "example.x"}


def test_dependants_of_a_rejected_claimant_claim_nothing(tmp_path):
    store = PackageStore(tmp_path / "store")

    def claiming(plugin_id, target, dependencies=None):
        entries = [
            {
                "id": "service",
                "kind": "backend",
                "path": "backend.py",
                "startup": [target],
            }
        ]
        return bundle(
            tmp_path, plugin_id=plugin_id, entries=entries, dependencies=dependencies
        )

    source = claiming("example.prov", "replay")
    provider = install(store, source)
    install(store, claiming("example.dep", "alert-delivery", {"example.prov": "1.0.0"}))
    damage(store, provider.sha256, "missing")
    # Both targets find new owners while the provider cannot run.
    install(store, claiming("example.aaa", "replay"))
    install(store, claiming("example.zzz", "alert-delivery"))
    shutil.copyfile(source, store._archive(provider.sha256))
    _, plan, failed = store.execution_plan()
    assert [manifest.id for manifest, _ in plan] == ["example.aaa", "example.zzz"]
    assert "startup target replay claimed" in failed["example.prov"]
    assert "which cannot run" in failed["example.dep"]


def test_a_package_over_budget_never_takes_a_startup_target(tmp_path, monkeypatch):
    store = PackageStore(tmp_path / "store")

    def claiming(plugin_id, count):
        entries = [
            {
                "id": f"service{index}",
                "kind": "backend",
                "path": "backend.py",
                **({"startup": ["replay"]} if index == 0 else {}),
            }
            for index in range(count)
        ]
        return bundle(tmp_path, plugin_id=plugin_id, entries=entries)

    # In plan order: aaa, then the restored bbb, then the owner ccc.
    install(store, bundle(tmp_path, plugin_id="example.aaa"))
    source = claiming("example.bbb", 2)
    restored = install(store, source)
    damage(store, restored.sha256, "missing")
    install(store, claiming("example.ccc", 1))
    monkeypatch.setattr(store_module, "MAX_PLAN_ENTRIES", 2)
    shutil.copyfile(source, store._archive(restored.sha256))
    _, plan, failed = store.execution_plan()
    assert [manifest.id for manifest, _ in plan] == ["example.aaa", "example.ccc"]
    assert failed == {"example.bbb": "active execution plan exceeds 2 entries"}


def test_an_archive_that_shrinks_while_it_is_read_fails_on_its_own():
    import io

    class Shrinking(io.BytesIO):
        def read(self, size=-1):
            return super().read(size)[:4]

    with pytest.raises(PackageError, match="truncated archive"):
        bundle_module._directory_budget(Shrinking(b"x" * 64), 64)


def test_a_member_read_cut_short_is_a_package_error(tmp_path, monkeypatch):
    source = bundle(tmp_path, plugin_id=GOOD)
    calls = []
    original = bundle_module._digest

    def cut_short(stream, limit):
        calls.append(limit)
        if len(calls) > 1:
            raise EOFError("simulated rewrite")
        return original(stream, limit)

    monkeypatch.setattr(bundle_module, "_digest", cut_short)
    with pytest.raises(PackageError, match="simulated rewrite"):
        bundle_module.verify_package(source)


def test_only_a_stopped_local_package_is_held_and_every_restore_wakes_the_owner():
    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), None)
    digest = "sha256:" + "a" * 64
    record = {"enabled": True, "packageSha256": digest, "generation": 3}
    runtime.packages = {"example.running": {}}
    runtime.dirty_backend = {"example.restart"}
    snapshot = {
        "plugins": {
            "example.local": record,
            "example.running": record,
            "example.restart": record,
            "example.market": {**record, "marketplace": {}},
        }
    }
    for plugin_id in snapshot["plugins"]:
        runtime.changed = False
        runtime.restored(plugin_id, digest, snapshot)
        assert runtime.changed
    assert runtime.held == {"example.local": (digest, 3)}


def test_staging_reports_only_a_written_back_copy(tmp_path):
    store = PackageStore(tmp_path / "store")
    _, bad, _, source = three(store, tmp_path)
    assert store.stage_restoring(source) == (bad, False)
    fresh = bundle(tmp_path, plugin_id="example.fresh")
    assert store.stage_restoring(fresh)[1] is False
    damage(store, bad.sha256, "truncated")
    assert store.stage_restoring(source) == (bad, True)


@pytest.mark.anyio
async def test_a_held_copy_waits_for_its_own_approval_behind_a_broken_provider(
    tmp_path,
):
    app = FastAPI()
    app.state.log = []
    app.include_router(create_unified_router())
    store = PackageStore(tmp_path / "store")
    install(store, bundle(tmp_path, plugin_id=GOOD, assets={"backend.py": LOGGING}))
    bad_source = bundle(tmp_path, plugin_id=BAD, assets={"backend.py": LOGGING})
    bad = install(store, bad_source)
    child_source = bundle(
        tmp_path,
        plugin_id=CHILD,
        dependencies={BAD: "1.0.0"},
        assets={"backend.py": LOGGING},
    )
    child = install(store, child_source)
    damage(store, bad.sha256, "missing")
    damage(store, child.sha256, "missing")
    prepare_unified(app, store=store)
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard
    await prepare_unified_startup(app)
    await activate_unified(app)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://127.0.0.1:18080",
        ) as client:
            base = "/api/v2/plugins/manage/unified"
            headers = guard.trusted_headers(user_action="unified-test")

            async def restore(source):
                response = await client.post(
                    base + "/stage", content=source.read_bytes(), headers=headers
                )
                assert response.status_code == 200, response.text

            # The dependant first: it still cannot run, and says why.
            await restore(child_source)
            errors = (await client.get(base, headers=headers)).json()["errors"]
            assert "which cannot run" in errors[CHILD]
            # Then the provider, approved; the dependant keeps waiting for its own.
            await restore(bad_source)
            response = await client.post(
                base + "/change",
                json={
                    "action": "activate",
                    "digest": bad.sha256,
                    "revision": 3,
                    "acknowledgement": f"full-trust:{bad.sha256}",
                },
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert response.json()["catalog"]["errors"] == {CHILD: RESTORED}
            assert ("start", BAD) in app.state.log
            assert ("start", CHILD) not in app.state.log
    finally:
        await stop_unified(app)
