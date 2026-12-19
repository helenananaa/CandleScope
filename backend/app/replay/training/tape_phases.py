
"""Bounded tape intervals sharing a durable publication barrier.

ONE_WAY ranges prove a trade-price risk envelope. HEDGE ranges stop before the
next pinned input and prove both legs at their unchanged public marks. Both
retain exact source order and deferred curves. ONE_WAY ranges keep two
complete-cohort review anchors. A HEDGE mark window keeps the number of review
nodes its run records (``hedge_review_nodes``): 2 (the median trade time and the
end) or 1 (the end). An account interaction aborts the unpublished batch for the
scalar coordinator.
"""

import json
import time
from bisect import bisect_right
from collections import Counter
from contextlib import nullcontext
from decimal import Decimal

from app.core.gc_policy import replay_batch_gc
from app.replay.training.persistence import account_marks as account_marks_ops
from app.replay.training.persistence import portfolio as portfolio_ops

from ..canonical import canonical_json
from ..checkpoints import CheckpointPlan
from ..constants import CommandType, REPLAY_PROTOCOL
from ..models import ReplayCommand
from ..multi_phase_commit import BatchStopRequested, commit_actor_phases
from ..sources.prepared_tape import TapePipeline
from ..storage import checkpoint_delta
from . import control_rules as control_rules_ops
from . import service_validation as service_validation_ops
from .account import InstrumentRule, isolated_margin_key
from .anchor_codec import PreparedAnchor
from .multi_interval import IntervalLeg, safe_envelope
from .phase_projection import PhaseSummary
from .review import PreparedReview, TapeReviewWindow
from .persistence.liquidation import MarkBatchAccounting
from .multitrack import StableMarketEvent, TapeEventKeys, PreparedGlobalEventHashes

MAX_COHORTS = 16
MAX_EVENTS_PER_TRACK = 8192


class TapeRiskBoundary(Exception):
    """The speculative batch must be replayed through the interaction path."""


def record_outcome(store, outcome):
    """Count accepted intervals and each reason a range fell back to exact steps."""
    outcomes = getattr(store, "_tape_interval_outcomes", None)
    if outcomes is None:
        outcomes = store._tape_interval_outcomes = Counter()
    outcomes[outcome] += 1


def refuse(store, reason):
    record_outcome(store, reason)
    return None


