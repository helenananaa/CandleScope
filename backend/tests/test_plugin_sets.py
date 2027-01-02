"""Resolver, locked input and group activation checks."""
import json
import shutil
import subprocess
import sys

import httpx
import pytest
from app.plugins.lifecycle import PackageStore, grants
from app.plugins.lifecycle import package_sets as sets
from app.plugins.lifecycle import store as store_module
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.management import LocalManagementGuard
from app.plugins.trust import PluginTrust
from candlescope_plugin_sdk.unified import Manifest, PlanError
from candlescope_plugin_sdk.unified.composition import (
    Candidate,
    lock_rows,
    make_lock,
    resolve,
)
from fastapi import FastAPI
from scripts.plugin_signing import SigningKey

from tests.test_local_publishers import (
    BASE,
    ID,
    _Vault,
    independent,
    policy,
    signed,
    stage,
)
from tests.test_plugin_lab import EXAMPLES, ROOT, _cli


def _data(pid, ver="1.0.0", deps=None):
    return {"schema": "candlescope.unified-plugin/1", "id": pid, "name": pid, "version": ver,
            "trust": "restricted", "hostApiVersion": 2, "dependencies": deps or {},
            "entries": [{"kind": "data", "id": "data", "path": "data.json"}]}


def test_resolver_reports_all_claimants_and_rejects_conflicting_or_changed_inputs():
    def source(*args):
        return Candidate(Manifest.from_wire(_data(*args)), "archive", "sha256:" + "b" * 64)

    a = source("demo.a", "1.0.0", {"demo.c": "1.0.0"})
    b = source("demo.b", "1.0.0", {"demo.c": "1.1.0"})
    c = source("demo.c")
    d = source("demo.c", "1.1.0")
    with pytest.raises(PlanError, match="demo.a needs demo.c@1.0.0.*demo.b needs demo.c@1.1.0"):
        resolve([a, b], [c, d])
    with pytest.raises(PlanError, match="Duplicate candidate"):
        resolve([c], [c])
    with pytest.raises(PlanError, match="cycle"):
        resolve([a], [source("demo.c", "1.0.0", {"demo.a": "1.0.0"})])
    answer = resolve([a], [d, c])
    assert answer == [c, a]
    pins = make_lock(answer)
    assert lock_rows(pins, install=True)[0]["pluginId"] == "demo.c"
    assert resolve([a], [c, d], locked=pins) == answer
    for change in ({"kind": "source"}, {"decision": "not allowed"}, {"sha256": "wrong"}):
        with pytest.raises(PlanError):
            lock_rows({**pins, "artifacts": [{**pins["artifacts"][0], **change}]}, install=True)
    pins["artifacts"][0]["sha256"] = "sha256:" + "e" * 64
    with pytest.raises(PlanError, match="changed"):
        resolve([a], [c], locked=pins)


def test_cli_resolves_service_then_rejects_edited_source_and_overwrite(tmp_path):
    consumer = EXAMPLES / "release-desk"
    source = EXAMPLES / "shared-releases"
    newer = tmp_path / "up"
    shutil.copytree(source, newer)
    manifest = newer / "manifest.json"
    doc = json.loads(manifest.read_bytes())
    doc["version"] = "0.1.3"
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    lock = tmp_path / "source.lock.json"
    args = ["check", consumer, "--strict", "--pool", source, "--pool", newer]
    first = _cli(tmp_path, *args, "--lock-out", lock)["result"]
    assert first["resolved"] == ["example.shared-releases"] and first["links"][0]["version"] == "0.1.3"
    assert first["lock"] == json.loads(lock.read_bytes())
    assert _cli(tmp_path, *args, "--locked", lock)["result"]["locked"]
    original = lock.read_bytes()
    data = newer / "releases.json"
    data.write_bytes(data.read_bytes() + b" ")
    for flag in ["--locked", "--lock-out"]:
        proc = subprocess.run([sys.executable, "-B", ROOT / "backend/scripts/unified_plugin.py", *args, flag, lock],
                              cwd=tmp_path, capture_output=True, timeout=40, check=False)
        assert proc.returncode == 2 and json.loads(proc.stderr)["status"] == "rejected"
    assert lock.read_bytes() == original

OTHER = "example.other"


def _pair(store, tmp_path, key, version="1.0.0", *, dependency=False):
    return [stage(store, signed(tmp_path, key, id=pid, version=version,
                               dependencies={ID: version} if dependency and pid == OTHER else {}))["packageSha256"]
            for pid in [OTHER, ID]]


