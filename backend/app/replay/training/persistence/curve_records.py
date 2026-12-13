"""Curve records operations on a caller-owned transaction."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from functools import lru_cache
from heapq import heapify, heappop, heappush
from threading import Lock

from app.replay.canonical import canonical_json

from ..errors import TrainingRunError
from ..models import (
    validate_v2_counter,
)
from . import public_time as public_time_ops

CURVE_BODY_LOADS = 0


_EQUITY_RESOLUTIONS: tuple[tuple[str, int, int], ...] = (
    ("EVENT", 0, 2_048),
    ("1M", 60_000, 4_096),
    ("15M", 900_000, 2_048),
    ("1H", 3_600_000, 2_048),
)


_EQUITY_BUCKET_MS = {name: bucket_ms for name, bucket_ms, _ in _EQUITY_RESOLUTIONS}


def upsert_equity_samples(
    connection: sqlite3.Connection | None,
    *,
    run_id: str,
    session_id: str,
    policy: str,
    revealed: bool,
    state: Mapping[str, object],
    component_state: Mapping[str, object],
    now_ms: int,
    retain: bool = True,
    pending_samples: dict | None = None,
    resolutions: Sequence[str] | None = None,
    origin: Mapping[str, object] | None = None,
) -> None:
    cursor = state.get("cursor")
    account = component_state.get("account")
    ledger = component_state.get("ledger")
    if (
        not isinstance(cursor, Mapping)
        or not isinstance(account, Mapping)
        or not isinstance(ledger, Mapping)
    ):
        return
    required_account = ("equity", "cash_balance", "unrealized_pnl")
    if any(not isinstance(account.get(key), str) for key in required_account):
        return
    ledger_hash = ledger.get("tail_hash")
    if not isinstance(ledger_hash, str):
        return
    public_ms = int(cursor["virtual_time_ms"])
    source_sequence = validate_v2_counter(
        state["source_sequence"], field_name="source_sequence"
    )
    if origin is not None:
        actual_origin = int(origin["actual_replay_start_ms"])
        public_origin = (
            actual_origin
            if policy == "NONE"
            else public_time_ops.required_synthetic_origin(
                origin["synthetic_origin_ms"]
            )
        )
        public_time = public_time_ops.project_public_time(
            actual_origin_ms=actual_origin,
            public_origin_ms=public_origin,
            policy=policy,
            revealed=revealed,
            public_time_ms=public_ms,
            sequence=source_sequence,
        )
    else:
        public_time = public_time_ops.public_time(
            connection,
            session_id=session_id,
            policy=policy,
            revealed=revealed,
            public_time_ms=public_ms,
            sequence=source_sequence,
        )
    public_time_json = canonical_json(public_time)
    revision = validate_v2_counter(state["revision"], field_name="revision")
    items = _EQUITY_RESOLUTIONS
    if resolutions is not None:
        wanted = set(resolutions)
        items = tuple(item for item in _EQUITY_RESOLUTIONS if item[0] in wanted)
    for resolution, bucket_ms, limit in items:
        bucket_id = source_sequence if bucket_ms == 0 else public_ms // bucket_ms
        values = (
            run_id,
            resolution,
            bucket_id,
            source_sequence,
            revision,
            public_time_json,
            account["equity"],
            account["cash_balance"],
            account["unrealized_pnl"],
            ledger_hash,
            state["state_hash"],
            now_ms,
            now_ms,
        )
        if pending_samples is None:
            write_equity_samples(connection, (values,))
        else:
            key = (run_id, resolution, bucket_id)
            previous = pending_samples.get(key)
            if previous is not None:
                # An upsert keeps the first insertion timestamp.
                values = (*values[:11], previous[11], values[12])
            pending_samples[key] = values
        if retain:
            prune_equity_resolution(
                connection, run_id=run_id, resolution=resolution, limit=limit
            )


def write_equity_samples(connection, rows, *, historical=False):
    condition = (
        " WHERE (excluded.source_sequence, excluded.revision) >= "
        "(replay_equity_sample.source_sequence, replay_equity_sample.revision)"
        if historical
        else ""
    )
    connection.executemany(
        """
        INSERT INTO replay_equity_sample(
            run_id, resolution, bucket_id, source_sequence, revision,
            public_time_json, equity, cash_balance, unrealized_pnl,
            ledger_tail_hash, state_hash, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id, resolution, bucket_id) DO UPDATE SET
            source_sequence = excluded.source_sequence,
            revision = excluded.revision,
            public_time_json = excluded.public_time_json,
            equity = excluded.equity,
            cash_balance = excluded.cash_balance,
            unrealized_pnl = excluded.unrealized_pnl,
            ledger_tail_hash = excluded.ledger_tail_hash,
            state_hash = excluded.state_hash,
            updated_at_ms = excluded.updated_at_ms
        """
        + condition,
        rows,
    )


def load_pending_interval_curves(connection, *, run_id, resolution=None, cutoff=None):
    pending = []
    predicate = ""
    parameters = [run_id]
    if cutoff is not None:
        if resolution == "EVENT":
            predicate = " AND (end_sequence >= ? OR start_sequence IS NULL)"
            parameters.append(cutoff)
        elif resolution in _EQUITY_BUCKET_MS:
            predicate = " AND (end_time_ms >= ? OR end_time_ms IS NULL)"
            parameters.append(cutoff * _EQUITY_BUCKET_MS[resolution])
    for row in connection.execute(
        """
        SELECT command_id, samples_json, end_sequence,
               start_sequence, start_time_ms, end_time_ms
        FROM replay_interval_curve
        WHERE run_id=? AND materialized=0
        """
        + predicate
        + " ORDER BY end_sequence, command_id",
        parameters,
    ):
        # Parse each small indexed header once for planning, origin lookup
        # and expansion. Do not retain decoded legacy sample arrays here.
        raw = str(row["samples_json"])
        pending.append(
            {
                "command_id": str(row["command_id"]),
                "samples_json": raw,
                "payload": json.loads(raw) if raw.startswith("{") else None,
                "curve_json": None,
                "end_sequence": int(row["end_sequence"]),
                "start_sequence": (
                    None
                    if row["start_sequence"] is None
                    else int(row["start_sequence"])
                ),
                "start_time_ms": (
                    None if row["start_time_ms"] is None else int(row["start_time_ms"])
                ),
                "end_time_ms": (
                    None if row["end_time_ms"] is None else int(row["end_time_ms"])
                ),
            }
        )
    return pending


def interval_bound_window(interval, payload, *, bucket_ms):
    start_seq = interval.get("start_sequence")
    end_seq = interval.get("end_sequence")
    start_time = interval.get("start_time_ms")
    end_time = interval.get("end_time_ms")
    start = int(payload["start"])
    end = int(payload["end"])
    revision_base = int(payload.get("revision_base", 0))
    last_version = (
        int(end_seq) if end_seq is not None else 0,
        revision_base + max(0, end - start),
    )
    if bucket_ms == 0:
        if start_seq is None or end_seq is None:
            return None, None, last_version
        return int(end_seq), int(start_seq), last_version
    if start_time is None or end_time is None:
        return None, None, last_version
    return (
        int(end_time) // bucket_ms,
        int(start_time) // bucket_ms,
        last_version,
    )


class TapeSampleCoverage:
    """Bounded, repository-local proof of the exact versions in a tape interval.

    Cache only complete, small sets of bucket endpoints. SQLite remains the
    authority for both the raw interval and the user's current samples.
    """

    _MAX_INTERVALS = 512
    _MAX_BUCKETS = 64
    # Pinned marks can produce two short intervals per minute. Store
    # compact identities separately to avoid flushing the general cache.
    _MAX_SINGLE_MINUTES = 8_192

    def __init__(self):
        self._entries = OrderedDict()
        self._single_minutes = OrderedDict()
        self._lock = Lock()

    @staticmethod
    def key(run_id, resolution, interval, stored):
        # Reading the actual body also detects edits under an unchanged ID.
        digest = hashlib.sha256(stored.encode("utf-8")).digest()
        return TapeSampleCoverage.key_from_digest(run_id, resolution, interval, digest)

    @staticmethod
    def key_from_digest(run_id, resolution, interval, digest):
        return (
            run_id, resolution, interval["start_sequence"], interval["end_sequence"],
            interval["start_time_ms"], interval["end_time_ms"],
            hashlib.sha256(interval["samples_json"].encode("utf-8")).digest(),
            digest,
        )

    def covers_minute(self, key):
        with self._lock:
            if key not in self._single_minutes:
                return False
            self._single_minutes.move_to_end(key)
            return True

    def remember_minute(self, key):
        with self._lock:
            self._single_minutes[key] = None
            self._single_minutes.move_to_end(key)
            if len(self._single_minutes) > self._MAX_SINGLE_MINUTES:
                self._single_minutes.popitem(last=False)

    def covers(self, key, cached):
        with self._lock:
            versions = self._entries.get(key)
            if versions is None:
                return False
            self._entries.move_to_end(key)
        resolution = key[1]
        return all(
            (current := cached.get((resolution, bucket))) is not None and current >= version
            for bucket, version in versions
        )

    def remember(self, key, versions, limit):
        # An exhausted limit can hide earlier occupied buckets.
        if len(versions) >= limit or len(versions) > self._MAX_BUCKETS:
            return
        with self._lock:
            self._entries[key] = tuple(versions)
            self._entries.move_to_end(key)
            if len(self._entries) > self._MAX_INTERVALS:
                self._entries.popitem(last=False)


def interval_body_loader(connection, *, run_id):
    # Neighboring slices may share a basis. Scope the cache to a single SQL
    # read and stream older bodies out as soon as they are no longer needed.
    @lru_cache(maxsize=8)
    def load_body(curve_id):
        global CURVE_BODY_LOADS
        row = connection.execute(
            "SELECT data_json FROM replay_prepared_curve WHERE run_id=? AND curve_id=?",
            (run_id, curve_id),
        ).fetchone()
        if row is None:
            raise ValueError("indexed curve basis is missing")
        CURVE_BODY_LOADS += 1
        return str(row[0])

    return load_body


def _curve_payload(interval):
    if interval.get("payload") is not None:
        return interval["payload"]
    return json.loads(interval["samples_json"])


def interval_curve_origins(connection, pending):
    sessions = set()
    for item in pending:
        payload = _curve_payload(item)
        if isinstance(payload, dict) and payload.get("schema") == "indexed-curve.v1":
            sessions.add(str(payload["session_id"]))
    origins = {}
    for session_id in sessions:
        dataset = connection.execute(
            """
            SELECT actual_replay_start_ms, synthetic_origin_ms
            FROM replay_dataset_ref WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if dataset is None:
            raise TrainingRunError(
                "TRAINING_RUN_STORAGE_DEGRADED",
                "training dataset time binding is missing",
                status_code=503,
            )
        origins[session_id] = {
            "actual_replay_start_ms": int(dataset["actual_replay_start_ms"]),
            "synthetic_origin_ms": dataset["synthetic_origin_ms"],
        }
    return origins


