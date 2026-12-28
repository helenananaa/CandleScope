"""Actual Python modules, JSONL processes and guarded HTTP through the new owner."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from tests.plugin_signing_testkit import sign_fixture
from app.local_data.runtime import LocalOfflineProfileMiddleware
from app.plugins.lifecycle import LifecycleError, PackageStore, build_package
from app.plugins.lifecycle import store as store_module
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.bootstrap import (
    activate_unified,
    prepare_unified,
    stop_unified,
)
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.management import LocalManagementGuard
from app.plugins.security.sandbox import restricted_runtime_profile
from fastapi import FastAPI

pytestmark = pytest.mark.usefixtures("signed_plugin_host")

WORKER = """import json,sys,os
for line in sys.stdin:
    frame=json.loads(line)
    if frame['method']=='cancel': continue
    params=frame['params']
    result=({'protocol':params['protocol'],'identity':params['identity']} if frame['method']=='activate'
            else {'pid':os.getpid(),'input':params['input']})
    print(json.dumps({'jsonrpc':'2.0','id':frame['id'],'generation':frame['generation'],'result':result}),flush=True)
"""
BACKEND = """def activate(ctx):
    ctx.app.state.log.append(('start', ctx.entry_id))
    ctx.track(lambda: ctx.app.state.log.append(('stop', ctx.entry_id)))
    ctx.publish({'started':ctx.entry_id})
def invoke(ctx, payload):
    return {'entry':ctx.entry_id,'input':payload}
