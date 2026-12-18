import json
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from time import perf_counter

import pytest
from app.replay.training.errors import TrainingRunError
from app.replay.training import tape_phases
from app.replay.training.models import ReplayV2CommandType as C
from app.replay.training.multi_interval_store import reconstruct_portfolio_interval

from tests import test_replay_v2_training_phase5 as fixtures
from tests.fixtures.replay.hedge_input_fakes import (
    import_hedge_track_public_inputs,
    prepare_hedge_request,
)
from tests.test_replay_hedge_tape_cohort_batch import _assert_complete_global_prefix
from tests.test_replay_tape_phases import arguments
from tests.test_replay_v2_training_phase6 import _send

pytestmark = pytest.mark.anyio


async def set_review_nodes(service, run, nodes):
    assert await service.store.run_extension_write(lambda c: c.execute(
        "UPDATE replay_training_run SET hedge_review_nodes=? WHERE run_id=?", (nodes, run),
    ).rowcount) == 1


async def make_run(
    root,
    *,
    enabled,
    margin="CROSS",
    sides=("LONG", "SHORT"),
    track_count=1,
    initial_equity="10000",
    later_mark="105",
    time_policy="NONE",
    track_marks=None,
    review_nodes=None,
):
    root.mkdir()
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT",
               "ADAUSDT", "XRPUSDT", "LTCUSDT", "BNBUSDT")[:track_count]
    service = await fixtures._trade_service(
        root / "run.db",
        archive_root=root / "tape",
        symbols=symbols,
        symbol_time_offset_ms=5 if track_count > 1 else 0,
    )
    service.settings = replace(
        service.settings,
        replay_fast_forward_optimization_enabled=enabled,
        controller_ttl_seconds=600,
    )
    request = replace(
        await fixtures._trade_request(service),
        integrity_mode="SANDBOX",
        margin_mode=margin,
        initial_equity=initial_equity,
        time_disclosure_policy=time_policy,
    )
    request = await prepare_hedge_request(
        service,
        request,
        root=root,
        prefix="fixed-mark",
        book_mode="OFF",
        mark_prices=[
            "100" if i < 2 else later_mark
            for i in range(request.forward_cache_ms // 60000 + 1)
        ],
        funding_event_offset_bars=2,
        required_symbols=list(symbols),
    )
    for symbol in symbols[1:]:
        await import_hedge_track_public_inputs(
            service,
            request,
            root=root,
            prefix="second",
            symbol=symbol,
            mark_prices=track_marks,
            include_book=False,
        )
    created = await service.training.create_run(request)
    run, sid = created["run"]["run_id"], created["run"]["adapter_session_id"]
    if review_nodes is not None:
        # New runs keep one review node per mark window. review_nodes=2 makes
        # this a run created before training schema v33, before any advance.
        await set_review_nodes(service, run, review_nodes)
    await fixtures._acquire(
        service, run_id=run, selected_session_id=sid, command_id="acquire"
    )

    async def send(key, kind, payload):
        return await _send(
            service,
            run_id=run,
            session_id=sid,
            command_id=key,
            command_type=kind,
            payload=payload,
        )

    for symbol in symbols[1:]:
        await send(
            "add-" + symbol,
            C.ADD_TRACK,
            {
                "exchange": "binance",
                "market_type": "futures",
                "symbol": symbol,
                "settlement_asset": "USDT",
                "subscription_tier": "FULL",
            },
        )
    for i, symbol in enumerate(symbols):
        if i:
            viewer = await service.training.get_viewer_state(run)
            selected = await send(
                "select-" + symbol,
                C.SELECT_TRACK,
                {
                    "track_id": f"track-{i + 1}",
                    "expected_viewer_revision": viewer["semantic_view_revision"],
                },
            )
            sid = selected["session_id"]
        for side in sides:
            if margin == "ISOLATED":
                await send(
                    "margin-" + symbol + side,
                    C.ALLOCATE_ISOLATED_MARGIN,
                    {
                        "track_id": f"track-{i + 1}",
                        "position_side": side,
                        "amount": "1000",
                    },
                )
            await send(
                "open-" + symbol + side,
                C.PLACE_ORDER,
                {
                    "client_order_id": "open-" + symbol + side,
                    "position_side": side,
                    "side": "BUY" if side == "LONG" else "SELL",
                    "order_type": "MARKET",
                    "quantity": "1" if side == "LONG" else "2",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
            )
    from app.replay.training.control_rules import virtual_event_time_ms

    binding = await service.training.store.run_binding(run)
    await send(
        "prime",
        C.ADVANCE_TO,
        {
            "virtual_time_ms": virtual_event_time_ms(
                binding, request.requested_start_ms + 1010
            ),
            "stop_on_event": False,
        },
    )
    return service, run, sid, request, send


async def test_hedge_withdrawal_counts_removed_track_cash_in_run_ledger(tmp_path):
    service, run, sid, _, _ = await make_run(
        tmp_path / "removed-track", enabled=False, sides=(), track_count=3,
    )
    try:
        async def send(key, kind, payload):
            return await _send(service, run_id=run, session_id=sid, command_id=key,
                               command_type=kind, payload=payload)

        async def select(track_id):
            viewer = await service.training.get_viewer_state(run)
            selected = await send("select-" + track_id, C.SELECT_TRACK, {
                "track_id": track_id,
                "expected_viewer_revision": viewer["semantic_view_revision"],
            })
            return selected["session_id"]

        await send("deposit-third", C.DEPOSIT, {"amount": "5000", "reason": "deposit"})
        sid = await select("track-2")
        await send("withdraw-second", C.WITHDRAW, {"amount": "9000", "reason": "withdraw"})
        sid = await select("track-1")
        # Builds before review-anchored removal was refused detached the track row
        # and kept its adapter; its ledger cash stays with the run.
        def detach_like_older_build(connection):
            for table in ("replay_training_market_track", "replay_archive_pin", "replay_data_segment_ref"):
                connection.execute(f"DELETE FROM {table} WHERE run_id = ? AND track_id = 'track-2'", (run,))
            connection.execute(
                "DELETE FROM replay_training_pin WHERE run_id = ? AND pin_id = 'track-2-dataset'", (run,),
            )

        await service.training.store.base_store.run_extension_write(detach_like_older_build)

        before = await service.training.get_market_tracks(run)
        assert [track["track_id"] for track in before["tracks"]] == ["track-1", "track-3"]
        assert before["portfolio"]["cash_balance"] == "6000"
        assert before["portfolio"]["ledger"]["cash_total"] == "6000"
        with pytest.raises(TrainingRunError) as rejected:
            await send("over-ledger-limit", C.WITHDRAW, {"amount": "9000", "reason": "withdraw"})
        assert rejected.value.code == "RISK_LIMIT_EXCEEDED"
        assert (await service.training.get_market_tracks(run))["portfolio"] == before["portfolio"]

        await send("exact-ledger-limit", C.WITHDRAW, {"amount": "6000", "reason": "withdraw"})
        after = (await service.training.get_market_tracks(run))["portfolio"]
        assert after["cash_balance"] == after["ledger"]["cash_total"] == "0"
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("margin", ["CROSS", "ISOLATED"])
async def test_hedge_fixed_funding_withdrawal_reads_limits_without_audit_projection(
    tmp_path, monkeypatch, margin,
):
    service, run, sid, request, send = await make_run(
        tmp_path / "withdrawal", enabled=False, margin=margin, sides=("LONG",),
    )
    try:
        await send("fixed-funding", C.CHANGE_FUNDING_POLICY, {
            "funding_mode": "SANDBOX_FIXED", "fixed_funding_rate": "0.001",
            "funding_interval_ms": 60_000, "reason": "practice funding",
        })
        from app.replay.training.control_rules import virtual_event_time_ms

        binding = await service.training.store.run_binding(run)
        await send("apply-funding", C.ADVANCE_TO, {
            "virtual_time_ms": virtual_event_time_ms(binding, request.requested_start_ms + 75_010),
            "stop_on_event": False,
        })
        portfolio = (await service.training.get_market_tracks(run))["portfolio"]
        assert Decimal(portfolio["funding_cashflow"]) < 0
        snapshot = (await service.get_session(sid))["snapshot"]
        local = snapshot["components"]["account"]
        expected = min(
            Decimal(account[key]) for account in (portfolio, local)
            for key in ("cash_balance", "available_equity")
        )

        async def unexpected_projection(*args, **kwargs):
            pytest.fail("withdrawal built the full market and audit projection")

        with monkeypatch.context() as patch:
            patch.setattr(service.training.store, "get_market_tracks", unexpected_projection)
            await send("withdraw-with-funding", C.WITHDRAW, {"amount": "1", "reason": "practice"})

        stored = await service.store.get_command(sid, "withdraw-with-funding")
        assert Decimal(stored.command["payload"]["withdrawal_limit"]) == expected
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize(
    "margin,sides,track_count,capital_kind,review_nodes",
    [
        ("CROSS", ("LONG",), 1, None, None),
        ("CROSS", ("SHORT",), 1, None, None),
        ("CROSS", ("LONG", "SHORT"), 1, None, None),
        ("ISOLATED", ("LONG", "SHORT"), 1, None, None),
        ("CROSS", ("LONG", "SHORT"), 2, None, None),
        # Runs created before training schema v33 keep two nodes per window.
        ("CROSS", ("LONG", "SHORT"), 2, None, 2),
        ("ISOLATED", ("LONG", "SHORT"), 2, None, None),
        ("CROSS", ("LONG", "SHORT"), 8, None, None),
        ("CROSS", ("LONG", "SHORT"), 2, C.DEPOSIT, None),
        ("CROSS", ("LONG", "SHORT"), 2, C.WITHDRAW, None),
    ],
    ids=["cross-long", "cross-short", "cross-both", "isolated-both",
         "cross-two", "cross-two-two-nodes", "isolated-two", "cross-eight",
         "capital-deposit", "capital-withdraw"],
)
async def test_hedge_tape_intervals_match_scalar_across_mark_and_funding(
    tmp_path, monkeypatch, margin, sides, track_count, capital_kind, review_nodes
):
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(
        fixtures,
        "_multi_trade_sources",
        lambda *a, **kw: source(*a, trades_per_minute=60, **kw),
    )
    outcomes = []
    for enabled in (True, False):
        service, run, sid, request, send = await make_run(
            tmp_path / str(enabled),
            enabled=enabled,
            margin=margin,
            sides=sides,
            track_count=track_count,
            review_nodes=review_nodes,
        )
        try:
            if capital_kind is not None:
                before = (await service.training.get_market_tracks(run))["portfolio"]
                await send("capital-before-interval", capital_kind,
                           {"amount": "10", "reason": "interval capital parity"})
                after = (await service.training.get_market_tracks(run))["portfolio"]
                delta = Decimal(10) if capital_kind == C.DEPOSIT else Decimal(-10)
                assert Decimal(after["cash_balance"]) == Decimal(before["cash_balance"]) + delta
                assert (await service.training.get_live_market_tracks(run))["portfolio"]["equity"] == after["equity"]
                assert (await service.training.get_run(run))["equity"] == after["equity"]
            start_writes = service.store._metrics["transactions"]
            start = perf_counter()
            await send(
                "advance",
                C.ADVANCE_TO,
                {
                    "virtual_time_ms": request.requested_start_ms + 3 * 60000 - 1,
                    "stop_on_event": False,
                },
            )
            elapsed = perf_counter() - start
            writes = service.store._metrics["transactions"] - start_writes
            assert (await service.training.audit_account(run))["status"] == "PASS"
            await _assert_complete_global_prefix(service, run)
            heads = await service.training.store.get_market_track_heads(run)
            portfolio = (await service.training.get_market_tracks(run))["portfolio"]
            for resolution in ("EVENT", "1M"):
                await service.training.equity(run, resolution=resolution, limit=1000)
            curve_rows = await service.store.run_extension_read(
                lambda c: [
                    tuple(r)
                    for r in c.execute(
                        "SELECT resolution,bucket_id,source_sequence,public_time_json,equity,cash_balance,unrealized_pnl "
                        "FROM replay_equity_sample ORDER BY resolution,bucket_id"
                    )
                ]
            )
            excursions = await service.store.run_extension_read(
                lambda c: [
                    tuple(r)
                    for r in c.execute(
                        "SELECT track_id,highest_mark,lowest_mark FROM replay_training_trade_projection ORDER BY track_id,position_side"
                    )
                ]
            )
            rows = await service.store.run_extension_read(
                lambda c, run=run: c.execute(
                    "SELECT basis_json,summary_json FROM replay_multi_bar_interval WHERE run_id=? ORDER BY end_time_ms",
                    (run,),
                ).fetchall()
            )
            intervals = [
                json.loads(r[0])
                for r in rows
                if json.loads(r[0])["schema"] == "multi-tape-interval.v2"
            ]
            assert bool(intervals) == enabled
            if enabled:
                for row in rows:
                    basis, summary = map(json.loads, row)
                    if basis["schema"] != "multi-tape-interval.v2":
                        continue
                    restored = reconstruct_portfolio_interval(
                        basis, input_root=tmp_path, bucket_ms=0
                    )
                    for key in ("last", "peak", "trough", "max_drawdown"):
                        assert Decimal(restored[key]) == Decimal(summary[key])
                    # Never cross even an unchanged mark, let alone funding.
                    assert (basis["start_time_ms"] // 60000) == (
                        basis["end_time_ms"] // 60000
                    )
            outcomes.append(
                {
                    "finance": [(t["position"], t["account"]) for t in heads],
                    "equity": portfolio["equity"],
                    "positions": portfolio["positions"],
                    "orders": portfolio["orders"],
                    "fills": portfolio["fills"],
                    "curve": curve_rows,
                    "excursions": excursions,
                    "source_chain": service._sessions[sid].actor._event_chain_hash,
                    "broker": service._sessions[sid].actor._reducer.snapshot(),
                    "events": [
                        (
                            e["actual_event_time_ms"],
                            e["event_phase"],
                            e["track_id"],
                            e["source_sequence"],
                        )
                        for e in await service.training.store.global_events(run)
                    ],
                    "elapsed": elapsed,
                    "writes": writes,
                }
            )
        finally:
            await service.shutdown(step_timeout=5)
    (tmp_path / "comparison.json").write_text(json.dumps(outcomes, indent=2))
    for field in (
        "finance",
        "equity",
        "positions",
        "orders",
        "fills",
        "events",
        "curve",
        "excursions",
        "source_chain",
        "broker",
    ):
        assert outcomes[0][field] == outcomes[1][field]
    assert outcomes[0]["writes"] < outcomes[1]["writes"] / 2


async def test_hedge_tape_intervals_continue_past_an_earlier_track_input_bound(
    tmp_path, monkeypatch
):
    # An added FULL track is bound through the dataset end (the final bar's
    # open), the primary through that bar's close. Past the earlier bound the
    # exact path keeps the leg's committed mark; intervals must do the same.
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(
        fixtures,
        "_multi_trade_sources",
        lambda *a, **kw: source(*a, trades_per_minute=60, **kw),
    )
    outcomes = []
    for enabled in (True, False):
        service, run, sid, request, send = await make_run(
            tmp_path / str(enabled),
            enabled=enabled,
            sides=("LONG",),
            track_count=2,
            track_marks=["200", "200", "200", "210", "220"],
        )
        try:
            bounds = await service.store.run_extension_read(
                lambda c: dict(
                    c.execute(
                        "SELECT track_id,bound_range_end_ms FROM replay_hedge_track_public_binding WHERE run_id=?",
                        (run,),
                    ).fetchall()
                )
            )
            earlier, final = bounds["track-2"], bounds["track-1"]
            assert earlier == request.requested_start_ms + 3 * 60000 < final
            await send(
                "before-bound",
                C.ADVANCE_TO,
                {"virtual_time_ms": earlier - 1, "stop_on_event": False},
            )
            counted = dict(getattr(service.training.store, "_tape_interval_outcomes", {}))
            start_writes = service.store._metrics["transactions"]
            result = await send(
                "past-bound",
                C.ADVANCE_TO,
                {"virtual_time_ms": final - 1, "stop_on_event": False},
            )
            writes = service.store._metrics["transactions"] - start_writes
            assert result["cursor"]["virtual_time_ms"] == final - 1
            assert (await service.training.audit_account(run))["status"] == "PASS"
            await _assert_complete_global_prefix(service, run)
            recorded = service.training.store._tape_interval_outcomes
            if enabled:
                assert recorded["accepted"] > counted.get("accepted", 0)
            else:
                assert set(recorded) == {"disabled"}
            heads = await service.training.store.get_market_track_heads(run)
            # The mark committed at the earlier bound holds until the archive's
            # next mark, which lies beyond this target.
            assert {
                t["track_id"]: Decimal(t["position"]["long"]["mark_price"]) for t in heads
            } == {"track-1": Decimal("105"), "track-2": Decimal("210")}
            rows = await service.store.run_extension_read(
                lambda c: c.execute(
                    "SELECT basis_json,summary_json FROM replay_multi_bar_interval WHERE run_id=? AND start_time_ms>=?",
                    (run, earlier),
                ).fetchall()
            )
            past = [
                tuple(map(json.loads, r))
                for r in rows
                if json.loads(r[0])["schema"] == "multi-tape-interval.v2"
            ]
            assert bool(past) == enabled
            for basis, summary in past:
                restored = reconstruct_portfolio_interval(
                    basis, input_root=tmp_path, bucket_ms=0
                )
                for key in ("last", "peak", "trough", "max_drawdown"):
                    assert Decimal(restored[key]) == Decimal(summary[key])
            portfolio = (await service.training.get_market_tracks(run))["portfolio"]
            for resolution in ("EVENT", "1M"):
                await service.training.equity(run, resolution=resolution, limit=1000)
            outcomes.append(
                {
                    "finance": [(t["position"], t["account"]) for t in heads],
                    "portfolio": [
                        portfolio[k]
                        for k in (
                            "equity",
                            "cash_balance",
                            "positions",
                            "orders",
                            "fills",
                            "fees_paid",
                            "funding_cashflow",
                        )
                    ],
                    "ledger": await service.store.run_extension_read(
                        lambda c: [
                            tuple(r)
                            for r in c.execute(
                                "SELECT ledger_sequence,track_id,kind,cash_delta,virtual_time_ms,source_sequence,entry_hash "
                                "FROM replay_training_contract_ledger WHERE run_id=? ORDER BY ledger_sequence",
                                (run,),
                            )
                        ]
                    ),
                    "inputs": await service.store.run_extension_read(
                        lambda c: [
                            tuple(r)
                            for r in c.execute(
                                "SELECT track_id,last_event_sequence,state_json,input_chain_hash "
                                "FROM replay_hedge_track_public_projection WHERE run_id=? ORDER BY track_id",
                                (run,),
                            )
                        ]
                    ),
                    "curve": await service.store.run_extension_read(
                        lambda c: [
                            tuple(r)
                            for r in c.execute(
                                "SELECT resolution,bucket_id,source_sequence,public_time_json,equity,cash_balance,unrealized_pnl "
                                "FROM replay_equity_sample ORDER BY resolution,bucket_id"
                            )
                        ]
                    ),
                    "events": [
                        (
                            e["actual_event_time_ms"],
                            e["event_phase"],
                            e["track_id"],
                            e["source_sequence"],
                        )
                        for e in await service.training.store.global_events(run)
                    ],
                    "report": await service.training.report(run),
                    "source_chain": service._sessions[sid].actor._event_chain_hash,
                    "writes": writes,
                }
            )
        finally:
            await service.shutdown(step_timeout=5)
    for field in (
        "finance",
        "portfolio",
        "ledger",
        "inputs",
        "curve",
        "events",
        "report",
        "source_chain",
    ):
        assert outcomes[0][field] == outcomes[1][field]
    assert outcomes[0]["writes"] < outcomes[1]["writes"] / 2


@pytest.mark.parametrize(
    "count,restart,time_policy",
    [
        (53, False, "NONE"),
        (53, True, "NONE"),
        (53, False, "HIDE_ALL"),
        (53, True, "HIDE_ALL"),
    ],
)
async def test_exact_source_count_keeps_partial_final_cohort(
    tmp_path, monkeypatch, count, restart, time_policy
):
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(
        fixtures,
        "_multi_trade_sources",
        lambda *a, **kw: source(*a, trades_per_minute=60, trades_per_timestamp=2, **kw),
    )
    outcomes = []
    for enabled in (True, False):
        root = tmp_path / str(enabled)
        service, run, sid, _request, _send_command = await make_run(
            root, enabled=enabled, time_policy=time_policy
        )
        try:
            before = (await service.get_session_state(sid))["cursor"]["source_sequence"]
            snapshot = await service.get_session(sid)
            cmd = fixtures._command(
                run,
                "exact",
                C.ADVANCE,
                snapshot,
                {"basis": "SOURCE_EVENT", "count": count},
            )
            if enabled and restart:
                kwargs = await arguments(service, run, sid)
                goal = await service.training._ordered_source_goal(
                    kwargs["tracks"],
                    max_events=count,
                    expected_snapshot=snapshot["snapshot"],
                )
                kwargs.update(
                    command=cmd,
                    target=goal.target_virtual_time_ms,
                    source_goal=goal,
                    runtime_snapshot=await service.training.hedge_inputs.runtime_snapshot(
                        run
                    ),
                )
                assert (
                    await tape_phases.try_advance(service.training, **kwargs)
                    is not None
                )
                await service.shutdown(step_timeout=5)
                service = await fixtures._trade_service(
                    root / "run.db", archive_root=root / "tape", symbols=("BTCUSDT",)
                )
                service.settings = replace(
                    service.settings, replay_fast_forward_optimization_enabled=True
                )
            result = await service.training.command(run, cmd)
            assert result["cursor"]["source_sequence"] == before + count
            assert await service.training.command(run, cmd) == result
            count_intervals = await service.store.run_extension_read(
                lambda c, run=run: c.execute(
                    "SELECT count(*) FROM replay_multi_bar_interval WHERE run_id=?",
                    (run,),
                ).fetchone()[0]
            )
            assert bool(count_intervals) == enabled
            outcomes.append(
                (
                    result["cursor"],
                    (await service.training.get_market_tracks(run))["portfolio"][
                        "positions"
                    ],
                    service._sessions[sid].actor._event_chain_hash,
                )
            )
            assert (await service.training.audit_account(run))["status"] == "PASS"
        finally:
            await service.shutdown(step_timeout=5)
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize("nodes", [1, 2])
@pytest.mark.parametrize("policy", ["NONE", "HIDE_ALL"])
async def test_adjacent_mark_windows_match_separate_commits_after_late_rollback(tmp_path, monkeypatch, policy, nodes):
    from app.replay.training import hedge_tape_interval
    from app.replay.training.control_rules import virtual_event_time_ms

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 7)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))
    outcomes, writes = [], []
    for limit in (1, 3):
        monkeypatch.setattr(hedge_tape_interval, "MAX_MARK_INTERVALS", limit)
        service, run, sid, req, send = await make_run(
            tmp_path / str(limit), enabled=True, track_count=2, time_policy=policy,
            track_marks=["200", "200", "200", "206", "201", "209", "210", "211"],
            review_nodes=nodes,
        )
        try:
            store = service.training.store
            binding = await store.run_binding(run)
            start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
            target = start + 180000
            await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
            commit = service.store.commit_command_phases
            heads = {key: await service.get_session_state(key) for key in service._sessions}
            for session in service._sessions.values():
                session.actor._checkpoint_event_interval = 1
            def checkpoints():
                return [[(r.virtual_time_ms, r.source_sequence) for r in session.actor._checkpoints.records()]
                        for session in service._sessions.values()]

            def records(connection):
                return tuple([tuple(row) for row in connection.execute(sql, (run,))] for sql in (
                    "SELECT basis_json,summary_json FROM replay_multi_bar_interval WHERE run_id=? ORDER BY end_time_ms",
                    "SELECT data_json FROM replay_prepared_curve WHERE run_id=? ORDER BY rowid",
                    "SELECT category,event_type,virtual_time_ms,source_sequence,event_sequence,"
                    "json_extract(projection_json,'$.domain.equity'),json_extract(projection_json,'$.domain.ledger_count') "
                    "FROM replay_review_timeline_event WHERE run_id=? ORDER BY timeline_sequence",
                    "SELECT track_id,virtual_time_ms,source_sequence,event_sequence FROM replay_review_actor_anchor "
                    "WHERE run_id=? ORDER BY track_id,checkpoint_id",
                    "SELECT ledger_sequence,track_id,kind,cash_delta,entry_hash FROM replay_training_contract_ledger "
                    "WHERE run_id=? ORDER BY ledger_sequence",
                ))

            if limit == 3:
                old_ring = checkpoints()
                before = await service.store.run_extension_read(records)
                cursors = await service.training.hedge_inputs._projection_cursors(run)
                prior = await store.global_events(run)
                async def fail_late(phases):
                    # Three mark windows, one or two phases each.
                    assert len(phases) == 3 * nodes
                    rows, pre, post = phases[-1]
                    def fail(connection):
                        post(connection)
                        assert not hedge_tape_interval.validate_input_cursors(connection, run, cursors)
                        raise RuntimeError("late mark batch failure")
                    return await commit([*phases[:-1], (rows, pre, fail)])

                kwargs = await arguments(service, run, sid)
                kwargs.update(target=target, runtime_snapshot=await service.training.hedge_inputs.runtime_snapshot(run))
                with monkeypatch.context() as patch:
                    patch.setattr(service.store, "commit_command_phases", fail_late)
                    with pytest.raises(RuntimeError, match="late mark batch failure"):
                        await tape_phases.try_advance(service.training, **kwargs)
                assert await service.store.run_extension_read(records) == before
                assert await service.training.hedge_inputs._projection_cursors(run) == cursors
                assert await store.global_events(run) == prior
                assert checkpoints() == old_ring
                for key, head in heads.items():
                    assert (await service.get_session_state(key))["state_hash"] == head["state_hash"]
                    assert service._sessions[key].actor._events.after(head["sequence"]) == ()

            count = service.store._metrics["transactions"]
            response = await send("advance", C.ADVANCE_TO, dict(virtual_time_ms=target, stop_on_event=True))
            writes.append(service.store._metrics["transactions"] - count)
            assert (await service.training.audit_account(run))["status"] == "PASS"
            await _assert_complete_global_prefix(service, run)
            streams = [
                [(e.sequence, e.revision, e.virtual_time_ms, e.type.value,
                  e.data.get("snapshot", {}).get("checkpoint_count"))
                 for e in service._sessions[key].actor._events.after(head["sequence"])]
                for key, head in heads.items()
            ]
            outcomes.append((response["cursor"], response["data"]["consumed"], response["data"]["stable_order"],
                             await service.store.run_extension_read(records), streams, checkpoints(),
                             await service.training.hedge_inputs._projection_cursors(run)))
        finally:
            await service.shutdown(step_timeout=5)
    assert writes[0] - writes[1] == 2
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize("nodes", [1, 2])
async def test_adjacent_mark_restart_resumes_only_after_complete_windows(tmp_path, monkeypatch, nodes):
    import threading
    from app.replay import multi_actor_batch
    from app.replay.checkpoints import CheckpointCodec

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 7)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))
    root = tmp_path / "restart"
    service, run, sid, req, send = await make_run(
        root, enabled=True, track_count=2,
        track_marks=["200", "200", "200", "206", "201", "209", "210", "211"],
        review_nodes=nodes,
    )
    try:
        await send("past-funding", C.ADVANCE_TO, dict(
            virtual_time_ms=req.requested_start_ms + 125000, stop_on_event=False,
        ))
        kwargs = await arguments(service, run, sid)
        kwargs["runtime_snapshot"] = await service.training.hedge_inputs.runtime_snapshot(run)
        original = CheckpointCodec._encode
        workers = []
        main = threading.get_ident()

        def observed(codec, payload, **options):
            if options.get("component_bytes") is not None:
                workers.append(threading.get_ident())
            return original(codec, payload, **options)

        with monkeypatch.context() as patch:
            # Encode every checkpoint in full, here on the lane threads.
            patch.setattr(multi_actor_batch, "_PARALLEL_CHECKPOINT_BYTES", 0)
            patch.setattr(multi_actor_batch, "_MIN_PLAN_BYTES", 2**62)
            patch.setattr(CheckpointCodec, "_encode", observed)
            before = service.store._metrics["transactions"]
            events, committed = await tape_phases.try_advance(service.training, **kwargs)
            assert service.store._metrics["transactions"] == before + 1
            # Two tracks, two windows, one checkpoint per phase.
            assert len(workers) == 4 * nodes and main not in workers
            assert len({event.actual_event_time_ms for event in events if event.event_phase == 30}) == 2
        assert committed < kwargs["target"]
        prior = await service.training.store.global_events(run)
        await service.shutdown(step_timeout=5)
        service = await fixtures._trade_service(
            root / "run.db", archive_root=root / "tape",
            symbols=("BTCUSDT", "ETHUSDT"), symbol_time_offset_ms=5,
        )
        service.settings = replace(service.settings, replay_fast_forward_optimization_enabled=True)
        recovered = await service.training.command(run, kwargs["command"])
        assert recovered["data"]["recovered"] is True
        assert recovered["cursor"]["virtual_time_ms"] == kwargs["target"]
        assert await service.training.command(run, kwargs["command"]) == recovered
        assert (await service.training.store.global_events(run))[:len(prior)] == prior
        assert (await service.training.audit_account(run))["status"] == "PASS"
        await _assert_complete_global_prefix(service, run)
    finally:
        await service.shutdown(step_timeout=5)


