"""Versioned, committed tape intervals with deferred adapter/portfolio curves.

Only revealed price/time ranges are stored. No per-trade account snapshots are
prepared. Review anchors are complete global cohorts: ONE_WAY at the trough and
endpoint, HEDGE at the median trade time and endpoint or, for runs that keep one
review node per mark window, at the endpoint only.
"""

import hashlib
from bisect import bisect_right
from dataclasses import dataclass
from decimal import Decimal
from itertools import repeat
from operator import itemgetter

from ..canonical import _canonical_object_sha256, canonical_json, canonical_json_bytes, canonical_sha256
from ..broker.shared_prepared import LazySequence, account_sample
from .multi_interval import ordered_equity_summary, ordered_tape_summary, IntervalLeg
from .account import InstrumentRule


def _one_way_rows(arguments, lanes, plans, prices, current, midpoint):
    """Ordered basis rows, both partition summaries and per-phase price bounds.

    The native walk keeps each price literal. The reference path converts
    every print to Decimal once and spells the rows with str() as before.
    """
    full = ordered_tape_summary(
        **arguments,
        lanes=[(tid, plans[sid], prices[sid], first, last, sequence)
               for sid, tid, first, last, sequence in lanes if first < last],
        partition_after=(current, midpoint),
    )
    if full is not None:
        literals = full["price_bounds"]
        bounds = ({}, {})
        for sid, tid, first, last, _ in lanes:
            if first < last:
                low, high, later_low, later_high = literals[tid]
                if low is not None:
                    bounds[0][sid] = Decimal(low), Decimal(high)
                if later_low is not None:
                    bounds[1][sid] = Decimal(later_low), Decimal(later_high)
        return full, full["ordered_events"], bounds
    values, events = {}, []
    for sid, tid, first, last, sequence in lanes:
        values[sid] = list(map(Decimal, prices[sid][first:last]))
        events.extend(zip(plans[sid][first:last], repeat(20), repeat(tid),
                          range(sequence + first + 1, sequence + last + 1), values[sid]))
    full = ordered_equity_summary(**arguments, events=events, _partition_after=(current, midpoint))
    pivot = full["partition_time_ms"]
    bounds = ({}, {})
    for sid, _tid, first, last, _ in lanes:
        split = bisect_right(plans[sid], pivot, first, last) - first
        for ordinal, part in enumerate((values[sid][:split], values[sid][split:])):
            if part:
                bounds[ordinal][sid] = min(part), max(part)
    return full, [[*e[:4], str(e[4])] for e in full["ordered_events"]], bounds