"""


def bundle(
    tmp_path,
    *,
    entries=None,
    assets=None,
    trust="full-trust",
    plugin_id="example.multi",
    version="1.0.0",
    dependencies=None,
    commands=None,
    manifest_changes=None,
):
    folder = tmp_path / uuid.uuid4().hex
    folder.mkdir()
    entries = entries or [{"id": "service", "kind": "backend", "path": "backend.py"}]
    manifest = {
        "schema": "candlescope.unified-plugin/1",
        "id": plugin_id,
        "name": "Multi",
        "version": version,
        "hostApiVersion": 1,
        "trust": trust,
        "entries": entries,
        "dependencies": dependencies or {},
    }
    if commands is not None:
        manifest["commands"] = commands
    manifest.update(manifest_changes or {})
    (folder / "manifest.json").write_text(json.dumps(manifest))
    for name, content in (assets or {"backend.py": BACKEND}).items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    output = tmp_path / (uuid.uuid4().hex + ".cspkg")
    build_package(folder, output, signer=sign_fixture)
    return output


def install(store, source):
    package = store.stage(source)
    store.activate(
        package.sha256,
        expected_revision=store.snapshot()["revision"],
        acknowledgement=f"{package.manifest.trust}:{package.sha256}",
    )
    return package


@asynccontextmanager
async def owner(tmp_path, store=None, **kwargs):
    app = SimpleNamespace(state=SimpleNamespace(log=[]))
    runtime = UnifiedRuntime(app, store or PackageStore(tmp_path / "store"), **kwargs)
    try:
        await runtime.start()
        yield runtime, app
    finally:
        await runtime.stop()


@pytest.mark.anyio
async def test_same_package_runs_two_backend_entries_and_a_real_sidecar(tmp_path):
    entries = [
        {"id": "first", "kind": "backend", "path": "first.py"},
        {"id": "second", "kind": "backend", "path": "second.py"},
        {
            "id": "worker",
            "kind": "sidecar",
            "path": "worker.py",
            "runtime": "python-module",
        },
    ]
    async with owner(tmp_path) as (runtime, app):
        package = install(
            runtime.store,
            bundle(
                tmp_path,
                entries=entries,
                assets={"first.py": BACKEND, "second.py": BACKEND, "worker.py": WORKER},
            ),
        )
        await runtime.reconcile()
        assert app.state.log == [("start", "first"), ("start", "second")]
        assert len(runtime.running) == 3
        assert {run.identity for run in runtime.running.values()} == {
            runtime.store.identity(package.manifest.id)
        }
        for key, run in list(runtime.running.items()):
            result = await runtime.invoke(
                *key, run.identity.to_wire(), run.instance, {"probe": True}
            )
            assert result["input"] == {"probe": True}
        transport = runtime.running[(package.manifest.id, "worker")].executor.transport
        process = transport.process
        runtime.store.disable(package.manifest.id, expected_revision=1)
        await runtime.reconcile()
        assert not runtime.running
        assert process.returncode is not None
        assert app.state.log[-2:] == [("stop", "second"), ("stop", "first")]


@pytest.mark.anyio
async def test_partial_activation_failure_cleans_peers_and_never_offers_remote_entries(
    tmp_path,
):
    entries = [
        {"id": "first", "kind": "backend", "path": "first.py"},
        {"id": "bad", "kind": "backend", "path": "bad.py"},
        {"id": "ui", "kind": "frontend", "path": "ui.mjs"},
    ]
    async with owner(tmp_path) as (runtime, app):
        package = install(
            runtime.store,
            bundle(
                tmp_path,
                entries=entries,
                assets={
                    "first.py": BACKEND,
                    "bad.py": "def activate(ctx):\n    raise RuntimeError('broken-entry')\n",
                    "ui.mjs": "export function activate() {}",
                },
            ),
        )
        await runtime.reconcile()
        assert not runtime.running
        assert app.state.log == [("start", "first"), ("stop", "first")]
        assert "broken-entry" in runtime.errors[package.manifest.id]
        assert not runtime.outputs
        assert (await runtime.realm_plan("window", "frontend"))["entries"] == []
        await runtime.reconcile()
        assert len(app.state.log) == 2  # no automatic retry of arbitrary host code


@pytest.mark.anyio
async def test_unavailable_executor_rejects_whole_package_before_import(tmp_path):
    entries = [
        {"id": "service", "kind": "backend", "path": "backend.py"},
        {"id": "worker", "kind": "sidecar", "path": "app.jar", "runtime": "java-jar"},
    ]
    async with owner(tmp_path, executables={}) as (runtime, app):
        install(
            runtime.store,
            bundle(
                tmp_path,
                entries=entries,
                assets={"backend.py": BACKEND, "app.jar": "unavailable"},
            ),
        )
        await runtime.reconcile()
        assert not app.state.log and not runtime.running
        assert "runtime unavailable" in runtime.errors["example.multi"]


@pytest.mark.anyio
async def test_restricted_sidecar_never_silently_runs_as_full_trust(tmp_path):
    async with owner(tmp_path) as (runtime, _):
        install(
            runtime.store,
            bundle(
                tmp_path,
                trust="restricted",
                entries=[
                    {
                        "id": "worker",
                        "kind": "sidecar",
                        "path": "worker.py",
                        "runtime": "python-module",
                    }
                ],
                assets={"worker.py": WORKER},
            ),
        )
        await runtime.reconcile()
        if runtime.running:
            spec = runtime.running[
                ("example.multi", "worker")
            ].executor.transport.process_spec
            assert spec.trust_level == "untrusted" and spec.sandbox_policy is not None
        else:
            error = runtime.errors["example.multi"].lower()
            assert error
            if not restricted_runtime_profile("python-module").supported():
                assert "qualified isolated runtime" in error


@pytest.mark.anyio
@pytest.mark.parametrize("changes,error", [
    # A provider contribution must follow the provider contract.
    ({"contributions": [{"id": "symbols", "kind": "symbol-provider/2", "entryId": "worker",
                         "configuration": {"exchange": "keyed-fx"}}]}, "symbol provider configuration"),
    # Host capabilities are spent by contributions; a package without them asks for nothing.
    ({"permissions": [{"id": "network.connect/1", "scope": {"domains": ["fx.example.com"]}}]},
     "spent by contributions"),
    ({"permissions": ["secrets.use/1"]}, "spent by contributions"),
    ({"permissions": ["files.read/1"]}, "unsupported unified capability"),
    # Such an entry speaks the contribution protocol only.
    ({"commands": [{"id": "search", "title": "Search", "entryId": "worker"}],
      "contributions": [{"id": "symbols", "kind": "symbol-provider/2", "entryId": "worker",
                         "configuration": {"exchange": "keyed-fx"}}]},
     "cannot also serve commands"),
])
async def test_version_2_packages_are_checked_before_they_run(tmp_path, changes, error):
    # ADR-PLUGIN-001 P3: a registry that names an invalid one (written by hand or
    # another build) still fails only that package.
    async with owner(tmp_path) as (runtime, _):
        source = bundle(tmp_path, entries=[{"id": "worker", "kind": "sidecar", "path": "worker.py",
                                            "runtime": "python-module"}],
                        assets={"worker.py": WORKER}, manifest_changes={"hostApiVersion": 2, **changes})
        staged = runtime.store.stage(source)
        with pytest.raises(LifecycleError, match=error):
            runtime.validate_activation(staged.manifest)
        approved = runtime.store.review(staged.sha256).get("capabilities")
        runtime.store.activate(staged.sha256, expected_revision=0, acknowledgement=f"full-trust:{staged.sha256}"
                               + (f":capabilities:{approved['sha256']}" if approved else ""))
        await runtime.reconcile()
        assert not runtime.running
        assert error in runtime.errors["example.multi"]


@pytest.mark.anyio
async def test_a_version_2_package_without_contributions_runs_on_the_version_1_protocol(tmp_path):
    async with owner(tmp_path) as (runtime, _):
        source = bundle(tmp_path, entries=[{"id": "worker", "kind": "sidecar", "path": "worker.py",
                                            "runtime": "python-module"}],
                        assets={"worker.py": WORKER}, manifest_changes={"hostApiVersion": 2})
        install(runtime.store, source)
        await runtime.reconcile()
        assert set(runtime.running) == {("example.multi", "worker")}
        assert runtime.running[("example.multi", "worker")].executor.capabilities is None


@pytest.mark.anyio
async def test_late_results_and_published_callbacks_are_revoked_before_cleanup(
    tmp_path,
):
    source = (
        BACKEND
        + """
import asyncio
async def invoke(ctx, payload):
    try: await ctx.app.state.release.wait()
    except asyncio.CancelledError: await ctx.app.state.release.wait()
    return 'late'
