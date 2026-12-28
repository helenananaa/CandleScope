"""Translate plugin trust failures into marketplace contract errors."""

from __future__ import annotations

from .. import signatures
from .errors import MarketplaceError

SIGNATURE_ALGORITHM = signatures.ALGORITHM
key_id = signatures.key_id
encode_base64url = signatures.encode


def decode_base64url(value: str, *, label: str, expected_size: int) -> bytes:
    try:
        return signatures.decode(value, expected_size)
    except signatures.SignatureError as exc:
        raise MarketplaceError(
            "PLUGIN_MARKETPLACE_SIGNATURE_INVALID", f"{label}: {exc}"
        ) from exc


def validate_key_id(value: str, *, label: str) -> str:
    if not isinstance(value, str) or signatures.KEY_ID.fullmatch(value) is None:
        raise MarketplaceError(
            "PLUGIN_MARKETPLACE_KEY_INVALID",
            f"{label} must be an Ed25519 + ML-DSA-65 key identity",
        )
    return value


def verify_signature(
    *,
    purpose: str,
    public_key: bytes,
    expected_key_id: str,
    signature: str,
    message: bytes,
    label: str,
) -> None:
    validate_key_id(expected_key_id, label=f"{label}.keyId")
    if key_id(public_key) != expected_key_id:
        raise MarketplaceError(
            "PLUGIN_MARKETPLACE_KEY_MISMATCH",
            f"{label} key identity does not match its public key",
        )
    try:
        signatures.verify(
            public_key, expected_key_id, signature, purpose=purpose, message=message
        )
    except signatures.SignatureError as exc:
        raise MarketplaceError(
            "PLUGIN_MARKETPLACE_SIGNATURE_INVALID",
            f"{label} signature verification failed",
        ) from exc
