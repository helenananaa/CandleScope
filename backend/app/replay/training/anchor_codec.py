"""Bounded, versioned storage codec for immutable review actor anchors."""

from __future__ import annotations

import hashlib
import zlib
from dataclasses import dataclass

from ..storage import checkpoint_delta
from ..checkpoints import CheckpointPlan


ANCHOR_PAYLOAD_ENCODING_RAW = "RAW"
ANCHOR_PAYLOAD_ENCODING_ZLIB_V1 = "ZLIB_V1"
ANCHOR_PAYLOAD_ENCODINGS = frozenset(
    {
        ANCHOR_PAYLOAD_ENCODING_RAW,
        ANCHOR_PAYLOAD_ENCODING_ZLIB_V1,
    }
)
MAX_ANCHOR_PAYLOAD_RAW_BYTES = 512 * 1024 * 1024
ANCHOR_ZLIB_LEVEL = 6
DELTA_MAGIC = b"CSRP-REVIEW-DELTA-V1\x00"


@dataclass(frozen=True, slots=True)
class EncodedAnchorPayload:
    payload: bytes
    encoding: str
    raw_bytes: int
    stored_bytes: int
    raw_sha256: str


@dataclass(frozen=True, slots=True)
class PreparedAnchor:
    """One immutable phase candidate, usable only for its exact checkpoint."""

    raw: bytes | CheckpointPlan
    encoded: EncodedAnchorPayload | None
    planned: CheckpointPlan | None = None

    @classmethod
    def prepare(cls, checkpoint: bytes | CheckpointPlan, *, delta=None, encode=True) -> "PreparedAnchor":
        """``encode=False`` leaves any compression to the writer.

        ONE_WAY phases anchor only when the phase adds a review event, which
        the writer decides, so compressing every candidate would mostly be
        wasted. The writer then encodes exactly the bytes it verified.
        """
        if delta is not None and delta.source is checkpoint and delta.full_wire is not None:
            # A predicted full base has a compressed wire digest, unlike the
            # plain plan. The recorder checks it against the actual row.
            raw = bytes(delta.full_wire)
            # A small intervening checkpoint can delay rotation. Retain the
            # original plain digest for the actual SQL delta in that case.
            return cls(raw, encode_anchor_payload(raw) if encode else None,
                       checkpoint if isinstance(checkpoint, CheckpointPlan) else None)
        if isinstance(checkpoint, CheckpointPlan):
            return cls(checkpoint, None)
        raw = bytes(checkpoint)
        # Large tape checkpoints normally already have a compact SQL patch.
        # Decide in the writer after the immutable base has been verified.
        return cls(raw, None if not encode or len(raw) >= checkpoint_delta.MIN_BYTES
                   else encode_anchor_payload(raw))


def incremental_anchor(connection, row, *, run_id, track, raw_bytes):
    """Copy the existing logical delta, with a review-owned one-hop base.

    RAW describes the outer storage layer. The framed patch is already
    compressed. The temporary SQL base id is never dereferenced on replay.
    """
    packed = bytes(row["payload"])
    if not packed.startswith(checkpoint_delta.MAGIC):
        return None
    # ORDER BY otherwise tempts SQLite to scan older track checkpoints when
    # no review anchor exists for a new recovery base.
    base = connection.execute(
        """SELECT a.checkpoint_id, a.payload_sha256
           FROM replay_checkpoint_delta_ref r
           JOIN replay_checkpoint_base b ON b.base_id=r.base_id
           JOIN replay_review_actor_anchor a INDEXED BY idx_replay_review_anchor_digest
             ON a.adapter_session_id=b.session_id
             AND a.payload_sha256=b.payload_sha256
           WHERE r.checkpoint_id=? AND a.run_id=? AND a.track_id=? AND a.dataset_epoch=?
             AND b.session_id=? AND a.checkpoint_id<? AND a.source_sequence<=?
             AND a.virtual_time_ms<=? AND substr(a.payload,1,?)<>?
           ORDER BY a.checkpoint_id DESC LIMIT 1""",
        (row["checkpoint_id"], run_id, track["track_id"], track["dataset_epoch"],
         row["session_id"], row["checkpoint_id"], row["source_sequence"],
         track["virtual_time_ms"], len(DELTA_MAGIC), DELTA_MAGIC),
    ).fetchone()
    if base is None:
        return None
    header = int(base["checkpoint_id"]).to_bytes(8, "big") + bytes.fromhex(base["payload_sha256"][7:])
    body = header + packed
    wire = DELTA_MAGIC + hashlib.sha256(body).digest() + body
    if len(wire) + 128 >= raw_bytes:
        return None
    return EncodedAnchorPayload(wire, ANCHOR_PAYLOAD_ENCODING_RAW, raw_bytes, len(wire), row["payload_sha256"])


def _full_anchor(row):
    stored = bytes(row["payload"])
    if stored.startswith(DELTA_MAGIC):
        raise ValueError("review delta must reference a full anchor")
    encoding = row["payload_encoding"]
    size = int(row["stored_bytes"])
    if size == 0 and encoding == ANCHOR_PAYLOAD_ENCODING_RAW:
        size = len(stored)
    return decode_anchor_payload(
        stored, encoding=encoding, raw_bytes=int(row["payload_bytes"]),
        stored_bytes=size, raw_sha256=row["payload_sha256"],
    )