def _approval(plan, key):
    items = []
    for review in plan["reviews"]:
        digest = review["packageSha256"]
        grant = review.get("localReview") or {}
        items.append({"digest": digest, "decision": grant.get("decision"),
                      "acknowledgement": grants.acknowledgement(Manifest.from_wire(review["manifest"]), digest),
                      "fingerprint": key.pin()["keyId"] if grant.get("requiresFingerprint") else None})
    return {"action": "apply", "revision": plan["revision"], "lock": plan["lock"], "items": items}


def _begin(store, digests, key):
    return sets.begin(store, _approval(sets.plan(store, digests), key), lambda m: None)


def _install(store, digests, key):
    trial = _begin(store, digests, key)
    settled, healthy = sets.finish(store, trial["revision"], healthy=True)
    assert healthy
    return settled


def test_local_set_atomic_review_vault_cleanup_and_disable_in_flight(tmp_path):
    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "s", vault)
    digests = _pair(store, tmp_path, key)
    preview = sets.plan(store, digests, reserve=True)
    assert not vault.records
    for review in preview["reviews"]:
        store.archive_action({"release": review["lease"]})
    assert not store.archives._leases
    for change in [{"fingerprint": "wrong"}, {"decision": None}, {"acknowledgement": None}]:
        payload = _approval(preview, key)
        payload["items"][1].update(change)
        with pytest.raises(ValueError):
            sets.begin(store, payload, lambda m: None)
        assert not store.snapshot()["plugins"] and not vault.records
    one = _install(store, digests, key)
    assert one["revision"] == 3 and len(vault.records) == 2
    assert {row["generation"] for row in one["plugins"].values()} == {1, 2}
    assert not sets.plan(store, digests)["reviews"]
    with pytest.raises(ValueError, match="registry changed"):
        sets.begin(store, _approval(preview, key), lambda m: None)
    new = _pair(store, tmp_path, key, "1.1.0")
    switch = _begin(store, new, key)
    assert len(vault.records) == 4 and switch["revision"] == 5
    pinned = store.archives.pinned(switch, set())
    assert set(digests + new) <= pinned
    with pytest.raises(ValueError, match="observation"):
        sets.begin(store, _approval(preview, key), lambda m: None)
    disabled = store.revoke_local(ID, expected_revision=5)
    assert not disabled.get("setTrial") and not disabled["plugins"][ID]["enabled"]
    assert disabled["plugins"][OTHER] == one["plugins"][OTHER] and len(vault.records) == 1
    with pytest.raises(ValueError):
        sets.finish(store, 5, healthy=True)


def test_dependency_policy_is_the_same_during_resolution_and_atomic_upgrade(tmp_path):
    key = SigningKey.generate()
    independent_store = independent(tmp_path / "s", _Vault())
    pair = _pair(independent_store, tmp_path, key, dependency=True)
    with pytest.raises(ValueError, match="LOCAL_DEPENDENCY_NOT_ALLOWED"):
        sets.plan(independent_store, pair)
    doc = policy(key)
    doc["publishers"][0]["pluginIds"].append(OTHER)
    store = PackageStore(tmp_path / "other", trust=PluginTrust(doc))
    digests = _pair(store, tmp_path, key, dependency=True)
    with pytest.raises(ValueError, match="missing dependency"):
        sets.plan(store, digests[:1])
    plan = sets.plan(store, digests)
    assert [p["pluginId"] for p in plan["lock"]["artifacts"]] == [ID, OTHER]
    _install(store, digests, key)
    assert sets.export_set(store, selected=[OTHER])["lock"] == plan["lock"]
    new = _pair(store, tmp_path, key, "2.0.0", dependency=True)
    with pytest.raises(ValueError, match="requires"):
        sets.plan(store, new[1:])
    _install(store, new, key)
    target = sets.plan(store, [], plan["lock"])
    assert len(target["reviews"]) == 2
    rollback = sets.begin(store, _approval(target, key), lambda m: None)
    settled, healthy = sets.finish(store, rollback["revision"], healthy=True)
    assert healthy and {r["version"] for r in settled["plugins"].values()} == {"1.0.0"}
    with pytest.raises(ValueError, match="SET_ARCHIVE_CHANGED"):
        sets.plan(store, new, plan["lock"])


@pytest.mark.parametrize("committed", [False, True, "damaged"])
def test_group_journal_interruption_before_and_after_commit_recovers_every_member(tmp_path, monkeypatch, committed):
    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "s", vault)
    original = _install(store, _pair(store, tmp_path, key), key)
    receipts = dict(vault.records)
    new = _pair(store, tmp_path, key, "2.0.0")
    write = store_module.atomic_write_json

    def interrupt(path, data):
        if path == store.registry:
            if committed:
                write(path, data)
            raise OSError("simulated power interruption")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "atomic_write_json", interrupt)
        with pytest.raises(OSError, match="interruption"):
            _begin(store, new, key)
    assert store.journal.exists()
    if committed == "damaged":
        store._archive(new[1]).write_bytes(b"damaged after crash")
    same = independent(store.root, vault)
    same.recover_local()
    assert not same.journal.exists()
    assert same.snapshot()["plugins"] == original["plugins"] and vault.records == receipts