@pytest.mark.parametrize("nodes", [1, 2])
@pytest.mark.parametrize("policy", ["NONE", "HIDE_ALL"])
async def test_mark_prefix_commits_once_or_rolls_back_with_the_market(tmp_path, monkeypatch, policy, nodes):
    from app.replay.training import hedge_tape_interval
    from app.replay.training.control_rules import virtual_event_time_ms

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 6)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))
    results, writes = [], []
    for mode in ("combined", "separate", "rollback"):
        service, run, sid, req, send = await make_run(
            tmp_path / mode, enabled=True, track_count=2, sides=("LONG",), time_policy=policy,
            track_marks=["200", "200", "200", "206", "208", "209", "210"],
            review_nodes=nodes,
        )
        try:
            store = service.training.store
            binding = await store.run_binding(run)
            start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
            await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
            prior_cursors = await service.training.hedge_inputs._projection_cursors(run)
            prior_events = await store.global_events(run)
            prior_state = await service.get_session_state(sid)
            commit = service.store.commit_command_phases
            staged = []
            review = store._review
            project = review.projection
            reused = []

            def compare_projection(connection, **kwargs):
                result = project(connection, **kwargs)
                if kwargs.get("tape_tail") is not None:
                    full = project(connection, **{**kwargs, "tape_tail": None})
                    assert result == full
                    tail = kwargs["tape_tail"]
                    totals = connection.execute(
                        """SELECT COUNT(*), SUM(length(CAST(projection_json AS BLOB)))
                           FROM replay_review_timeline_event WHERE run_id=?""", (run,),
                    ).fetchone()
                    assert (tail.event_count, tail.projection_bytes) == tuple(totals)
                    reused.append(tail.key)
                return result

            async def intercept(phases, **options):
                rows, pre, post = phases[0]

                def inspect(connection):
                    pre(connection)
                    if not hedge_tape_interval.validate_input_cursors(connection, run, prior_cursors):
                        staged.append(True)

                def finish(connection):
                    post(connection)
                    if mode == "rollback":
                        # Leave a cached candidate frame with no durable row.
                        # Retrying must not count its ledger or equity twice.
                        assert review._tape_tail is not None
                        raise tape_phases.TapeRiskBoundary()

                return await commit([(rows, inspect, finish), *phases[1:]], **options)

            with monkeypatch.context() as patch:
                patch.setattr(review, "projection", compare_projection)
                if mode == "separate":
                    patch.setattr(hedge_tape_interval, "plan_mark_prefix", lambda *args: None)
                else:
                    patch.setattr(service.store, "commit_command_phases", intercept)
                if mode == "rollback":
                    kwargs = await arguments(service, run, sid)
                    kwargs["runtime_snapshot"] = await service.training.hedge_inputs.runtime_snapshot(run)
                    assert await tape_phases.try_advance(service.training, **kwargs) is None
                    assert staged == [True]
                    assert await service.training.hedge_inputs._projection_cursors(run) == prior_cursors
                    assert await store.global_events(run) == prior_events
                    assert (await service.get_session_state(sid))["state_hash"] == prior_state["state_hash"]
                    patch.setattr(service.store, "commit_command_phases", commit)
                before = service.store._metrics["transactions"]
                response = await send("next", C.ADVANCE_TO, dict(
                    virtual_time_ms=start + 60000, stop_on_event=True,
                ))
                writes.append(service.store._metrics["transactions"] - before)
                assert reused
                if mode == "combined":
                    assert staged == [True]
            await _assert_complete_global_prefix(service, run)
            assert (await service.training.audit_account(run))["status"] == "PASS"
            events = await store.global_events(run)
            assert response["data"]["consumed"] == len(events) - len(prior_events)
            portfolio = (await service.training.get_market_tracks(run))["portfolio"]
            intervals = await service.store.run_extension_read(lambda c: [
                (json.loads(row[0]), json.loads(row[1])) for row in c.execute(
                    "SELECT basis_json,summary_json FROM replay_multi_bar_interval "
                    "WHERE run_id=? AND start_time_ms>=? ORDER BY end_time_ms", (run, start)
                )
            ])
            assert len(intervals) == nodes
            assert Decimal(intervals[0][0]["initial_prices"]["track-2"]) == 206
            timeline = await service.store.run_extension_read(lambda c: [
                tuple(row) for row in c.execute(
                    "SELECT category,event_type,virtual_time_ms,source_sequence,"
                    "json_extract(projection_json,'$.domain.equity'),"
                    "json_extract(projection_json,'$.domain.ledger_count') "
                    "FROM replay_review_timeline_event WHERE run_id=? ORDER BY timeline_sequence", (run,)
                )
            ])
            results.append((response["cursor"], response["data"]["stable_order"],
                            portfolio["positions"], portfolio["equity"], intervals, timeline,
                            await service.training.hedge_inputs._projection_cursors(run)))
        finally:
            await service.shutdown(step_timeout=5)
    assert results[0] == results[1] == results[2]
    assert writes[0] < writes[1]