def prepare_intervals(context, snapshots, plans, prices, times, *, current, binding, revision_offset=0, nodes=2):
    pinned = context.get("valuation") == "PINNED_HEDGE_MARK"
    lanes = []
    for track, snapshot in snapshots:
        sid = track["adapter_session_id"]
        lanes.append((sid, track["track_id"], bisect_right(plans[sid], current),
                      bisect_right(plans[sid], times[-1]), snapshot["cursor"]["source_sequence"]))
    arguments = {k: context[k] for k in ("cash", "legs", "initial_prices")}
    midpoint = times[len(times) // 2 - 1]
    bounds = None
    if pinned:
        events = []
        for sid, tid, first, last, sequence in lanes:
            # These rows are the final JSON basis. Keep the exact pinned
            # spelling once per lane, including trailing decimal zeros.
            mark = str(context["initial_prices"][tid])
            events.extend([plans[sid][i], 20, tid, sequence + i + 1, mark] for i in range(first, last))
        # The account stays level until the next exact input boundary.
        # Keep every print for ordering, excursions and deferred actor curves.
        fixed = ordered_equity_summary(**arguments, events=())
        # (time, phase, track, sequence) is unique, so the fifth field
        # cannot break a tie. Avoid constructing a second array of keys.
        events.sort()
        # A run with one review node per mark window (nodes=1) keeps the
        # whole range as one interval. Older runs also split at the median.
        pivot = times[-1] if nodes == 1 else midpoint
    else:
        full, events, bounds = _one_way_rows(arguments, lanes, plans, prices, current, midpoint)
        pivot = full["partition_time_ms"]
    endpoints = [pivot] if pinned and nodes == 1 else [pivot, times[-1]]
    marks = dict(context["initial_prices"])
    intervals, previous = [], current
    # Both reducers return time-ordered rows. Split once after the entire
    # pivot cohort; a single interval takes every row. The caller already
    # supplied the unique sorted timestamps.
    cut = bisect_right(events, pivot, key=itemgetter(0))
    time_cut = bisect_right(times, pivot)
    for ordinal, end in enumerate(endpoints):
        selected_events = events[:cut] if ordinal == 0 else events[cut:]
        summary = dict(fixed, events=len(selected_events)) if pinned else full["partitions"][ordinal]
        basis = dict(
            schema="multi-tape-interval.v2" if pinned else "multi-tape-interval.v1",
            start_time_ms=previous,
            end_time_ms=end,
            cash=str(context["cash"]),
            initial_prices={t: str(p) for t, p in marks.items()},
            legs=[
                dict(
                    track_id=leg.track_id,
                    side=leg.side,
                    quantity=str(leg.quantity),
                    entry=str(leg.entry),
                    rule=leg.rule.to_dict(),
                )
                for leg in context["legs"]
            ],
            events=selected_events,
        )
        if pinned:
            basis["valuation"] = "PINNED_HEDGE_MARK"
            basis["input_cursors"] = context["input_cursors"]
        curves = []
        for track, snapshot in snapshots:
            sid = track["adapter_session_id"]
            if sid != binding["adapter_session_id"]:
                continue
            sample_times = times[:time_cut] if ordinal == 0 else times[time_cut:]
            if not sample_times:
                continue
            components = snapshot["components"]
            position = components["position"]
            positions = ([position["long"], position["short"]]
                         if position.get("position_mode") == "HEDGE" else [position])
            offsets = [bisect_right(plans[sid], at) for at in sample_times]
            sequences = [snapshot["cursor"]["source_sequence"] + i for i in offsets]
            curve = dict(
                schema="tape-curve.v1",
                start=sequences[0],
                times=sample_times,
                sequences=sequences,
                prices=[
                    prices[sid][i - 1] if i else positions[0].get("mark_price") or "0"
                    for i in offsets
                ],
                account=dict(
                    cash=components["account"]["cash_balance"],
                    legs=[[leg["quantity"], leg["entry_price"] or "0"] for leg in positions],
                ),
                ledger_hash=components["ledger"]["tail_hash"],
            )
            curves.append(
                dict(
                    basis=curve,
                    session_id=sid,
                    revision=snapshot["revision"] + revision_offset + ordinal + 1,
                    revealed=snapshot.get("revealed", False),
                    policy=binding["time_disclosure_policy"],
                )
            )
        interval = dict(summary=summary, basis=basis, curves=curves)
        if bounds is not None:
            # Each track's revealed low and high in this phase, for trade MAE/MFE.
            interval["price_bounds"] = bounds[ordinal]
        intervals.append(interval)
        if not pinned and ordinal == 0:
            # Only the second interval starts from these marks. The last
            # print of each track wins, so scan back until all are found.
            seen = set()
            for e in reversed(selected_events):
                if len(seen) == len(bounds[0]):
                    break
                if e[2] not in seen:
                    seen.add(e[2])
                    marks[e[2]] = e[4]
        previous = end
    return intervals, endpoints


@dataclass(frozen=True)
class PreparedIntervalRecord:
    interval: dict
    run_id: str
    command_id: str
    summary_json: str
    basis_json: str
    curves: tuple
    minute_digests: tuple[bytes | None, ...]

    @classmethod
    def prepare(cls, interval, run_id, command_id):
        curves = []
        minute_digests = []
        for curve in interval["curves"]:
            data = curve["basis"]
            encoded = canonical_json_bytes(data)
            curve_id = _canonical_object_sha256(
                dict(run_id=run_id, command_id=command_id, data=data),
                encoded_fields={"data": encoded},
            )
            curves.append((curve_id, encoded.decode("utf-8")))
            # Reuse the worker's encoded body before entering SQLite.
            times = data["times"]
            minute_digests.append(
                hashlib.sha256(encoded).digest()
                if times[0] // 60_000 == times[-1] // 60_000 else None
            )
        return cls(
            interval, run_id, command_id,
            canonical_json(interval["summary"]), canonical_json_bytes(interval["basis"]).decode("utf-8"),
            tuple(curves), tuple(minute_digests),
        )

    def validate(self, interval, run_id, command_id):
        if (self.interval is not interval or self.run_id != run_id
                or self.command_id != command_id
                or len(self.curves) != len(interval["curves"])):
            raise ValueError("prepared interval record lost its basis")


def persist_interval(store, connection, *, run_id, command_id, interval, prepared=None):
    if prepared is None:
        prepared = PreparedIntervalRecord.prepare(interval, run_id, command_id)
    prepared.validate(interval, run_id, command_id)
    basis, summary = interval["basis"], interval["summary"]
    equity = connection.execute(
        "SELECT current_equity FROM replay_training_run WHERE run_id=?", (run_id,)
    ).fetchone()[0]
    if Decimal(equity) != Decimal(summary["last"]):
        raise ValueError("tape interval portfolio basis changed")
    connection.execute(
        "INSERT INTO replay_multi_bar_interval VALUES (?,?,?,?,?,?)",
        (
            run_id,
            command_id,
            basis["start_time_ms"],
            basis["end_time_ms"],
            prepared.summary_json,
            prepared.basis_json,
        ),
    )
    for curve, (curve_id, curve_json), digest in zip(
        interval["curves"], prepared.curves, prepared.minute_digests, strict=True
    ):
        data = curve["basis"]
        connection.execute(
            "INSERT INTO replay_prepared_curve VALUES (?,?,?)",
            (curve_id, run_id, curve_json),
        )
        payload = dict(
            schema="indexed-curve.v1",
            curve_id=curve_id,
            start=0,
            end=len(data["times"]),
            session_id=curve["session_id"],
            revision_base=0,
            fixed_revision=curve["revision"],
            policy=curve["policy"],
            revealed=curve["revealed"],
            created_at_ms=store.base_store._validated_now_ms(),
        )
        payload_json = canonical_json(payload)
        connection.execute(
            "INSERT INTO replay_interval_curve(run_id,command_id,end_sequence,samples_json,start_sequence,start_time_ms,end_time_ms) VALUES (?,?,?,?,?,?,?)",
            (
                run_id,
                command_id,
                data["sequences"][-1],
                payload_json,
                data["sequences"][0],
                data["times"][0],
                data["times"][-1],
            ),
        )
        if digest is not None:
            store._curves.remember_tape_minute(run_id, data, payload_json, digest)


def restore_curve(basis):
    times, prices = basis["times"], basis["prices"]
    if (
        not 1 <= len(times) == len(prices) == len(basis["sequences"]) <= 65536
        or times != sorted(times)
        or basis["sequences"] != sorted(basis["sequences"])
    ):
        raise ValueError("invalid tape curve range")
    # Existing samples only need the validated coordinates. Derive a
    # reference once, and only for an interval that supplies a new sample.
    anchor = None

    def chain(index):
        nonlocal anchor
        if anchor is None:
            anchor = canonical_sha256(basis)
        return anchor + ":" + str(index)

    return {
        **basis,
        "samples": LazySequence(
            len(times), lambda i: account_sample(basis["account"], prices[i])
        ),
        "chains": LazySequence(len(times) + 1, chain),
    }


def sample_reference(value):
    if value.startswith("tape-interval-state:"):
        anchor, offset = value[len("tape-interval-state:") :].rsplit(":", 1)
        return dict(
            state_hash=None,
            interval_reference=dict(basis_hash=anchor, offset=int(offset)),
        )
    if value.startswith("interval-state:"):
        return dict(state_hash=None, source_event_hash=value[len("interval-state:") :])
    return dict(state_hash=value)


def reconstruct(basis, *, limit, bucket_ms):
    events = basis["events"]
    if basis.get("schema") == "multi-tape-interval.v2" and (
        basis.get("valuation") != "PINNED_HEDGE_MARK"
        or any(Decimal(e[4]) != Decimal(basis["initial_prices"][e[2]]) for e in events)
    ):
        raise ValueError("pinned HEDGE tape interval changed its financial mark")
    if len(events) > 65536 or any(
        not basis["start_time_ms"] < e[0] <= basis["end_time_ms"] for e in events
    ):
        raise ValueError("tape interval crossed its committed range")
    buckets = {}
    for at in sorted({e[0] for e in events}):
        buckets[at if bucket_ms == 0 else at // bucket_ms] = at
    legs = [
        IntervalLeg(
            leg["track_id"],
            leg["side"],
            Decimal(leg["quantity"]),
            Decimal(leg["entry"]),
            InstrumentRule.from_mapping(leg["rule"]),
        )
        for leg in basis["legs"]
    ]
    return ordered_equity_summary(
        cash=Decimal(basis["cash"]),
        legs=legs,
        initial_prices={t: Decimal(p) for t, p in basis["initial_prices"].items()},
        events=[(*e[:4], Decimal(e[4])) for e in events],
        sample_times=set(list(buckets.values())[-limit:]),
    )
