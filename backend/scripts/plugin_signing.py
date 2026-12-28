"""Offline signing helpers. This module is excluded from the installed host."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import zipfile
from pathlib import Path
from dataclasses import dataclass

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

from app.plugins import signatures


@dataclass(frozen=True, repr=False)
class SigningKey:
    ed: Ed25519PrivateKey
    ml: MLDSA65PrivateKey

    @classmethod
    def generate(cls) -> SigningKey:
        return cls(Ed25519PrivateKey.generate(), MLDSA65PrivateKey.generate())

    @classmethod
    def load(cls, ed: str, ml: str) -> SigningKey:
        try:
            keys = [
                serialization.load_der_private_key(
                    base64.b64decode(k, validate=True), None
                )
                for k in (ed, ml)
            ]
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid plugin signing key pair") from exc
        if not isinstance(keys[0], Ed25519PrivateKey) or not isinstance(
            keys[1], MLDSA65PrivateKey
        ):
            raise ValueError("expected Ed25519 and ML-DSA-65 private keys")
        return cls(*keys)

    def private_parts(self) -> tuple[str, str]:
        def encode(key):
            return base64.b64encode(
                key.private_bytes(
                    serialization.Encoding.DER,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            ).decode("ascii")

        return encode(self.ed), encode(self.ml)

    @property
    def public(self) -> bytes:
        return (
            self.ed.public_key().public_bytes_raw()
            + self.ml.public_key().public_bytes_raw()
        )

    def pin(self) -> dict[str, str]:
        return {
            "keyId": signatures.key_id(self.public),
            "publicKey": signatures.encode(self.public),
        }

    def bundle_signer(self, publisher_id: str):
        from app.plugins.lifecycle.bundle import bundle_statement

        def sign_files(files: dict) -> dict:
            return {
                **self.pin(),
                "publisherId": publisher_id,
                **self.sign("bundle", bundle_statement(files, publisher_id)),
            }

        return sign_files

    def sign(self, purpose: str, message: bytes) -> dict[str, str]:
        identity = signatures.key_id(self.public)
        data = signatures.signing_input(purpose, identity, message)
        value = signatures.encode(self.ed.sign(data) + self.ml.sign(data))
        signatures.verify(
            self.public, identity, value, purpose=purpose, message=message
        )
        return {"algorithm": signatures.ALGORITHM, "keyId": identity, "value": value}


def sign_archive(source: Path, output: Path, key: SigningKey, publisher: str):
    """Re-envelope verified members; do not import or extract an input bundle."""
    from app.plugins.lifecycle.bundle import CHUNK, bundle_envelope, verify_package

    package = verify_package(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".sign-") as tmp:
        target = Path(tmp) / "signed.cspkg"
        with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "w") as dest:
            for name, meta in package.files.items():
                remaining = meta["size"]
                with (
                    src.open(name) as stream,
                    dest.open(zipfile.ZipInfo(name), "w") as out,
                ):
                    while block := stream.read(CHUNK):
                        remaining -= len(block)
                        if remaining < 0:
                            raise ValueError("package changed while signing")
                        out.write(block)
            dest.writestr(
                zipfile.ZipInfo("bundle.json"),
                bundle_envelope(package.files, key.bundle_signer(publisher)),
            )
        result = verify_package(target)
        if result.files != package.files or result.signer_id != key.pin()["keyId"]:
            raise ValueError("signed package verification failed")
        os.link(target, output)
        return result


def _read(path: Path) -> dict:
    from candlescope_plugin_sdk.platform_v2 import loads_strict

    with path.open("rb") as stream:
        data = loads_strict(stream.read(1024 * 1024 + 1))
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _write_new(path: Path, document: dict) -> None:
    # Never replace a key, build input, or an existing signature.
    encoded = json.dumps(document, indent=2) + "\n"
    with open(path, "x", encoding="utf-8", opener=_private_opener) as stream:
        stream.write(encoded)


def _private_opener(path, flags):
    return os.open(path, flags, 0o600)


def read_key(path: Path) -> SigningKey:
    try:
        data = _read(path)
        if (
            set(data) != {"algorithm", "ed25519", "mlDsa65"}
            or data["algorithm"] != signatures.ALGORITHM
        ):
            raise ValueError()
        return SigningKey.load(data["ed25519"], data["mlDsa65"])
    except Exception:
        # A key parser error must not echo private material.
        raise ValueError("invalid signing key file") from None


def register_commands(commands):
    gen = commands.add_parser(
        "keygen", help="create a private key file and a separate public pin"
    )
    gen.add_argument("--key", type=Path, required=True)
    gen.add_argument("--public", type=Path, required=True)
    sign = commands.add_parser("sign", help="sign a verified archive into a new file")
    sign.add_argument("package", type=Path)
    sign.add_argument("output", type=Path)
    sign.add_argument("--publisher", required=True)
    sign.add_argument("--key", type=Path, required=True)
    for action in ("sign-statement", "verify-statement"):
        sub = commands.add_parser(action)
        sub.add_argument("purpose", choices=("artifact", "release", "index"))
        sub.add_argument("statement", type=Path)
        sub.add_argument("signature", type=Path)
        sub.add_argument(
            "--key" if action == "sign-statement" else "--public",
            type=Path,
            required=True,
        )
    policy = commands.add_parser(
        "policy",
        help="create a reviewed host policy revision, never modify the running host",
    )
    policy.add_argument("source", type=Path)
    policy.add_argument("output", type=Path)
    updates = policy.add_mutually_exclusive_group(required=True)
    updates.add_argument("--add-publisher", type=Path, metavar="PUBLIC_PIN")
    updates.add_argument("--add-market", type=Path, metavar="PUBLIC_PIN")
    updates.add_argument("--revoke-key")
    updates.add_argument("--revoke-package", metavar="SHA256")
    updates.add_argument("--revoke-content", type=Path, metavar="SIGNED_BUNDLE")
    updates.add_argument("--minimum", nargs=2, metavar=("PLUGIN", "VERSION"))
    policy.add_argument("--publisher")
    policy.add_argument("--plugin-id", action="append")
    policy.add_argument("--full-trust", action="store_true")


def _change_policy(args) -> dict:
    from app.plugins.trust import PluginTrust, version_key
    from candlescope_plugin_sdk.unified.manifest import version

    doc = _read(args.source)
    current = PluginTrust(doc)
    if args.add_publisher or args.add_market:
        pin = _read(args.add_publisher or args.add_market)
        if set(pin) != {"keyId", "publicKey"} or pin["keyId"] in current.revoked_keys:
            raise ValueError("invalid or revoked public pin")
        if args.add_market:
            doc["marketKeys"].append(pin)
        else:
            doc["publishers"].append(
                {
                    **pin,
                    "publisherId": args.publisher,
                    "pluginIds": args.plugin_id,
                    "fullTrust": args.full_trust,
                }
            )
    elif args.revoke_key:
        doc["revokedKeyIds"].append(args.revoke_key)
    elif args.revoke_package:
        doc["revokedPackages"].append(args.revoke_package)
    elif args.revoke_content:
        from app.plugins.lifecycle.bundle import verify_package

        digest = verify_package(args.revoke_content).content_sha256
        if not digest:
            raise ValueError("revoking signed content requires a signed bundle")
        doc["revokedPackages"].append(digest)
    else:
        pid, floor = args.minimum
        if version_key(
            version(floor, "minimumVersion")
        ) <= current.minimum_versions.get(pid, ()):
            raise ValueError("minimum version must increase")
        doc["minimumVersions"][pid] = floor
    doc["revision"] += 1
    revised = PluginTrust(doc)
    _write_new(args.output, doc)
    return {"revision": revised.revision}


def run_command(args):
    if args.command == "keygen":
        if args.public.exists() or args.key.resolve() == args.public.resolve():
            raise ValueError("choose separate new private and public key files")
        key = SigningKey.generate()
        ed, ml = key.private_parts()
        _write_new(
            args.key, {"algorithm": signatures.ALGORITHM, "ed25519": ed, "mlDsa65": ml}
        )
        _write_new(args.public, key.pin())
        return {"keyId": key.pin()["keyId"]}
    if args.command == "policy":
        return _change_policy(args)
    if args.command == "sign":
        return sign_archive(
            args.package, args.output, read_key(args.key), args.publisher
        ).review()

    from candlescope_plugin_sdk.platform_v2 import (
        JsonLimits,
        canonical_dumps,
        loads_strict,
    )

    limits = JsonLimits(
        max_message_bytes=8 * 1024 * 1024,
        max_string_bytes=2 * 1024 * 1024,
        max_depth=48,
        max_container_items=100_000,
    )
    with args.statement.open("rb") as stream:
        body = loads_strict(stream.read(limits.max_message_bytes + 1), limits=limits)
    if not isinstance(body, dict) or "signature" in body:
        raise ValueError("provide the unsigned statement object")
    message = canonical_dumps(body, limits=limits).encode("utf-8")
    if args.command == "sign-statement":
        sig = read_key(args.key).sign(args.purpose, message)
        _write_new(args.signature, sig)
    else:
        pin, sig = _read(args.public), _read(args.signature)
        if (
            set(pin) != {"keyId", "publicKey"}
            or set(sig) != {"algorithm", "keyId", "value"}
            or sig["algorithm"] != signatures.ALGORITHM
            or sig["keyId"] != pin["keyId"]
        ):
            raise ValueError("invalid statement signature or key pin")
        signatures.verify(
            signatures.decode(pin["publicKey"], signatures.PUBLIC_BYTES),
            pin["keyId"],
            sig["value"],
            purpose=args.purpose,
            message=message,
        )
    return {"keyId": sig["keyId"], "purpose": args.purpose}