async def test_resting_limit_batches_complete_cohorts_before_exact_count(
    tmp_path, monkeypatch
):
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(
        fixtures, "_multi_trade_sources",
        lambda *a, **kw: source(*a, trades_per_minute=80, trades_per_timestamp=2, **kw),
    )
    outcomes, writes = [], []
    for enabled in (True, False):
        service, run, sid, _, send = await make_run(
            tmp_path / str(enabled), enabled=enabled, sides=("LONG",),
        )
        try:
            await send("rest", C.PLACE_ORDER, {
                "client_order_id": "rest", "side": "SELL", "position_side": "LONG",
                "order_type": "LIMIT", "quantity": "1", "reduce_only": True,
                "limit_price": "110", "stop_price": None,
            })
            start = (await service.get_session_state(sid))["cursor"]["source_sequence"]
            before = service.store._metrics["transactions"]
            result = await send("exact", C.ADVANCE, {"basis": "SOURCE_EVENT", "count": 41})
            writes.append(service.store._metrics["transactions"] - before)
            assert result["cursor"]["source_sequence"] == start + 41
            actor = service._sessions[sid].actor
            assert actor._reducer.open_orders
            outcomes.append((result["cursor"], actor._event_chain_hash, actor._reducer.snapshot()))
            if enabled:
                await service.shutdown(step_timeout=5)
                root = tmp_path / str(enabled)
                service = await fixtures._trade_service(
                    root / "run.db", archive_root=root / "tape", symbols=("BTCUSDT",),
                )
                await service.get_session(sid)
                reopened = service._sessions[sid].actor
                assert reopened._event_chain_hash == outcomes[-1][1]
                assert reopened._reducer.snapshot() == outcomes[-1][2]
            assert (await service.training.audit_account(run))["status"] == "PASS"
        finally:
            await service.shutdown(step_timeout=5)
    assert outcomes[0] == outcomes[1]
    assert writes[0] < writes[1] / 2


