"""Prepare signed market fixtures and one preserved installation in a fresh directory."""

from __future__ import annotations

import argparse
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.plugins.center.private_storage import StorageNamespace
from app.plugins.center.center import PluginCenter
from app.plugins.lifecycle.bundle import BUNDLE_SCHEMA, build_package
from app.plugins.marketplace import encode_base64url
from app.plugins.security.storage import atomic_write_json
from scripts.plugin_signing import read_key
from tests.plugin_predecessor_testkit import (
    SETTINGS_FILE, V2_HOST_VERSION, grants_path, install_v2, private_storage, registry_path, sandbox_directory,
)
from tests.plugin_marketplace_testkit import (
    PUBLISHER_ID,
    SOURCE_ORIGIN,
    SignedMarketplaceBuilder,
    build_marketplace_bundle,
)

THEME_ID = "qa.marketplace-theme"


def digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def add_theme(root, builder, plugin_id, version, color, published, *, broken=False):
    source = root / "source" / plugin_id / version
    (source / "sbom").mkdir(parents=True)
    entries = [{"id": "theme", "kind": "data", "path": "theme.json"}]
    if broken:
        entries.append({"id": "extra", "kind": "data", "path": "extra.json"})
        (source / "extra.json").write_text("{", encoding="utf-8")
    atomic_write_json(
        source / "manifest.json",
        {
            "schema": "candlescope.unified-plugin/1",
            "id": plugin_id,
            "version": version,
            "name": "Marketplace QA Theme",
            "trust": "restricted",
            "hostApiVersion": 1,
            "entries": entries,
        },
    )
    atomic_write_json(
        source / "theme.json",
        {
            "schema": "candlescope.theme/1",
            "base": "light",
            "tokens": {"bg-primary": color},
        },
    )
    atomic_write_json(
        source / "sbom/cyclonedx.json",
        {
            "bomFormat": "CycloneDX",
            "metadata": {
                "component": {
                    "name": plugin_id,
                    "version": version,
                    "licenses": [{"expression": "MIT"}],
                }
            },
            "components": [],
        },
    )
    output = root / "artifacts" / f"{plugin_id}-{version}.cspkg"
    package = build_package(source, output, signer=builder.publisher_private_key.bundle_signer(PUBLISHER_ID))
    builder.add_release_statement(
        {
            "pluginId": plugin_id,
            "version": version,
            "publisherId": PUBLISHER_ID,
            "artifact": {
                "packageFormat": BUNDLE_SCHEMA,
                "fileName": output.name,
                "url": f"{SOURCE_ORIGIN}/artifacts/{output.name}",
                "size": package.size,
                "sha256": package.sha256,
                "manifestSha256": digest((source / "manifest.json").read_bytes()),
                "sbomSha256": digest((source / "sbom/cyclonedx.json").read_bytes()),
            },
            "publishedAt": published.isoformat().replace("+00:00", "Z"),
            "licenseExpression": "MIT",
            "dependencies": [],
            "sha256Sums": f"{package.sha256.removeprefix('sha256:')}  {output.name}\n",
        }
    )
    return {
        "id": plugin_id,
        "version": version,
        "sha256": package.sha256,
        "file": output.name,
        "color": color,
    }


def main(root: Path, market_key: Path) -> None:
    root = root.resolve()
    (root / "artifacts").mkdir(parents=True)
    # Fresh application storage and ephemeral signing keys for this QA session.
    profile = root / "profile"
    profile.mkdir()
    builder = SignedMarketplaceBuilder.create()
    builder.root_private_key = read_key(market_key)
    current = datetime.now(UTC).replace(microsecond=0)
    # The QA host separately pins candlescope.hello-command to its offline
    # author. The marketplace cannot take over that publisher's name.
    old = build_marketplace_bundle(root / "legacy", plugin_id="qa.marketplace-legacy").bundle
    builder.add_release(old)
    legacy_id = old.manifest.plugin.id
    initial = add_theme(root, builder, THEME_ID, "1.0.0", "#ece5d2", current)
    upgrade = add_theme(root, builder, THEME_ID, "1.1.0", "#dcefe4", current)
    successor = add_theme(root, builder, legacy_id, "0.2.0", "#dfe7f8", current)
    failed = add_theme(
        root, builder, THEME_ID, "1.2.0", "#f7d6e2", current, broken=True
    )
    atomic_write_json(
        root / "roots.json",
        {
            "schemaVersion": 2,
            "marketplaces": [
                {
                    **builder.root.to_public_wire(),
                    "publicKey": encode_base64url(builder.root.public_key),
                }
            ],
        },
    )
    previous = None
    for sequence, length in enumerate((2, 4, 5), 1):
        index = builder.index_bytes(
            sequence=sequence,
            previous_index_sha256=previous,
            generated_at=current,
            expires_at=current + timedelta(days=2),
            releases=builder.releases[:length],
        )
        (root / f"index-{sequence}.json").write_bytes(index)
        previous = digest(index)
    # Exercise the new dual-signed chain with an independently seeded
    # predecessor. The genuine single-signature checkout has its own profile
    # and must never be silently promoted or have its grants rewritten.
    plugin_root = profile / "plugins"
    publisher_identity = f"publisher-key:{builder.publisher['keyId']}"
    install_v2(plugin_root, old, publisher_identity=publisher_identity)
    platform = PluginCenter(
        root=plugin_root, host_version=V2_HOST_VERSION,
        marketplace_enabled=True, marketplace_roots=(builder.root,),
    )
    storage = private_storage(plugin_root)
    platform.marketplace.import_index(
        (root / "index-1.json").read_bytes(), marketplace_id=builder.root.marketplace_id
    )
    namespace = StorageNamespace(legacy_id, publisher_identity)
    storage.kv_put(namespace, "bookmark", {"row": 7})
    storage.kv_put(
        StorageNamespace(legacy_id, "qa.other"), "unshared", True
    )
    atomic_write_json(
        plugin_root / SETTINGS_FILE,
        {
            "schemaVersion": 1,
            "revision": 1,
            "records": [
                {
                    "pluginId": legacy_id,
                    "publisherIdentityHash": digest(publisher_identity.encode())[7:],
                    "contributionId": "preferences",
                    "schemaSha256": digest(b"qa-preferences"),
                    "value": {"density": "compact"},
                    "updatedAt": current.isoformat(),
                }
            ],
        },
    )
    sandbox = sandbox_directory(plugin_root, old, publisher_identity)
    sandbox.mkdir(parents=True)
    (sandbox / "state.bin").write_bytes(b"original sandbox data\n")
    relative_sources = [
        registry_path(plugin_root),
        grants_path(plugin_root),
        plugin_root / SETTINGS_FILE,
        storage.root
        / namespace.publisher_key
        / legacy_id
        / "storage-v1.sqlite",
        sandbox / "state.bin",
    ]
    atomic_write_json(
        root / "fixtures.json",
        {
            "marketplaceId": builder.root.marketplace_id,
            "legacy": {
                "id": legacy_id,
                "version": old.manifest.plugin.version,
                "sha256": old.sha256,
            },
            "sources": {
                str(path.relative_to(profile)): digest(path.read_bytes())
                for path in relative_sources
            },
            "initial": initial,
            "upgrade": upgrade,
            "successor": successor,
            "failed": failed,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--market-key", type=Path, required=True)
    args = parser.parse_args()
    main(args.directory, args.market_key)
