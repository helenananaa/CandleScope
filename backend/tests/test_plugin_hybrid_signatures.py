"""The same dual-signature boundary must hold on every path to execution."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import zipfile

import pytest
from candlescope_plugin_sdk.platform_v2 import canonical_dumps

from app.plugins import signatures, trust
from app.plugins.center.bootstrap import marketplace_roots_from_environment
from app.plugins.center.errors import CorePluginError
from app.plugins.lifecycle import (
    LifecycleError,
    PackageError,
    PackageStore,
    build_package,
)
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.marketplace import MarketplaceError
from app.plugins.marketplace.models import verify_marketplace_index
from app.plugins.signatures import SignatureError
from app.plugins.trust import PluginTrust, UPDATE_REQUIRED
from scripts.plugin_signing import SigningKey, sign_archive
from tests.plugin_marketplace_testkit import (
    MARKETPLACE_ID,
    MARKETPLACE_TEST_NOW,
    SignedMarketplaceBuilder,
    build_marketplace_bundle,
)

ID = "example.signed"
PUBLISHER = "example.publisher"
CLI = Path(__file__).resolve().parents[1] / "scripts" / "unified_plugin.py"


def source(tmp_path, name="src", *, version="1.0.0", **fields):
    path = tmp_path / name
    path.mkdir()
    manifest = {
        "schema": "candlescope.unified-plugin/1",
        "hostApiVersion": 1,
        "id": ID,
        "name": "Example",
        "version": version,
        "trust": "restricted",
        "entries": [{"id": "example", "kind": "data", "path": "data.json"}],
        **fields,
    }
    (path / "manifest.json").write_text(json.dumps(manifest))
    (path / "data.json").write_text("{}")
    return path


def policy(*keys, **changes):
    return {
        "schema": trust.TRUST_SCHEMA,
        "revision": 1,
        "marketKeys": [],
        "publishers": [
            {
                "publisherId": PUBLISHER,
                "pluginIds": [ID],
                "fullTrust": False,
                **key.pin(),
            }
            for key in keys
        ],
        "revokedKeyIds": [],
        "revokedPackages": [],
        "minimumVersions": {},
        **changes,
    }


def activate(store, pkg):
    return store.activate(
        pkg.sha256,
        expected_revision=store.snapshot()["revision"],
        acknowledgement=f"{pkg.manifest.trust}:{pkg.sha256}",
    )


def alter(archive, name, rewrite):
    with zipfile.ZipFile(archive) as src:
        members = [(n, src.read(n)) for n in src.namelist()]
    with zipfile.ZipFile(archive, "w") as dest:
        for n, data in members:
            if n == name:
                data = json.dumps(rewrite(json.loads(data))).encode()
            dest.writestr(n, data)


def corrupt(sig, offset):
    data = bytearray(signatures.decode(sig, signatures.SIGNATURE_BYTES))
    data[offset] ^= 1
    return signatures.encode(data)


@pytest.mark.parametrize("offset", [0, 63, 64, -1])
def test_both_components_are_required_for_archives_and_index(tmp_path, offset):
    key = SigningKey.generate()
    archive = tmp_path / "plugin.cspkg"
    build_package(source(tmp_path), archive, signer=key.bundle_signer(PUBLISHER))

    def changed(envelope):
        sig = envelope["signature"]
        sig["value"] = corrupt(sig["value"], offset)
        return envelope

    alter(archive, "bundle.json", changed)
    with pytest.raises(PackageError, match="PLUGIN_SIGNATURE_INVALID"):
        PackageStore(tmp_path / "store", trust=PluginTrust(policy(key))).stage(archive)
    builder = SignedMarketplaceBuilder.create()
    builder.add_release(build_marketplace_bundle(tmp_path / "market").bundle)
    body = changed(builder.index_document())
    with pytest.raises(MarketplaceError) as error:
        verify_marketplace_index(
            canonical_dumps(body).encode(), root=builder.root, now=MARKETPLACE_TEST_NOW
        )
    assert error.value.code == "PLUGIN_MARKETPLACE_SIGNATURE_INVALID"
    # An authentic index cannot vouch for an invalid publisher signature.
    body = builder.index_document()
    changed(body["releases"][0])
    with pytest.raises(MarketplaceError) as error:
        verify_marketplace_index(
            builder.resign_index(body), root=builder.root, now=MARKETPLACE_TEST_NOW
        )
    assert error.value.code == "PLUGIN_MARKETPLACE_SIGNATURE_INVALID"


@pytest.mark.parametrize(
    "change",
    [
        "ed-only",
        "label",
        "unknown",
        "key",
        "publisher",
        "strip",
        "padding",
        "truncated",
    ],
)
def test_no_algorithm_downgrade_or_mislabelled_publisher(tmp_path, change):
    key = SigningKey.generate()
    path = tmp_path / "plugin.cspkg"
    build_package(source(tmp_path), path, signer=key.bundle_signer(PUBLISHER))

    def changed(envelope):
        sig = envelope["signature"]
        if change == "ed-only":
            sig["value"] = signatures.encode(
                signatures.decode(sig["value"], signatures.SIGNATURE_BYTES)[:64]
            )
        elif change == "label":
            sig["algorithm"] = "ed25519"
        elif change == "unknown":
            sig["fallback"] = True
        elif change == "key":
            sig["publicKey"] = SigningKey.generate().pin()["publicKey"]
        elif change == "publisher":
            sig["publisherId"] = "example.other"
        elif change == "strip":
            del envelope["signature"]
        elif change == "padding":
            sig["value"] += "="
        else:
            sig["value"] = sig["value"][:-1]
        return envelope

    alter(path, "bundle.json", changed)
    store = PackageStore(tmp_path / "store", trust=PluginTrust(policy(key)))
    store.development = True
    with pytest.raises(PackageError):
        store.stage(path)
    assert not store.packages.exists()


def test_public_pin_is_external_scoped_and_neither_half_may_be_shared(tmp_path):
    key, other = SigningKey.generate(), SigningKey.generate()
    for half in (SigningKey(key.ed, other.ml), SigningKey(other.ed, key.ml)):
        with pytest.raises(SignatureError):
            PluginTrust(policy(key, marketKeys=[half.pin()]))
    sig = key.sign("index", b"{}")
    with pytest.raises(SignatureError):
        signatures.verify(
            key.public, sig["keyId"], sig["value"], purpose="release", message=b"{}"
        )
    store = PackageStore(
        tmp_path / "store", trust=PluginTrust(policy(key, marketKeys=[other.pin()]))
    )
    for number, (signer, fields) in enumerate(
        (
            (SigningKey.generate(), {}),
            (other, {}),
            (key, {"trust": "full-trust"}),
            (key, {"id": "example.other"}),
            (key, {"id": "candlescope.pine-compat"}),
        )
    ):
        target = tmp_path / f"{number}.cspkg"
        raw = source(tmp_path, str(number), **fields)
        result = build_package(raw, target, signer=signer.bundle_signer(PUBLISHER))
        assert not result.review()["publisherVerified"]
        with pytest.raises(LifecycleError):
            store.stage(target)
    assert store.snapshot()["plugins"] == {}


def test_preserved_legacy_package_never_autostarts_even_in_development(
    tmp_path, monkeypatch
):
    root = tmp_path / "store"
    archive = tmp_path / "old.cspkg"
    old = build_package(source(tmp_path), archive)
    store = PackageStore(root)
    with pytest.raises(LifecycleError, match=UPDATE_REQUIRED):
        store.stage(archive)
    store.packages.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(archive, store._archive(old.sha256))
    record = store.snapshot()
    record.pop("executorsAttached")
    record.update(generation=1, revision=1)
    record["plugins"][ID] = {
        "version": old.manifest.version,
        "packageSha256": old.sha256,
        "generation": 1,
        "enabled": True,
        "trust": "restricted",
        "history": [],
    }
    store.registry.write_text(json.dumps(record))
    private = store.private_directory(ID) / "keep.txt"
    private.write_text("saved data")
    monkeypatch.setenv("CANDLESCOPE_PLUGIN_DEVELOPMENT", "1")
    dev = PackageStore(root)
    for owner in (store, dev):
        _, plan, errors = owner.execution_plan()
        assert plan == () and UPDATE_REQUIRED in errors[ID]
        with pytest.raises(LifecycleError, match=UPDATE_REQUIRED):
            owner.materialize(old.sha256)
        with pytest.raises(LifecycleError):
            activate(owner, old)
    assert store.snapshot()["plugins"] == record["plugins"]
    assert store.review(old.sha256)["activationBlocked"].startswith(UPDATE_REQUIRED)
    assert store._archive(old.sha256).read_bytes() == archive.read_bytes()
    key = SigningKey.generate()
    new_store = PackageStore(root, trust=PluginTrust(policy(key)))
    new = tmp_path / "new.cspkg"
    sign_archive(archive, new, key, PUBLISHER)
    active = activate(new_store, new_store.stage(new))
    assert active["plugins"][ID]["history"] == [old.sha256]
    with pytest.raises(LifecycleError, match=UPDATE_REQUIRED):
        activate(new_store, old)
    assert new_store.identity(ID).package_sha256 != old.sha256
    assert private.read_text() == "saved data"


def test_restricted_development_requires_opt_in_and_stops_on_next_normal_boot(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CANDLESCOPE_PLUGIN_DEVELOPMENT", "1")
    store = PackageStore(tmp_path / "development")
    path = tmp_path / "preview.cspkg"
    unsigned = build_package(source(tmp_path), path)
    store.stage(path)
    assert store.review(unsigned.sha256)["development"]
    activate(store, unsigned)
    assert store.identity(ID) is not None
    for n, fields in enumerate(
        (
            {"trust": "full-trust"},
            {"id": "candlescope.pine-compat"},
            {"permissions": ["chart.compute/1"]},
            {"dependencies": {"example.other": "1.0.0"}},
            {
                "entries": [
                    {
                        "id": "worker",
                        "kind": "sidecar",
                        "path": "main.py",
                        "runtime": "python-module",
                    }
                ]
            },
        )
    ):
        candidate = source(tmp_path, str(n), **fields)
        (candidate / "main.py").write_text("raise AssertionError()")
        archive = candidate.with_suffix(".cspkg")
        build_package(candidate, archive)
        with pytest.raises(LifecycleError, match=UPDATE_REQUIRED):
            store.stage(archive)
    monkeypatch.delenv("CANDLESCOPE_PLUGIN_DEVELOPMENT")
    assert UPDATE_REQUIRED in PackageStore(store.root).execution_plan()[2][ID]


@pytest.mark.anyio
@pytest.mark.parametrize("block", ["key", "digest", "content", "minimum"])
async def test_revoked_package_does_not_execute_or_disappear_on_restart(
    tmp_path, block
):
    key, next_key = SigningKey.generate(), SigningKey.generate()
    root = tmp_path / "store"
    archive = tmp_path / "plugin.cspkg"
    package = build_package(
        source(tmp_path), archive, signer=key.bundle_signer(PUBLISHER)
    )
    old = PackageStore(root, trust=PluginTrust(policy(key)))
    activate(old, old.stage(archive))
    changes = {
        "key": {"revokedKeyIds": [package.signer_id]},
        "digest": {"revokedPackages": [package.sha256]},
        "content": {"revokedPackages": [package.content_sha256]},
        "minimum": {"minimumVersions": {ID: "1.0.1-beta.2"}},
    }
    store = PackageStore(
        root, trust=PluginTrust(policy(key, next_key, **changes[block]))
    )
    if block == "content":
        repack = tmp_path / "repacked.cspkg"
        repacked = sign_archive(archive, repack, next_key, PUBLISHER)
        assert repacked.sha256 != package.sha256
        with pytest.raises(LifecycleError, match=UPDATE_REQUIRED):
            store.stage(repack)
    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), store)
    try:
        await runtime.start()
        assert ID not in runtime.packages
        assert runtime.catalog()["plugins"][0]["error"].startswith(UPDATE_REQUIRED)
        with pytest.raises(LifecycleError, match=UPDATE_REQUIRED):
            store.materialize(package.sha256)
        state = store.disable(ID, expected_revision=1)
        assert not state["plugins"][ID]["enabled"]
        signed = tmp_path / "update.cspkg"
        build_package(
            source(tmp_path, "update", version="1.0.1"),
            signed,
            signer=next_key.bundle_signer(PUBLISHER),
        )
        activate(store, store.stage(signed))
        await runtime.reconcile()
        assert ID in runtime.packages
        with pytest.raises(LifecycleError, match=UPDATE_REQUIRED):
            activate(store, package)
    finally:
        await runtime.stop()


def test_index_authority_cannot_double_as_the_publisher(tmp_path):
    builder = SignedMarketplaceBuilder.create()
    builder.publisher_private_key = builder.root_private_key
    builder.add_release(build_marketplace_bundle(tmp_path / "market").bundle)
    with pytest.raises(MarketplaceError) as error:
        verify_marketplace_index(
            builder.index_bytes(), root=builder.root, now=MARKETPLACE_TEST_NOW
        )
    assert error.value.code == "PLUGIN_MARKETPLACE_PUBLISHER_INVALID"


@pytest.mark.parametrize("collision", ["plugin", "key", "publisher"])
def test_market_authority_cannot_override_an_offline_name(tmp_path, collision):
    offline = SigningKey.generate()
    indexed = offline if collision == "key" else SigningKey.generate()
    publisher = PUBLISHER if collision == "publisher" else "another.publisher"
    plugin_id = ID if collision == "plugin" else "another.plugin"
    path = tmp_path / "copy.cspkg"
    pkg = build_package(
        source(tmp_path, id=plugin_id), path, signer=indexed.bundle_signer(publisher)
    )
    store = PackageStore(tmp_path / "owner", trust=PluginTrust(policy(offline)))
    with pytest.raises(LifecycleError, match="not trusted"):
        store.stage(
            path,
            marketplace_digest=pkg.sha256,
            marketplace_publisher={
                "publisherId": publisher,
                "publisherKeyId": pkg.signer_id,
            },
        )
    assert not store.packages.exists()


def test_reserving_a_marketplace_digest_requires_independent_publisher_evidence(
    tmp_path,
):
    key, impostor = SigningKey.generate(), SigningKey.generate()
    archive = tmp_path / "plugin.cspkg"
    signed = build_package(
        source(tmp_path), archive, signer=key.bundle_signer(PUBLISHER)
    )
    store = PackageStore(tmp_path / "store", trust=PluginTrust(policy()))
    with pytest.raises(LifecycleError, match="signed release and publisher"):
        store.stage(archive, marketplace_digest=signed.sha256)
    with pytest.raises(LifecycleError, match="different publisher"):
        store.stage(
            archive,
            marketplace_digest=signed.sha256,
            marketplace_publisher={
                "publisherId": PUBLISHER,
                "publisherKeyId": impostor.pin()["keyId"],
            },
        )
    assert "marketplacePackages" not in store.snapshot()
    assert not store.packages.exists()


def test_official_market_is_off_and_an_external_root_cannot_enroll_itself(tmp_path):
    assert marketplace_roots_from_environment({}) == ()
    doc = json.loads(trust.HOST_POLICY.read_text())
    assert PluginTrust(doc).market_keys
    assert not any(
        "private" in json.dumps(entry).lower() for entry in doc["publishers"]
    )
    path = tmp_path / "roots.json"
    env = {"CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS": str(path)}
    root = {
        "marketplaceId": MARKETPLACE_ID,
        "indexUrl": "https://plugins.example.test/index.json",
        "enabled": True,
    }
    for pin in (SigningKey.generate().pin(), doc["publishers"][0]):
        path.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "marketplaces": [
                        {**root, "keyId": pin["keyId"], "publicKey": pin["publicKey"]},
                    ],
                }
            )
        )
        with pytest.raises(CorePluginError, match="build-pinned marketplace roots"):
            marketplace_roots_from_environment(env)
    path.write_text(
        json.dumps(
            {"schemaVersion": 2, "marketplaces": [{**root, **doc["marketKeys"][0]}]}
        )
    )
    assert (
        marketplace_roots_from_environment(env)[0].key_id
        == doc["marketKeys"][0]["keyId"]
    )


def test_cli_rotation_revocation_and_detached_statements(tmp_path):
    def run(*arguments, ok=True):
        result = subprocess.run(
            [sys.executable, str(CLI), *map(str, arguments)],
            cwd=tmp_path,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert result.returncode == (0 if ok else 2), result.stderr
        if ok:
            return json.loads(result.stdout)["result"]
        assert not result.stdout
        return json.loads(result.stderr)["error"]

    src = source(tmp_path)
    (tmp_path / "base.json").write_text(json.dumps(policy()))
    kid = run("keygen", "--key", "old", "--public", "old.pub")["keyId"]
    second = run("keygen", "--key", "new", "--public", "new.pub")["keyId"]
    assert kid != second
    assert set(json.loads((tmp_path / "old.pub").read_text())) == {"publicKey", "keyId"}
    before = (tmp_path / "old").read_bytes()
    run("keygen", "--key", "old", "--public", "spare.pub", ok=False)
    assert before == (tmp_path / "old").read_bytes()
    run("build", src, "unsigned.cspkg")
    run("verify", "unsigned.cspkg", ok=False)
    result = run(
        "sign", "unsigned.cspkg", "one.cspkg", "--publisher", PUBLISHER, "--key", "old"
    )
    assert not result["publisherVerified"]
    run("verify", "one.cspkg", ok=False)
    run(
        "policy",
        "base.json",
        "one.json",
        "--add-publisher",
        "old.pub",
        "--publisher",
        PUBLISHER,
        "--plugin-id",
        ID,
    )
    assert run("--trust-policy", "one.json", "verify", "one.cspkg")["publisherVerified"]
    run(
        "policy",
        "one.json",
        "overlap.json",
        "--add-publisher",
        "new.pub",
        "--publisher",
        PUBLISHER,
        "--plugin-id",
        ID,
    )
    run("sign", "one.cspkg", "two.cspkg", "--publisher", PUBLISHER, "--key", "new")
    for archive in ("one.cspkg", "two.cspkg"):
        assert run("--trust-policy", "overlap.json", "verify", archive)[
            "publisherVerified"
        ]
    run("policy", "overlap.json", "new.json", "--revoke-key", kid)
    run("--trust-policy", "new.json", "verify", "one.cspkg", ok=False)
    assert run("--trust-policy", "new.json", "verify", "two.cspkg")["publisherVerified"]
    run("policy", "new.json", "blocked.json", "--revoke-content", "one.cspkg")
    run("--trust-policy", "blocked.json", "verify", "two.cspkg", ok=False)
    run("policy", "new.json", "minimum.json", "--minimum", ID, "1.0.2")
    run("policy", "minimum.json", "lower.json", "--minimum", ID, "1.0.0", ok=False)
    run("--trust-policy", "minimum.json", "verify", "two.cspkg", ok=False)
    (tmp_path / "statement.json").write_text('{"b":1,"a":2}')
    run("sign-statement", "release", "statement.json", "release.sig", "--key", "new")
    (tmp_path / "statement.json").write_text('{"a":2, "b": 1}')
    assert (
        run(
            "verify-statement",
            "release",
            "statement.json",
            "release.sig",
            "--public",
            "new.pub",
        )["keyId"]
        == second
    )
    run(
        "verify-statement",
        "index",
        "statement.json",
        "release.sig",
        "--public",
        "new.pub",
        ok=False,
    )


def test_preview_and_release_sealing_are_isolated(tmp_path, monkeypatch):
    import importlib.util

    script = CLI.parents[2] / "frontend/scripts/desktop_plugin_signatures.py"
    spec = importlib.util.spec_from_file_location("desktop_plugin_signatures", script)
    signing = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(signing)
    from app.plugins.lifecycle.script_bundle import SCRIPT_BUNDLES

    plugins = tmp_path / "plugins"
    plugins.mkdir()
    signer = signing.preview_signer(plugins)
    release = SigningKey.generate()
    pinned = tmp_path / "host.json"
    doc = policy()
    doc["publishers"] = [
        {
            **release.pin(),
            "publisherId": trust.OFFICIAL_PUBLISHER,
            "pluginIds": sorted(trust.BUILTINS),
            "fullTrust": True,
        }
    ]
    pinned.write_text(json.dumps(doc))
    monkeypatch.setattr(trust, "HOST_POLICY", pinned)
    for pid, script in SCRIPT_BUNDLES.items():
        src = source(
            tmp_path,
            script.exchange,
            id=pid,
            trust="full-trust",
            entries=[
                {
                    "id": script.entry,
                    "kind": "sidecar",
                    "runtime": "python-module",
                    "path": "main.py",
                }
            ],
        )
        (src / "main.py").write_text("raise AssertionError('never run')")
        file = plugins / f"{script.exchange}.cspkg"
        bundle = build_package(src, file, signer=signer)
        (plugins / f"unified-{script.exchange}.json").write_text(
            json.dumps(
                {
                    "schema": f"candlescope.bundled-unified-{script.exchange}/1",
                    "filename": file.name,
                    "size": bundle.size,
                    "sha256": bundle.sha256,
                }
            )
        )
    preview, _ = signing._policy(plugins, official=False)
    assert len(list(signing._packages(plugins, preview))) == 2
    with pytest.raises(ValueError, match="preview"):
        signing._policy(plugins, official=True)
    for name in ("ED25519", "MLDSA65"):
        monkeypatch.delenv(f"CANDLESCOPE_PLUGIN_PUBLISHER_{name}_KEY", raising=False)
    with pytest.raises(ValueError, match="requires both"):
        signing.seal_release(plugins)
    for key in (SigningKey.generate(), release):
        ed, ml = key.private_parts()
        monkeypatch.setenv("CANDLESCOPE_PLUGIN_PUBLISHER_ED25519_KEY", ed)
        monkeypatch.setenv("CANDLESCOPE_PLUGIN_PUBLISHER_MLDSA65_KEY", ml)
        if key is not release:
            with pytest.raises(ValueError, match="do not match"):
                signing.seal_release(plugins)
        else:
            signing.seal_release(plugins)
    assert not (plugins / signing.PREVIEW_PIN).exists()
    official, _ = signing._policy(plugins, official=True)
    packages = list(signing._packages(plugins, official))
    assert len(packages) == 2
    for descriptor, _, path, pkg in packages:
        assert pkg.signer_id == release.pin()["keyId"]
        for value in (ed, ml):
            assert value.encode() not in path.read_bytes() + descriptor.read_bytes()
