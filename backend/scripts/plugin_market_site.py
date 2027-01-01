"""Assemble a static repository from a complete, separately signed release history."""
from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from app.plugins.lifecycle.bundle import BUNDLE_SCHEMA, verify_package
from app.plugins.lifecycle.paths import is_link
from app.plugins.marketplace import models
from app.plugins.marketplace.history import MAX_HISTORY_BYTES, MAX_HISTORY_FILES, filename
from app.plugins.marketplace.service import MAX_REMOTE_ARTIFACT_BYTES, PluginMarketplaceService
from scripts.plugin_market import _digest, _read, _write


def _relative(url, root):
    base, target = urlsplit(root.index_url), urlsplit(url)
    prefix = base.path.rpartition("/")[0] + "/"
    if (base.scheme != target.scheme or target.netloc != base.netloc or target.query or target.fragment
            or not target.path.startswith(prefix)):
        raise ValueError("repository files must be under the pinned index directory")
    parts = target.path[len(prefix):].split("/")
    if any(not re.fullmatch(r"[a-zA-Z0-9][-A-Za-z0-9_.]{0,155}", p) or p.endswith(".")
           or p.split(".")[0].lower() in {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                                         *(f"lpt{i}" for i in range(1, 10))} for p in parts):
        raise ValueError("use portable static repository paths without query parameters")
    return Path(*parts)


def _copy(source, destination, release, artifact, publisher):
    if (is_link(source) or not source.is_file() or artifact.package_format != BUNDLE_SCHEMA
            or artifact.size > MAX_REMOTE_ARTIFACT_BYTES or source.stat().st_size != artifact.size):
        raise ValueError("expected a bounded unified package for each published file")
    destination.parent.mkdir(exist_ok=True, parents=True)
    with source.open("rb") as stream, destination.open("xb") as output:
        shutil.copyfileobj(stream, output, 1024 * 1024)
    package = verify_package(destination)
    if ((package.manifest.id, package.manifest.version) != release.identity
            or (package.sha256, package.size) != (artifact.sha256, artifact.size)
            or package.publisher_id != publisher.publisher_id or package.signer_id != publisher.key_id):
        raise ValueError("package does not match the reviewed release or publisher")
    with zipfile.ZipFile(destination) as archive:
        if _digest(archive.read("manifest.json")) != artifact.manifest_sha256:
            raise ValueError("package manifest differs from signed index")
        with archive.open("sbom/cyclonedx.json") as data:
            if "sha256:" + hashlib.file_digest(data, "sha256").hexdigest() != artifact.sbom_sha256:
                raise ValueError("package SBOM differs from signed index")


def assemble(args, root, now):
    if root.offline_only or not 1 <= len(args.index) <= MAX_HISTORY_FILES + 1:
        raise ValueError("choose an online root and provide a complete bounded index history")
    target = args.output.absolute()
    if target.exists() or is_link(target) or not target.parent.is_dir() or is_link(args.artifacts):
        raise ValueError("choose a new site path and a regular artifacts directory")
    base = target.parent.resolve(strict=True)
    target = base / target.name
    if target.resolve() != target or target.exists():
        raise ValueError("site destination must be new")
    head = _relative(root.index_url, root)
    with tempfile.TemporaryDirectory(prefix=".site-", dir=base) as folder:
        stage = Path(folder) / "public"
        (stage / "history").mkdir(parents=True)
        latest, remaining = None, MAX_HISTORY_BYTES
        for i, path in enumerate(args.index, 1):
            prior = i < len(args.index)
            raw = _read(path)
            if prior:
                remaining -= len(raw)
                if remaining < 0:
                    raise ValueError("history exceeds the cold start byte budget")
            item = models.verify_marketplace_index(raw, root=root, allow_expired=prior, now=now)
            PluginMarketplaceService._assert_index_update(latest, item)
            if item.sequence != i:
                raise ValueError("expected an unbroken index history starting at one")
            _write(stage / filename(item.index_sha256), raw)
            latest = item
        count = 0
        issued = set()
        for release in latest.releases:
            if latest.is_revoked(release, now=now):
                continue
            publisher = latest.publisher_by_id()[release.publisher_id]
            for artifact in release.artifacts:
                dest = _relative(artifact.url, root)
                if (dest.name != artifact.file_name or dest.suffix.lower() != ".cspkg"
                        or dest.parts[0].lower() == "history" or str(dest).casefold() in issued):
                    raise ValueError("use one distinct public URL per artifact")
                issued.add(str(dest).casefold())
                _copy(args.artifacts / dest.name, stage / dest, release, artifact, publisher)
                count += 1
        _write(stage / head, latest.canonical_bytes)
        if (is_link(target) or is_link(stage) or target.exists() or target.resolve().parent != base
                or stage.resolve(strict=True).parent.parent != base):
            raise ValueError("repository destination changed")
        stage.rename(target)
    return {"marketplaceId": root.marketplace_id, "indexSha256": latest.index_sha256,
            "sequence": latest.sequence, "artifacts": count, "published": False}
