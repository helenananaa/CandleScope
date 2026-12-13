"""Bound the work of a single JSON encoding pass over a large result."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator

from .identity import canonical_json
from .strategy.qualified_json import try_protocol_bytes

_ROWS = 512


def _encode(value, *, canonical: bool) -> bytes:
    raw = try_protocol_bytes(value, canonical=canonical)
    if raw is not None:
        return raw
    if canonical:
        return canonical_json(value).encode("utf-8")
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _pieces(payload: dict, *, canonical: bool) -> Iterator[bytes]:
    """Chart hashes sort keys. The HTTP body preserves insertion order."""
    yield b"{"
    for i, key in enumerate(sorted(payload) if canonical else payload):
        if i:
            yield b","
        yield _encode(key, canonical=canonical)
        yield b":"
        value = payload[key]
        if type(value) is not list or len(value) <= _ROWS:
            yield _encode(value, canonical=canonical)
            continue
        yield b"["
        for index in range(0, len(value), _ROWS):
            if index:
                yield b","
            yield _encode(value[index:index + _ROWS], canonical=canonical)[1:-1]
        yield b"]"
    yield b"}"


def chart_digest(payload: dict) -> str:
    digest = hashlib.sha256()
    for piece in _pieces(payload, canonical=True):
        digest.update(piece)
    return "sha256:" + digest.hexdigest()


def result_body(payload: dict) -> bytes:
    """Encode the JSON-ready payload in the synchronous route worker."""
    return b"".join(_pieces(payload, canonical=False))
