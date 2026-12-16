"""One exact encoding of the fills and ledger for the three result hashes."""

import hashlib
from decimal import Decimal

from app.core.config import getenv
from app.market_dataset.snapshot import canonical_json, sha256_hex

try:
    import orjson
except ImportError:
    orjson = None
try:
    import _candlescope_tape as _native
except ImportError:
    _native = None

_tree = (getattr(_native, "canonical_tree", None)
         if getattr(_native, "TAPE_ABI", None) == 1
         and getenv("BACKTEST_NATIVE_ENCODING_ENABLED", "1").strip() == "1" else None)


record_fields = getattr(_native, "record_fields", None) if _tree is not None else None


def canonical_bytes(value):
    """``canonical_json(value)`` as UTF-8, or None when the native encoder may differ.

    Only plain JSON and exact Decimals. The market dataset's reference
    encoder renders Decimal through str and escapes every non-ASCII byte.
    """
    if (orjson is None or _tree is None or type(value) not in (list, dict)
            or not _tree(value, Decimal, Decimal)):
        return None
    try:
        raw = orjson.dumps(value, default=str, option=orjson.OPT_SORT_KEYS)
    except orjson.JSONEncodeError:
        return None
    return raw if raw.isascii() and b"\x7f" not in raw else None


def financial_hash(value):
    raw = canonical_bytes(value)
    return sha256_hex(value) if raw is None else hashlib.sha256(raw).hexdigest()


def result_hashes(fills, ledger, identity, *, fill_hash=None):
    """Keep custom inner-kernel fill hashes and the complete outer report."""
    fill_wire = canonical_bytes(fills)
    ledger_wire = canonical_bytes(ledger)
    if fill_wire is None or ledger_wire is None:
        return (
            sha256_hex(fills) if fill_hash is None else fill_hash, sha256_hex(ledger),
            sha256_hex({**identity, "fills": fills, "ledger": ledger}),
        )
    digest = hashlib.sha256(b"{")
    fields = {key: canonical_json(value).encode("utf-8") for key, value in identity.items()}
    fields.update(fills=fill_wire, ledger=ledger_wire)
    for i, key in enumerate(sorted(fields)):
        if i:
            digest.update(b",")
        digest.update(canonical_json(key).encode("utf-8"))
        digest.update(b":")
        digest.update(fields[key])
    digest.update(b"}")
    return (
        hashlib.sha256(fill_wire).hexdigest() if fill_hash is None else fill_hash,
        hashlib.sha256(ledger_wire).hexdigest(), digest.hexdigest(),
    )