@pytest.mark.anyio
async def test_guarded_plan_set_rollback_and_lock_restore(tmp_path, monkeypatch):
    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "s", vault)
    app = FastAPI()
    runtime = UnifiedRuntime(app, store)
    app.state.unified_plugin_runtime = runtime
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard
    app.include_router(create_unified_router())
    action = guard.trusted_headers(user_action="approve")
    url = BASE + "/sets"
    await runtime.start()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 4567)),
                                     base_url="http://127.0.0.1:18080") as client:
            async def send(body):
                r = await client.post(url, headers=action, json=body)
                assert r.status_code == 200, r.text
                assert "receiptId" not in r.text and "isolationId" not in r.text
                return r.json()

            first = await send({"action": "plan", "digests": _pair(store, tmp_path, key), "lock": None})
            assert len(first["reviews"]) == 2 and not runtime.packages
            approval = _approval(first, key)
            assert (await client.post(url, headers=guard.trusted_headers(), json=approval)).status_code == 403
            assert (await send(approval))["status"] == "active"
            backup = await send({"action": "export"})
            assert backup["lock"] == first["lock"] and "decision" not in json.dumps(backup)
            original = store.snapshot()["plugins"]
            materialize = runtime._materialize

            async def fault(manifest, identity, **kw):
                if manifest.id == OTHER and manifest.version == "1.1.0":
                    raise ValueError("synthetic startup fault")
                return await materialize(manifest, identity, **kw)

            update = {"action": "plan", "digests": _pair(store, tmp_path, key, "1.1.0"), "lock": None}
            with monkeypatch.context() as patch:
                patch.setattr(runtime, "_materialize", fault)
                bad = await send(_approval(await send(update), key))
                assert bad["status"] == "rolled-back" and OTHER in bad["errors"]
                assert store.snapshot()["plugins"] == original and len(vault.records) == 2
                assert all(runtime.packages[k]["identity"].package_sha256 == r["packageSha256"]
                           for k, r in original.items())
            assert (await send(_approval(await send(update), key)))["status"] == "active"
            revert = await send({"action": "plan", "digests": [], "lock": backup["lock"]})
            assert all(r["localReview"]["rollback"] for r in revert["reviews"])
            assert (await send(_approval(revert, key)))["status"] == "active"
            assert (await send({"action": "export"})) == backup and len(vault.records) == 2
    finally:
        await runtime.stop()


@pytest.mark.anyio
async def test_set_disconnect_cannot_abandon_partial_activation(tmp_path, monkeypatch):
    import asyncio
    from contextlib import nullcontext

    from app.plugins.lifecycle.api import _settle

    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "s", vault)
    runtime = UnifiedRuntime(FastAPI(), store)
    await runtime.start()
    pending, proceed = asyncio.Event(), asyncio.Event()
    materialize = runtime._materialize

    async def delayed(manifest, identity, **kw):
        if manifest.id == OTHER:
            pending.set()
            await proceed.wait()
            raise ValueError("synthetic failure during disconnect")
        return await materialize(manifest, identity, **kw)

    monkeypatch.setattr(runtime, "_materialize", delayed)
    body = _approval(sets.plan(store, _pair(store, tmp_path, key)), key)
    request = asyncio.create_task(_settle(sets.activate_set(runtime, body, nullcontext())))
    try:
        await asyncio.wait_for(pending.wait(), 15)
        assert store.snapshot().get("setTrial")
        request.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not store.snapshot().get("setTrial") and not store.snapshot()["plugins"]
        assert not vault.records and not runtime.packages
    finally:
        proceed.set()
        await asyncio.gather(request, return_exceptions=True)
        await runtime.stop()


def test_scaffold_normalizes_only_its_own_templates_not_author_edits(tmp_path):
    from types import SimpleNamespace

    from scripts import plugin_author

    for i, template in enumerate(plugin_author.TEMPLATES):
        dest = tmp_path / str(i)
        plugin_author.run_command(SimpleNamespace(command="scaffold", destination=dest, template=template,
                                  name="Generated", peer_id=None, plugin_id=f"demo.item{i}"))
        assert all(b"\r" not in p.read_bytes() for p in dest.rglob("*") if p.is_file())
    source = tmp_path / "0"
    manifest = source / "manifest.json"
    original = plugin_author._candidate(source)
    manifest.write_bytes(manifest.read_bytes().replace(b"\n", b"\r\n"))
    assert plugin_author._candidate(source).digest != original.digest