def require_safe_prices(store, connection, run_id, planned_prices, planned_bounds=None):
    """Prove no liquidation anywhere in the bounded trade-price envelope.

    Read the financial basis under the writer lock. This is only permission to
    batch; exact cohort account/review writes still run afterwards.
    ``planned_bounds`` caches each track's planned low and high between the
    read-side check and the writer check of the same plan. The account and
    its marks are always read again.
    """
    account = connection.execute(
        "SELECT a.*,r.initial_equity FROM replay_training_contract_account a "
        "JOIN replay_training_run r USING(run_id) WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if account is None or account["status"] != "ACTIVE":
        raise TapeRiskBoundary()
    rows = connection.execute(
        "SELECT * FROM replay_training_market_track WHERE run_id=? ORDER BY stable_ordinal,track_id",
        (run_id,),
    ).fetchall()
    tracks = [portfolio_ops.market_track_from_row(row) for row in rows]
    portfolio = portfolio_ops.portfolio_projection(
        initial_equity=account["initial_equity"], tracks=tracks
    )
    isolated = json.loads(account["isolated_margin_json"])
    legs, bounds, initial_prices = [], {}, {}
    for track in tracks:
        if track["subscription_tier"] != "FULL":
            continue
        position = track["position"]
        quantity = Decimal(position.get("quantity", "0"))
        initial_prices[track["track_id"]] = Decimal(position.get("mark_price") or "0")
        if not quantity:
            continue
        tid = track["track_id"]
        rule = connection.execute(
            "SELECT rule_json FROM replay_training_instrument_rule WHERE run_id=? AND track_id=? ORDER BY revision DESC LIMIT 1",
            (run_id, tid),
        ).fetchone()
        if rule is None:
            raise TapeRiskBoundary()
        low = high = Decimal(position["mark_price"])
        planned = None if planned_bounds is None else planned_bounds.get(tid)
        if planned is None:
            values = list(map(Decimal, planned_prices.get(tid, ())))
            planned = (min(values), max(values)) if values else ()
            if planned_bounds is not None:
                planned_bounds[tid] = planned
        # Same as min/max over [mark, *planned]: the mark wins ties.
        if planned and planned[0] < low:
            low = planned[0]
        if planned and planned[1] > high:
            high = planned[1]
        bounds[tid] = low, high
        legs.append(
            IntervalLeg(
                tid,
                "LONG" if quantity > 0 else "SHORT",
                abs(quantity),
                Decimal(position["entry_price"]),
                InstrumentRule.from_mapping(json.loads(rule[0])),
                Decimal(isolated.get(isolated_margin_key(tid, None), "0")),
            )
        )
    if not safe_envelope(
        cash=Decimal(portfolio["cash_balance"]) + Decimal(account["overlay_cash"]),
        legs=legs,
        bounds=bounds,
        margin_mode=account["margin_mode"],
        reserved_margin=Decimal(portfolio["reserved_margin"]),
    ):
        raise TapeRiskBoundary("price envelope")
    if any(Decimal(leg.rule.contract_size) != 1 for leg in legs):
        raise TapeRiskBoundary()
    return dict(
        cash=Decimal(portfolio["cash_balance"]) + Decimal(account["overlay_cash"]),
        legs=legs,
        initial_prices=initial_prices,
        fingerprint=account_marks_ops.hedge_risk_fingerprint(connection, run_id=run_id),
    )


def coordinator_waves(store, command, binding, job, budget):
    """Renew a bounded scan window only for a progressing durable tape job."""
    while True:
        before = (
            None if job is None else (job["current_virtual_time_ms"], job["consumed"])
        )
        yield from range(budget)
        if (
            job is None
            or binding.get("source_kind") != "AGG_TRADE"
            or (command.run_id, command.command_id)
            not in getattr(store, "_multi_interval_commands", ())
            or job["status"] != "RUNNING"
            or (job["current_virtual_time_ms"], job["consumed"]) <= before
        ):
            return


def update_intent(store, connection, run_id):
    """Bookmark every committed cohort, including exact fallback interactions."""
    intents = connection.execute(
        "SELECT command_id,session_id,plan_json FROM replay_training_advance_intent "
        "WHERE run_id=? AND command_id=? AND status='RUNNING'",
        (run_id, store._tape_intent_commands[run_id]),
    ).fetchall()
    for intent in intents:
        plan = json.loads(intent["plan_json"])
        if plan.get("schema") != "tape-cohort-advance.v1":
            continue
        rows = connection.execute(
            "SELECT s.session_id,s.state_hash,s.source_sequence,s.revision,t.virtual_time_ms FROM replay_session s JOIN replay_training_market_track t ON t.adapter_session_id=s.session_id WHERE t.run_id=? AND t.subscription_tier='FULL' ORDER BY t.stable_ordinal",
            (run_id,),
        ).fetchall()
        if len({r["virtual_time_ms"] for r in rows}) != 1:
            raise ValueError("tape intent requires a complete global cohort")
        plan.update(
            latest_tracks=[dict(r) for r in rows],
            risk_fingerprint=account_marks_ops.hedge_risk_fingerprint(connection, run_id=run_id),
        )
        selected = next(r for r in rows if r["session_id"] == intent["session_id"])
        cursor = {
            k: selected[k] for k in ("source_sequence", "virtual_time_ms", "revision")
        }
        connection.execute(
            "UPDATE replay_training_advance_intent SET plan_json=?,latest_cursor_json=? WHERE run_id=? AND command_id=?",
            (
                canonical_json(plan),
                canonical_json(cursor),
                run_id,
                intent["command_id"],
            ),
        )


async def try_advance(owner, *, command, binding, tracks, snapshots, target, runtime_snapshot=None,
                      source_goal=None, settled_marks=(), stop_event=None, wait_for_pause_lookup=None,
                      read_ahead=None):
    service, store = owner.replay_service, owner.store
    hedge = binding.get("position_mode") == "HEDGE"
    if not service.settings.replay_fast_forward_optimization_enabled:
        return refuse(store, "disabled")
    if (
        binding.get("source_kind") != "AGG_TRADE"
        or binding.get("position_mode") not in {"ONE_WAY", "HEDGE"}
        or (source_goal is not None and len(tracks) != 1)
        or binding.get("funding_mode") == "SANDBOX_FIXED"
        or (not hedge and binding.get("funding_mode") != "OFF")
        or binding.get("book_mode", "OFF") != "OFF"
        or binding.get("account_data_mode") == "HISTORICAL_EXACT"
        or not 1 <= len(tracks) <= 8
    ):
        return refuse(store, "ineligible_binding")
    if any(s["state"] != "PAUSED" or s["cursor"].get("at_end") for _, s in snapshots):
        return refuse(store, "track_not_paused_or_at_end")
    clocks = {s["cursor"]["virtual_time_ms"] for _, s in snapshots}
    if len(clocks) != 1:
        return refuse(store, "clock_diverged")
    with replay_batch_gc():
        return await _advance_batch(
            owner, command=command, binding=binding, tracks=tracks, snapshots=snapshots,
            target=target, runtime_snapshot=runtime_snapshot, source_goal=source_goal,
            settled_marks=settled_marks, current=clocks.pop(), hedge=hedge,
            read_ahead=read_ahead,
            # Previously settled inputs still need their global ordering rows.
            stop_event=None if settled_marks else stop_event,
            wait_for_pause_lookup=None if settled_marks else wait_for_pause_lookup,
        )


async def _advance_batch(owner, *, command, binding, tracks, snapshots, target, runtime_snapshot,
                         source_goal, settled_marks, current, hedge, stop_event, wait_for_pause_lookup,
                         read_ahead):
    service, store = owner.replay_service, owner.store
    # Phases, review nodes and intervals per mark window. A run keeps its
    # rule for life, so restarts and retries rebuild the same phases.
    per = binding["hedge_review_nodes"] if hedge else 2
    valuation_start = current
    started = time.perf_counter()
    upcoming = read_ahead.take_plans() if read_ahead is not None else {}
    if settled_marks:
        if not hedge or any(e.event_phase != 30 for e in settled_marks):
            return refuse(store, "unsettled_input")
        # Only the valuation clock moved. Actor commands below still advance
        # from the last committed market cursor, including the idle gap.
        valuation_start = control_rules_ops.virtual_event_time_ms(
            binding, max(e.actual_event_time_ms for e in settled_marks)
        )
        if not current <= valuation_start < target:
            return refuse(store, "mark_outside_interval")
    # A single ONE_WAY track also has its full price envelope checked under
    # the writer lock, including reserved margin. Keep multi-market resting
    # orders on their existing path when marks depend on every trade.
    order_tracks = set()
    for track, snapshot in snapshots:
        for order in snapshot["components"]["orders"]:
            if order["status"] not in {"OPEN", "PARTIALLY_FILLED"}:
                continue
            if ((not hedge and len(tracks) != 1) or order["order_type"] == "MARKET"
                    or order.get("status_reason") == "TAPE_TRIGGERED"):
                return refuse(store, "open_order")
            order_tracks.add(track["track_id"])
    context = None
    if hedge:
        from .hedge_tape_interval import prepare_context
        context = await prepare_context(
            owner, run_id=command.run_id, binding=binding, tracks=tracks,
            current=valuation_start, target=target, runtime_snapshot=runtime_snapshot,
        )
        if context is None:
            return None  # prepare_context recorded its own reason.
    parent_target = target
    if hedge:
        target = context["target"]
    if source_goal is not None:
        # Keep the entire final timestamp on the exact-count path: the user's
        # requested event may be in the middle of a same-time trade cohort.
        target = min(target, source_goal.target_virtual_time_ms - 1)
    plans = {}
    limits = {}
    blocks = {}
    prices = {}
    prefixes = []
    if hedge:
        initial_cursors = context["input_cursors"]
        phase_fingerprint = context["fingerprint"]
    cap = target
    for track, snapshot in snapshots:
        if stop_event is not None and stop_event.is_set():
            return None
        sid = service_validation_ops.track_session_id(track)
        controlled = await owner._ensure_track_controller(
            session_id=sid,
            client_instance_id=command.client_instance_id,
            command_id=command.command_id,
            known_snapshot=snapshot,
        )
        if controlled["revision"] != snapshot["revision"]:
            return refuse(store, "controller_revision")
        # The broker knows strict limit crosses, triggered stops and orphaned
        # reduce-only orders. Screen each track before taking the common cap.
        # Even when screening returns one unsafe event for scalar progress,
        # the last timestamp (including all ties) is excluded below.
        plan = await service.plan_source_chunk(
            sid,
            target_time_ms=target,
            max_events=min(MAX_EVENTS_PER_TRACK, service.settings.event_buffer_size),
            screen_interactions=track["track_id"] in order_tracks,
            prepare_tape=True,
            resident_plan=upcoming.get(sid),
        )
        if (hedge and not plans and not plan["event_times_ms"] and not order_tracks
                and not settled_marks and source_goal is None):
            from .hedge_tape_interval import following_mark_prefixes, plan_mark_prefix

            prefix = plan_mark_prefix(context, runtime_snapshot, binding, parent_target)
            if prefix is not None:
                prefixes = following_mark_prefixes(
                    prefix, context, runtime_snapshot, binding, parent_target,
                    limit=read_ahead.window_limit if read_ahead is not None else 3,
                )
                valuation_start = prefix.virtual_time_ms
                cap = target = prefixes[-1].target
                plan = await service.plan_source_chunk(
                    sid, target_time_ms=target,
                    max_events=min(MAX_EVENTS_PER_TRACK, service.settings.event_buffer_size),
                    screen_interactions=False, prepare_tape=True,
                    resident_plan=upcoming.get(sid),
                )
        blocks[sid] = plan.get("prepared_tape")
        limits[sid] = plan["max_events"]
        times = tuple(plan["event_times_ms"])
        if not times:
            return refuse(store, "no_source_event")
        if times[0] <= valuation_start:
            return refuse(store, "source_at_cursor")
        # A validated lookahead beyond the last cohort proves it is both
        # complete and nonterminal. Do not force each offset market through
        # a separate scalar barrier just before every pinned mark.
        block = blocks[sid]
        if block is None or block.next_time is None or block.next_time <= times[-1]:
            cap = min(cap, times[-1] - 1)
        else:
            cap = min(cap, block.next_time - 1)
        plans[sid] = times
        prices[sid] = tuple(plan["event_prices"])
    if stop_event is not None and stop_event.is_set():
        return None
    times = sorted({t for values in plans.values() for t in values if current < t <= cap})
    windows = []
    if prefixes:
        from .hedge_tape_interval import complete_mark_windows
        windows = complete_mark_windows(prefixes, plans, times, cap)
        if not windows:
            return refuse(store, "incomplete_mark_window")
        # Speculative reads can run out of rows in a later mark window.
        # Start that window with a fresh per-track budget so varying the
        # commit size cannot introduce extra midpoint and review frames.
        # Still accept a bounded prefix when a single window exceeds the cap.
        if len(windows) > 1 and cap < windows[-1][0].target:
            windows.pop()
    if len(times) < 2:
        return refuse(store, "single_cohort")
    while not hedge:
        planned_prices = {
            track["track_id"]: prices[service_validation_ops.track_session_id(track)][
                : bisect_right(plans[service_validation_ops.track_session_id(track)], times[-1])
            ]
            for track, _ in snapshots
        }
        planned_bounds = {}
        try:
            context = await store.base_store.run_extension_read(
                lambda c: require_safe_prices(store, c, command.run_id, planned_prices, planned_bounds)
            )
            break
        except TapeRiskBoundary as error:
            if str(error) != "price envelope":
                return refuse(store, "risk_boundary")
            times = times[: len(times) // 2]
            if len(times) < 2:
                return refuse(store, "price_envelope")
    from .tape_interval import prepare_intervals, persist_interval, PreparedIntervalRecord
    from ..timing import timed_to_thread

    def prepare():
        intervals, endpoints, batches = [], [], []
        offset = control_rules_ops.actual_event_time_ms(binding, current) - current
        prepared_events = 0
        for prefix, selected in windows or [(None, times)]:
            if prepared_events >= 2048:
                # Preparing a long sequence of pure Python rows on one
                # worker can starve the event loop even before SQL starts.
                time.sleep(0.0001)
                prepared_events = 0
            basis = context if prefix is None else {
                **context, "input_cursors": prefix.cursors, "initial_prices": prefix.prices,
            }
            parts, ends = prepare_intervals(
                basis, snapshots, plans, prices, selected, binding=binding,
                current=valuation_start if prefix is None else prefix.virtual_time_ms,
                revision_offset=len(intervals), nodes=per,
            )
            intervals.extend(parts)
            endpoints.extend(ends)
            # Reuse the curve basis to validate the order of every print.
            for part in parts:
                events = part["basis"]["events"]
                batches.append(TapeEventKeys.from_basis(events, offset))
                prepared_events += len(events)
        return intervals, endpoints, batches

    intervals, endpoints, batches = await timed_to_thread(
        "tape_interval_prepare", prepare,
    )
    # Previously settled marks already contributed to progress. Newly staged
    # marks contribute once, and only after the entire transaction commits.
    phases, stable = [], []
    pinned_portfolio = None
    phase_marks = {}
    mark_accounting = None
    tape_window = None
    risk_window = read_ahead.risk_window if read_ahead is not None else nullcontext
    bases = {}
    prepared_review = None

    def prepare_basis(connection):
        nonlocal prepared_review
        if hedge:
            prepared_review = PreparedReview.prepare(connection, command.run_id)
        for sid in plans:
            bases[sid] = checkpoint_delta.read_delta_basis(connection, sid)

    previous = current
    for ordinal, at in enumerate(endpoints):
        commands, expected = [], {}
        # ONE_WAY preparation already found each phase's revealed low and
        # high while walking the same prints.
        known = intervals[ordinal].get("price_bounds")
        bounds = {} if known is None else known
        prepared_tape = {}
        for track, snapshot in snapshots:
            sid, tid = service_validation_ops.track_session_id(track), track["track_id"]
            first = bisect_right(plans[sid], previous)
            last = bisect_right(plans[sid], at)
            if first < last and known is None:
                values = list(map(Decimal, prices[sid][first:last]))
                bounds[sid] = min(values), max(values)
            if blocks[sid] is not None:
                prepared_tape[sid] = blocks[sid].slice(first, last, snapshot["revision"] + ordinal, at)
            sequence = snapshot["cursor"]["source_sequence"]
            expected[sid] = (
                snapshot["revision"] + ordinal,
                sequence + first,
                sequence + last,
            )
            commands.append(
                (
                    sid,
                    ReplayCommand(
                        protocol=REPLAY_PROTOCOL,
                        command_id=control_rules_ops.multi_command_id(
                            command.command_id,
                            tid,
                            "tape_batch",
                            snapshot["revision"] + ordinal,
                        ),
                        client_instance_id=command.client_instance_id,
                        expected_revision=snapshot["revision"] + ordinal,
                        type=CommandType.ADVANCE_BY,
                        payload={"ms": at - previous},
                    ),
                )
            )
        market_events = batches[ordinal]
        prefix = windows[ordinal // per][0] if windows and ordinal % per == 0 else None
        mark_writer = None
        prefix_events = settled_marks if ordinal == 0 else ()
        if prefix is not None:
            prefix_events = tuple(
                StableMarketEvent(e.event_time_ms, e.event_phase, e.stable_track_id, e.event_sequence)
                for e in prefix.events
            )
            mark_writer = store._hedge_input_write_operation(
                command.run_id, events=prefix.events, virtual_time_ms=prefix.virtual_time_ms
            )
            stable.extend(event.ordering_key for event in prefix_events)
        ordered = (TapeEventKeys(tuple(e.ordering_key for e in prefix_events) + market_events.keys)
                   if prefix_events else market_events)
        encoded = {}
        prepared_deltas = {}
        interval_command_id = (command.command_id + ":tape:" + str(int(ordinal % per == per - 1))
                               + ":" + str(at))

        def prepare_candidates(mutations, encoded=encoded, ordered=ordered, ordinal=ordinal,
                               deltas=prepared_deltas, market_count=len(market_events),
                               interval=intervals[ordinal], cid=interval_command_id):
            encoded["hashes"] = PreparedGlobalEventHashes.prepare(ordered, market_count=market_count)
            encoded["interval"] = PreparedIntervalRecord.prepare(interval, command.run_id, cid)
            for sid, mutation in mutations.items():
                if isinstance(mutation.checkpoint, CheckpointPlan):
                    # Hash the planned envelope here, not on the event loop.
                    # The writer and the review recorder read its digest.
                    mutation.checkpoint.seal()
                if mutation.checkpoint is not None:
                    delta = checkpoint_delta.prepare_delta(mutation.checkpoint, bases.get(sid), ordinal)
                    if delta is not None:
                        deltas[sid] = delta
            # The writer reuses these exact checkpoints for review anchors
            # after checking each digest against the active row. ONE_WAY
            # phases rarely add a review event, so only HEDGE compresses here.
            encoded["checkpoints"] = {
                sid: PreparedAnchor.prepare(mutation.checkpoint, delta=deltas.get(sid), encode=hedge)
                for sid, mutation in mutations.items()
                if mutation.checkpoint is not None
            }

        def before(connection, expected=expected, ordinal=ordinal, bounds=bounds,
                   prefix=prefix, mark_writer=mark_writer, prefix_events=prefix_events):
            nonlocal phase_fingerprint, pinned_portfolio, mark_accounting, tape_window
            if ordinal == 0 and pipeline is not None:
                pipeline.write_started = time.perf_counter()
            active_bounds = getattr(store, "_tape_interval_bounds", None)
            if active_bounds is None:
                active_bounds = store._tape_interval_bounds = {}
            for sid in expected:
                active_bounds.pop(sid, None)
            active_bounds.update(bounds)
            for sid, (revision, first, _) in expected.items():
                row = connection.execute(
                    "SELECT revision,source_sequence FROM replay_session WHERE session_id=?",
                    (sid,),
                ).fetchone()
                if row is None or tuple(row) != (revision, first):
                    raise ValueError("tape phase lost its committed source basis")
            if ordinal == 0 or prefix is not None:
                pinned_portfolio = None
                phase_marks.clear()
                if ordinal == 0:
                    phase_fingerprint = context["fingerprint"]
                    # Each retry gets a fresh cache. Adjacent windows contain
                    # only public marks and screened trades; funding, fills
                    # and liquidation executions cannot cross this batch.
                    mark_accounting = MarkBatchAccounting() if len(windows) > 1 else None
                    if mark_accounting is not None:
                        tape_window = TapeReviewWindow.open(
                            connection, command.run_id, endpoints[0], endpoints[-1],
                        )
                if phase_fingerprint != account_marks_ops.hedge_risk_fingerprint(
                    connection, run_id=command.run_id
                ):
                    raise TapeRiskBoundary()
                if hedge:
                    from .hedge_tape_interval import validate_input_cursors
                    prior = initial_cursors if ordinal == 0 else windows[ordinal // per - 1][0].cursors
                    if not validate_input_cursors(connection, command.run_id, prior):
                        raise TapeRiskBoundary()
                    if mark_writer is not None:
                        if mark_writer(connection) != prefix_events:
                            raise TapeRiskBoundary()
                        with risk_window():
                            phase_fingerprint = store._finalize_hedge_inputs_in_transaction(
                                connection, run_id=command.run_id, risk_virtual_time_ms=prefix.virtual_time_ms,
                                cached_fingerprint=phase_fingerprint,
                                mark_accounting=mark_accounting,
                            )
                        if (phase_fingerprint is None or not validate_input_cursors(
                                connection, command.run_id, prefix.cursors)):
                            raise TapeRiskBoundary()
                        if connection.execute(
                            "SELECT 1 FROM replay_training_liquidation_case WHERE run_id=? "
                            "AND state NOT IN ('COMPLETED','BANKRUPT','FAILED_CLOSED','RECOVERED_AFTER_CANCEL') LIMIT 1",
                            (command.run_id,),
                        ).fetchone():
                            raise TapeRiskBoundary()
                else:
                    require_safe_prices(store, connection, command.run_id, planned_prices, planned_bounds)
            if ordinal == 0:
                intent = store._advance_intent_writer(
                    run_id=command.run_id,
                    command_id=command.command_id,
                    command=command.to_dict(),
                    session_id=binding["adapter_session_id"],
                    initial_cursor=command.expected_cursor.to_dict(),
                    target_virtual_time_ms=parent_target,
                    plan={"schema": "tape-cohort-advance.v1", **(
                        {"target_source_sequence": source_goal.target_source_sequence}
                        if source_goal is not None else {}
                    )},
                    summary=None,
                )(connection)
                if intent["status"] != "RUNNING":
                    raise ValueError("tape parent intent is already terminal")
            if hedge:
                # Each phase is staged by one serialized SQLite writer. Bind
                # its metadata to that connection, never to a later command.
                phase = PhaseSummary.load(connection, command.run_id)
                for sid in expected:
                    store._pinned_tape_phases[sid] = (connection, phase)

        def after(
            connection, expected=expected, at=at, ordered=ordered, ordinal=ordinal,
            encoded=encoded, cid=interval_command_id
        ):
            nonlocal pinned_portfolio
            for sid, (_, _, last) in expected.items():
                row = connection.execute(
                    "SELECT s.source_sequence,t.virtual_time_ms FROM replay_session s JOIN replay_training_market_track t ON t.adapter_session_id=s.session_id WHERE s.session_id=?",
                    (sid,),
                ).fetchone()
                if row is None or tuple(row) != (last, at):
                    raise ValueError("tape phase missed its complete cohort")
            if connection.execute(
                "SELECT 1 FROM replay_training_liquidation_case WHERE run_id=? AND state NOT IN ('COMPLETED','BANKRUPT','FAILED_CLOSED','RECOVERED_AFTER_CANCEL') LIMIT 1",
                (command.run_id,),
            ).fetchone():
                raise TapeRiskBoundary()
            if hedge:
                with risk_window():
                    fingerprint = store._finalize_hedge_inputs_in_transaction(
                        connection, run_id=command.run_id, risk_virtual_time_ms=at,
                        cached_fingerprint=phase_fingerprint, phase_marks=phase_marks,
                    )
                if fingerprint != phase_fingerprint:
                    raise TapeRiskBoundary("fixed-mark account basis changed")
            recorded = store._record_global_events_in_transaction(
                connection,
                run_id=command.run_id,
                ordered=ordered,
                materialize_portfolio=False,
                prepared_hashes=encoded["hashes"],
                tape_review_session=binding["adapter_session_id"] if hedge else None,
                anchor_checkpoints=None if hedge else encoded["checkpoints"],
                # Neither phase can commit in isolation. Only the endpoint
                # can be a restart boundary for this parent command.
                defer_intent=ordinal + 1 < len(endpoints),
            )
            persist_interval(
                store,
                connection,
                run_id=command.run_id,
                command_id=cid,
                prepared=encoded["interval"],
                interval=intervals[ordinal],
            )
            if hedge:
                # The nodes of one mark window share one writer transaction
                # and each has just revalidated the same risk fingerprint. Only
                # reuse the financial summary, never cursors or review history.
                if pinned_portfolio is None:
                    from .review_account import capture_account
                    pinned_portfolio = capture_account(connection, command.run_id, tape_review=True)
                # An unchanged public mark has no financial SOURCE_EVENT
                # descriptor. Still retain each committed phase as a usable
                # historical review/fork anchor, not only an invisible curve.
                store._append_review_timeline_event(
                    connection, run_id=command.run_id,
                    session_id=binding["adapter_session_id"],
                    context={"kind": "DIRECT", "category": "SYSTEM", "event_type": "HEDGE_TAPE_INTERVAL",
                             "continue_tape_batch": ordinal > 0,
                             "tape_window": tape_window,
                             "share_mark": ordinal % per == 1,
                             "include_source": bool(recorded["inserted"])},
                    state=None, checkpoint=None, now_ms=store.base_store._validated_now_ms(),
                    pinned_portfolio=pinned_portfolio,
                    phase_checkpoints=encoded["checkpoints"],
                    prepared_review=prepared_review,
                )

        phases.append(
            dict(commands=commands, before=before, after=after, tape_summary=True,
                 tape_endpoint=ordinal % per == per - 1, prepared_tape=prepared_tape,
                 prepare_candidates=prepare_candidates, prepared_deltas=prepared_deltas)
        )
        stable.extend(market_events.keys)
        previous = at
    phases[0]["prepare_basis"] = prepare_basis
    pipeline = None
    committed = False
    if wait_for_pause_lookup is not None:
        await wait_for_pause_lookup()
    if stop_event is not None and stop_event.is_set():
        return None
    if read_ahead is not None and source_goal is None and not order_tracks and endpoints[-1] < parent_target:
        read_ahead.schedule(service, phases[-1]["prepared_tape"], parent_target)
        if windows and windows[-1][0].target < parent_target:
            counts = {sid: bisect_right(values, endpoints[-1]) for sid, values in plans.items()}
            pipeline = TapePipeline(read_ahead, phases[-1]["prepared_tape"], parent_target,
                                    len(windows), counts, limits, started, stop_event=stop_event)
            phases[-1]["before_commit"] = pipeline.ready
    try:
        store._tape_intent_commands[command.run_id] = command.command_id
        active = getattr(store, "_tape_interval_active", None)
        if active is None:
            active = store._tape_interval_active = set()
        active.add(command.run_id)
        await commit_actor_phases(service, phases, tape=True, stop_event=stop_event)
        committed = True
    except BatchStopRequested:
        return None
    except TapeRiskBoundary:
        return refuse(store, "commit_risk_boundary")
    finally:
        getattr(store, "_tape_interval_active", set()).discard(command.run_id)
        getattr(store, "_portfolio_summary_runs", {}).pop(command.run_id, None)
        for sid in plans:
            getattr(store, "_tape_interval_bounds", {}).pop(sid, None)
            store._pinned_tape_phases.pop(sid, None)
        if pipeline is not None:
            await pipeline.finish(committed)
    used = getattr(store, "_multi_interval_commands", None)
    if used is None:
        used = store._multi_interval_commands = set()
    used.add((command.run_id, command.command_id))
    if hedge:
        fingerprint = await store.base_store.run_extension_read(
            lambda c: account_marks_ops.hedge_risk_fingerprint(c, run_id=command.run_id)
        )
        store._cache_committed_hedge_fingerprint(command.run_id, fingerprint)
    record_outcome(store, "accepted")
    return TapeEventKeys(tuple(stable)), endpoints[-1]