"""
    )
    async with owner(tmp_path) as (runtime, app):
        app.state.release = asyncio.Event()
        package = install(
            runtime.store, bundle(tmp_path, assets={"backend.py": source})
        )
        await runtime.reconcile()
        run = runtime.running[(package.manifest.id, "service")]
        task = asyncio.create_task(
            runtime.invoke(
                package.manifest.id, "service", run.identity.to_wire(), run.instance, {}
            )
        )
        await asyncio.sleep(0)
        runtime.store.disable(package.manifest.id, expected_revision=1)
        await runtime.reconcile()
        with pytest.raises(LifecycleError, match="revoked"):
            run.executor.context.publish("late publication")
        app.state.release.set()
        with pytest.raises((LifecycleError, asyncio.CancelledError)):
            await task


@pytest.mark.anyio
async def test_host_updates_report_restart_and_process_updates_get_fresh_instances(
    tmp_path,
):
    async with owner(tmp_path) as (runtime, app):
        package = install(runtime.store, bundle(tmp_path))
        await runtime.reconcile()
        install(runtime.store, bundle(tmp_path, version="2.0.0"))
        await runtime.reconcile()
        assert "restart required" in runtime.errors[package.manifest.id]
        assert app.state.log == [("start", "service"), ("stop", "service")]
        assert not runtime.running
    # A fresh process/owner has a new instance and may load the already approved version.
    async with owner(tmp_path, store=runtime.store) as (restarted, app):
        assert app.state.log == [("start", "service")]
        assert (
            restarted.running[(package.manifest.id, "service")].identity.plugin_version
            == "2.0.0"
        )


@pytest.mark.anyio
async def test_safe_mode_and_process_ownership_prevent_duplicate_execution(tmp_path):
    store = PackageStore(tmp_path / "store")
    install(store, bundle(tmp_path))
    async with owner(tmp_path, store=store, safe_mode=True) as (runtime, app):
        assert not runtime.running and not app.state.log
        other = UnifiedRuntime(app, store)
        with pytest.raises(Exception, match="lock"):
            await other.start()
        await other.stop()
        assert (await runtime.realm_plan("window", "frontend"))["entries"] == []


@pytest.mark.anyio
async def test_remote_instances_are_independent_and_revoked_assets_cannot_be_used(
    tmp_path,
):
    entries = [
        {"id": "ui", "kind": "frontend", "path": "ui.mjs"},
        {"id": "desktop", "kind": "desktop", "path": "desktop.mjs"},
    ]
    async with owner(tmp_path) as (runtime, _):
        package = install(
            runtime.store,
            bundle(
                tmp_path,
                entries=entries,
                assets={
                    "ui.mjs": "export function activate() {}",
                    "desktop.mjs": "export function activate() {}",
                },
            ),
        )
        one = await runtime.realm_plan("window-a", "frontend")
        two = await runtime.realm_plan("window-b", "frontend")
        desktop = await runtime.realm_plan("desktop", "desktop")
        assert (
            len(one["entries"]) == len(two["entries"]) == len(desktop["entries"]) == 1
        )
        first = one["entries"][0]
        assert (
            first["identity"]
            == two["entries"][0]["identity"]
            == desktop["entries"][0]["identity"]
        )
        assert first["instanceId"] != two["entries"][0]["instanceId"]
        with pytest.raises(LifecycleError):
            runtime.report(two["sessionId"], first["instanceId"], "running")
        ticket = first["assetBase"].split("/")[-2]
        assert runtime.asset(ticket, "ui.mjs")[0].startswith(b"export")
        runtime.store.disable(package.manifest.id, expected_revision=1)
        with pytest.raises(LifecycleError):
            runtime.asset(ticket, "ui.mjs")
        with pytest.raises(LifecycleError):
            runtime.report(one["sessionId"], first["instanceId"], "running")


@pytest.mark.anyio
async def test_guarded_http_lifecycle_uses_actual_bootstrap_and_rejects_stale_instances(
    tmp_path,
):
    app = FastAPI()
    app.state.log = []
    app.include_router(create_unified_router())
    store = PackageStore(tmp_path / "store")
    prepare_unified(app, store=store)
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard
    await activate_unified(app)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://127.0.0.1:18080",
        ) as client:
            base = "/api/v2/plugins/manage/unified"
            assert (await client.get(base)).status_code == 403
            headers = guard.trusted_headers(user_action="unified-test")
            source = bundle(tmp_path)
            review = (
                await client.post(
                    base + "/stage", content=source.read_bytes(), headers=headers
                )
            ).json()
            digest = review["packageSha256"]
            assert "activationBlocked" not in review and "capabilities" not in review
            response = await client.post(
                base + "/change",
                json={
                    "action": "activate",
                    "digest": digest,
                    "revision": 0,
                    "acknowledgement": "full-trust:" + digest,
                },
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert app.state.log == [("start", "service")]
            entry = response.json()["catalog"]["plugins"][0]["entries"][0]["observed"][
                0
            ]
            call = {
                "pluginId": "example.multi",
                "entryId": "service",
                "identity": entry["identity"],
                "instanceId": entry["instanceId"],
                "input": {"ok": 1},
            }
            assert (
                await client.post(base + "/invoke", json=call, headers=headers)
            ).json()["result"]["input"] == {"ok": 1}
            rejected = await client.post(
                base + "/change",
                json={"action": "disable", "id": "example.multi", "revision": 0},
                headers=headers,
            )
            assert rejected.status_code == 409
            assert (
                await client.post(
                    base + "/change",
                    json={"action": "disable", "id": "example.multi", "revision": 1},
                    headers=headers,
                )
            ).status_code == 200
            assert (
                await client.post(base + "/invoke", json=call, headers=headers)
            ).status_code == 409
            forwarded = {**headers, "X-Forwarded-For": "127.0.0.1"}
            assert (await client.get(base, headers=forwarded)).status_code == 403
    finally:
        await stop_unified(app)


@pytest.mark.anyio
async def test_review_says_when_this_build_cannot_activate_a_package(tmp_path, monkeypatch):
    # The plugin center explains instead of offering a confirmation that
    # activation would refuse (ADR-PLUGIN-001 P3a).
    app = FastAPI()
    app.state.log = []
    app.include_router(create_unified_router())
    prepare_unified(app, store=PackageStore(tmp_path / "store"))
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard
    await activate_unified(app)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://127.0.0.1:18080",
        ) as client:
            base = "/api/v2/plugins/manage/unified"
            headers = guard.trusted_headers(user_action="unified-test")
            source = bundle(tmp_path, entries=[{"id": "worker", "kind": "sidecar", "path": "worker.py",
                                                "runtime": "python-module"}],
                            assets={"worker.py": WORKER}, manifest_changes={"hostApiVersion": 2, "contributions": [
                                {"id": "symbols", "kind": "symbol-provider/2", "entryId": "worker",
                                 "configuration": {"exchange": "keyed-fx", "_sandbox": 1}}],
                                "permissions": [{"id": "network.connect/1", "scope": {"_sandbox": True}}]})
            staged = (await client.post(base + "/stage", content=source.read_bytes(), headers=headers)).json()
            digest = staged["packageSha256"]
            # The provider contract refuses this configuration, so the review
            # says so and the plugin center offers no confirmation.
            assert "symbol provider configuration" in staged["activationBlocked"]
            # Plugin-defined keys reach the review whole, whatever they start with.
            assert staged["capabilities"]["permissions"] == [
                {"id": "network.connect/1", "scope": {"_sandbox": True}}]
            assert staged["manifest"]["contributions"][0]["configuration"] == {
                "_sandbox": 1, "exchange": "keyed-fx"}
            approval = f"full-trust:{digest}:capabilities:{staged['capabilities']['sha256']}"
            refused = await client.post(base + "/change", json={
                "action": "activate", "digest": digest, "revision": 0, "acknowledgement": approval},
                headers=headers)
            assert refused.status_code == 409
            store = app.state.unified_plugin_runtime.store
            assert store.snapshot()["plugins"] == {}
            again = (await client.post(base + "/review", json={"digest": digest}, headers=headers)).json()
            assert "symbol provider configuration" in again["activationBlocked"]
            assert again["capabilities"] == staged["capabilities"]
            # An older build that cannot run version 2 reviews it from the upload
            # and keeps nothing.
            with monkeypatch.context() as older:
                older.setattr(store_module, "ACTIVATED_API_VERSIONS", frozenset({1}))
                kept = sorted(store.packages.iterdir())
                other = bundle(tmp_path, entries=[{"id": "worker", "kind": "sidecar", "path": "worker.py",
                                                   "runtime": "python-module"}],
                               assets={"worker.py": WORKER}, version="2.0.0",
                               manifest_changes={"hostApiVersion": 2})
                preview = (await client.post(base + "/stage", content=other.read_bytes(), headers=headers)).json()
                assert "cannot run hostApiVersion 2" in preview["activationBlocked"]
                assert sorted(store.packages.iterdir()) == kept
    finally:
        await stop_unified(app)


@pytest.mark.anyio
async def test_unified_command_dispatch_is_guarded_declared_and_revocable(tmp_path):
    worker = """import json,sys,time