def curve_sample_offsets(times, start, end, *, bucket_ms, limit):
    if start >= end or limit <= 0:
        return []
    if bucket_ms == 0:
        return list(range(max(start, end - limit), end))
    selected = []
    index = end - 1
    while index >= start and len(selected) < limit:
        bucket = int(times[index]) // bucket_ms
        selected.append(index)
        low, high = start, index
        while low < high:
            mid = (low + high) // 2
            if int(times[mid]) // bucket_ms < bucket:
                low = mid + 1
            else:
                high = mid
        index = low - 1
    selected.reverse()
    return selected


def plan_interval_curve_samples(
    pending, cached, *, resolution, limit, bases, load_body=None, coverage=None, run_id=None
):
    # Plan bucket endpoints before evaluating account values. Cached and
    # deferred samples compete in the same global window, including shared
    # buckets at interval boundaries. Keep the newest sequence/revision.
    chosen = {
        bucket: (version, None)
        for (name, bucket), version in cached.items()
        if name == resolution
    }
    chosen = dict(sorted(chosen.items(), reverse=True)[:limit])
    buckets = list(chosen)
    heapify(buckets)
    bucket_ms = _EQUITY_BUCKET_MS[resolution]

    def offer(bucket, version, sample):
        old = chosen.get(bucket)
        if old is not None and old[0] >= version:
            return
        if len(chosen) >= limit and bucket < buckets[0]:
            return
        if old is None:
            heappush(buckets, bucket)
        chosen[bucket] = (version, sample)
        if len(chosen) > limit:
            del chosen[heappop(buckets)]

    for interval in reversed(pending):
        payload = _curve_payload(interval)
        if isinstance(payload, dict) and payload.get("schema") == "indexed-curve.v1":
            start, end = int(payload["start"]), int(payload["end"])
            last_bucket, _first_bucket, _version = interval_bound_window(
                interval, payload, bucket_ms=bucket_ms
            )
            stored = interval.get("curve_json")
            if (
                last_bucket is not None
                and len(chosen) >= limit
                and last_bucket < buckets[0]
            ):
                continue
            if stored is None and load_body is not None:
                stored = load_body(str(payload["curve_id"]))
            if start >= end:
                continue
            if stored is None:
                raise ValueError("indexed curve basis is missing")
            coverage_key = minute_key = None
            if coverage is not None and bucket_ms and "fixed_revision" in payload:
                first, last = interval["start_time_ms"], interval["end_time_ms"]
                # A validated single-minute tape has one occupied bucket
                # at every supported coarser resolution. Its last sequence
                # and fixed revision must still be covered by the SQL sample.
                if (
                    first is not None and last is not None
                    and bucket_ms % 60_000 == 0 and first // 60_000 == last // 60_000
                    and interval["end_sequence"] is not None and start == 0
                ):
                    minute_key = coverage.key(run_id, None, interval, stored)
                    version = (interval["end_sequence"], payload["fixed_revision"])
                    current = cached.get((resolution, last // bucket_ms))
                    if (
                        current is not None and coverage.covers_minute(minute_key)
                        and current >= version
                    ):
                        continue
                else:
                    coverage_key = coverage.key(run_id, resolution, interval, stored)
                    if coverage.covers(coverage_key, cached):
                        continue
            key = payload.get("curve_id", stored)
            basis = bases.get(key)
            if basis is None:
                basis = json.loads(stored)
                if basis.get("schema") == "shared-curve.v1":
                    from ...broker.shared_prepared import restore_curve

                    basis = restore_curve(basis)
                elif basis.get("schema") == "prepared-curve.v2":
                    from ...broker.shared_prepared import restore_legacy_curve

                    basis = restore_legacy_curve(basis)
                elif basis.get("schema") == "tape-curve.v1":
                    from ..tape_interval import restore_curve

                    basis = restore_curve(basis)
                elif basis.get("schema") != "prepared-curve.v1":
                    raise ValueError("indexed curve basis version is unsupported")
                # Shared BAR slices reuse a decoded basis. Each tape basis
                # belongs to one interval and is retained only by winning
                # offsets in the global window, never by the whole session.
                if basis.get("schema") != "tape-curve.v1":
                    bases[key] = basis
            if basis.get("schema") == "tape-curve.v1" and (
                basis["times"][0] < interval["start_time_ms"]
                or basis["times"][-1] > interval["end_time_ms"]
                or basis["sequences"][0] < interval["start_sequence"]
                or basis["sequences"][-1] != interval["end_sequence"]
            ):
                raise ValueError("tape curve escaped its committed interval")
            if last_bucket is None:
                last_bucket = (
                    basis["start"] + end
                    if bucket_ms == 0
                    else int(basis["times"][end - 1]) // bucket_ms
                )
            if len(chosen) >= limit and last_bucket < buckets[0]:
                continue
            offsets = curve_sample_offsets(
                basis["sequences"]
                if bucket_ms == 0 and "sequences" in basis
                else basis["times"],
                start,
                end,
                bucket_ms=1 if bucket_ms == 0 and "sequences" in basis else bucket_ms,
                limit=limit,
            )
            endpoints = (
                [] if coverage_key is not None and basis.get("schema") == "tape-curve.v1"
                else None
            )
            for offset in offsets:
                sequence = (
                    basis["sequences"][offset]
                    if "sequences" in basis
                    else basis["start"] + offset + 1
                )
                bucket = (
                    sequence
                    if bucket_ms == 0
                    else int(basis["times"][offset]) // bucket_ms
                )
                version = (
                    sequence,
                    payload.get(
                        "fixed_revision", payload["revision_base"] + offset - start + 1
                    ),
                )
                offer(bucket, version, (payload, basis, offset))
                if endpoints is not None:
                    endpoints.append((bucket, version))
            if endpoints is not None:
                coverage.remember(coverage_key, endpoints, limit)
            if (
                minute_key is not None and basis.get("schema") == "tape-curve.v1"
                and end == len(basis["times"])
            ):
                coverage.remember_minute(minute_key)
        else:
            if not isinstance(payload, list) or any(
                not isinstance(row, list) or len(row) != 13 for row in payload
            ):
                raise ValueError("interval curve record is malformed")
            for row in payload:
                if row[1] == resolution:
                    offer(int(row[2]), (int(row[3]), int(row[4])), row)
    return chosen


def expand_pending_interval_curves(
    pending, origins, *, run_id, resolution, limit, cached=None, bases=None, plan=None
):
    cached = {} if cached is None else cached
    if plan is None:
        plan = plan_interval_curve_samples(
            pending, cached, resolution=resolution, limit=limit, bases={} if bases is None else bases
        )
    grouped = {}
    for _version, sample in plan.values():
        if sample is None or isinstance(sample, list):
            continue
        _payload, basis, offset = sample
        grouped.setdefault(id(basis), (basis, []))[1].append(offset)
    if grouped:
        from ...broker.shared_prepared import prefetch_account_samples

        for basis, offsets in grouped.values():
            prefetch_account_samples(basis, offsets)
    expanded = {}
    for bucket, (version, sample) in plan.items():
        if sample is None:
            continue
        if isinstance(sample, list):
            if sample[0] != run_id:
                raise ValueError("interval curve record is malformed")
            expanded[(run_id, resolution, bucket)] = sample
            continue
        payload, basis, offset = sample
        equity, cash, pnl = basis["samples"][offset]
        upsert_equity_samples(
            None,
            run_id=run_id,
            session_id=payload["session_id"],
            policy=payload["policy"],
            revealed=payload["revealed"],
            state={
                "cursor": {"virtual_time_ms": basis["times"][offset]},
                "source_sequence": version[0],
                "revision": version[1],
                "state_hash": (
                    "tape-interval-state:"
                    if basis.get("schema") == "tape-curve.v1"
                    else "interval-state:"
                )
                + basis["chains"][offset + 1],
            },
            component_state={
                "account": {
                    "equity": equity,
                    "cash_balance": cash,
                    "unrealized_pnl": pnl,
                },
                "ledger": {"tail_hash": basis["ledger_hash"]},
            },
            now_ms=payload["created_at_ms"],
            retain=False,
            pending_samples=expanded,
            resolutions=(resolution,),
            origin=origins[str(payload["session_id"])],
        )
    # Fully covered legacy records can retire. Indexed records remain the
    # reconstructible authority for other resolutions and larger windows;
    # persisted sample versions prevent repeated account evaluation.
    completed = []
    available = dict(cached)
    for row in expanded.values():
        available[(row[1], row[2])] = (row[3], row[4])
    for interval in pending:
        payload = _curve_payload(interval)
        if isinstance(payload, list) and all(
            row[0] == run_id
            and available.get((row[1], row[2]), (-1, -1)) >= (row[3], row[4])
            for row in payload
        ):
            completed.append(interval["command_id"])
    return list(expanded.values()), completed


def persist_interval_curve_samples(
    connection, *, run_id, rows, materialized_ids, resolution
):
    if rows:
        write_equity_samples(connection, rows, historical=True)
    for command_id in materialized_ids:
        connection.execute(
            "UPDATE replay_interval_curve SET materialized=1 WHERE run_id=? AND command_id=?",
            (run_id, command_id),
        )
    if rows:
        if materialized_ids:
            for name, _bucket_ms, keep in _EQUITY_RESOLUTIONS:
                prune_equity_resolution(
                    connection, run_id=run_id, resolution=name, limit=keep
                )
        else:
            keep = next(
                item[2] for item in _EQUITY_RESOLUTIONS if item[0] == resolution
            )
            prune_equity_resolution(
                connection, run_id=run_id, resolution=resolution, limit=keep
            )


def write_interval_curve(
    connection,
    *,
    run_id,
    command_id,
    end_sequence,
    rows,
    start_sequence=None,
    start_time_ms=None,
    end_time_ms=None,
):
    connection.execute(
        """
        INSERT INTO replay_interval_curve(
            run_id, command_id, end_sequence, samples_json,
            start_sequence, start_time_ms, end_time_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            command_id,
            end_sequence,
            canonical_json(list(rows)),
            start_sequence,
            start_time_ms,
            end_time_ms,
        ),
    )


def prune_equity_resolution(connection, *, run_id, resolution, limit):
    connection.execute(
        """DELETE FROM replay_equity_sample WHERE rowid IN (
               SELECT rowid FROM replay_equity_sample
               WHERE run_id = ? AND resolution = ?
               ORDER BY bucket_id DESC LIMIT -1 OFFSET ?
           )""",
        (run_id, resolution, limit),
    )
