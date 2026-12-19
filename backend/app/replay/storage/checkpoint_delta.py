"""SQLite-owned checkpoint deltas against independently retained full bases.

The actor and exported review anchors still exchange self-contained v1 bytes.
No delta depends on another delta; bases and references share the write transaction.
"""

import hashlib
import json
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock

from ..canonical import _shared_list_prefix, canonical_json_bytes
from ..checkpoints import (
    CHECKPOINT_COMPRESSION_MIN_BYTES, CHECKPOINT_SCHEMA_VERSION, CHECKPOINT_ZLIB_MAGIC,
    CHECKPOINT_MAX_RAW_BYTES, CheckpointCodec, CheckpointError, CheckpointPlan, _OwnedCheckpoint,
)
from ..immutable_json import FrozenList, freeze

MAGIC = b"CSRP-SQL-DELTA-V1\x00"
BASE_INTERVAL = 16
MIN_BYTES = 8192
BASE_CACHE_MAX_ENTRIES = 8
# How far into a list a shift ("s") patch looks for the new first item.
SHIFT_SCAN = 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS replay_checkpoint_base (
    base_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES replay_session(session_id) ON DELETE CASCADE,
    payload BLOB NOT NULL,
    payload_sha256 TEXT NOT NULL,
    uses INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_replay_checkpoint_base_session
ON replay_checkpoint_base(session_id, base_id DESC);
CREATE TABLE IF NOT EXISTS replay_checkpoint_delta_ref (
    checkpoint_id INTEGER PRIMARY KEY REFERENCES replay_checkpoint(checkpoint_id) ON DELETE CASCADE,
    base_id INTEGER NOT NULL REFERENCES replay_checkpoint_base(base_id)
        DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX IF NOT EXISTS idx_replay_checkpoint_delta_base
ON replay_checkpoint_delta_ref(base_id);
"""


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


# A small disposable cache. Keys include exact bytes, so corruption or rolled-back
# base-id reuse never substitutes a different base. Large bases use the normal path.
_base_cache = OrderedDict()
_base_lock = Lock()


def _logical(payload):
    if type(payload) is _OwnedCheckpoint and payload.schema == CHECKPOINT_SCHEMA_VERSION:
        return payload.payload
    return freeze(CheckpointCodec().decode(payload))


def _remember_base(payload, value):
    # Bound by raw JSON, not compressed wire size. Imported compressed bases
    # have no trusted raw-size receipt and are deliberately not retained.
    raw_size = payload.raw_size if type(payload) is _OwnedCheckpoint else (
        None if payload.startswith(CHECKPOINT_ZLIB_MAGIC) else len(payload)
    )
    if raw_size is None or raw_size > 4 * 1024 * 1024:
        return
    key = digest(payload)
    with _base_lock:
        _base_cache[key] = (payload, value)
        _base_cache.move_to_end(key)
        while len(_base_cache) > BASE_CACHE_MAX_ENTRIES:
            _base_cache.popitem(last=False)


def _base_value(payload, *, verified_digest=None):
    key = verified_digest if verified_digest is not None else digest(payload)
    with _base_lock:
        cached = _base_cache.get(key)
        if cached is not None and cached[0] == payload:
            _base_cache.move_to_end(key)
            return cached[1]
    value = _logical(payload)
    _remember_base(payload, value)
    return value


def difference(base, value):
    if base is value or (type(base) is type(value) and not isinstance(base, (dict, list)) and base == value):
        return None
    if isinstance(base, dict) and isinstance(value, dict):
        changed = {}
        additions = 0
        for key, item in value.items():
            if key not in base:
                additions += 1
                changed[key] = ["=", item]
                continue
            prior = base[key]
            if prior is item:
                continue
            patch = difference(prior, item)
            if patch is not None:
                changed[key] = patch
        removed = [] if len(value) == len(base) + additions else sorted(base.keys() - value.keys())
        return ["d", removed, changed] if removed or changed else None
    if isinstance(base, list) and isinstance(value, list):
        if value and base and base[0] is not value[0] and base[0] != value[0]:
            # A sliding window drops rows from the front. Diff the rest after
            # the drop instead of rewriting every row by position.
            first = value[0]
            for drop in range(1, min(len(base), SHIFT_SCAN + 1)):
                if base[drop] is first or base[drop] == first:
                    return ["s", drop, difference(base[drop:], value)]
        common = min(len(base), len(value))
        changed = {}
        start = 0
        if (common >= 32 and _shared_list_prefix is not None
                and type(base) in (list, FrozenList) and type(value) in (list, FrozenList)):
            start = _shared_list_prefix(base, value)
        for i in range(start, common):
            # Closed candles and ledger rows are shared immutable objects.
            # Avoid a recursive comparison for every retained row.
            if base[i] is value[i]:
                continue
            patch = difference(base[i], value[i])
            if patch is not None:
                changed[str(i)] = patch
        return ["l", common, changed, value[common:]] if changed or len(base) != len(value) else None
    return ["=", value]


def apply(base, patch):
    if patch is None:
        return base
    if not isinstance(patch, list) or not patch:
        raise CheckpointError("invalid checkpoint delta")
    if patch[0] == "=" and len(patch) == 2:
        return patch[1]
    if patch[0] == "d" and len(patch) == 3 and isinstance(base, dict):
        result = dict(base)
        for key in patch[1]:
            del result[key]
        for key, item in patch[2].items():
            result[key] = apply(base.get(key), item)
        return result
    if patch[0] == "s" and len(patch) == 3 and isinstance(base, list):
        drop = patch[1]
        if type(drop) is not int or not 0 < drop <= len(base):
            raise CheckpointError("invalid checkpoint delta shift")
        return apply(base[drop:], patch[2])
    if patch[0] == "l" and len(patch) == 4 and isinstance(base, list):
        length = patch[1]
        if not isinstance(length, int) or not 0 <= length <= len(base):
            raise CheckpointError("invalid checkpoint delta list length")
        result = base[:length]
        for index, item in patch[2].items():
            index = int(index)
            if not 0 <= index < length:
                raise CheckpointError("invalid checkpoint delta offset")
            result[index] = apply(base[index], item)
        return result + patch[3]
    raise CheckpointError("invalid checkpoint delta operation")


def _pack_delta(base_id, logical_base, payload):
    planned = isinstance(payload, CheckpointPlan)
    patch = difference(logical_base, payload.payload if planned else _logical(payload))
    envelope = {"base_id": base_id, "patch": patch}
    if planned:
        envelope["wire"] = "plain-v1"
    return MAGIC + zlib.compress(canonical_json_bytes(envelope), 1)


@dataclass(frozen=True, slots=True)
class PreparedDelta:
    """A speculative patch, never authoritative for the durable base or its use count."""

    source: bytes | CheckpointPlan
    base_id: int
    logical_base: object
    packed: bytes | None = None
    full_wire: bytes | None = None


def read_delta_basis(connection, session_id):
    row = connection.execute(
        "SELECT base_id,uses,payload_sha256 FROM replay_checkpoint_base "
        "WHERE session_id=? ORDER BY base_id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is None or row["uses"] >= BASE_INTERVAL:
        return (0, BASE_INTERVAL, None)
    # Only speculate with a bounded immutable receipt, not a second decode
    # of an imported or cold base. The writer still verifies the DB checksum.
    with _base_lock:
        cached = _base_cache.get(row["payload_sha256"])
    if cached is None:
        return None
    return (row["base_id"], row["uses"], cached[1])


def prepare_delta(payload, basis, ordinal):
    if (basis is None or len(payload) < MIN_BYTES
            or type(payload) not in (CheckpointPlan, _OwnedCheckpoint)):
        return None
    if payload.raw_size > 2 * 1024 * 1024:
        return None
    base_id, uses, logical = basis
    # Small checkpoints can shift the rollover. This estimate only schedules
    # compression. New base IDs and actual rotation remain writer decisions.
    if uses + ordinal == BASE_INTERVAL:
        wire = payload.full() if isinstance(payload, CheckpointPlan) else payload
        return PreparedDelta(payload, base_id, logical, full_wire=wire)
    if uses + ordinal > BASE_INTERVAL:
        return None
    packed = _pack_delta(base_id, logical, payload)
    return PreparedDelta(payload, base_id, logical, packed=packed)


class CheckpointBatch:
    """Verified bases owned by one serialized multi-phase write attempt."""

    def __init__(self):
        self.sessions = set()
        self.bases = {}
        self.uses = {}

    def reset(self):
        self.sessions.clear()
        self.bases.clear()
        self.uses.clear()

    def flush(self, connection):
        connection.executemany(
            "UPDATE replay_checkpoint_base SET uses=? WHERE base_id=?",
            ((count, base_id) for base_id, count in self.uses.items()),
        )


def compact(connection, session_id, payload, *, batch=None, prepared=None):
    planned = isinstance(payload, CheckpointPlan)

    def full():
        if prepared is not None and prepared.source is payload and prepared.full_wire is not None:
            return prepared.full_wire
        return payload.full() if planned else payload

    if len(payload) < MIN_BYTES:
        return full(), None
    cached = batch.bases.get(session_id) if batch is not None else None
    if cached is None:
        base = connection.execute(
            "SELECT * FROM replay_checkpoint_base WHERE session_id=? ORDER BY base_id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        uses = BASE_INTERVAL if base is None else int(base["uses"])
        if uses < BASE_INTERVAL:
            base_id = int(base["base_id"])
            raw_base = bytes(base["payload"])
            if digest(raw_base) != base["payload_sha256"]:
                # Never cache or reference a corrupt base, even for a single phase.
                connection.execute("UPDATE replay_checkpoint_base SET uses=? WHERE base_id=?", (BASE_INTERVAL, base_id))
                return full(), None
            logical_base = _base_value(raw_base, verified_digest=base["payload_sha256"])
    else:
        base_id, uses, logical_base = cached
    if uses >= BASE_INTERVAL:
        wire = full()
        cursor = connection.execute(
            "INSERT INTO replay_checkpoint_base(session_id,payload,payload_sha256,uses) VALUES (?,?,?,1)",
            (session_id, wire, digest(wire)),
        )
        logical_base = _logical(wire)
        _remember_base(wire, logical_base)
        if batch is not None:
            batch.bases[session_id] = (cursor.lastrowid, 1, logical_base)
        return wire, None
    if (prepared is not None and prepared.source is payload and prepared.base_id == base_id
            and prepared.logical_base is logical_base and prepared.packed is not None):
        packed = prepared.packed
    else:
        packed = _pack_delta(base_id, logical_base, payload)
    if batch is None:
        connection.execute("UPDATE replay_checkpoint_base SET uses=uses+1 WHERE base_id=?", (base_id,))
    else:
        batch.bases[session_id] = (base_id, uses + 1, logical_base)
        batch.uses[base_id] = uses + 1
    # Include a margin for the reference row and SQLite overhead.
    if len(packed) + 128 >= (len(payload) // 8 if planned else len(payload)):
        return full(), None
    return packed, base_id


def decode_patch(payload):
    if not payload.startswith(MAGIC):
        raise CheckpointError("invalid checkpoint delta header")
    decoded = json.loads(CheckpointCodec._decode_wire(CHECKPOINT_ZLIB_MAGIC + payload[len(MAGIC):]))
    if not isinstance(decoded, dict) or not (
        set(decoded) == {"base_id", "patch"} or
        (set(decoded) == {"base_id", "patch", "wire"} and decoded["wire"] == "plain-v1")
    ):
        raise CheckpointError("invalid checkpoint delta envelope")
    return decoded


def expand(base, patch, expected_digest, *, plain=False):
    codec = CheckpointCodec()
    logical = apply(_base_value(base), patch)
    if plain:
        material = {"schema_version": CHECKPOINT_SCHEMA_VERSION, "payload": logical}
        raw = canonical_json_bytes({"checksum": digest(canonical_json_bytes(material)), **material})
        if len(raw) > CHECKPOINT_MAX_RAW_BYTES or digest(raw) != expected_digest:
            raise CheckpointError("checkpoint checksum mismatch")
        return raw
    payload = codec.encode(logical)
    # V1 deltas store the logical patch but not the optional small-wire
    # compression flag. Tape phases use that flag even below 32 KiB.
    if len(payload) < CHECKPOINT_COMPRESSION_MIN_BYTES and not payload.startswith(CHECKPOINT_ZLIB_MAGIC):
        if digest(payload) == expected_digest:
            return payload
        payload = codec.encode(logical, compress_small=True)
    if digest(payload) != expected_digest:
        raise CheckpointError("checkpoint checksum mismatch")
    return payload


def resolve(connection, row):
    payload = bytes(row["payload"])
    if payload.startswith(MAGIC):
        decoded = decode_patch(payload)
        reference = connection.execute(
            "SELECT b.* FROM replay_checkpoint_delta_ref r JOIN replay_checkpoint_base b USING(base_id) "
            "WHERE r.checkpoint_id=? AND b.session_id=? AND b.base_id=?",
            (row["checkpoint_id"], row["session_id"], decoded["base_id"]),
        ).fetchone()
        if reference is None:
            raise CheckpointError("checkpoint delta base missing")
        base = bytes(reference["payload"])
        if digest(base) != reference["payload_sha256"]:
            raise CheckpointError("checkpoint delta base checksum mismatch")
        return expand(base, decoded["patch"], row["payload_sha256"], plain="wire" in decoded)
    if digest(payload) != row["payload_sha256"]:
        raise CheckpointError("checkpoint checksum mismatch")
    return payload


def collect(connection, session_id):
    connection.execute(
        "DELETE FROM replay_checkpoint_base WHERE session_id=? "
        "AND base_id != (SELECT MAX(base_id) FROM replay_checkpoint_base WHERE session_id=?) "
        "AND base_id NOT IN (SELECT base_id FROM replay_checkpoint_delta_ref)",
        (session_id, session_id),
    )