for line in sys.stdin:
    request=json.loads(line)
    params=request['params']
    reply={key:request[key] for key in ('jsonrpc','id','generation')}
    if request['method']=='activate':
        reply['result']={key:params[key] for key in ('protocol','identity')}
    elif 'invalid' in params['input']:
        reply['error']={'code':-32602,'message':'invalid search','data':{'code':'INVALID_CONTRACT'}}
    else:
        if 'wait' in params['input']:
            time.sleep(30)
        reply['result']=params['input']
    print(json.dumps(reply),flush=True)
"""
    source = bundle(
        tmp_path,
        entries=[
            {
                "id": "worker",
                "kind": "sidecar",
                "path": "worker.py",
                "runtime": "python-module",
            }
        ],
        assets={"worker.py": worker},
        commands=[{"id": "search", "title": "Search", "entryId": "worker"}],
    )
    async with owner(tmp_path) as (runtime, _):
        app = FastAPI()
        app.state.unified_plugin_runtime = runtime
        guard = LocalManagementGuard(["http://127.0.0.1:15173"])
        app.state.unified_management_guard = guard
        app.include_router(create_unified_router())
        verified = install(runtime.store, source)
        await runtime.reconcile()
        base = "/api/v2/plugins/manage/unified"
        headers = guard.trusted_headers(user_action="command-test")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18080"
        ) as client:
            assert (await client.get(base + "/commands")).status_code == 403
            (command,) = (await client.get(base + "/commands", headers=headers)).json()[
                "commands"
            ]
            assert command["entryId"] == "worker"
            call = {
                "pluginId": command["pluginId"],
                "commandId": command["id"],
                "identity": command["identity"],
                "instanceId": command["instanceId"],
                "input": {"text": "波" * 30_000},
            }
            url = base + "/commands/invoke"
            assert (
                await client.post(url, json=call, headers=guard.trusted_headers())
            ).status_code == 403
            assert (
                await client.post(
                    url, json={**call, "commandId": "worker"}, headers=headers
                )
            ).status_code == 409
            invalid = await client.post(
                url, json={**call, "input": {"invalid": True}}, headers=headers
            )
            assert (invalid.status_code, invalid.json()["detail"]) == (
                400,
                "invalid search",
            )
            result = await client.post(url, json=call, headers=headers)
            assert result.json() == {
                key: call[key] for key in ("identity", "instanceId")
            } | {"result": call["input"]}
            invalid_identity = {**call["identity"], "generation": True}
            assert (
                await client.post(
                    url, json={**call, "identity": invalid_identity}, headers=headers
                )
            ).status_code == 409

            pending = asyncio.create_task(
                client.post(
                    url, json={**call, "input": {"wait": True}}, headers=headers
                )
            )
            async with asyncio.timeout(5):
                while not runtime.calls:
                    await asyncio.sleep(0.01)
            runtime.store.disable(verified.manifest.id, expected_revision=1)
            await runtime.reconcile()
            assert (await pending).status_code == 409
            assert (await client.get(base + "/commands", headers=headers)).json() == {
                "commands": []
            }
            install(runtime.store, source)
            await runtime.reconcile()
            (current,) = (await client.get(base + "/commands", headers=headers)).json()[
                "commands"
            ]
            assert current["instanceId"] != command["instanceId"]
            assert current["identity"]["generation"] > command["identity"]["generation"]
            assert (
                await client.post(url, json=call, headers=headers)
            ).status_code == 409


@pytest.mark.anyio
async def test_hello_command_sample_uses_unified_activation(tmp_path):
    source = (
        Path(__file__).resolve().parents[2] / "examples/unified-plugins/hello-command"
    )
    candidate = tmp_path / "hello-command.cspkg"
    build_package(source, candidate, signer=sign_fixture)
    async with owner(tmp_path) as (runtime, _):
        package = install(runtime.store, candidate)
        await runtime.reconcile()
        (command,) = runtime.command_catalog()
        target = (
            package.manifest.id,
            command["id"],
            command["identity"],
            command["instanceId"],
        )
        with pytest.raises(LifecycleError, match="non-empty string"):
            await runtime.invoke_command(*target, {"name": ""})
        assert await runtime.invoke_command(*target, {"name": " 波浪 "}) == {
            "message": "Hello, 波浪!",
            "contributionId": "hello",
        }
        runtime.store.disable(package.manifest.id, expected_revision=1)
        await runtime.reconcile()
        assert not runtime.command_catalog()
        with pytest.raises(LifecycleError):
            await runtime.invoke_command(*target, {})


@pytest.mark.anyio
async def test_async_activation_timeout_cleans_a_late_returned_resource(tmp_path):
    source = """import asyncio
