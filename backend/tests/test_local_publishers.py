"""Independent publisher approvals use real signatures and the existing package store."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid

import httpx
import pytest
from fastapi import FastAPI

from app.host_credentials import CredentialVaultError
from app.plugins.lifecycle import LifecycleError, PackageStore, build_package, grants
from app.plugins.lifecycle import store as store_module
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.local_publishers import LocalPublishers, PERIOD_MS
from app.plugins.lifecycle.publisher_preview import (
    DIRECTORIES, PREVIEW_ROOT, create_preview, preview_authority,
)
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.management import LocalManagementGuard
from app.plugins.trust import PluginTrust
from scripts.plugin_signing import SigningKey
from tests.test_plugin_hybrid_signatures import CLI, ID, PUBLISHER, alter, policy, source
from tests.test_plugin_provider_credentials import _Vault

BASE = "/api/v2/plugins/manage/unified"


def independent(root, vault, *, now=None, clock=None, trust=None):
    authority = LocalPublishers(root, vault=vault, clock_ms=now, **({"monotonic": clock} if clock else {}))
    return PackageStore(root, trust=trust or PluginTrust(policy()), local_publishers=authority)


def signed(tmp_path, key, *, publisher=PUBLISHER, **options):
    token = uuid.uuid4().hex[:8]
    path = tmp_path / f"{token}.cspkg"
    build_package(source(tmp_path, name=token, **options), path, signer=key.bundle_signer(publisher))
    return path


def stage(store, path):
    package, _ = store.stage_restoring(path, for_review=True)
    return store.review(package.sha256)


def request(review, key=None):
    from candlescope_plugin_sdk.unified import Manifest

    manifest = Manifest.from_wire(review["manifest"])
    return dict(
        expected_revision=review["registryRevision"],
        acknowledgement=grants.acknowledgement(manifest, review["packageSha256"]),
        local_decision=review["localReview"]["decision"],
        fingerprint=key.pin()["keyId"] if key else None,
    )


def approve(store, review, key=None):
    return store.activate(review["packageSha256"], **request(review, key))["plugins"][ID]


def test_default_host_and_ordinary_activation_never_accept_an_independent_signature(tmp_path):
    key, vault = SigningKey.generate(), _Vault()
    path = signed(tmp_path, key)
    store = independent(tmp_path / "store", vault)
    normal = PackageStore(tmp_path / "normal", trust=store.trust)
    for candidate in (store, normal):
        with pytest.raises(LifecycleError, match="not trusted"):
            candidate.stage(path)
    with pytest.raises(LifecycleError, match="not trusted"):
        stage(normal, path)
    review = stage(store, path)
    assert review["localReview"]["status"] == "new" and not review["publisherVerified"]
    body = request(review, key)
    for change in (
        {"fingerprint": None}, {"fingerprint": "hybrid1:abcd"},
        {"fingerprint": SigningKey.generate().pin()["keyId"]},
        {"acknowledgement": "not-approved"}, {"local_decision": "old"},
        {"local_decision": None, "fingerprint": None},
    ):
        with pytest.raises(LifecycleError):
            store.activate(review["packageSha256"], **{**body, **change})
        assert not store.snapshot()["plugins"] and not vault.records
    record = approve(store, review, key)
    assert record["enabled"] and store.identity(ID).generation == 1
    assert len(vault.records) == 1
    # A copied registry and all package bytes do not transfer the OS receipt.
    copy = tmp_path / "copy"
    shutil.copytree(store.root, copy)
    assert "MISSING" in independent(copy, _Vault()).execution_plan()[2][ID]
    assert "DISABLED" in PackageStore(copy, trust=store.trust).execution_plan()[2][ID]
    assert independent(store.root, vault).identity(ID).generation == 1
    store.uninstall(ID, expected_revision=1)
    assert not vault.records


def test_update_rotation_rollback_revoke_and_reverify(tmp_path):
    vault = _Vault()
    now = 1_900_000_000_000
    store = independent(tmp_path / "store", vault, now=lambda: now)
    old, new = SigningKey.generate(), SigningKey.generate()
    first = approve(store, stage(store, signed(tmp_path, old)), old)
    grant = first["localPublisher"]
    now += 10000
    upgrade = stage(store, signed(tmp_path, old, version="1.1.0"))
    assert not upgrade["localReview"]["requiresFingerprint"]
    second = approve(store, upgrade)
    assert second["localPublisher"]["expiresAtMs"] == grant["expiresAtMs"]
    assert second["localPublisher"]["isolationId"] == grant["isolationId"]
    assert len(vault.records) == 1 and grant["receiptId"] not in vault.records
    with pytest.raises(LifecycleError, match="registry changed"):
        approve(store, upgrade)
    rollback = store.review(first["packageSha256"])
    assert rollback["localReview"]["rollback"]
    assert approve(store, rollback)["version"] == "1.0.0"
    with pytest.raises(ValueError, match="LOCAL_OWNER_CONFLICT"):
        stage(store, signed(tmp_path, new, publisher="another"))
    rotation = stage(store, signed(tmp_path, new, version="2.0.0"))
    assert rotation["localReview"]["keyChanged"]
    with pytest.raises(LifecycleError, match="FINGERPRINT"):
        approve(store, rotation, old)
    third = approve(store, rotation, new)
    assert third["localPublisher"]["isolationId"] != grant["isolationId"]
    with pytest.raises(LifecycleError, match="FINGERPRINT"):
        approve(store, store.review(first["packageSha256"]))
    prior = store.registry.read_bytes()
    revoked = store.revoke_local(ID, expected_revision=4)["plugins"][ID]
    assert not revoked["enabled"] and not vault.records
    assert not store.identity(ID)
    with pytest.raises(LifecycleError):
        store.materialize(third["packageSha256"])
    # Restoring the file cannot resurrect the retired OS approval.
    current = store.registry.read_bytes()
    store.registry.write_bytes(prior)
    assert "MISSING" in store.execution_plan()[2][ID]
    store.registry.write_bytes(current)
    restore = store.review(third["packageSha256"])
    assert restore["localReview"]["status"] == "revoked"
    restored = approve(store, restore, new)
    assert restored["localPublisher"]["isolationId"] != third["localPublisher"]["isolationId"]
    assert restored["generation"] == 6 and len(vault.records) == 1


def test_scope_change_requires_a_new_decision_without_reusing_storage(tmp_path):
    store = independent(tmp_path / "store", _Vault())
    key = SigningKey.generate()
    first = approve(store, stage(store, signed(tmp_path, key)), key)
    changed = stage(store, signed(tmp_path, key, version="1.1.0", entries=[
        {"id": "more", "path": "data.json", "kind": "data"},
    ]))
    assert changed["localReview"]["scopeChanged"]
    assert changed["localReview"]["requiresFingerprint"]
    with pytest.raises(LifecycleError, match="FINGERPRINT"):
        approve(store, changed)
    second = approve(store, changed, key)
    assert first["localPublisher"]["isolationId"] != second["localPublisher"]["isolationId"]


@pytest.mark.parametrize("jump", ["forward", "backward", "monotonic", "missing", "metadata"])
def test_expiry_and_received_evidence_fence_upgrade_and_launch(tmp_path, jump):
    key, vault = SigningKey.generate(), _Vault()
    now, mono = 1_900_000_000_000, 100
    store = independent(tmp_path / "local", vault, now=lambda: now, clock=lambda: mono)
    approved = approve(store, stage(store, signed(tmp_path, key)), key)
    pending = stage(store, signed(tmp_path, key, version="2.0.0"))
    assert not pending["localReview"]["requiresFingerprint"]
    if jump == "forward":
        now += PERIOD_MS - 1
        assert store.identity(ID)
        now += 1
    elif jump == "backward":
        now -= 1
    elif jump == "monotonic":
        mono += PERIOD_MS // 1000
    elif jump == "missing":
        vault.records.clear()
    else:
        raw = json.loads(store.registry.read_bytes())
        raw["plugins"][ID]["localPublisher"]["isolationId"] = "0" * 32
        store.registry.write_text(json.dumps(raw))
    assert ID in store.execution_plan()[2]
    with pytest.raises(LifecycleError):
        store.materialize(approved["packageSha256"])
    with pytest.raises(LifecycleError, match="REVIEW_CHANGED"):
        approve(store, pending)
    renewal = store.review(pending["packageSha256"])
    assert renewal["localReview"]["requiresFingerprint"]
    updated = approve(store, renewal, key)
    assert updated["localPublisher"]["isolationId"] != approved["localPublisher"]["isolationId"]


@pytest.mark.parametrize("side", ["before", "after"])
def test_crash_retires_only_the_uncommitted_approval(tmp_path, monkeypatch, side):
    vault, key = _Vault(), SigningKey.generate()
    store = independent(tmp_path / "store", vault)
    approve(store, stage(store, signed(tmp_path, key)), key)
    review = stage(store, signed(tmp_path, key, version="2.0.0"))
    write = store_module.atomic_write_json

    def interrupt(path, state):
        if path == store.registry:
            if side == "after":
                write(path, state)
            raise OSError("simulated crash")
        write(path, state)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "atomic_write_json", interrupt)
        with pytest.raises(OSError, match="simulated crash"):
            approve(store, review)
    assert len(vault.records) == 2
    restarted = independent(store.root, vault)
    assert restarted.identity(ID).generation == (1 if side == "before" else 2)
    assert len(vault.records) == 1 and not restarted.journal.exists()


@pytest.mark.parametrize("reason", [
    "built-in", "reserved-publisher", "reserved-id", "reserved-key", "market-key",
    "revoked-key", "revoked-bundle", "revoked-content", "version", "full-trust", "damage",
])
def test_no_external_fallback_beyond_build_policies(tmp_path, reason):
    key, official = SigningKey.generate(), SigningKey.generate()
    doc, options = policy(), {}
    if reason == "built-in":
        options["id"] = "candlescope.pine-compat"
    if reason == "reserved-publisher":
        options["publisher"] = "candlescope.official"
    if reason == "reserved-id":
        doc = policy(official)
        options["publisher"] = "third.party"
    if reason == "reserved-key":
        doc = policy(official)
        key = SigningKey(official.ed, key.ml)
        options.update(publisher="third.party", id="third.party.plugin")
    if reason == "market-key":
        doc["marketKeys"] = [key.pin()]
    if reason == "revoked-key":
        doc["revokedKeyIds"] = [key.pin()["keyId"]]
    if reason == "version":
        doc["minimumVersions"][ID] = "2.0.0"
    if reason == "full-trust":
        options["trust"] = "full-trust"
    path = signed(tmp_path, key, **options)
    if reason in {"revoked-bundle", "revoked-content"}:
        pkg = store_module.verify_package(path)
        doc["revokedPackages"] = [pkg.sha256 if reason == "revoked-bundle" else pkg.content_sha256]
    if reason == "damage":
        alter(path, "manifest.json", lambda data: {**data, "name": "tampered"})
    vault = _Vault()
    store = independent(tmp_path / "local", vault, trust=PluginTrust(doc))
    with pytest.raises(ValueError):
        stage(store, path)
    assert not store.snapshot()["plugins"] and not vault.records


def test_system_vault_failure_is_closed_and_separate_from_other_plugins(tmp_path, monkeypatch):
    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "store", vault)
    review = stage(store, signed(tmp_path, key))

    def denied(*args):
        raise CredentialVaultError("CREDENTIAL_VAULT_UNAVAILABLE")

    with monkeypatch.context() as patch:
        patch.setattr(vault, "store", denied)
        with pytest.raises(LifecycleError, match="LOCAL_APPROVAL_UNAVAILABLE"):
            approve(store, review, key)
        assert not store.snapshot()["plugins"]
    approve(store, review, key)
    with monkeypatch.context() as patch:
        patch.setattr(vault, "read", denied)
        assert "UNAVAILABLE" in store.execution_plan()[2][ID]
        assert store.review(review["packageSha256"])["localReview"]["requiresFingerprint"]
    other = stage(store, signed(tmp_path, key, id="example.other"))
    assert other["localReview"]["requiresFingerprint"]


def test_desktop_profile_is_explicit_separate_and_never_created_over_existing_data(tmp_path):
    root = tmp_path / "preview"
    env = create_preview(root)["environment"]
    assert preview_authority({}, root) is None
    assert env == {PREVIEW_ROOT: str(root.resolve())}
    with pytest.raises(ValueError):
        create_preview(root)
    with pytest.raises(ValueError):
        preview_authority(env, root / "platform")
    env.update({k: str(root / name) for k, name in DIRECTORIES.items()})
    assert preview_authority(env, root / "platform").root == root / "platform" / "unified"
    for key in DIRECTORIES:
        with pytest.raises(ValueError):
            preview_authority({**env, key: str(tmp_path)}, root / "platform")
    with pytest.raises(ValueError):
        preview_authority({**env, "CANDLESCOPE_PLUGIN_DEVELOPMENT": "1"}, root / "platform")
    (root / ".candlescope-publisher-preview").write_text("unknown")
    with pytest.raises(ValueError):
        preview_authority(env, root / "platform")


@pytest.mark.parametrize("template", [
    "close-average", "social-data", "public-releases", "economic-calendar", "market-heatmap",
    "funding-rates", "funding-board", "activity-scan", "activity-scan-ts",
    "practice-balance", "practice-ticket", "live-feed", "paged-activity", "range-channel",
    "metrics-service", "metrics-desk",
])
def test_independent_author_can_scaffold_sign_and_check_in_a_new_profile(tmp_path, template):
    def cli(*args, valid=True):
        proc = subprocess.run([sys.executable, "-B", CLI, *args], cwd=tmp_path,
                              text=True, capture_output=True, timeout=30)
        if not valid:
            assert proc.returncode != 0, proc.stdout
            return None
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)["result"]

    author = tmp_path / "my-plugin"
    scaffold = cli("scaffold", author, "--template", template, "--plugin-id", ID, "--name", "Independent")
    if template in ("public-releases", "economic-calendar", "activity-scan", "activity-scan-ts"):
        import hashlib
        data = (author / ("events.json" if template == "economic-calendar" else "releases.json")).read_bytes()
        assert scaffold["archiveSha256"] == hashlib.sha256(data).hexdigest()
    cli("scaffold", author, "--plugin-id", ID, "--name", "Cannot overwrite", valid=False)
    fingerprint = cli("keygen", "--key", "signing.key", "--public", "publisher.pub")["keyId"]
    cli("build", author, "release.cspkg", "--key", "signing.key", "--publisher", PUBLISHER,
        *([] if template in {"economic-calendar", "funding-board", "activity-scan-ts",
                             "practice-balance", "practice-ticket", "metrics-desk"} else ["--include-python-sdk"]))
    args = ("verify-local", "release.cspkg", "--plugin-id", ID, "--publisher", PUBLISHER)
    result = cli(*args, "--fingerprint", fingerprint)
    assert result["fingerprintMatched"] and not result["publisherVerified"]
    assert not result["executorsAttached"] and result["manifest"]["version"] == "0.1.0"
    cli(*args, "--fingerprint", fingerprint[:-1], valid=False)
    cli("verify", "release.cspkg", valid=False)
    cli("preview-init", "clean")
    cli("preview-init", "clean", valid=False)
    shutil.copy(tmp_path / "signing.key", author / "private.key")
    cli("build", author, "bad.cspkg", "--key", author / "private.key", "--publisher", PUBLISHER, valid=False)
    assert not (tmp_path / "bad.cspkg").exists()


@pytest.mark.anyio
async def test_management_session_and_local_decision_are_both_required(tmp_path):
    key, vault = SigningKey.generate(), _Vault()
    now = 1_900_000_000_000
    app = FastAPI()
    store = independent(tmp_path / "store", vault, now=lambda: now)
    runtime = UnifiedRuntime(app, store)
    app.state.unified_plugin_runtime = runtime
    guard = LocalManagementGuard(["http://127.0.0.1:15173"])
    app.state.unified_management_guard = guard
    app.include_router(create_unified_router())
    action = guard.trusted_headers(user_action="approve")
    path = signed(tmp_path, key)
    await runtime.start()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 4567)),
                                     base_url="http://127.0.0.1:18080") as client:
            stage_url = BASE + "/stage"
            response = await client.post(stage_url, headers=action, content=path.read_bytes())
            assert response.status_code == 200, response.text
            review = response.json()
            assert "activationBlocked" not in review
            payload = {
                "action": "approve-local", "digest": review["packageSha256"],
                "acknowledgement": request(review)["acknowledgement"],
                "decision": review["localReview"]["decision"], "revision": 0, "fingerprint": key.pin()["keyId"],
            }
            change = BASE + "/change"
            for headers in ({}, guard.trusted_headers(), {**action, "X-CandleScope-CSRF": "old"},
                            {**action, "Origin": "http://127.0.0.1:15555"}):
                assert (await client.post(change, headers=headers, json=payload)).status_code == 403
            failed = await client.post(change, headers=action, json={**payload, "fingerprint": None})
            assert failed.status_code == 409 and not vault.records
            response = await client.post(change, headers=action, json=payload)
            assert response.status_code == 200, response.text
            assert "receiptId" not in response.text and "isolationId" not in response.text
            assert response.json()["catalog"]["plugins"][0]["desired"]["localPublisher"]["status"] == "active"
            assert runtime.packages[ID]["storage"].parent == store.root / "local-private"
            now += PERIOD_MS
            await runtime.reconcile()
            assert not runtime.packages
            assert (await client.get(BASE, headers=action)).json()["plugins"][0]["desired"]["localPublisher"]["status"] == "expired"
            revoke = {"action": "revoke-local", "id": ID, "revision": 1}
            assert (await client.post(change, json=revoke, headers=guard.trusted_headers())).status_code == 403
            done = await client.post(change, json=revoke, headers=action)
            assert done.status_code == 200 and not vault.records
    finally:
        await runtime.stop()


def test_locked_vault_revocation_fences_backups_and_finishes_cleanup_on_restart(tmp_path, monkeypatch):
    vault, key = _Vault(), SigningKey.generate()
    store = independent(tmp_path / "store", vault)
    first = approve(store, stage(store, signed(tmp_path, key)), key)
    original = store.registry.read_bytes()
    with monkeypatch.context() as patch:
        def denied(*args):
            raise CredentialVaultError("CREDENTIAL_DELETE_FAILED")

        patch.setattr(vault, "delete", denied)
        store.revoke_local(ID, expected_revision=1)
        assert not store.identity(ID)
        assert store._cleanup.exists() and len(vault.records) == 1
        store.registry.write_bytes(original)
        restarted = independent(store.root, vault)
        assert "REVOKED" in restarted.execution_plan()[2][ID]
        with pytest.raises(LifecycleError):
            restarted.materialize(first["packageSha256"])
    retry = independent(store.root, vault)
    assert "MISSING" in retry.execution_plan()[2][ID]
    assert not vault.records and not retry._cleanup.exists()


def test_expired_receipt_after_a_committed_crash_does_not_block_recovery(tmp_path, monkeypatch):
    vault, key = _Vault(), SigningKey.generate()
    now = 1_900_000_000_000
    store = independent(tmp_path / "store", vault, now=lambda: now)
    review = stage(store, signed(tmp_path, key))
    write = store_module.atomic_write_json

    def interrupt(path, state):
        write(path, state)
        if path == store.registry:
            raise OSError("power failure")

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "atomic_write_json", interrupt)
        with pytest.raises(OSError, match="power failure"):
            approve(store, review, key)
    now += PERIOD_MS
    restarted = independent(store.root, vault, now=lambda: now)
    assert "EXPIRED" in restarted.execution_plan()[2][ID]
    assert not restarted.journal.exists()
    assert approve(restarted, restarted.review(review["packageSha256"]), key)["generation"] == 2


def test_late_materialization_never_borrows_a_reapproval_of_the_same_archive(tmp_path):
    vault, key = _Vault(), SigningKey.generate()
    store = independent(tmp_path / "store", vault)
    original = approve(store, stage(store, signed(tmp_path, key)), key)
    digest = original["packageSha256"]
    store.revoke_local(ID, expected_revision=1)
    fresh = approve(store, store.review(digest), key)
    with pytest.raises(LifecycleError, match="LOCAL_REVIEW_CHANGED"):
        store.materialize(digest, expected_local=original["localPublisher"])
    root, files = store.materialize(digest, expected_local=fresh["localPublisher"])
    store.release_materialization(root, files)


def test_edited_receipt_pointer_cannot_retire_another_approval(tmp_path):
    vault, key = _Vault(), SigningKey.generate()
    store = independent(tmp_path / "store", vault)
    first = approve(store, stage(store, signed(tmp_path, key)), key)
    other = stage(store, signed(tmp_path, key, id="example.other"))
    store.activate(other["packageSha256"], **request(other, key))
    state = json.loads(store.registry.read_bytes())
    state["plugins"]["example.other"]["localPublisher"]["receiptId"] = first["localPublisher"]["receiptId"]
    store.registry.write_text(json.dumps(state))
    store.revoke_local("example.other", expected_revision=2)
    assert store.identity(ID).generation == 1


@pytest.mark.skipif(sys.platform != "win32", reason="restricted Python requires Windows AppContainer")
@pytest.mark.anyio
async def test_independent_series_new_destination_cannot_reuse_keys_or_late_calls(tmp_path):
    from app.data_sources import credentials
    from app.data_sources.registry import plugin_sources
    from app.plugins.capabilities.series.contract import ExtensionError
    from app.plugins.lifecycle.capabilities import UnifiedCapabilities
    from app.plugins.security.audit import AuditLog
    from tests.test_plugin_provider_credentials import KEY, PUBLIC_IP, _key_store, _Transport
    from tests.test_unified_extensions import MARKET, response, target
    from tests.test_unified_providers import EXAMPLES, SDK

    key, vault = SigningKey.generate(), _Vault()
    now = 1_900_000_000_000
    store = independent(tmp_path / "local", vault, now=lambda: now)
    runtime = UnifiedRuntime(FastAPI(), store)
    vendor = _Transport(response(5), response(8))
    runtime._capabilities = UnifiedCapabilities(
        AuditLog(tmp_path / "audit" / "events"), current=runtime._capability_current,
        alive=runtime._capability_alive, snapshot=store.snapshot,
        network_resolver=lambda host, port: (PUBLIC_IP,), network_transport=vendor,
    )
    author = tmp_path / "independent"
    shutil.copytree(EXAMPLES / "social-data", author)
    manifest = author / "manifest.json"
    metadata = json.loads(manifest.read_bytes())
    metadata["id"] = ID
    manifest.write_text(json.dumps(metadata), encoding="utf8")

    def release(name):
        destination = tmp_path / f"{name}.cspkg"
        build_package(author, destination, python_sdk=SDK, signer=key.bundle_signer(PUBLISHER))
        return stage(store, destination)

    async def request_body():
        item, *_ = await runtime.providers.extensions.catalog()
        return {**target(item), "market": MARKET}

    keys, _ = _key_store(tmp_path)
    try:
        await runtime.start()
        first = release("first")
        approve(store, first, key)
        await runtime.reconcile()
        assert not runtime.errors
        ext = runtime.providers.extensions
        old_dir = runtime.packages[ID]["storage"]
        (old_dir / "previous-user").write_text("user content")
        old, = plugin_sources(ID)
        assert old.id.startswith(ID + ":local.")
        keys.save(old.id, "apiKey", KEY)
        original = await request_body()
        assert (await ext.query(original))["result"]["observations"][0]["values"]["mentions"] == 5
        assert len(vendor.requests) == 1
        metadata["version"] = "2.0.0"
        manifest.write_text(json.dumps(metadata).replace("signals.example.com", "next.example.com"))
        program = author / "source.py"
        program.write_text(program.read_text().replace("signals.example.com", "next.example.com"))
        upgrade = release("changed-domain")
        assert upgrade["localReview"]["scopeChanged"]
        assert "signals.example.com" in json.dumps(upgrade["localReview"]["previousManifest"])
        assert "publisherKeyId" not in upgrade
        with pytest.raises(LifecycleError, match="FINGERPRINT"):
            approve(store, upgrade)
        assert (await ext.query(original))["result"]["observations"][0]["values"]["mentions"] == 5
        approve(store, upgrade, key)
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.query(original)
        await runtime.reconcile()
        assert not runtime.errors
        new, = plugin_sources(ID)
        assert old.id != new.id and not keys.secret(new.id, "apiKey")
        assert keys.secret(old.id, "apiKey") == KEY
        assert not (runtime.packages[ID]["storage"] / "previous-user").exists()
        with pytest.raises(ExtensionError, match="CREDENTIAL_MISSING"):
            await ext.query(await request_body())
        assert len(vendor.requests) == 1
        keys.save(new.id, "apiKey", KEY + "-new")
        fresh = await request_body()
        assert (await ext.query(fresh))["result"]["observations"][0]["values"]["mentions"] == 8
        assert len(vendor.requests) == 2
        assert dict(vendor.requests[1].headers)["authorization"] == f"Bearer {KEY}-new"
        now += PERIOD_MS
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.query(fresh)
        await runtime.reconcile()
        assert ID not in runtime.packages and not plugin_sources(ID)
        assert not await ext.catalog() and not ext._cache
        assert (old_dir / "previous-user").read_text() == "user content"
        store.revoke_local(ID, expected_revision=2)
        assert not vault.records
    finally:
        await runtime.stop()
        credentials.activate(None)


def test_bad_data_never_stops_good_local_install(tmp_path):
    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "store", vault)
    first = approve(store, stage(store, signed(tmp_path, key)), key)
    root = source(tmp_path, version="1.1.0")
    (root / "data.json").write_text("{bad}")
    path = tmp_path / "bad.cspkg"
    build_package(root, path, signer=key.bundle_signer(PUBLISHER))
    bad = stage(store, path)
    assert "JSON" in bad["activationBlocked"]
    with pytest.raises(ValueError):
        approve(store, bad)
    assert store.snapshot()["plugins"][ID] == first and len(vault.records) == 1


@pytest.mark.parametrize("end", ["pass", "fail", "interrupt", "revoke", "lost-receipt"])
def test_local_trial_keeps_exact_receipt_until_settlement(tmp_path, end):
    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "store", vault)
    old = approve(store, stage(store, signed(tmp_path, key)), key)
    next_review = stage(store, signed(tmp_path, key, version="1.0.1"))
    state = store.activate(next_review["packageSha256"], **request(next_review), observe_local=True)
    assert state["localTrial"]["previous"] == old and len(vault.records) == 2
    if end == "revoke":
        store.revoke_local(ID, expected_revision=state["revision"])
    elif end in ("pass", "fail"):
        store.finish_local(ID, state["generation"], healthy=end == "pass")
    elif end == "lost-receipt":
        vault.delete(old["localPublisher"]["receiptId"])
    restarted = independent(store.root, vault)
    restarted.recover_local()
    result = restarted.snapshot()
    assert "localTrial" not in result
    record = result["plugins"][ID]
    if end in ("revoke", "lost-receipt"):
        assert not record["enabled"] and restarted.identity(ID) is None
        assert not vault.records
    else:
        assert record == (state["plugins"][ID] if end == "pass" else old)
        assert restarted.identity(ID) and len(vault.records) == 1


@pytest.mark.anyio
async def test_failed_runtime_update_restores_prior_instance(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from app.plugins.lifecycle.api import _activate

    key, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "store", vault)
    old = approve(store, stage(store, signed(tmp_path, key)), key)
    runtime = UnifiedRuntime(FastAPI(), store)
    await runtime.start()
    try:
        review = stage(store, signed(tmp_path, key, version="1.1.0"))
        materialize = runtime._materialize

        async def broken(manifest, identity, **kw):
            if identity.plugin_version == "1.1.0":
                raise ValueError("startup failed")
            return await materialize(manifest, identity, **kw)

        monkeypatch.setattr(runtime, "_materialize", broken)
        reply = await _activate(runtime, {"digest": review["packageSha256"],
            "revision": review["registryRevision"], "decision": review["localReview"]["decision"],
            "acknowledgement": request(review)["acknowledgement"]}, nullcontext())
        assert reply["activation"] == {"status": "restored", "error": "startup failed"}
        assert runtime.packages[ID]["identity"].package_sha256 == old["packageSha256"]
        assert len(vault.records) == 1
    finally:
        await runtime.stop()