@pytest.mark.parametrize("boundary", ["funding", "liquidation", "order"])
async def test_hedge_tape_exact_event_stop_after_safe_prefix(
    tmp_path, monkeypatch, boundary
):
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(
        fixtures,
        "_multi_trade_sources",
        lambda *a, **kw: source(*a, trades_per_minute=60, **kw),
    )
    outcomes = []
    for enabled in (True, False):
        service, run, _sid, request, send = await make_run(
            tmp_path / str(enabled),
            enabled=enabled,
            sides=("LONG",),
            initial_equity="40" if boundary == "liquidation" else "10000",
            later_mark="1" if boundary == "liquidation" else "105",
        )
        try:
            if boundary == "order":
                await send(
                    "limit",
                    C.PLACE_ORDER,
                    {
                        "client_order_id": "limit",
                        "side": "SELL",
                        "position_side": "LONG",
                        "order_type": "LIMIT",
                        "quantity": "1",
                        "reduce_only": True,
                        "limit_price": "101",
                        "stop_price": None,
                    },
                )
            result = await send(
                "advance",
                C.ADVANCE_TO,
                {
                    "virtual_time_ms": request.requested_start_ms + 3 * 60000 - 1,
                    "stop_on_event": True,
                },
            )
            assert (
                result["cursor"]["virtual_time_ms"]
                < request.requested_start_ms + 3 * 60000 - 1
            )
            portfolio = (await service.training.get_market_tracks(run))["portfolio"]
            outcomes.append(
                (
                    result["cursor"],
                    result["data"].get("event_stop"),
                    [
                        portfolio[k]
                        for k in (
                            "equity",
                            "cash_balance",
                            "positions",
                            "fees_paid",
                            "funding_cashflow",
                        )
                    ],
                )
            )
            assert (await service.training.audit_account(run))["status"] == "PASS"
        finally:
            await service.shutdown(step_timeout=5)
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize("historical_anchor", [False, True])
async def test_hedge_tape_review_fork_keeps_pinned_marks_and_export_semantics(
    tmp_path, monkeypatch, historical_anchor
):
    from app.replay.training.portfolio_history import export_intervals

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(
        fixtures,
        "_multi_trade_sources",
        lambda *a, **kw: source(*a, trades_per_minute=60, **kw),
    )
    service, run, _sid, request, send = await make_run(tmp_path / "run", enabled=True)
    try:
        await send(
            "advance",
            C.ADVANCE_TO,
            {"virtual_time_ms": request.requested_start_ms + 3 * 60000 - 1},
        )
        parent = (await service.training.get_market_tracks(run))["portfolio"]
        expected = parent
        await service.training.record_review_marker(
            run, command_id="fork-here", text="HEDGE interval endpoint"
        )
        event_id = None
        if historical_anchor:
            # A real interval anchor before funding and before the mark changed,
            # not just the ordinary command/marker after the terminal tail.
            anchor = await service.store.run_extension_read(
                lambda c: c.execute(
                    "SELECT end_time_ms,summary_json,basis_json FROM replay_multi_bar_interval "
                    "WHERE run_id=? AND end_time_ms>? AND end_time_ms<? ORDER BY end_time_ms LIMIT 1",
                    (
                        run,
                        request.requested_start_ms + 60000,
                        request.requested_start_ms + 120000,
                    ),
                ).fetchone()
            )
            event_id = await service.store.run_extension_read(
                lambda c: c.execute(
                    "SELECT event_id FROM replay_review_timeline_event WHERE run_id=? AND virtual_time_ms=? "
                    "ORDER BY timeline_sequence DESC LIMIT 1",
                    (run, anchor[0]),
                ).fetchone()[0]
            )
        review = await service.training.start_review(run, event_id=event_id)
        if historical_anchor:
            expected = review["projection"]["domain"]["portfolio"]
            assert Decimal(expected["equity"]) == Decimal(json.loads(anchor[1])["last"])
            assert expected["equity"] != parent["equity"]
        for key in (
            "equity",
            "available_equity",
            "unrealized_pnl",
            "margin_used",
            "reserved_margin",
        ):
            assert review["projection"]["domain"]["portfolio"][key] == expected[key]
        fork = await service.training.fork_run(
            run, event_id=review["selected_event_id"]
        )
        child = fork["run"]["run_id"]
        restored = (await service.training.get_market_tracks(child))["portfolio"]
        if historical_anchor:
            for key in (
                "equity",
                "available_equity",
                "unrealized_pnl",
                "margin_used",
                "reserved_margin",
            ):
                assert restored[key] == expected[key]
            assert [
                {"track_id": p["track_id"], "position_side": p["position_side"],
                 "quantity": p["position"]["quantity"]}
                for p in restored["positions"]
            ] == expected["positions"]
            assert Decimal(restored["cash_balance"]) == Decimal(
                json.loads(anchor[2])["cash"]
            )
            assert restored["fees_paid"] == parent["fees_paid"]
            assert restored["funding_cashflow"] == "0"
            heads = await service.training.store.get_market_track_heads(child)
            assert all(
                Decimal(t["position"][leg]["mark_price"]) == 100
                for t in heads
                for leg in ("long", "short")
            )
        else:
            for key in (
                "equity",
                "cash_balance",
                "positions",
                "fees_paid",
                "funding_cashflow",
            ):
                assert restored[key] == expected[key]
        assert (await service.training.audit_account(child))["status"] == "PASS"
        assert (await service.training.get_market_tracks(run))["portfolio"] == parent
        rows = await service.store.run_extension_read(
            lambda c: [
                tuple(r)
                for r in c.execute(
                    "SELECT command_id,start_time_ms,end_time_ms,summary_json,basis_json FROM replay_multi_bar_interval WHERE run_id=? ORDER BY end_time_ms",
                    (run,),
                )
            ]
        )
        snapshot = {
            "rows": rows,
            "end": rows[-1][2],
            "run_id": run,
            "versions": {},
            "settlement_asset": "USDT",
            "markets": [],
        }
        exported = [
            json.loads(line) for line in export_intervals(snapshot, input_root=tmp_path)
        ]
        assert exported[0]["schema"] == "replay.portfolio-curve-export.v3"
        assert any(row.get("kind") == "pinned_hedge_mark" for row in exported)
        assert not any(row.get("kind") == "trade_mark" for row in exported)
    finally:
        await service.shutdown(step_timeout=5)


