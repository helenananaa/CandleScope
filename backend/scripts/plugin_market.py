"""Offline publication tools. A publisher proposes a release, a curator appends it.

These commands never change a host policy, install a package or fetch a URL.
Both roles use the existing dual-signature format and the host's index parser.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
import re
import zipfile

from candlescope_plugin_sdk.platform_v2 import JsonLimits, canonical_dumps, canonical_sha256, loads_strict

from app.plugins.lifecycle.bundle import BUNDLE_SCHEMA, verify_package
from app.plugins.marketplace import models
from scripts.plugin_signing import read_key

COMMANDS = {"market-root", "market-release", "market-index", "market-verify", "market-site"}
PROPOSAL = "candlescope.marketplace-proposal/1"
SBOM = "sbom/cyclonedx.json"


def register_commands(commands):
    root = commands.add_parser("market-root", help="describe a market using a public pin, without trusting it")
    root.add_argument("--market-id", required=True)
    root.add_argument("--index-url", required=True)
    root.add_argument("--public", type=Path, required=True)
    root.add_argument("--offline-only", action="store_true", help="require local index and package imports")
    release = commands.add_parser("market-release", help="sign a proposal for a signed unified package with a CycloneDX SBOM")
    release.add_argument("package", type=Path)
    release.add_argument("--url", required=True)
    release.add_argument("--display-name", required=True)
    index = commands.add_parser("market-index", help="append approved proposals or revocations and sign a new index")
    index.add_argument("--previous", type=Path)
    index.add_argument("--days", type=int, default=30)
    index.add_argument("--add", nargs=4, action="append", default=[],
                       metavar=("PROPOSAL", "PLUGIN_ID", "PUBLISHER_ID", "FINGERPRINT"))
    index.add_argument("--revoke-release", action="append", default=[], metavar="SHA256")
    index.add_argument("--reason", default="WITHDRAWN")
    verify = commands.add_parser("market-verify", help="check an index against a supplied root, without granting access")
    verify.add_argument("index", type=Path)
    site = commands.add_parser("market-site", help="assemble an offline copy of a verified static repository")
    history = site.add_mutually_exclusive_group(required=True)
    history.add_argument("--index", type=Path, action="append", help="one index per sequence in order")
    history.add_argument("--index-directory", type=Path, help="directory containing 1.json through N.json")
    site.add_argument("--artifacts", type=Path, required=True)
    site.add_argument("--output", type=Path, required=True)
    for command in (index, verify, site):
        command.add_argument("--roots", type=Path, required=True)
        command.add_argument("--market-id", required=True)
    for command in (release, index):
        command.add_argument("--key", type=Path, required=True)
    for command in (root, release, index):
        command.add_argument("--output", type=Path, required=True)


def _bytes(value):
    return canonical_dumps(value).encode("utf-8")


def _read(path: Path, maximum=models.MAX_INDEX_BYTES):
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError("marketplace input too large")
    return data


def _write(path, data):
    # Canonical signed JSON has no trailing newline, including on Windows.
    with path.open("xb") as stream:
        stream.write(data)


def _digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _utc(now):
    return now.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _inventory(package, path):
    from app.plugins.marketplace.service import PluginMarketplaceService

    part = package.files.get(SBOM)
    if not part or part["size"] > 1024 * 1024:
        raise ValueError("a signed sbom/cyclonedx.json is required")
    try:
        with zipfile.ZipFile(path) as archive, archive.open(SBOM) as stream:
            raw = stream.read(part["size"] + 1)
    except (KeyError, zipfile.BadZipFile) as error:
        raise ValueError("cannot read signed SBOM") from error
    if _digest(raw) != part["sha256"]:
        raise ValueError("SBOM changed after verification")
    doc = loads_strict(raw)
    try:
        app = doc["metadata"]["component"]
        if (doc["bomFormat"] != "CycloneDX" or app["name"] != package.manifest.id
                or app["version"] != package.manifest.version or not isinstance(doc["components"], list)):
            raise ValueError("SBOM identity does not match the signed manifest")
        license_of = PluginMarketplaceService._license_expression
        components = [
            {"name": re.sub(r"[-_.]+", "-", item["name"]).lower(), "version": item["version"],
             "licenseExpression": license_of(item["licenses"], "SBOM component")}
            for item in doc["components"]
        ]
        return license_of(app["licenses"], "SBOM application"), sorted(
            components, key=lambda item: (item["name"], item["version"])
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("invalid CycloneDX inventory") from error


def _append(releases, statement, signature):
    previous = releases[-1]["transparency"]["recordSha256"] if releases else models.ZERO_SHA256
    record = {
        "logIndex": len(releases) + 1, "previousRecordSha256": previous,
        "leafSha256": canonical_sha256({"statement": statement, "signature": signature}),
    }
    releases.append({**statement, "signature": signature,
                     "transparency": {**record, "recordSha256": canonical_sha256(record)}})


def _release(args, now):
    from app.plugins.lifecycle.runtime import UnifiedRuntime

    package = verify_package(args.package)
    key = read_key(args.key)
    if package.signer_id != key.pin()["keyId"]:
        raise ValueError("release must be signed by the package publisher")
    UnifiedRuntime.validate_marketplace_scope(package.manifest)
    license_expression, dependencies = _inventory(package, args.package)
    sums = f"{package.sha256[7:]}  {args.package.name}\n"
    publisher = {"publisherId": package.publisher_id, "displayName": args.display_name,
                 "status": "active", **key.pin()}
    statement = {
        "pluginId": package.manifest.id, "version": package.manifest.version,
        "publisherId": package.publisher_id, "publishedAt": _utc(now),
        "artifact": {"fileName": args.package.name, "url": args.url, "packageFormat": BUNDLE_SCHEMA,
                     "size": package.size, "sha256": package.sha256,
                     "manifestSha256": package.files["manifest.json"]["sha256"],
                     "sbomSha256": package.files[SBOM]["sha256"]},
        "licenseExpression": license_expression, "dependencies": dependencies,
        "sha256Sums": sums, "sha256SumsSha256": _digest(sums.encode("utf-8")),
    }
    sig = key.sign("release", _bytes(statement))
    single = []
    _append(single, statement, sig)
    models._release(single[0], 0, publishers={package.publisher_id: models._publisher(publisher, 0)},
                    source_origin=models._origin(args.url, "artifact"), generated_at=now)
    _write(args.output, _bytes({"schema": PROPOSAL, "publisher": publisher, "statement": statement, "signature": sig}))
    return {"publisherId": package.publisher_id, "fingerprint": package.signer_id,
            "pluginId": package.manifest.id, "version": package.manifest.version, "packageSha256": package.sha256}


def _index(args, root, now):
    from app.plugins.marketplace.service import PluginMarketplaceService

    key = read_key(args.key)
    if root.key_id != key.pin()["keyId"] or not root.enabled:
        raise ValueError("marketplace key does not match the enabled root")
    if len(args.add) > models.MAX_RELEASES or len(args.revoke_release) > models.MAX_REVOCATIONS:
        raise ValueError("too many marketplace changes")
    if not 1 <= args.days <= models.MAX_INDEX_LIFETIME.days:
        raise ValueError("invalid marketplace validity period")
    previous = None
    old = {}
    remaining = models.MAX_INDEX_BYTES
    if args.previous:
        raw = _read(args.previous)
        remaining -= len(raw)
        previous = models.verify_marketplace_index(raw, root=root, allow_expired=True, now=now)
        if previous.schema_version != models.INDEX_SCHEMA_VERSION:
            raise ValueError("this tool appends single-artifact indexes only")
        old = loads_strict(raw, limits=models._JSON_LIMITS)
    publishers = {p["publisherId"]: p for p in old.get("publishers", [])}
    releases = old.get("releases", [])
    revocations = old.get("revocations", [])
    if (len(releases) + len(args.add) > models.MAX_RELEASES
            or len(revocations) + len(args.revoke_release) > models.MAX_REVOCATIONS):
        raise ValueError("too many marketplace entries")
    for path, plugin_id, publisher_id, fingerprint in args.add:
        # Publisher pins can repeat across proposals. Charge the retained
        # records, not repeated copies of an existing public key.
        proposal = loads_strict(_read(Path(path), 1024 * 1024), limits=JsonLimits(max_message_bytes=1024 * 1024))
        if (not isinstance(proposal, dict) or set(proposal) != {"schema", "publisher", "statement", "signature"}
                or proposal["schema"] != PROPOSAL or not isinstance(proposal["publisher"], dict)
                or not isinstance(proposal["statement"], dict)):
            raise ValueError("invalid release proposal")
        p, statement = proposal["publisher"], proposal["statement"]
        if publisher_id not in publishers:
            remaining -= len(_bytes(p))
        if (p.get("publisherId") != publisher_id or p.get("keyId") != fingerprint
                or statement.get("publisherId") != publisher_id or statement.get("pluginId") != plugin_id
                or publishers.setdefault(publisher_id, p) != p
                or not isinstance(statement.get("artifact"), dict)
                or not isinstance(statement["artifact"].get("sha256"), str)
                or statement["artifact"].get("packageFormat") != BUNDLE_SCHEMA
                or set(statement) & {"signature", "transparency"}):
            raise ValueError("proposal does not match reviewed plugin and publisher")
        _append(releases, statement, proposal["signature"])
        remaining -= len(_bytes(releases[-1]))
        if remaining < 0:
            raise ValueError("marketplace index too large")
    digests = {release["artifact"]["sha256"] for release in releases}
    revoked = {r["subject"] for r in revocations if r["scope"] == "release"}
    for digest in args.revoke_release:
        if digest not in digests or digest in revoked:
            raise ValueError("the release digest must exist and must not be revoked already")
        revoked.add(digest)
        revocations.append({"scope": "release", "subject": digest, "reasonCode": args.reason, "effectiveAt": _utc(now)})
    body = {
        "schemaVersion": models.INDEX_SCHEMA_VERSION,
        "marketplace": {
            "id": root.marketplace_id, "sourceOrigin": root.source_origin,
            "sequence": previous.sequence + 1 if previous else 1,
            "previousIndexSha256": previous.index_sha256 if previous else None,
            "generatedAt": _utc(now), "expiresAt": _utc(now + timedelta(days=args.days)),
            "transparencyHeadSha256": releases[-1]["transparency"]["recordSha256"] if releases else models.ZERO_SHA256,
        },
        "publishers": [publishers[k] for k in sorted(publishers)], "releases": releases,
        "revocations": sorted(revocations, key=lambda v: (v["scope"], v["subject"], v["effectiveAt"])),
    }
    data = _bytes({**body, "signature": key.sign("index", _bytes(body))})
    verified = models.verify_marketplace_index(data, root=root, now=now)
    PluginMarketplaceService._assert_index_update(previous, verified)
    _write(args.output, data)
    return verified


def run_command(args):
    now = datetime.now(UTC).replace(microsecond=0)
    if args.command == "market-release":
        return _release(args, now)
    if args.command == "market-root":
        pin = loads_strict(_read(args.public, models.MAX_ROOTS_BYTES))
        if not isinstance(pin, dict) or set(pin) != {"keyId", "publicKey"}:
            raise ValueError("market-root requires a public pin")
        data = _bytes({"schemaVersion": models.ROOTS_SCHEMA_VERSION, "marketplaces": [
            {"marketplaceId": args.market_id, "indexUrl": args.index_url, "enabled": True,
             **({"offlineOnly": True} if args.offline_only else {}), **pin}
        ]})
        root, = models.load_marketplace_roots_bytes(data)
        _write(args.output, data)
        return root.to_public_wire()
    roots = models.load_marketplace_roots_bytes(_read(args.roots, models.MAX_ROOTS_BYTES))
    root = next((r for r in roots if r.marketplace_id == args.market_id), None)
    if root is None:
        raise ValueError("unknown marketplace root")
    if args.command == "market-site":
        from scripts.plugin_market_site import assemble

        return assemble(args, root, now)
    if args.command == "market-index":
        index = _index(args, root, now)
    else:
        index = models.verify_marketplace_index(_read(args.index), root=root, now=now)
    return {"marketplaceId": index.marketplace_id, "sequence": index.sequence, "indexSha256": index.index_sha256,
            "releases": len(index.releases), "revocations": len(index.revocations), "expiresAt": index.expires_at}
