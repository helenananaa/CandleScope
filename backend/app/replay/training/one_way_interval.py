"""Atomic ONE_WAY BAR jumps over aligned, interaction-free close cohorts."""

import asyncio
from decimal import Decimal

from app.data_engine.interval_policy import parse_interval_ms

from . import control_rules
from .multi_interval import ordered_equity_summary
from .tape_phases import TapeRiskBoundary, require_safe_prices


def eligible(binding, snapshots, target, settings):
    if (not settings.replay_fast_forward_optimization_enabled
            or binding.get("account_model") != "TOUCH_OR_TAPE_V2"
            or binding.get("funding_mode") != "OFF"
            or binding.get("account_status") != "ACTIVE"
            or binding.get("account_data_mode") != "APPROX_PROXY"):
        return False
    step = parse_interval_ms(binding["base_interval"])
    if not step or target - snapshots[0][1]["cursor"]["virtual_time_ms"] < 2 * step:
        return False
    return any(not control_rules.snapshot_is_flat(s) for _, s in snapshots) and not any(
        order["status"] in {"OPEN", "PARTIALLY_FILLED"}
        and not (order["order_type"] == "LIMIT" and order.get("reduce_only")
                 and order.get("status_reason") != "TAPE_TRIGGERED")
        for _, s in snapshots for order in s["components"]["orders"]
    )


async def plan_groups(owner, command, binding, snapshots, start, target):
    step = parse_interval_ms(binding["base_interval"])
    # Bounded work per commit and per deferred curve. Never include the terminal bar.
    target = min(target, start + step * 8192)
    # safe_end in each actor clips its plan before the first possible touch.
    sources = await asyncio.gather(*(
        owner.replay_service.plan_source_chunk(
            track["adapter_session_id"], target_time_ms=target,
            max_events=8192, indexed=True,
        ) for track, _ in snapshots
    ))
    plans = []
    for (track, snapshot), source in zip(snapshots, sources, strict=True):
        if not source or not getattr(source["index"], "shared", False):
            return None
        index, end = source["index"], source["end"]
        if end - source["start"] < 2 or index.market.base_ms != step:
            return None
        target = min(target, index.times[end - 1])
        plans.append(dict(source, run_id=command.run_id, track_id=track["track_id"],
                          session_id=track["adapter_session_id"], snapshot=snapshot))
    for plan in plans:
        plan["end"] = plan["index"].end_for_time(target)
        if not 2 <= plan["end"] - plan["start"] <= 8192:
            return None
    bounds = await asyncio.to_thread(lambda: {
        plan["track_id"]: plan["index"].closes.range_bounds(start=plan["start"], end=plan["end"])
        for plan in plans
    })
    # Same contract rules as trade-price marks. The commit barrier checks the
    # account fingerprint and every source revision again before publication.
    try:
        context = await owner.store.base_store.run_extension_read(
            lambda c: require_safe_prices(owner.store, c, command.run_id, bounds))
    except TapeRiskBoundary:
        return None
    if set(context["initial_prices"]) != set(bounds):
        return None
    return await asyncio.to_thread(_groups, command, binding, plans, context, start, target, step)


def _groups(command, binding, plans, context, start, target, step):
    from .multi_interval_advance import indexed_command

    events = []
    count = plans[0]["end"] - plans[0]["start"]
    for plan in plans:
        idx = plan["index"]
        rows = idx.market.timed_closes(plan["start"], plan["end"])
        if len(rows) != count or not start < rows[0][0] <= start + step:
            return None
        for i, (at, price) in enumerate(rows):
            if at != target - (count - 1 - i) * step:
                return None
            events.append((at, 20, plan["track_id"], idx.start + plan["start"] + i + 1, Decimal(price)))
    marks = dict(context["initial_prices"])
    summary = ordered_equity_summary(cash=context["cash"], legs=context["legs"],
                                     initial_prices=marks, events=events)
    # Keep a separate restorable low point only when it lies inside the jump.
    trough = summary["trough_time_ms"]
    ends = [trough, target] if trough and start < trough < target else [target]
    groups = []
    consumed = 0
    for end in ends:
        selected = [e for e in events if start < e[0] <= end]
        part = summary if len(ends) == 1 else ordered_equity_summary(
            cash=context["cash"], legs=context["legs"], initial_prices=marks, events=selected)
        tracks, commands = [], []
        for plan in plans:
            snapshot = plan["snapshot"]
            phase = dict(plan, start=plan["start"] + consumed, end=plan["index"].end_for_time(end),
                         snapshot=dict(snapshot, revision=snapshot["revision"] + consumed),
                         first_mark=None, last_mark=None)
            tracks.append(phase)
            commands.append(indexed_command(phase, command, end))
        basis = dict(schema="multi-bar-close.v1", start_time_ms=start, end_time_ms=end,
                     cash=str(context["cash"]), initial_prices={k: str(v) for k, v in marks.items()},
                     events=[[*e[:4], str(e[4])] for e in sorted(selected)],
                     legs=[dict(track_id=l.track_id, side=l.side, quantity=str(l.quantity),
                                entry=str(l.entry), rule=l.rule.to_dict()) for l in context["legs"]])
        groups.append(dict(run_id=command.run_id, command_id=command.command_id + ":multi:" + str(start),
                           start_time=start, target=end, actual_delta=control_rules.actual_event_time_ms(binding, end) - end,
                           tracks=tracks, commands=commands, summary=part, basis=basis, close_marks=True,
                           selected_session_id=binding["adapter_session_id"], policy=binding["time_disclosure_policy"],
                           parent_command=command, fingerprint=context["fingerprint"]))
        marks.update((event[2], event[4]) for event in selected)
        consumed += len(selected) // len(plans)
        start = end
    return groups