async def activate(ctx):
    try: await ctx.app.state.release.wait()
    except asyncio.CancelledError: await ctx.app.state.release.wait()
    return lambda: ctx.app.state.log.append('late-cleanup')
"""
    async with owner(tmp_path, execution_timeout=0.02) as (runtime, app):
        app.state.release = asyncio.Event()
        install(runtime.store, bundle(tmp_path, assets={"backend.py": source}))
        starting = asyncio.create_task(runtime.reconcile())
        done, _ = await asyncio.wait({starting}, timeout=1)
        app.state.release.set()
        await starting
        assert done, "coordinator waited indefinitely for cancelled activation"
        for _ in range(20):
            if "late-cleanup" in app.state.log:
                break
            await asyncio.sleep(0)
        assert app.state.log == ["late-cleanup"]
        assert not runtime.running
        assert "timed out" in runtime.errors["example.multi"]


@pytest.mark.anyio
async def test_worker_exit_stops_peers_and_is_not_reported_as_running(tmp_path):
    entries = [
        {"id": "service", "kind": "backend", "path": "backend.py"},
        {
            "id": "worker",
            "kind": "sidecar",
            "path": "worker.py",
            "runtime": "python-module",
        },
    ]
    async with owner(tmp_path) as (runtime, app):
        install(
            runtime.store,
            bundle(
                tmp_path,
                entries=entries,
                assets={"backend.py": BACKEND, "worker.py": WORKER},
            ),
        )
        await runtime.reconcile()
        worker = runtime.running[("example.multi", "worker")].executor.transport.process
        worker.kill()
        await worker.wait()
        await runtime.reconcile()
        assert not runtime.running
        assert app.state.log[-1] == ("stop", "service")
        assert "sidecar exited" in runtime.errors["example.multi"]


@pytest.mark.anyio
async def test_owned_background_failure_revokes_the_package(tmp_path):
    source = (
        BACKEND
        + """\nimport asyncio
def activate(ctx):
    async def work():
        await ctx.app.state.release.wait()
        raise RuntimeError('owned task failed')
    ctx.task(work())
