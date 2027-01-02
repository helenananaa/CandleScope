"""Seal only CandleScope's two bundled runtimes. Never load plugin code."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
PREVIEW_PIN = "preview-publisher.json"


def bootstrap(runtime: Path):
    sys.path[:0] = [
        str(ROOT / "backend"),
        str(ROOT / "packages/candlescope-plugin-sdk/src"),
        str(runtime / "site-packages"),
    ]


def preview_signer(directory: Path):
    from app.plugins.trust import OFFICIAL_PUBLISHER
    from scripts.plugin_signing import SigningKey

    key = SigningKey.generate()
    with (directory / PREVIEW_PIN).open("x", encoding="utf-8") as stream:
        json.dump(key.pin(), stream)
    return key.bundle_signer(OFFICIAL_PUBLISHER)


def _policy(directory: Path, *, official: bool):
    from app.plugins.trust import BUILTINS, HOST_POLICY, OFFICIAL_PUBLISHER, PluginTrust
    from candlescope_plugin_sdk.platform_v2 import loads_strict

    doc = loads_strict(HOST_POLICY.read_bytes())
    public = directory / PREVIEW_PIN
    if public.exists():
        if official:
            raise ValueError("release packages cannot use a preview publisher")
        pin = loads_strict(public.read_bytes())
        if set(pin) != {"keyId", "publicKey"}:
            raise ValueError("invalid preview publisher pin")
        # Only this build gets this public pin. No configuration or package
        # in a running app can add it, extend its scope or change revocations.
        doc["publishers"].append(
            {
                **pin,
                "publisherId": OFFICIAL_PUBLISHER,
                "pluginIds": sorted(BUILTINS),
                "fullTrust": True,
            }
        )
    return PluginTrust(doc), doc


def _packages(directory: Path, trust):
    from app.plugins.lifecycle.bundle import verify_package
    from app.plugins.lifecycle.script_bundle import SCRIPT_BUNDLES
    from app.plugins.trust import BUILTINS, OFFICIAL_PUBLISHER
    from candlescope_plugin_sdk.platform_v2 import loads_strict

    for plugin_id in sorted(BUILTINS):
        spec = SCRIPT_BUNDLES[plugin_id]
        descriptor = directory / f"unified-{spec.exchange}.json"
        data = loads_strict(descriptor.read_bytes())
        if (
            set(data) != {"schema", "filename", "sha256", "size"}
            or data["schema"] != f"candlescope.bundled-unified-{spec.exchange}/1"
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+[.]cspkg", data["filename"])
        ):
            raise ValueError(f"invalid descriptor for {plugin_id}")
        path = directory / data["filename"]
        package = verify_package(path)
        trust.admit(package)
        manifest = package.manifest
        if (
            package.publisher_id != OFFICIAL_PUBLISHER
            or manifest.id != plugin_id
            or package.sha256 != data["sha256"]
            or package.size != data["size"]
            or manifest.trust != "full-trust"
            or manifest.host_api_version != 1
            or len(manifest.entries) != 1
            or manifest.entries[0].id != spec.entry
            or manifest.entries[0].runtime != "python-module"
            or manifest.dependencies
            or manifest.permissions
        ):
            raise ValueError(f"unexpected bundled runtime: {plugin_id}")
        yield descriptor, data, path, package


def seal_release(directory: Path):
    from app.plugins.trust import OFFICIAL_PUBLISHER, PluginTrust
    from scripts.plugin_signing import SigningKey, sign_archive

    parts = [
        os.environ.pop(f"CANDLESCOPE_PLUGIN_PUBLISHER_{k}_KEY", "")
        for k in ("ED25519", "MLDSA65")
    ]
    if not all(parts):
        raise ValueError("release requires both official plugin publisher secrets")
    key = SigningKey.load(*parts)
    host = PluginTrust.load()
    if key.pin()["keyId"] not in host.publishers:
        raise ValueError("publisher secrets do not match a host pin")
    preview, _ = _policy(directory, official=False)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".seal-") as tmp:
        replacements = []
        for descriptor, data, path, package in _packages(directory, preview):
            target = Path(tmp) / path.name
            signed = sign_archive(path, target, key, OFFICIAL_PUBLISHER)
            if signed.files != package.files:
                raise ValueError("plugin files changed while signing")
            host.admit(signed)
            data.update(sha256=signed.sha256, size=signed.size)
            new_descriptor = Path(tmp) / descriptor.name
            new_descriptor.write_text(
                json.dumps(data, indent=2) + "\n", encoding="utf-8"
            )
            replacements.extend([(target, path), (new_descriptor, descriptor)])
        for source, destination in replacements:
            os.replace(source, destination)
    (directory / PREVIEW_PIN).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("--sign-release", action="store_true")
    parser.add_argument("--official", action="store_true")
    parser.add_argument("--install-policy", type=Path)
    args = parser.parse_args()
    runtime = args.runtime.resolve(strict=True)
    bootstrap(runtime)
    directory = runtime / "plugins"
    if args.sign_release:
        seal_release(directory)
    official = (
        args.official
        or args.sign_release
        or (
            os.environ.get("GITHUB_REF_TYPE") == "tag"
            and os.environ.get("GITHUB_EVENT_NAME") == "push"
        )
    )
    trust, document = _policy(directory, official=official)
    for _, _, _, package in _packages(directory, trust):
        print(
            f"Verified {package.manifest.id} {package.manifest.version} {package.signer_id}"
        )
    if args.install_policy:
        if configured := os.environ.get("CANDLESCOPE_DESKTOP_PLUGIN_NODE_DIR"):
            from app.plugins.lifecycle.node_preparation import prepare

            source = Path(configured)
            if not source.is_absolute():
                raise ValueError("Use an absolute Node staging directory")
            ready = prepare(source / "node.exe", output=runtime.parent / "plugin-node", license_file=source / "LICENSE")
            print("Prepared restricted Node.js", ready["version"], ready["sha256"])
        # Pin in the host, not in a descriptor alongside a user-provided archive.
        args.install_policy.write_text(
            json.dumps(document, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    main()