@pytest.mark.parametrize("nodes", [1, 2])
@pytest.mark.parametrize("failure", [False, "write", "risk", "inputs"])
async def test_hedge_tape_atomic_failure_or_restart_resumes_parent(
    tmp_path, monkeypatch, failure, nodes
):
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(
        fixtures,
        "_multi_trade_sources",
        lambda *a, **kw: source(*a, trades_per_minute=60, **kw),
    )
    root = tmp_path / "run"
    service, run, sid, _request, _send_command = await make_run(root, enabled=True, review_nodes=nodes)
    try:
        kwargs = await arguments(service, run, sid)
        kwargs[
            "runtime_snapshot"
        ] = await service.training.hedge_inputs.runtime_snapshot(run)
        before = await service.get_session_state(sid)
        events_before = await service.training.store.global_events(run)
        portfolio_before = (await service.training.get_market_tracks(run))["portfolio"]
        commit = service.store.commit_command_phases

        async def intercepted(phases):
            assert service._sessions[sid].actor._events.after(before["sequence"]) == ()
            if failure in {"write", "risk"}:
                rows, pre, post = phases[-1]

                def fail(connection):
                    post(connection)
                    raise (
                        tape_phases.TapeRiskBoundary()
                        if failure == "risk"
                        else RuntimeError("injected write")
                    )

                phases = [*phases[:-1], (rows, pre, fail)]
            return await commit(phases)

        monkeypatch.setattr(service.store, "commit_command_phases", intercepted)
        if failure == "inputs":
            from app.replay.training import hedge_tape_interval

            monkeypatch.setattr(
                hedge_tape_interval, "validate_input_cursors", lambda *args: False
            )
        if failure == "write":
            with pytest.raises(RuntimeError, match="injected write"):
                await tape_phases.try_advance(service.training, **kwargs)
        else:
            result = await tape_phases.try_advance(service.training, **kwargs)
            assert (result is None) == bool(failure)
        monkeypatch.setattr(service.store, "commit_command_phases", commit)
        assert not service.training.store._pinned_tape_phases
        if failure:
            after = await service.get_session_state(sid)
            assert (after["cursor"], after["state_hash"]) == (
                before["cursor"],
                before["state_hash"],
            )
            assert await service.training.store.global_events(run) == events_before
            assert (await service.training.get_market_tracks(run))[
                "portfolio"
            ] == portfolio_before
            assert service._sessions[sid].actor._events.after(before["sequence"]) == ()
        else:
            published = service._sessions[sid].actor._events.after(before["sequence"])
            assert len(published) == 1
            event = published[0]
            assert event.type.value == "replay.snapshot"
            emitted = event.data["snapshot"]
            assert emitted["status_reason"] == "tape_cohort_batch_complete"
            current = await service.get_session_state(sid)
            assert emitted["sequence"] == event.sequence == current["sequence"]
            for key in ("revision", "state_hash", "cursor"):
                assert emitted[key] == current[key]
            await service.shutdown(step_timeout=5)
            service = await fixtures._trade_service(
                root / "run.db", archive_root=root / "tape", symbols=("BTCUSDT",)
            )
            service.settings = replace(
                service.settings, replay_fast_forward_optimization_enabled=True
            )
            recovered = await service.training.command(run, kwargs["command"])
            assert recovered["data"]["recovered"] is True
            assert recovered["cursor"]["virtual_time_ms"] == kwargs["target"]
            assert await service.training.command(run, kwargs["command"]) == recovered
            assert (await service.training.audit_account(run))["status"] == "PASS"
            await _assert_complete_global_prefix(service, run)
    finally:
        await service.shutdown(step_timeout=5)