def resolve_anchor(connection, row):
    stored = bytes(row["payload"])
    if not stored.startswith(DELTA_MAGIC):
        return _full_anchor(row)
    if (row["payload_encoding"] != ANCHOR_PAYLOAD_ENCODING_RAW
            or len(stored) != row["stored_bytes"] or len(stored) >= row["payload_bytes"]
            or row["payload_bytes"] > MAX_ANCHOR_PAYLOAD_RAW_BYTES):
        raise ValueError("invalid review delta size or encoding")
    offset = len(DELTA_MAGIC)
    body = stored[offset + 32:]
    if hashlib.sha256(body).digest() != stored[offset:offset + 32]:
        raise ValueError("review delta checksum mismatch")
    base_id = int.from_bytes(body[:8], "big")
    if not 0 < base_id < row["checkpoint_id"]:
        raise ValueError("invalid review base id")
    base = connection.execute(
        """SELECT * FROM replay_review_actor_anchor
           WHERE run_id=? AND track_id=? AND checkpoint_id=? AND adapter_session_id=?
             AND dataset_epoch=? AND payload_sha256=? AND source_sequence<=? AND virtual_time_ms<=?""",
        (row["run_id"], row["track_id"], base_id, row["adapter_session_id"],
         row["dataset_epoch"], "sha256:" + body[8:40].hex(), row["source_sequence"], row["virtual_time_ms"]),
    ).fetchone()
    if base is None:
        raise ValueError("missing review delta base")
    decoded = checkpoint_delta.decode_patch(body[40:])
    raw = checkpoint_delta.expand(_full_anchor(base), decoded["patch"], row["payload_sha256"],
                                  plain="wire" in decoded)
    if len(raw) != row["payload_bytes"]:
        raise ValueError("review delta reconstructed size mismatch")
    return bytes(raw)


def _sha256(payload: bytes) -> str:
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _validated_positive_size(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} must be a positive integer")
    return value


def encode_anchor_payload(payload: bytes) -> EncodedAnchorPayload:
    if not isinstance(payload, bytes) or not payload:
        raise ValueError("review anchor payload must be non-empty bytes")
    if len(payload) > MAX_ANCHOR_PAYLOAD_RAW_BYTES:
        raise ValueError("review anchor payload exceeds the raw byte budget")
    # Level 6 stores about 4% more than level 9 on tape anchors and takes
    # a third of the time inside the writer transaction. Any level decodes
    # as ZLIB_V1, and the digest covers the raw bytes.
    compressed = zlib.compress(payload, level=ANCHOR_ZLIB_LEVEL)
    if len(compressed) < len(payload):
        stored = compressed
        encoding = ANCHOR_PAYLOAD_ENCODING_ZLIB_V1
    else:
        stored = payload
        encoding = ANCHOR_PAYLOAD_ENCODING_RAW
    return EncodedAnchorPayload(
        payload=stored,
        encoding=encoding,
        raw_bytes=len(payload),
        stored_bytes=len(stored),
        raw_sha256=_sha256(payload),
    )


def decode_anchor_payload(
    payload: bytes,
    *,
    encoding: str,
    raw_bytes: int,
    stored_bytes: int,
    raw_sha256: str,
) -> bytes:
    if not isinstance(payload, bytes) or not payload:
        raise ValueError("review anchor stored payload must be non-empty bytes")
    if encoding not in ANCHOR_PAYLOAD_ENCODINGS:
        raise ValueError("review anchor payload encoding is unsupported")
    expected_raw_bytes = _validated_positive_size(
        raw_bytes,
        field_name="review anchor raw byte count",
    )
    if expected_raw_bytes > MAX_ANCHOR_PAYLOAD_RAW_BYTES:
        raise ValueError("review anchor payload exceeds the raw byte budget")
    expected_stored_bytes = _validated_positive_size(
        stored_bytes,
        field_name="review anchor stored byte count",
    )
    if len(payload) != expected_stored_bytes:
        raise ValueError("review anchor stored byte count does not match")
    if (
        not isinstance(raw_sha256, str)
        or len(raw_sha256) != 71
        or not raw_sha256.startswith("sha256:")
    ):
        raise ValueError("review anchor raw checksum is invalid")

    if encoding == ANCHOR_PAYLOAD_ENCODING_RAW:
        if len(payload) != expected_raw_bytes:
            raise ValueError("raw review anchor byte count does not match")
        raw = payload
    else:
        try:
            decoder = zlib.decompressobj()
            output = bytearray()
            pending = payload
            while pending:
                remaining_budget = expected_raw_bytes + 1 - len(output)
                if remaining_budget <= 0:
                    raise ValueError(
                        "review anchor payload exceeds its declared size"
                    )
                output.extend(decoder.decompress(pending, remaining_budget))
                pending = decoder.unconsumed_tail
                if not pending:
                    break
            remaining_budget = expected_raw_bytes + 1 - len(output)
            output.extend(decoder.flush(max(1, remaining_budget)))
        except zlib.error as exc:
            raise ValueError("compressed review anchor payload is invalid") from exc
        if (
            not decoder.eof
            or decoder.unused_data
            or len(output) != expected_raw_bytes
        ):
            raise ValueError("compressed review anchor payload is invalid")
        raw = bytes(output)

    if _sha256(raw) != raw_sha256:
        raise ValueError("review anchor raw checksum does not match")
    return raw


__all__ = [
    "ANCHOR_PAYLOAD_ENCODINGS",
    "ANCHOR_PAYLOAD_ENCODING_RAW",
    "ANCHOR_PAYLOAD_ENCODING_ZLIB_V1",
    "EncodedAnchorPayload",
    "MAX_ANCHOR_PAYLOAD_RAW_BYTES",
    "decode_anchor_payload",
    "encode_anchor_payload",
    "resolve_anchor",
]
