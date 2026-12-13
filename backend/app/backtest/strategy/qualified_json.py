"""Exact JSON encoding for qualified backtest inputs and results.

The ASCII-only encoder relies on its typed caller. Loaded parts and HTTP
results qualify their trees before encoding. The standard library remains
authoritative when the optional accelerator is unavailable.
"""

import json
from app.core.config import getenv

try:
    import orjson
except ImportError:
    orjson = None

try:
    import _candlescope_tape as _tape
except ImportError:
    _tape = None

if getattr(_tape, "TAPE_ABI", None) != 1:
    _tape = None
_frame_inputs = getattr(_tape, "frame_inputs", None)
_protocol_tree = getattr(_tape, "canonical_tree", None)
frame_digest = getattr(_tape, "frame_digest", None)
event_wire_size = getattr(_tape, "event_wire_size", None)

_ENABLED = getenv("BACKTEST_NATIVE_ENCODING_ENABLED", "1").strip() == "1"


def try_protocol_bytes(value, *, canonical: bool) -> bytes | None:
    """Encode plain trees only when orjson agrees with the wire encoder.

    No frozen container classes are accepted here. The native tree check
    excludes floats, subclasses and non-string keys. The report format
    additionally sorts keys and escapes all non-ASCII and DEL characters.
    """
    if not _ENABLED or orjson is None or _protocol_tree is None:
        return None
    if not _protocol_tree(value, None, None):
        return None
    try:
        raw = orjson.dumps(value, option=orjson.OPT_SORT_KEYS if canonical else 0)
    except orjson.JSONEncodeError:
        return None
    if canonical and (not raw.isascii() or b"" in raw):
        return None
    return raw


def try_report_part(raw):
    """Decode only parts the native parser can reproduce exactly."""
    if not _ENABLED or orjson is None or _protocol_tree is None:
        return None
    try:
        rows = orjson.loads(raw)
    except orjson.JSONDecodeError:
        return None
    # An out-of-range integer can come back from a native parser as a
    # float. Require both the exact primitive domain and a byte round trip.
    if try_protocol_bytes(rows, canonical=True) == raw.encode("utf-8"):
        return rows
    return None


def encode_ascii_tree(value):
    if _ENABLED and orjson is not None:
        try:
            return orjson.dumps(value, option=orjson.OPT_SORT_KEYS)
        except orjson.JSONEncodeError:
            # Python integers can exceed the native encoder's range.
            pass
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def try_bar_input_bytes(sequence, watermark, bar, trade, features):
    """Native frame hashing only when exact JSON primitives prove compatibility."""
    if not _ENABLED or orjson is None:
        return None
    if type(sequence) is not int or type(watermark) is not int or type(bar) is not dict:
        return None
    if not (_frame_inputs or _portable_frame_inputs)(bar, trade, features):
        return None
    try:
        encoded = orjson.dumps({"sequence": sequence, "watermark": watermark,
            "bar": bar, "trade": trade, "features": features}, option=orjson.OPT_SORT_KEYS)
    except orjson.JSONEncodeError:
        return None
    # UTF-8 and ensure_ascii=True differ for non-ASCII and U+007F.
    return encoded if encoded.isascii() and b"\x7f" not in encoded else None


def _portable_frame_inputs(bar, trade, features):
    for key, value in bar.items():
        if type(key) is not str or (value is not None and type(value) not in (str, int, bool)):
            return False
    if trade is not None:
        if type(trade) is not dict or not trade:
            return False
        for key, value in trade.items():
            if type(key) is not str or (value is not None and type(value) not in (str, int, bool)):
                return False
    if features is not None:
        if type(features) is not dict:
            return False
        for key, value in features.items():
            if type(key) is not str or type(value) is not str:
                return False
    return True


def portable_event_size(payload, sequence, timestamp, role):
    """Count the same JSON bytes when only the optional JSON wheel is present."""
    if (type(payload) is not dict or type(sequence) is not int or type(timestamp) is not int
            or type(role) is not str or not _portable_frame_inputs(payload, None, None)):
        return None
    try:
        # Sorting changes the order, never the size, of native object keys.
        encoded = orjson.dumps({"sequence": sequence, "event_time_ms": timestamp,
                                "role": role, "payload": payload})
    except orjson.JSONEncodeError:
        return None
    if encoded.isascii() and b"\x7f" not in encoded:
        return len(encoded)
    return None


def bounded_ascii_observation(value, byte_limit):
    """Fast qualification after the caller has checked the fixed schema keys.

    Restrict every dynamic value to an exact primitive first. The encoder then
    proves the 53-bit integer bound and ASCII/message bounds in native code.
    """
    if not _ENABLED or orjson is None:
        return None
    for key in ("runId", "revisionId", "phase", "inputHash"):
        if type(value[key]) is not str:
            return False
    for key in ("generation", "sequence", "eventTimeMs", "watermarkMs"):
        if type(value[key]) is not int:
            return False
    for name in ("market", "features", "accountView"):
        mapping = value[name]
        if type(mapping) is not dict or len(mapping) > 8:
            return False
        for key, item in mapping.items():
            if type(key) is not str or type(item) is not str:
                return False
    bar = value["bar"]
    for key in ("open", "high", "low", "close", "volume"):
        if type(bar[key]) is not str:
            return False
    for key in ("openTimeMs", "closeTimeMs"):
        if type(bar[key]) is not int:
            return False
    try:
        encoded = orjson.dumps(value, option=orjson.OPT_STRICT_INTEGER)
    except orjson.JSONEncodeError:
        return False
    # Each string is bounded by the entire encoding; request wrapping still
    # stays far below the SDK's 256 KiB message ceiling.
    return len(encoded) <= byte_limit and encoded.isascii() and b"\x7f" not in encoded