@pytest.mark.anyio
async def test_staggered_prints_use_pinned_marks_even_without_batching(tmp_path, monkeypatch):
    # After the second minute starts, track 1 prints 101 against a pinned
    # mark of 100. A clock-only update on it followed by track 2's later
    # print must not temporarily post 101 and then reverse it.
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *args, **kw: source(*args, trades_per_minute=5, **kw))
    ledgers = []
    for enabled in (False, True):
        service, run, _, req, send = await make_run(
            tmp_path / str(enabled), enabled=enabled, sides=("LONG",), track_count=2,
        )
        try:
            start = req.requested_start_ms + 60_000
            await send("jump", C.ADVANCE_TO, dict(virtual_time_ms=start + 59_999, stop_on_event=False))
            ledger = await service.store.run_extension_read(lambda c: [
                tuple(row) for row in c.execute(
                    "SELECT virtual_time_ms,kind,cash_delta,entry_hash FROM replay_training_contract_ledger "
                    "WHERE run_id=? ORDER BY ledger_sequence", (run,))
            ])
            assert not any(at > start and kind in {"POSITION_MUTATION", "MARGIN_MUTATION"}
                           for at, kind, _, _ in ledger)
            ledgers.append(ledger)
            assert (await service.training.audit_account(run))["status"] == "PASS"
        finally:
            await service.shutdown(step_timeout=5)
    assert ledgers[0] == ledgers[1]