"""
    )
    async with owner(tmp_path) as (runtime, app):
        app.state.release = asyncio.Event()
        install(runtime.store, bundle(tmp_path, assets={"backend.py": source}))
        await runtime.reconcile()
        app.state.release.set()
        for _ in range(20):
            if "example.multi" in runtime.errors:
                break
            await asyncio.sleep(0)
        await runtime.reconcile()
        assert not runtime.running
        assert "owned task failed" in runtime.errors["example.multi"]


@pytest.mark.anyio
async def test_node_desktop_and_backend_consume_one_owner_over_real_http(tmp_path):
    import uvicorn

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed on this runner")
    app = FastAPI()
    app.state.log = []
    app.include_router(create_unified_router())
    store = PackageStore(tmp_path / "store")
    desktop = """import {writeFile} from 'node:fs/promises';
import path from 'node:path';
export async function activate(ctx) {
  ctx.host.events.push(['start',ctx.entryId,ctx.identity.generation]);
  await writeFile(path.join(ctx.storage,'desktop-note.txt'),'preserve');
  ctx.track(()=>ctx.host.events.push(['stop',ctx.entryId]));
}
"""
    entries = [
        {"id": "service", "kind": "backend", "path": "backend.py"},
        {"id": "desktop", "kind": "desktop", "path": "desktop.mjs"},
    ]
    package = install(
        store,
        bundle(
            tmp_path,
            entries=entries,
            assets={"backend.py": BACKEND, "desktop.mjs": desktop},
        ),
    )
    prepare_unified(app, store=store)
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard

    @asynccontextmanager
    async def lifespan(application):
        await activate_unified(application)
        try:
            yield
        finally:
            await stop_unified(application)

    app.router.lifespan_context = lifespan
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    process = None
    try:
        for _ in range(500):
            if server.started:
                break
            if serving.done():
                await serving
            await asyncio.sleep(0.01)
        assert server.started
        fixture = (
            Path(__file__).resolve().parents[2]
            / "frontend/tests/fixtures/unified-runtime-client.mjs"
        )
        process = await asyncio.create_subprocess_exec(
            node,
            str(fixture),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def command(message):
            process.stdin.write((json.dumps(message) + "\n").encode())
            await process.stdin.drain()
            return json.loads(await asyncio.wait_for(process.stdout.readline(), 10))

        base = f"http://127.0.0.1:{port}/api/v2/plugins/manage/unified"
        response = await command(
            {"action": "start", "base": base, "headers": guard.trusted_headers()}
        )
        assert response["events"] == [["start", "desktop", 1]]
        observed = response["diagnostics"]["active"][0]
        runtime = app.state.unified_plugin_runtime
        assert (
            observed["identity"]
            == runtime.running[(package.manifest.id, "service")].identity.to_wire()
        )
        assert app.state.log == [("start", "service")]
        async with httpx.AsyncClient() as client:
            result = await client.post(
                base + "/change",
                headers=guard.trusted_headers(user_action="disable-test"),
                json={"action": "disable", "id": package.manifest.id, "revision": 1},
            )
            assert result.status_code == 200, result.text
            assert (
                result.json()["catalog"]["plugins"][0]["entries"][1]["observed"][0][
                    "state"
                ]
                == "pending-stop"
            )
        stopped = await command({"action": "refresh"})
        assert stopped["diagnostics"]["active"] == []
        assert stopped["events"][-1] == ["stop", "desktop"]
        assert (
            runtime.catalog()["plugins"][0]["entries"][1]["observed"][0]["state"]
            == "pending-restart"
        )
        store.uninstall(package.manifest.id, expected_revision=2)
        await runtime.reconcile()
        assert runtime.catalog()["orphaned"][0]["pluginId"] == package.manifest.id
        assert (
            store.private_directory(package.manifest.id) / "desktop-note.txt"
        ).read_text() == "preserve"
        await command({"action": "stop"})
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 5)
        assert process.returncode == 0
    finally:
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        server.should_exit = True
        await asyncio.wait_for(serving, 10)
        listener.close()


@pytest.mark.anyio
async def test_uninstall_keeps_private_data_and_unrecognized_execution_files(tmp_path):
    source = (
        BACKEND
        + """
def activate(ctx):
    (ctx.storage / 'private-note.txt').write_text('keep-private')
    (ctx.root / 'user-note.txt').write_text('keep-extra')
