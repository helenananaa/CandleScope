"""One mandatory, versioned signature suite for CandleScope plugins.

Verification only. The fixed-width encodings put Ed25519 first. No component
can select an algorithm, purpose, or trust anchor on behalf of the verifier.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re

ALGORITHM = "ed25519+ml-dsa-65/v1"
PUBLIC_BYTES = 32 + 1952
SIGNATURE_BYTES = 64 + 3309
SIGNATURE_CHARS = (SIGNATURE_BYTES * 8 + 5) // 6
PURPOSES = frozenset({"index", "release", "artifact", "bundle"})
KEY_ID = re.compile(r"hybrid1:[0-9a-f]{64}")


class SignatureError(ValueError):
    """A required signature, key, or signature policy was rejected."""


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def decode(value: str, size: int) -> bytes:
    if not isinstance(value, str) or len(value) != (size * 8 + 5) // 6:
        raise SignatureError("invalid signature or public key length")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, binascii.Error) as exc:
        raise SignatureError("invalid base64url encoding") from exc
    if len(raw) != size or encode(raw) != value:
        raise SignatureError("noncanonical base64url encoding")
    return raw


def key_id(public_key: bytes) -> str:
    if not isinstance(public_key, bytes) or len(public_key) != PUBLIC_BYTES:
        raise SignatureError("expected an Ed25519 and ML-DSA-65 public key pair")
    return "hybrid1:" + hashlib.sha256(public_key).hexdigest()


def signing_input(purpose: str, identity: str, message: bytes) -> bytes:
    if purpose not in PURPOSES or not KEY_ID.fullmatch(identity):
        raise SignatureError("invalid signature domain or key ID")
    return (
        f"CandleScope.plugins\0{ALGORITHM}\0{purpose}\0{identity}\0".encode("ascii")
        + message
    )


def verify(
    public_key: bytes, identity: str, signature: str, *, purpose: str, message: bytes
) -> None:
    if key_id(public_key) != identity:
        raise SignatureError("public key does not match the required key ID")
    raw = decode(signature, SIGNATURE_BYTES)
    payload = signing_input(purpose, identity, message)
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
    except ImportError as exc:
        raise SignatureError("plugin signature verification is unavailable") from exc
    try:
        Ed25519PublicKey.from_public_bytes(public_key[:32]).verify(raw[:64], payload)
        MLDSA65PublicKey.from_public_bytes(public_key[32:]).verify(raw[64:], payload)
    except (InvalidSignature, ValueError, UnsupportedAlgorithm) as exc:
        raise SignatureError("plugin dual signature verification failed") from exc