@pytest.mark.parametrize("nodes", [1, 2])
@pytest.mark.parametrize("time_policy", ["NONE", "HIDE_ALL"])
async def test_settled_marks_join_next_tape_phase_once(tmp_path, monkeypatch, time_policy, nodes):
    from app.replay.storage import checkpoint_delta
    from app.replay.checkpoints import CheckpointPlan
    from app.replay.training.anchor_codec import PreparedAnchor, decode_anchor_payload, resolve_anchor
    from app.replay.training.control_rules import virtual_event_time_ms
    from app.replay.training.persistence import portfolio as portfolio_ops
    from app.replay.training.review import ReviewRecorder
    from app.replay.training.review_account import capture_account

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=12, **kw))
    original = tape_phases.try_advance
    joined = []
    refresh = portfolio_ops.refresh_contract_current_equity
    valuations = []
    append = ReviewRecorder.append
    anchors = []
    resolved = []
    resolve = checkpoint_delta.resolve

    def track_resolve(connection, row):
        resolved.append(row["session_id"])
        return resolve(connection, row)

    monkeypatch.setattr(checkpoint_delta, "resolve", track_resolve)

    def check_anchor(self, connection, **kwargs):
        pinned = kwargs.get("pinned_portfolio")
        if pinned is not None:
            assert pinned == capture_account(connection, kwargs["run_id"])
            fresh = kwargs["phase_checkpoints"]
            assert len(fresh) == 2
            for candidate in fresh.values():
                assert isinstance(candidate, PreparedAnchor)
                encoded = candidate.encoded
                if encoded is None:
                    assert len(candidate.raw) >= checkpoint_delta.MIN_BYTES
                    continue
                assert decode_anchor_payload(
                    encoded.payload, encoding=encoded.encoding, raw_bytes=encoded.raw_bytes,
                    stored_bytes=encoded.stored_bytes, raw_sha256=encoded.raw_sha256,
                ) == candidate.raw
            fallback = []
            if not anchors:
                sid = next(iter(fresh))
                kwargs["phase_checkpoints"] = {**fresh, sid: b"unrelated checkpoint"}
                fallback.append(sid)
            anchors.append(pinned)
            start = len(resolved)
            result = append(self, connection, **kwargs)
            assert resolved[start:] == fallback
            for sid, candidate in fresh.items():
                anchor = connection.execute(
                    "SELECT * FROM replay_review_actor_anchor WHERE run_id=? AND adapter_session_id=? "
                    "ORDER BY checkpoint_id DESC LIMIT 1", (kwargs["run_id"], sid),
                ).fetchone()
                raw = candidate.raw
                if isinstance(raw, CheckpointPlan):
                    # A planned delta row anchors the plain bytes, a full row its wire.
                    assert resolve_anchor(connection, anchor) in (bytes(raw), raw.full())
                else:
                    assert resolve_anchor(connection, anchor) == raw
            return result
        return append(self, connection, **kwargs)

    def count_valuation(*args, **kwargs):
        valuations.append(kwargs["run_id"])
        return refresh(*args, **kwargs)

    monkeypatch.setattr(portfolio_ops, "refresh_contract_current_equity", count_valuation)
    monkeypatch.setattr(ReviewRecorder, "append", check_anchor)

    async def observe(*args, **kwargs):
        prior = len(valuations)
        start = len(anchors)
        result = await original(*args, **kwargs)
        if result:
            assert len(valuations) == prior
            # One review node per phase; both nodes of a window share one
            # account summary.
            assert len(anchors) == start + nodes
            assert all(anchor is anchors[start] for anchor in anchors[start:])
        if result and kwargs.get("settled_marks"):
            joined.append((kwargs["settled_marks"], result[0]))
        return result

    monkeypatch.setattr(tape_phases, "try_advance", observe)
    outcomes = []
    for enabled in (True, False):
        service, run, sid, req, send = await make_run(
            tmp_path / str(enabled), enabled=enabled, sides=("LONG",), track_count=2,
            time_policy=time_policy, track_marks=["200", "201", "202", "206", "208"],
            review_nodes=nodes,
        )
        try:
            binding = await service.training.store.run_binding(run)
            target = virtual_event_time_ms(binding, req.requested_start_ms + 3 * 60000 + 5000)
            prior = len(await service.training.store.global_events(run))
            result = await send("through-marks", C.ADVANCE_TO,
                                dict(virtual_time_ms=target, stop_on_event=False))
            await _assert_complete_global_prefix(service, run)
            events = await service.training.store.global_events(run)
            assert result["data"]["consumed"] == len(events) - prior
            assert (await service.training.audit_account(run))["status"] == "PASS"
            portfolio = (await service.training.get_market_tracks(run))["portfolio"]
            outcomes.append((result["cursor"], result["data"]["stable_order"],
                             portfolio["equity"], portfolio["positions"],
                             service._sessions[sid].actor._event_chain_hash))
        finally:
            await service.shutdown(step_timeout=5)
    assert joined
    for marks, prints in joined:
        assert all(mark.event_phase == 30 for mark in marks)
        assert all(event.event_phase == 20 for event in prints)
        assert marks[-1].actual_event_time_ms < prints[0].actual_event_time_ms
    assert outcomes[0] == outcomes[1]