"""
    )
    async with owner(tmp_path) as (runtime, _):
        package = install(
            runtime.store, bundle(tmp_path, assets={"backend.py": source})
        )
        await runtime.reconcile()
        root = runtime.packages[package.manifest.id]["root"]
        runtime.store.uninstall(package.manifest.id, expected_revision=1)
        await runtime.reconcile()
        assert (root / "user-note.txt").read_text() == "keep-extra"
        assert not (root / "backend.py").exists()
        assert (
            runtime.store.private_directory(package.manifest.id) / "private-note.txt"
        ).read_text() == "keep-private"


@pytest.mark.anyio
async def test_startup_removes_code_left_by_killed_backends(tmp_path, monkeypatch):
    store = PackageStore(tmp_path / "store")
    installed = install(
        store, bundle(tmp_path, assets={"backend.py": BACKEND, "lib/a/x.txt": "x"})
    )
    # A killed backend never releases its tree.
    killed = [store.materialize(installed.sha256)[0] for _ in range(5)]
    (killed[0] / "user-note.txt").write_text("keep")
    (killed[1] / "backend.py").write_text("edited by the user")
    (killed[3] / "manifest.json").unlink()  # killed before the tree was complete
    older = killed[4].rename(store.root / "runs" / uuid.uuid4().hex)  # older naming
    monkeypatch.setattr("app.plugins.lifecycle.store.MAX_RETAINED_PACKAGE_BYTES", 1)
    with pytest.raises(LifecycleError, match="budget exhausted"):
        store.materialize(installed.sha256)
    monkeypatch.undo()

    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace(log=[])), store)
    try:
        await runtime.prepare_startup()
        assert not any(tree.exists() for tree in (killed[2], killed[3], older))
        assert [p.name for p in killed[0].rglob("*")] == ["user-note.txt"]
        assert [p.name for p in killed[1].rglob("*")] == ["backend.py"]
        await runtime.start()
        live = runtime.packages[installed.manifest.id]["root"]
        # Its own running code survives another preparation.
        await runtime.prepare_startup()
        assert (live / "backend.py").read_text() == BACKEND
    finally:
        await runtime.stop()


def test_startup_cleanup_keeps_what_is_not_the_package(tmp_path):
    store = PackageStore(tmp_path / "store")
    old = install(store, bundle(tmp_path, plugin_id="example.old"))
    damaged = install(store, bundle(tmp_path, plugin_id="example.damaged"))
    builds = [
        install(
            store,
            bundle(
                tmp_path,
                plugin_id="example.build",
                assets={"backend.py": BACKEND, name: "same text"},
            ),
        )
        for name in ("one.txt", "two.txt")
    ]
    runs = store.root / "runs"
    clean, broken, mixed = (
        store.materialize(item.sha256)[0] for item in (old, damaged, builds[0])
    )
    # Another build with the same manifest ships this file; this build does not.
    (mixed / "two.txt").write_text("same text")
    # Older trees carry no digest: the build that is complete in the tree owns it.
    older, ambiguous = (
        store.materialize(builds[1].sha256)[0].rename(runs / uuid.uuid4().hex)
        for _ in range(2)
    )
    (ambiguous / "two.txt").unlink()
    # The same files in another archive do not make that build ambiguous.
    repacked = tmp_path / "repacked.cspkg"
    with zipfile.ZipFile(store._archive(builds[1].sha256)) as source:
        with zipfile.ZipFile(repacked, "w") as target:
            for name in reversed(source.namelist()):
                target.writestr(zipfile.ZipInfo(name), source.read(name))
    assert store.stage(repacked).sha256 != builds[1].sha256
    for item in (old, damaged):
        store.uninstall(
            item.manifest.id, expected_revision=store.snapshot()["revision"]
        )
    store._archive(damaged.sha256).write_bytes(b"damaged")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "backend.py").write_text(BACKEND)
    link = runs / uuid.uuid4().hex
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")

    store.remove_interrupted_runs(store.run_trees())
    assert not clean.exists()
    assert (broken / "backend.py").exists()
    assert [p.name for p in mixed.rglob("*")] == ["two.txt"]
    assert not older.exists() and (ambiguous / "backend.py").exists()
    assert link.is_symlink() and (outside / "backend.py").exists()


@pytest.mark.anyio
async def test_expired_session_is_unknown_not_falsely_reported_stopped(tmp_path):
    async with owner(tmp_path) as (runtime, _):
        install(
            runtime.store,
            bundle(
                tmp_path,
                entries=[{"id": "ui", "kind": "frontend", "path": "ui.mjs"}],
                assets={"ui.mjs": "export function activate() {}"},
            ),
        )
        plan = await runtime.realm_plan("window", "frontend")
        first = plan["entries"][0]
        runtime.report(plan["sessionId"], first["instanceId"], "running")
        runtime.sessions[("frontend", "window")]["seen"] -= 121
        assert (
            runtime.catalog()["plugins"][0]["entries"][0]["observed"][0]["state"]
            == "unavailable"
        )
        new_plan = await runtime.realm_plan("window", "frontend")
        assert new_plan["entries"][0]["instanceId"] != first["instanceId"]
        with pytest.raises(LifecycleError):
            runtime.report(plan["sessionId"], first["instanceId"], "running")


@pytest.mark.anyio
async def test_restricted_view_serves_opaque_assets_and_revokes_tickets(tmp_path):
    app = FastAPI()
    app.include_router(create_unified_router())
    app.add_middleware(LocalOfflineProfileMiddleware, enabled=True)
    store = PackageStore(tmp_path / "store")
    package = install(
        store,
        bundle(
            tmp_path,
            trust="restricted",
            entries=[
                {"id": "view", "kind": "sandbox-view", "path": "index.html"},
                {"id": "config", "kind": "data", "path": "config.json"},
            ],
            assets={"index.html": "<p>Isolated</p>", "config.json": '{"value":42}'},
        ),
    )
    prepare_unified(app, store=store)
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard
    await activate_unified(app)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
            base_url="http://127.0.0.1:18080",
        ) as client:
            base = "/api/v2/plugins/manage/unified"
            assert (await client.get(base)).status_code == 403
            catalog = await client.get(base, headers=guard.trusted_headers())
            assert catalog.status_code == 200
            online = await client.get(
                "/api/v2/plugins/manage/catalog", headers=guard.trusted_headers()
            )
            assert online.json()["detail"]["code"] == "offline_profile_boundary"
            plan = (
                await client.post(
                    base + "/realm",
                    headers=guard.trusted_headers(),
                    json={"clientId": "window", "realm": "frontend"},
                )
            ).json()
            item = plan["entries"][0]
            assert item["entry"]["kind"] == "sandbox-view"
            response = await client.get(item["assetBase"] + "index.html")
            assert response.status_code == 200
            assert (
                "sandbox allow-scripts" in response.headers["Content-Security-Policy"]
            )
            assert "connect-src 'none'" in response.headers["Content-Security-Policy"]
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert (
                app.state.unified_plugin_runtime.catalog()["plugins"][0]["entries"][1][
                    "observed"
                ][0]["state"]
                == "ready"
            )
            store.disable(package.manifest.id, expected_revision=1)
            assert (
                await client.get(item["assetBase"] + "index.html")
            ).status_code == 404
    finally:
        await stop_unified(app)


@pytest.mark.anyio
async def test_startup_claim_is_frozen_and_retained_until_consumers_stop(tmp_path):
    from app.plugins.lifecycle.composition import startup_factory

    store = PackageStore(tmp_path / "store")
    entries = [
        {
            "id": "service",
            "kind": "backend",
            "path": "backend.py",
            "startup": ["replay"],
        }
    ]
    source = """
