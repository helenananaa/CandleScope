"""Interaction-free tape ranges bounded by the next pinned HEDGE input.

Trade prices build candles and broker excursions. Portfolio valuation retains
the already committed public mark, independently for both position legs. Every
public/simulation input (including unchanged marks) remains an exact boundary.
"""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from decimal import Decimal

from ..sources.prepared_tape import MAX_MARK_WINDOWS
from . import control_rules
from .hedge_timeline import IndexedHedgeSnapshot
from .multi_interval import safe_envelope
from .multi_interval_store import risk_context
from .tape_phases import refuse


# Keep pause and cancellation bounded even on a long DISPLAY_BAR advance.
MAX_MARK_INTERVALS = MAX_MARK_WINDOWS


def following_mark_prefixes(first, context, runtime_snapshot, binding, parent_target, *, limit=3):
    """Speculate only over pure public marks; the tape must still prove each gap."""
    prefixes = [first]
    while len(prefixes) < min(MAX_MARK_INTERVALS, limit):
        prior = prefixes[-1]
        if prior.target >= parent_target:
            break
        candidate = plan_mark_prefix(
            {**context, "input_cursors": prior.cursors, "target": prior.target, "prices": prior.prices},
            runtime_snapshot, binding, parent_target,
        )
        if candidate is None:
            break
        prefixes.append(candidate)
    return prefixes


def complete_mark_windows(prefixes, plans, times, cap):
    """Stop at the first mark without a complete, strictly later tape prefix."""
    windows = []
    for prefix in prefixes:
        start = prefix.virtual_time_ms
        end = min(prefix.target, cap)
        for lane in plans.values():
            first = bisect_left(lane, start)
            # A trade at the mark itself must run before the mark.
            if first == len(lane) or not start < lane[first] <= end:
                return windows
        selected = times[bisect_right(times, start):bisect_right(times, end)]
        if len(selected) < 2:
            break
        windows.append((prefix, selected))
        if end < prefix.target:
            break
    return windows


async def prepare_context(
    owner, *, run_id, binding, tracks, current, target, runtime_snapshot
):
    if not isinstance(runtime_snapshot, IndexedHedgeSnapshot) or binding.get(
        "funding_mode"
    ) not in {"OFF", "HISTORICAL_EXACT"}:
        return refuse(owner.store, "hedge_input_mode")
    public, simulation = await owner.hedge_inputs._projection_cursors(run_id)
    delta = control_rules.actual_event_time_ms(binding, target) - target
    next_input = runtime_snapshot.next_time(public, simulation, target + delta)
    if next_input is not None:
        target = min(target, next_input - delta - 1)
    if target <= current:
        return refuse(owner.store, "hedge_next_input")
    all_tracks = await owner.store.get_market_track_heads(run_id)
    full_ids = {t["track_id"] for t in tracks}
    if {
        t["track_id"] for t in all_tracks if t["subscription_tier"] == "FULL"
    } != full_ids:
        return refuse(owner.store, "hedge_full_tier")
    context = await risk_context(
        owner.store,
        run_id,
        [t for t in all_tracks if t["track_id"] in full_ids],
        all_tracks=all_tracks,
    )
    if context is None:
        return refuse(owner.store, "hedge_risk_context")
    if not safe_envelope(
        cash=context["cash"],
        legs=context["legs"],
        bounds={tid: (p, p) for tid, p in context["prices"].items()},
        margin_mode=context["margin_mode"],
        reserved_margin=context["reserved"],
    ):
        return refuse(owner.store, "hedge_unsafe_envelope")
    for archive in context["archives"].values():
        # A bound at or behind the cursor no longer limits the range. As on
        # the exact path, that leg keeps its committed public mark, and
        # next_time above still stops before any later event in its lane.
        end = archive["bound_range_end_ms"] - delta
        if end > current:
            target = min(target, end)
    return {
        **context,
        "initial_prices": context["prices"],
        "target": target,
        "valuation": "PINNED_HEDGE_MARK",
        "input_cursors": (public, simulation),
    }


@dataclass(frozen=True)
class MarkPrefix:
    events: tuple
    virtual_time_ms: int
    target: int
    cursors: tuple[dict[str, int], int]
    prices: dict[str, Decimal]


def plan_mark_prefix(context, runtime_snapshot, binding, parent_target):
    """Plan one public mark boundary and the open interval following it.

    The caller must prove every market lane starts strictly after the marks
    and apply them in the writer before staging any market state.
    """
    public, simulation = context["input_cursors"]
    mark_time = context["target"] + 1
    if mark_time >= parent_target:
        return None
    actual = control_rules.actual_event_time_ms(binding, mark_time)
    events = runtime_snapshot.events_through(public, simulation, actual)
    if not events:
        return None
    after = dict(public)
    prices = dict(context["prices"])
    seen = set()
    for event in events:
        if (event.event_time_ms != actual or event.source_kind != "PUBLIC"
                or event.event_kind != "MARK_INDEX" or event.event_phase != 30
                or event.track_id not in prices or event.track_id in seen):
            return None
        seen.add(event.track_id)
        prices[event.track_id] = Decimal(event.payload["mark_price"])
        after[event.track_id] = event.event_sequence
    delta = actual - mark_time
    next_input = runtime_snapshot.next_time(after, simulation, parent_target + delta)
    target = parent_target if next_input is None else next_input - delta - 1
    for archive in context["archives"].values():
        end = archive["bound_range_end_ms"] - delta
        if end >= mark_time:
            target = min(target, end)
    if target <= mark_time:
        return None
    # Reject possible liquidation and tier crossings before preparing actors.
    # Exact mark projection and liquidation detection still run at mark_time.
    if prices != context["prices"] and not safe_envelope(
        cash=context["cash"], legs=context["legs"], margin_mode=context["margin_mode"],
        reserved_margin=context["reserved"],
        bounds={tid: (min(old, prices[tid]), max(old, prices[tid]))
                for tid, old in context["prices"].items()},
    ):
        return None
    return MarkPrefix(events, mark_time, target, (after, simulation), prices)


def validate_input_cursors(connection, run_id, expected):
    public = {
        str(row[0]): int(row[1])
        for row in connection.execute(
            "SELECT track_id,last_event_sequence FROM replay_hedge_track_public_projection WHERE run_id=?",
            (run_id,),
        )
    }
    simulation = connection.execute(
        "SELECT last_event_sequence FROM replay_hedge_input_projection WHERE run_id=? AND source_kind='SIMULATION'",
        (run_id,),
    ).fetchone()
    return simulation is not None and (public, int(simulation[0])) == expected