async def test_tape_checkpoints_a_delta_can_replace_are_planned_not_compressed(tmp_path, monkeypatch):
    """#943: below 64 KiB the event loop compressed whole envelopes that the
    writer then replaced with a delta. Plan from the delta floor instead."""
    from app.replay import checkpoints, multi_actor_batch
    from app.replay.storage import checkpoint_delta
    from app.replay.training.control_rules import virtual_event_time_ms

    assert multi_actor_batch._MIN_PLAN_BYTES == checkpoint_delta.MIN_BYTES
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 7)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))
    planned, eager = [], []
    plan, encode = multi_actor_batch.plan_checkpoint, checkpoints.CheckpointCodec._encode

    def recorded_plan(payload, component_bytes):
        planned.append(len(component_bytes))
        return plan(payload, component_bytes)

    def recorded_encode(self, payload, *, compress_small, component_bytes):
        if component_bytes is not None:
            eager.append(len(component_bytes))
        return encode(self, payload, compress_small=compress_small, component_bytes=component_bytes)

    monkeypatch.setattr(multi_actor_batch, "plan_checkpoint", recorded_plan)
    monkeypatch.setattr(checkpoints.CheckpointCodec, "_encode", recorded_encode)
    service, run, sid, req, send = await make_run(
        tmp_path / "run", enabled=True, track_count=2,
        track_marks=["200", "200", "200", "206", "201", "209", "210", "211"],
    )
    try:
        service.store._max_recent_checkpoints = 10_000
        # No in-memory recovery checkpoint, which keeps the eager encoding.
        for session in service._sessions.values():
            session.actor._checkpoint_event_interval = 10**9
            session.actor._checkpoint_virtual_ms = 10**12
        binding = await service.training.store.run_binding(run)
        start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
        await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
        del planned[:], eager[:]
        await send("advance", C.ADVANCE_TO, dict(virtual_time_ms=start + 180000, stop_on_event=False))
        assert planned and min(planned) < multi_actor_batch._PARALLEL_CHECKPOINT_BYTES
        assert all(size < checkpoint_delta.MIN_BYTES for size in eager)

        def stored(connection):
            rows = connection.execute("SELECT * FROM replay_checkpoint WHERE session_id IN (%s)" % ",".join(
                "?" * len(service._sessions)), tuple(service._sessions)).fetchall()
            for row in rows:
                checkpoint_delta.resolve(connection, row)
            return [bytes(row["payload"]).startswith(checkpoint_delta.MAGIC) for row in rows]

        kinds = await service.store.run_extension_read(stored)
        assert any(kinds) and not all(kinds)
        assert (await service.training.audit_account(run))["status"] == "PASS"
        await _assert_complete_global_prefix(service, run)
    finally:
        await service.shutdown(step_timeout=5)


@pytest.mark.parametrize("nodes", [1, 2])
async def test_hedge_tape_plans_hash_in_the_candidate_worker_with_the_eager_digests(tmp_path, monkeypatch, nodes):
    import sys
    import threading
    from app.replay import checkpoints, multi_actor_batch
    from app.replay.storage import checkpoint_delta
    from app.replay.training.control_rules import virtual_event_time_ms
    from tests.test_replay_checkpoint_delta import eager_plan

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 7)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))
    # Plan every tape checkpoint, store most of them as deltas and rotate
    # the full base inside a batch, so both writer paths read the digest.
    monkeypatch.setattr(multi_actor_batch, "_MIN_PLAN_BYTES", 0)
    monkeypatch.setattr(checkpoint_delta, "MIN_BYTES", 0)
    monkeypatch.setattr(checkpoint_delta, "BASE_INTERVAL", 4)
    plans = []
    plan = multi_actor_batch.plan_checkpoint

    def recorded(payload, component_bytes):
        result = plan(payload, component_bytes)
        plans.append((result, *eager_plan(payload, component_bytes)))
        return result

    monkeypatch.setattr(multi_actor_batch, "plan_checkpoint", recorded)
    sealers = []
    seal = checkpoints.CheckpointPlan.seal

    def observed(self):
        if self._sealed is None:
            frame, callers = sys._getframe(1), set()
            while frame is not None:
                callers.add(frame.f_code.co_name)
                frame = frame.f_back
            sealers.append((threading.get_ident(), "prepare_candidates" in callers))
        return seal(self)

    monkeypatch.setattr(checkpoints.CheckpointPlan, "seal", observed)
    service, run, sid, req, send = await make_run(
        tmp_path / "run", enabled=True, track_count=2,
        track_marks=["200", "200", "200", "206", "201", "209", "210", "211"],
        review_nodes=nodes,
    )
    try:
        service.store._max_recent_checkpoints = 10_000
        # Keep no in-memory recovery checkpoint, so window-end phases are
        # planned too. A one-node run has no other phases.
        for session in service._sessions.values():
            session.actor._checkpoint_event_interval = 10**9
            session.actor._checkpoint_virtual_ms = 10**12
        binding = await service.training.store.run_binding(run)
        start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
        await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
        del plans[:], sealers[:]
        store = service.training.store
        before = Counter(getattr(store, "_tape_interval_outcomes", {}))
        await send("advance", C.ADVANCE_TO, dict(virtual_time_ms=start + 180000, stop_on_event=False))
        outcomes = Counter(store._tape_interval_outcomes)
        outcomes.subtract(before)
        assert outcomes["accepted"] and not outcomes["commit_risk_boundary"]
        # The candidate worker hashes every plan before the writer runs.
        assert plans and len(sealers) == len(plans)
        assert all(thread != threading.main_thread().ident and worker for thread, worker in sealers)
        for candidate, raw, digest in plans:
            assert candidate.sha256 == digest and bytes(candidate) == raw and len(candidate) == len(raw)

        def stored(connection):
            rows = connection.execute("SELECT * FROM replay_checkpoint WHERE session_id IN (%s)" % ",".join(
                "?" * len(service._sessions)), tuple(service._sessions)).fetchall()
            kinds = {bytes(row["payload"]).startswith(checkpoint_delta.MAGIC) for row in rows}
            return {row["payload_sha256"]: checkpoint_delta.resolve(connection, row) for row in rows}, kinds

        rows, kinds = await service.store.run_extension_read(stored)
        assert kinds == {True, False}
        for candidate, raw, digest in plans:
            # A delta row keeps the plain digest; a full row stores and
            # hashes the compressed wire of the same bytes.
            full = candidate.full()
            assert rows.get(digest) == raw or rows[checkpoint_delta.digest(full)] == full
        assert (await service.training.audit_account(run))["status"] == "PASS"
        await _assert_complete_global_prefix(service, run)
    finally:
        await service.shutdown(step_timeout=5)