def prepare(ctx):
    ctx.app.state.log.append('prepare')
    ctx.track(lambda: ctx.app.state.log.append('released'))
    async def wrap(default):
        consumer = await default()
        consumer['dependency'] = ctx.id
        return consumer
    ctx.wrap_factory('replay', wrap)
def activate(ctx):
    ctx.app.state.log.append('activate')
"""
    package = install(
        store, bundle(tmp_path, entries=entries, assets={"backend.py": source})
    )
    conflict = store.stage(
        bundle(
            tmp_path,
            entries=entries,
            assets={"backend.py": source},
            plugin_id="example.other",
        )
    )
    with pytest.raises(ValueError, match="startup target replay claimed"):
        store.activate(
            conflict.sha256,
            expected_revision=1,
            acknowledgement=f"full-trust:{conflict.sha256}",
        )

    app = SimpleNamespace(state=SimpleNamespace(log=[]))
    runtime = UnifiedRuntime(app, store)
    app.state.unified_plugin_runtime = runtime
    try:
        await runtime.prepare_startup()

        async def default():
            assert app.state.log == ["prepare"]
            return {"dependency": "builtin"}

        built = await startup_factory(app, "replay", default)()
        assert built["dependency"] == package.manifest.id
        await runtime.start()
        assert app.state.log == ["prepare", "activate"]
        store.disable(package.manifest.id, expected_revision=1)
        await runtime.reconcile()
        assert not runtime.running
        assert app.state.log == ["prepare", "activate"]
        assert (
            runtime.catalog()["plugins"][0]["entries"][0]["observed"][0]["state"]
            == "pending-restart"
        )
    finally:
        await runtime.stop()
    assert app.state.log == ["prepare", "activate", "released"]


@pytest.mark.anyio
async def test_interrupted_factory_and_independent_disable_keep_package_data(tmp_path):
    from app.plugins.lifecycle.composition import startup_factory

    store = PackageStore(tmp_path / "store")
    entries = [
        {
            "id": "service",
            "kind": "backend",
            "path": "backend.py",
            "startup": ["replay"],
        }
    ]
    source = """
def prepare(ctx):
    def fail(default):
        raise RuntimeError('simulated startup failure')
    ctx.wrap_factory('replay', fail)
def activate(ctx):
    pass
"""
    bad = install(
        store, bundle(tmp_path, entries=entries, assets={"backend.py": source})
    )
    child = install(
        store,
        bundle(
            tmp_path, plugin_id="example.child", dependencies={bad.manifest.id: "1.0.0"}
        ),
    )
    private = store.private_directory(bad.manifest.id) / "script.pine"
    private.write_text("preserve this script")
    app = SimpleNamespace(state=SimpleNamespace())
    runtime = UnifiedRuntime(app, store)
    app.state.unified_plugin_runtime = runtime
    try:
        await runtime.prepare_startup()
        with pytest.raises(RuntimeError, match="simulated startup failure"):
            startup_factory(app, "replay", object)()
    finally:
        await runtime.stop()

    retry = UnifiedRuntime(app, store)
    try:
        await retry.prepare_startup()
        assert "previous startup failed" in retry.errors[bad.manifest.id]
        assert not retry.composition.factories
    finally:
        await retry.stop()

    recovery = UnifiedRuntime(app, store)
    try:
        await recovery.prepare_startup(recovery_target=bad.manifest.id)
        await recovery.start()
        assert recovery.safe_mode and not recovery.running
        assert {
            key
            for key, record in store.snapshot()["plugins"].items()
            if not record["enabled"]
        } == {
            bad.manifest.id,
            child.manifest.id,
        }
        assert private.read_text() == "preserve this script"
        assert store.review(bad.sha256)["packageSha256"] == bad.sha256
    finally:
        await recovery.stop()
