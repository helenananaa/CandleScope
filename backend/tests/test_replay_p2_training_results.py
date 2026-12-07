from __future__ import annotations

import asyncio
import json
import random
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from app.replay.training.errors import TrainingRunError
from app.replay.training.models import (
    ReplayV2CommandType,
    TrainingCursor,
)
from tests.fixtures.replay.hedge_input_fakes import prepare_hedge_request
from tests.fixtures.replay.service_fakes import SessionIdFactory
from tests.test_replay_v2_training_phase5 import _acquire, _add_track, _command, _request, _service
from tests.test_replay_v2_training_phase6 import _risk_service, _sandbox_request, _send


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("selected_track", ["track-1", "track-2"])
@pytest.mark.parametrize("btc_side", ["BUY", "SELL"])
async def test_one_way_fork_hub_card_shows_shared_equity(tmp_path, selected_track, btc_side):
    service = await _service(tmp_path / "fork-equity.db")
    try:
        created = await service.training.create_run(await _request(service))
        run, session = created["run"]["run_id"], created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")
        await _add_track(service, run_id=run, selected_session_id=session,
                         symbol="ETHUSDT", tier="FULL", command_id="add-eth")

        async def send(cid, kind, payload):
            return await _send(service, run_id=run, session_id=session, command_id=cid,
                               command_type=kind, payload=payload)

        await send("open-btc", mode.EXECUTE_POSITION_INTENT,
                   {"intent": "OPEN", "side": btc_side, "quantity": "1", "leverage": "3"})
        await send("step-btc", mode.STEP_BASE, {"count": 2})
        await send("close-btc", mode.CLOSE_POSITION, {"quantity": None})
        btc_pnl = Decimal((await service.training.get_market_tracks(run))["portfolio"]["realized_pnl"])
        assert btc_pnl > 0 if btc_side == "BUY" else btc_pnl < 0

        selected = await send("select-eth", mode.SELECT_TRACK,
                              {"track_id": "track-2", "expected_viewer_revision": 0})
        session = selected["session_id"]
        await send("open-eth", mode.EXECUTE_POSITION_INTENT,
                   {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"})
        await send("step-eth", mode.STEP_BASE, {"count": 2})
        if selected_track == "track-1":
            await send("select-btc", mode.SELECT_TRACK,
                       {"track_id": "track-1", "expected_viewer_revision": 1})

        marker = await service.training.record_review_marker(run, command_id="fork-point", text="Fork here")
        fork = await service.training.fork_run(run, event_id=marker["event_id"])
        child = fork["run"]["run_id"]
        tracks = await service.training.get_market_tracks(child)
        assert tracks["viewer_state"]["selected_track_id"] == selected_track
        cards = await service.training.list_runs(limit=10, cursor=None, state=None,
                                                 source_kind=None, compatibility=None)
        card = next(card for card in cards["items"] if card["run_id"] == child)
        assert card["equity_status"] == "CURRENT"
        assert card["equity"] == tracks["portfolio"]["equity"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_training_results_summary_does_not_follow_the_selected_market(tmp_path):
    service = await _service(tmp_path / "multi-results.db")
    try:
        created = await service.training.create_run(await _request(service))
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")
        await _add_track(service, run_id=run, selected_session_id=session,
                         symbol="ETHUSDT", tier="FULL", command_id="add-eth")

        async def send(cid, kind, payload):
            return await _send(service, run_id=run, session_id=session, command_id=cid,
                               command_type=kind, payload=payload)

        for j, side in enumerate(("BUY", "SELL")):
            if j:
                selected = await send("select-eth", mode.SELECT_TRACK,
                                      {"track_id": "track-2", "expected_viewer_revision": 0})
                session = selected["session_id"]
            await send(f"open-{j}", mode.EXECUTE_POSITION_INTENT,
                       {"intent": "OPEN", "side": side, "quantity": "1", "leverage": "3"})
            await send(f"step-{j}", mode.STEP_BASE, {"count": 2})
            await send(f"close-{j}", mode.CLOSE_POSITION, {"quantity": None})
        eth = await service.training.training_results(run, limit=2)
        await send("select-btc", mode.SELECT_TRACK,
                   {"track_id": "track-1", "expected_viewer_revision": 1})
        btc = await service.training.training_results(run, limit=1)

        summary = eth["summary"]
        assert btc["summary"] == summary
        assert btc["truncated"] is True
        assert summary["max_drawdown"] is None
        assert summary["trade_count"] == 2
        assert summary["win_rate"] == "0.5"
        pnls = sorted(Decimal(item["gross_realized_pnl"]) for item in eth["items"])
        assert pnls[0] < 0 < pnls[1]
        assert Decimal(summary["average_win"]) == pnls[1]
        assert Decimal(summary["average_loss"]) == pnls[0]
        assert Decimal(summary["profit_factor"]).quantize(Decimal("0.000001")) == (
            pnls[1] / -pnls[0]
        ).quantize(Decimal("0.000001"))
        portfolio = (await service.training.get_market_tracks(run))["portfolio"]
        assert summary["fees_paid"] == portfolio["fees_paid"]
        assert Decimal(summary["gross_realized_pnl"]) == sum(pnls)
        assert Decimal(summary["net_realized_pnl"]) == sum(pnls) - Decimal(summary["fees_paid"])
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("change_fee", [False, True])
async def test_single_market_training_results_use_configured_fees(tmp_path, change_fee):
    service = await _service(tmp_path / "results-fees.db")
    try:
        created = await service.training.create_run(_sandbox_request(await _request(service)))
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")

        async def send(cid, kind, payload):
            return await _send(service, run_id=run, session_id=session, command_id=cid,
                               command_type=kind, payload=payload)

        if change_fee:
            await send("fees", mode.CHANGE_FEE_POLICY, {
                "maker_fee_bps": "4", "taker_fee_bps": "10", "reason": "new fee schedule",
            })
        for cid in ("open", "still-open"):
            await send(cid, mode.EXECUTE_POSITION_INTENT,
                       {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"})
            if cid == "open":
                await send("step", mode.STEP_BASE, {"count": 2})
                await send("close", mode.CLOSE_POSITION, {"quantity": None})

        report = (await service.report(session))["report"]
        summary = (await service.training.training_results(run, limit=100))["summary"]
        portfolio = (await service.training.get_market_tracks(run))["portfolio"]
        assert len(report["fills"]) == 3
        assert summary["trade_count"] == 1
        assert summary["max_drawdown"] == report["max_drawdown"]
        assert summary["gross_realized_pnl"] == report["realized_pnl"]
        assert Decimal(summary["fees_paid"]) == Decimal(portfolio["fees_paid"])
        assert Decimal(summary["net_realized_pnl"]) == (
            Decimal(report["realized_pnl"]) - Decimal(portfolio["fees_paid"])
        )
        if change_fee:
            assert Decimal(summary["fees_paid"]) > Decimal(report["fees_paid"])
        else:
            assert summary["fees_paid"] == report["fees_paid"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_training_results_drawdown_excludes_deposits_and_withdrawals(tmp_path):
    service = await _service(tmp_path / "capital-drawdown.db")
    try:
        request = replace(
            await _request(service),
            integrity_mode="PRACTICE",
            allowed_mutations=("deposit", "withdraw"),
            allow_rule_changes=True,
        )
        created = await service.training.create_run(request)
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")

        async def send(cid, kind, payload):
            return await _send(service, run_id=run, session_id=session, command_id=cid,
                               command_type=kind, payload=payload)

        await send("open", mode.EXECUTE_POSITION_INTENT,
                   {"intent": "OPEN", "side": "SELL", "quantity": "1", "leverage": "3"})
        await send("step", mode.STEP_BASE, {"count": 1})
        before = (await service.training.training_results(run, limit=100))["summary"]
        assert Decimal(before["max_drawdown"]) > 0

        for kind in (mode.WITHDRAW, mode.DEPOSIT):
            await send(kind.value, kind, {"amount": "1000", "reason": "practice capital"})
            after = (await service.training.training_results(run, limit=100))["summary"]
            assert after["max_drawdown"] == before["max_drawdown"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_hedge_legs_are_projected_as_two_independent_trade_results(
    tmp_path: Path,
) -> None:
    service = await _risk_service(tmp_path / "p2-hedge-training-results.db")
    try:
        request = await prepare_hedge_request(
            service,
            replace(await _request(service), market_type="futures"),
            root=tmp_path,
            prefix="p2-training-results",
        )
        created = await service.training.create_run(request)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])

        for command_id, side, position_side in (
            ("open-long", "BUY", "LONG"),
            ("open-short", "SELL", "SHORT"),
        ):
            session = await service.get_session(session_id)
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    command_id,
                    ReplayV2CommandType.PLACE_ORDER,
                    session,
                    {
                        "client_order_id": command_id,
                        "side": side,
                        "position_side": position_side,
                        "order_type": "MARKET",
                        "quantity": "1",
                        "reduce_only": False,
                        "limit_price": None,
                        "stop_price": None,
                        "leverage": "2",
                    },
                ),
            )

        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "advance-hedge-entries",
                ReplayV2CommandType.STEP_BASE,
                session,
                {"count": 2},
            ),
        )
        session = await service.get_session(session_id)
        position = session["snapshot"]["components"]["position"]
        assert position["position_mode"] == "HEDGE"
        assert Decimal(str(position["long"]["quantity"])) > 0
        assert Decimal(str(position["short"]["quantity"])) < 0

        for command_id, position_side in (
            ("close-long", "LONG"),
            ("close-short", "SHORT"),
        ):
            session = await service.get_session(session_id)
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    command_id,
                    ReplayV2CommandType.CLOSE_POSITION,
                    session,
                    {"quantity": None, "position_side": position_side},
                ),
            )

        results = await service.training.training_results(run_id, limit=100)  # type: ignore[union-attr]
        assert results["summary"]["trade_count"] == 2
        assert {item["position_side"] for item in results["items"]} == {"BUY", "SELL"}
        with sqlite3.connect(tmp_path / "p2-hedge-training-results.db") as connection:
            projected_track_ids = {
                str(row[0])
                for row in connection.execute(
                    """
                    SELECT track_id FROM replay_training_trade_projection
                    WHERE run_id = ?
                    """,
                    (run_id,),
                )
            }
        assert projected_track_ids == {"track-1#LONG", "track-1#SHORT"}
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_dense_results_bound_review_lookup_work(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "dense-results.db"
    service = await _service(database)
    try:
        training = service.training
        assert training is not None
        run_id = (await training.create_run(await _request(service)))["run"]["run_id"]
        with closing(sqlite3.connect(":memory:")) as connection:
            with closing(sqlite3.connect(database)) as source:
                source.backup(connection)
            connection.row_factory = sqlite3.Row
            start = connection.execute(
                "SELECT virtual_time_ms FROM replay_training_run WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            connection.execute("DELETE FROM replay_review_timeline_event")
            connection.executemany(
                """
                INSERT INTO replay_training_trade_result VALUES (
                    ?, 'track-1', ?, 'episode', ?, ?, 'BUY', '1', '10', '11', '1',
                    '0', '1', NULL, NULL, 1, ?, ?, 0, 1, '[]',
                    'REVEALED_MARK_PATH_CONSERVATIVE', 'REALIZED_GROSS_EX_FEES', 0
                )
                """,
                [(run_id, f"trade-{i}", f"fill-{i}", f"order-{i}", start + i, start + i + 1)
                 for i in range(500)],
            )
            connection.executemany(
                """
                INSERT INTO replay_training_contract_ledger VALUES (
                    ?, ?, ?, 'track-1', 'BROKER_FEE', '0', 'USDT', ?, 1,
                    'EXACT', 1, 'FILL', '', '{}', '', ?, 0
                )
                """,
                [(run_id, i + 10, f"fee:track-1:fill-{i // 8}" if i % 8 == 4 else f"posting-{i}",
                  start + i // 8 + 1, f"tail-{i}") for i in range(4_000)],
            )
            connection.executemany(
                """
                INSERT INTO replay_review_timeline_event VALUES (
                    ?, ?, ?, ?, ?, NULL, 'track-1', ?, 1, 1, '', '', ?, 0, '{}',
                    '{"tracks":[{"track_id":"track-1","symbol":"BTCUSDT"}]}', ?, ?, ?, 0
                )
                """,
                [(run_id, i + 1, f"event-{i}", category, category, start + i // 8 + 1,
                  f"tail-{i}", "sha256:" + "0" * 64, "sha256:" + "0" * 64, f"sha256:{i:064x}")
                 for i in range(4_000) for category in ["FILL" if i % 8 in (1, 5) else "ORDER"]],
            )

            async def read(operation):
                return operation(connection)

            monkeypatch.setattr(service.store, "run_extension_read", read)
            steps = 0

            def progress():
                nonlocal steps
                steps += 1_000
                return steps > 8_000_000

            connection.set_progress_handler(progress, 1_000)
            result = await training.training_results(run_id, limit=500)
            assert [item["review_event_id"] for item in result["items"]] == [
                f"event-{i * 8 + 5}" for i in reversed(range(500))
            ]
    finally:
        await service.shutdown(step_timeout=1.0)


# The results lookup before it was made linear, kept as the oracle for the rewrite.
_PREVIOUS_RESULTS_SQL = """
WITH visible_results AS MATERIALIZED (
SELECT result.*,
       CASE WHEN receipt.ledger_sequence IS NOT NULL THEN COALESCE((
           SELECT event.event_id
           FROM replay_review_timeline_event AS event
           CROSS JOIN replay_training_contract_ledger AS frame_tail
             ON frame_tail.run_id = event.run_id
            AND frame_tail.entry_hash = event.ledger_tail_hash
           WHERE event.run_id = result.run_id
             AND event.event_type = 'LIQUIDATION'
             AND event.command_id = 'liquidation-complete:' || liquidation.case_id
             AND frame_tail.ledger_sequence >= receipt.ledger_sequence
           ORDER BY event.timeline_sequence LIMIT 1
       ), (
           SELECT event.event_id
           FROM replay_review_timeline_event AS event
           CROSS JOIN replay_training_contract_ledger AS frame_tail
             ON frame_tail.run_id = event.run_id
            AND frame_tail.entry_hash = event.ledger_tail_hash
           WHERE event.run_id = result.run_id
             AND event.category = 'FILL'
             AND event.virtual_time_ms >= result.exit_time_ms
             AND frame_tail.ledger_sequence >= receipt.ledger_sequence
           ORDER BY event.timeline_sequence LIMIT 1
       )) END AS review_event_id
FROM replay_training_trade_result AS result
LEFT JOIN replay_training_contract_ledger AS receipt
  ON receipt.run_id = result.run_id
 AND receipt.posting_id = 'fee:' || result.track_id || ':' || result.fill_id
 AND receipt.virtual_time_ms = result.exit_time_ms
 AND json_type(receipt.metadata_json, '$.fork_parent_run_id') IS NULL
LEFT JOIN replay_training_liquidation_fill AS liquidation
  ON liquidation.run_id = result.run_id
 AND liquidation.order_id = result.track_id || ':' || result.closing_order_id
 AND liquidation.broker_fill_id = result.fill_id
WHERE result.run_id = ?
ORDER BY result.exit_time_ms DESC, result.track_id, result.trade_id
LIMIT ?
)
SELECT result.*, COALESCE(
    json_extract(frozen_track.value, '$.symbol'),
    (SELECT json_extract(session.config_json, '$.symbol')
     FROM replay_review_actor_anchor AS anchor
     JOIN replay_session AS session ON session.session_id = anchor.adapter_session_id
     WHERE anchor.run_id = result.run_id AND anchor.track_id = result.track_id
     ORDER BY anchor.checkpoint_id LIMIT 1),
    track.symbol
) AS symbol
FROM visible_results AS result
LEFT JOIN replay_review_timeline_event AS event
  ON event.run_id = result.run_id AND event.event_id = result.review_event_id
LEFT JOIN json_each(event.projection_json, '$.tracks') AS frozen_track
  ON json_extract(frozen_track.value, '$.track_id') = result.track_id
LEFT JOIN replay_training_market_track AS track
  ON track.run_id = result.run_id AND track.track_id = result.track_id
ORDER BY result.exit_time_ms DESC, result.track_id, result.trade_id
"""


def _seed_results_lookup(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    results: list[tuple],
    ledger: list[tuple],
    frames: list[tuple],
    liquidations: list[tuple] = (),
) -> None:
    """Replace one run's results, ledger, Review frames and liquidation fills."""

    for table in (
        "replay_training_trade_result",
        "replay_training_contract_ledger",
        "replay_review_timeline_event",
        "replay_training_liquidation_fill",
    ):
        connection.execute(f"DELETE FROM {table} WHERE run_id = ?", (run_id,))
    connection.executemany(
        """
        INSERT INTO replay_training_trade_result VALUES (
            ?, ?, ?, 'episode', ?, ?, 'BUY', '1', '10', '11', '1',
            '0', '1', NULL, NULL, 1, ?, ?, 0, 1, '[]',
            'REVEALED_MARK_PATH_CONSERVATIVE', 'REALIZED_GROSS_EX_FEES', 0
        )
        """,
        [(run_id, *row) for row in results],
    )
    connection.executemany(
        """
        INSERT INTO replay_training_contract_ledger VALUES (
            ?, ?, ?, NULL, 'BROKER_FEE', '0', 'USDT', ?, 1,
            'EXACT', 1, 'FILL', '', ?, '', ?, 0
        )
        """,
        [(run_id, *row) for row in ledger],
    )
    zero = "sha256:" + "0" * 64
    connection.executemany(
        """
        INSERT INTO replay_review_timeline_event VALUES (
            ?, ?, ?, ?, ?, ?, 'track-1', ?, 1, 1, '', '', ?, 0, '{}',
            ?, ?, ?, ?, 0
        )
        """,
        [
            (run_id, sequence, event_id, category, event_type, command_id,
             virtual_time_ms, tail_hash, projection, zero, zero, f"sha256:{sequence:064x}")
            for sequence, event_id, category, event_type, command_id,
                virtual_time_ms, tail_hash, projection in frames
        ],
    )
    connection.executemany(
        """
        INSERT INTO replay_training_liquidation_fill VALUES (
            ?, ?, ?, ?, ?, 1, '1', '1', '1', '0', '0', NULL, 0, 0, ?, 0
        )
        """,
        [
            (run_id, case_id, order_id, f"liq-fill-{index}", broker_fill_id,
             f"sha256:{index:064x}")
            for index, (case_id, order_id, broker_fill_id) in enumerate(liquidations)
        ],
    )


def _dense_results_lookup(start: int, *, exits: int, frames_per_exit: int):
    """Each exit has one ORDER frame, one FILL frame holding its fee receipt, and padding."""

    results = [
        ("track-1", f"trade-{i:05d}", f"fill-{i}", f"order-{i}", start + i, start + i + 1)
        for i in range(exits)
    ]
    ledger = []
    frames = []
    projection = '{"tracks":[{"track_id":"track-1","symbol":"BTCUSDT"}]}'
    for j in range(exits * frames_per_exit):
        exit_index, slot = divmod(j, frames_per_exit)
        posting = f"fee:track-1:fill-{exit_index}" if slot == 1 else f"posting-{j}"
        ledger.append((j + 10, posting, start + exit_index + 1, "{}", f"tail-{j}"))
        category = "FILL" if slot == 1 else "ORDER"
        frames.append((j + 1, f"event-{j}", category, category, None,
                       start + exit_index + 1, f"tail-{j}", projection))
    expected = [f"event-{i * frames_per_exit + 1}" for i in reversed(range(exits))]
    return results, ledger, frames, expected


async def test_results_lookup_matches_previous_query_on_random_runs(
    tmp_path: Path, monkeypatch
) -> None:
    database = tmp_path / "random-results.db"
    service = await _service(database)
    try:
        training = service.training
        assert training is not None
        run_id = (await training.create_run(await _request(service)))["run"]["run_id"]
        with closing(sqlite3.connect(database)) as source:
            start = source.execute(
                "SELECT virtual_time_ms FROM replay_training_run WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        connection = sqlite3.connect(":memory:")
        with closing(sqlite3.connect(database)) as source:
            source.backup(connection)
        connection.row_factory = sqlite3.Row

        # A second market whose symbol comes from its track row when no frame froze it.
        track = dict(connection.execute(
            "SELECT * FROM replay_training_market_track WHERE run_id = ? AND track_id = 'track-1'",
            (run_id,),
        ).fetchone())
        track.update(track_id="track-2", symbol="ETHUSDT", adapter_session_id=None,
                     stable_ordinal=int(track["stable_ordinal"]) + 1)
        connection.execute(
            f"INSERT INTO replay_training_market_track ({', '.join(track)}) "
            f"VALUES ({', '.join('?' for _ in track)})",
            tuple(track.values()),
        )

        async def read(operation):
            return operation(connection)

        monkeypatch.setattr(service.store, "run_extension_read", read)
        linked = unlinked = liquidated = 0
        for seed in range(60):
            rng = random.Random(seed)
            tracks = ["track-1", "track-2"]
            exits = rng.randint(0, 40)
            times = [start + rng.randint(1, 60) for _ in range(exits)]
            results = [
                (rng.choice(tracks), f"trade-{i:03d}", f"fill-{i}", f"order-{i}",
                 time_ms - rng.randint(0, 1), time_ms)
                for i, time_ms in enumerate(times)
            ]
            monotone = seed % 2 == 0
            ledger = []
            sequence = 0
            for track_id, _trade, fill_id, _order, _entry, exit_ms in results:
                if rng.random() < 0.85:
                    sequence += rng.randint(1, 3)
                    metadata = (
                        json.dumps({"fork_parent_run_id": "parent"})
                        if rng.random() < 0.15 else "{}"
                    )
                    receipt_time = exit_ms if rng.random() < 0.9 else exit_ms + 1
                    ledger.append((sequence, f"fee:{track_id}:{fill_id}",
                                   receipt_time, metadata, f"entry-{sequence}"))
            for _ in range(rng.randint(0, 30)):
                sequence += rng.randint(1, 3)
                ledger.append((sequence, f"other-{sequence}", start, "{}", f"entry-{sequence}"))
            if monotone:
                ledger.sort()
            else:
                rng.shuffle(ledger)
                ledger = [(index + 1, *row[1:]) for index, row in enumerate(ledger)]
            hashes = [row[4] for row in ledger]
            cases = [f"case-{index}" for index in range(3)]
            liquidations = [
                (rng.choice(cases), f"{track_id}:{order_id}", fill_id)
                for track_id, _trade, fill_id, order_id, _entry, _exit in results
                if rng.random() < 0.2
            ]
            frame_count = rng.randint(0, 120)
            frame_times = sorted(start + rng.randint(0, 62) for _ in range(frame_count))
            if not monotone:
                rng.shuffle(frame_times)
            tails = [
                rng.choice(hashes) if hashes and rng.random() < 0.9 else f"missing-{i}"
                for i in range(frame_count)
            ]
            if monotone and hashes:
                order = {value: index for index, value in enumerate(hashes)}
                kept = sorted((tail for tail in tails if tail in order), key=order.__getitem__)
                tails = kept + [tail for tail in tails if tail not in order]
                if rng.random() < 0.1:
                    rng.shuffle(tails)
            frames = []
            for index, (time_ms, tail_hash) in enumerate(zip(frame_times, tails)):
                roll = rng.random()
                if roll < 0.45:
                    category, event_type, command_id = "FILL", "FILL", None
                elif roll < 0.6:
                    category, event_type = "LIQUIDATION", "LIQUIDATION"
                    command_id = rng.choice(
                        [f"liquidation-complete:{case}" for case in cases] + ["liquidation-start"]
                    )
                else:
                    category = rng.choice(["ORDER", "POSITION", "EQUITY"])
                    event_type, command_id = category, None
                frozen = rng.sample(tracks, rng.randint(0, 2))
                projection = json.dumps(
                    {"tracks": [{"track_id": track, "symbol": f"SYM-{track}-{index}"}
                                for track in frozen]}
                )
                frames.append((index + 1, f"event-{index:04d}", category, event_type,
                               command_id, time_ms, tail_hash, projection))
            _seed_results_lookup(connection, run_id, results=results, ledger=ledger,
                                 frames=frames, liquidations=liquidations)
            limit = rng.choice([2_000, max(1, exits // 2)])
            previous = [
                (row["track_id"], row["trade_id"], row["review_event_id"], row["symbol"])
                for row in connection.execute(_PREVIOUS_RESULTS_SQL, (run_id, limit))
            ]
            current = [
                (item["track_id"], item["trade_id"], item["review_event_id"], item["symbol"])
                for item in (await training.training_results(run_id, limit=limit))["items"]
            ]
            assert current == previous, seed
            linked += sum(row[2] is not None for row in previous)
            unlinked += sum(row[2] is None for row in previous)
            liquidated += sum(
                row[2] is not None
                and connection.execute(
                    """
                    SELECT category FROM replay_review_timeline_event
                    WHERE run_id = ? AND event_id = ?
                    """,
                    (run_id, row[2]),
                ).fetchone()[0] == "LIQUIDATION"
                for row in previous
            )
        # The random runs cover linked, unlinked and liquidation-linked trades.
        assert linked > 100 and unlinked > 100 and liquidated > 5
        connection.close()
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("frames_per_exit", [2, 4])
async def test_results_at_limit_link_frames_in_linear_work(
    tmp_path: Path, monkeypatch, frames_per_exit: int
) -> None:
    database = tmp_path / "limit-results.db"
    service = await _service(database)
    try:
        training = service.training
        assert training is not None
        run_id = (await training.create_run(await _request(service)))["run"]["run_id"]
        with closing(sqlite3.connect(database)) as source:
            start = source.execute(
                "SELECT virtual_time_ms FROM replay_training_run WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        results, ledger, frames, expected = _dense_results_lookup(
            start, exits=2_000, frames_per_exit=frames_per_exit
        )
        with closing(sqlite3.connect(":memory:")) as connection:
            with closing(sqlite3.connect(database)) as source:
                source.backup(connection)
            connection.row_factory = sqlite3.Row
            _seed_results_lookup(connection, run_id, results=results, ledger=ledger,
                                 frames=frames)

            async def read(operation):
                return operation(connection)

            monkeypatch.setattr(service.store, "run_extension_read", read)
            steps = 0

            def progress():
                nonlocal steps
                steps += 1_000
                return steps > 4_000_000

            connection.set_progress_handler(progress, 1_000)
            result = await training.training_results(run_id, limit=2_000)
            assert [item["review_event_id"] for item in result["items"]] == expected
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_recent_exit_skips_review_frames_before_the_page(
    tmp_path: Path, monkeypatch
) -> None:
    """A long run with one recent close reads only the frames after that close."""

    database = tmp_path / "sparse-results.db"
    service = await _service(database)
    try:
        training = service.training
        assert training is not None
        run_id = (await training.create_run(await _request(service)))["run"]["run_id"]
        with closing(sqlite3.connect(database)) as source:
            start = source.execute(
                "SELECT virtual_time_ms FROM replay_training_run WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        entries = 2_000
        close_time = start + entries + 1
        projection = '{"tracks":[{"track_id":"track-1","symbol":"BTCUSDT"}]}'
        ledger = [
            (j + 1, f"entry-fee-{j}", start + j + 1, "{}", f"tail-{j}")
            for j in range(entries)
        ] + [(entries + 1, "fee:track-1:fill-close", close_time, "{}", "tail-close")]
        frames = [
            (j + 1, f"event-{j}", "FILL", "FILL", None, start + j + 1, f"tail-{j}", projection)
            for j in range(entries)
        ] + [(entries + 1, "event-close", "FILL", "FILL", None, close_time, "tail-close",
              projection)]
        results = [("track-1", "trade-close", "fill-close", "order-close", start, close_time)]
        with closing(sqlite3.connect(":memory:")) as connection:
            with closing(sqlite3.connect(database)) as source:
                source.backup(connection)
            connection.row_factory = sqlite3.Row
            _seed_results_lookup(connection, run_id, results=results, ledger=ledger,
                                 frames=frames)

            async def read(operation):
                return operation(connection)

            monkeypatch.setattr(service.store, "run_extension_read", read)
            steps = 0

            def progress():
                nonlocal steps
                steps += 1_000
                return steps > 50_000

            # Reading all 2,000 earlier frames takes about 216,000 VM steps.
            connection.set_progress_handler(progress, 1_000)
            result = await training.training_results(run_id, limit=2_000)
            assert [item["review_event_id"] for item in result["items"]] == ["event-close"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_liquidation_exit_skips_later_fill_frames(tmp_path: Path, monkeypatch) -> None:
    """An old liquidation exit links by its completion frame without reading later fills."""

    database = tmp_path / "liquidation-results.db"
    service = await _service(database)
    try:
        training = service.training
        assert training is not None
        run_id = (await training.create_run(await _request(service)))["run"]["run_id"]
        with closing(sqlite3.connect(database)) as source:
            start = source.execute(
                "SELECT virtual_time_ms FROM replay_training_run WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        later_fills = 1_000
        exit_time = start + 1
        projection = '{"tracks":[{"track_id":"track-1","symbol":"BTCUSDT"}]}'
        ledger = [(1, "fee:track-1:fill-liq", exit_time, "{}", "tail-liq")] + [
            (j + 2, f"entry-fee-{j}", exit_time + j + 1, "{}", f"tail-{j}")
            for j in range(later_fills)
        ]
        frames = [
            (1, "event-liq-fill", "FILL", "FILL", None, exit_time, "tail-liq", projection),
            (2, "event-liq-done", "LIQUIDATION", "LIQUIDATION", "liquidation-complete:case-1",
             exit_time, "tail-liq", projection),
        ] + [
            (j + 3, f"event-{j}", "FILL", "FILL", None, exit_time + j + 1, f"tail-{j}",
             projection)
            for j in range(later_fills)
        ]
        results = [("track-1", "trade-liq", "fill-liq", "order-liq", start, exit_time)]
        with closing(sqlite3.connect(":memory:")) as connection:
            with closing(sqlite3.connect(database)) as source:
                source.backup(connection)
            connection.row_factory = sqlite3.Row
            _seed_results_lookup(connection, run_id, results=results, ledger=ledger,
                                 frames=frames,
                                 liquidations=[("case-1", "track-1:order-liq", "fill-liq")])

            async def read(operation):
                return operation(connection)

            monkeypatch.setattr(service.store, "run_extension_read", read)
            steps = 0

            def progress():
                nonlocal steps
                steps += 1_000
                return steps > 50_000

            # Reading the 1,000 later FILL frames takes about 109,000 VM steps.
            connection.set_progress_handler(progress, 1_000)
            result = await training.training_results(run_id, limit=2_000)
            assert [item["review_event_id"] for item in result["items"]] == ["event-liq-done"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_same_cursor_partial_exits_link_to_their_own_fill_frames(tmp_path: Path) -> None:
    service = await _service(tmp_path / "same-cursor-exits.db")
    try:
        training = service.training
        assert training is not None
        created = await training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")

        async def send(command_id, kind, payload):
            return await _send(service, run_id=run_id, session_id=session_id, command_id=command_id,
                               command_type=kind, payload=payload)

        await send("open-two", ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                   {"intent": "OPEN", "side": "BUY", "quantity": "2", "leverage": "3"})
        await send("step", ReplayV2CommandType.STEP_BASE, {"count": 2})
        await send("close-first", ReplayV2CommandType.CLOSE_POSITION, {"quantity": "1"})
        await send("close-last", ReplayV2CommandType.CLOSE_POSITION, {"quantity": None})
        results = await training.training_results(run_id, limit=10)
        first, last = sorted(results["items"], key=lambda row: row["fill_id"])
        assert first["exit_source_sequence"] == last["exit_source_sequence"]
        assert first["review_event_id"] != last["review_event_id"]

        for trade, quantity in ((first, "1"), (last, "0")):
            frame = await training.start_review(run_id, event_id=trade["review_event_id"])
            assert frame["projection"]["tracks"][0]["position"]["quantity"] == quantity
            assert frame["projection"]["fills"][-1]["fill_id"] == trade["fill_id"]
        fork = await training.fork_run(run_id, event_id=first["review_event_id"])
        child = await service.get_session(fork["run"]["adapter_session_id"])
        assert child["snapshot"]["components"]["position"]["quantity"] == "1"
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("secondary", [False, True], ids=["primary", "secondary"])
async def test_inherited_trades_do_not_link_to_child_fill_frames(tmp_path: Path, secondary: bool) -> None:
    service = await _service(tmp_path / "inherited-exits.db")
    try:
        training = service.training
        assert training is not None
        run = (await training.create_run(await _request(service)))["run"]
        await _acquire(service, run_id=run["run_id"],
                       selected_session_id=run["adapter_session_id"], command_id="acquire")
        track_id = "track-2" if secondary else "track-1"
        if secondary:
            await _add_track(service, run_id=run["run_id"],
                             selected_session_id=run["adapter_session_id"],
                             symbol="ETHUSDT", tier="FULL", command_id="add-eth")
            await _send(service, run_id=run["run_id"], session_id=run["adapter_session_id"],
                        command_id="select-eth", command_type=ReplayV2CommandType.SELECT_TRACK,
                        payload={"track_id": track_id, "expected_viewer_revision": 0})

        async def send(run, command_id, kind, payload):
            return await _send(service, run_id=run["run_id"], session_id=session_id,
                               command_id=command_id, command_type=kind, payload=payload)

        async def trade(run):
            await send(run, "open", ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                       {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"})
            await send(run, "step", ReplayV2CommandType.STEP_BASE, {"count": 1})
            await send(run, "close", ReplayV2CommandType.CLOSE_POSITION, {"quantity": None})

        async def trade_session(run):
            tracks = (await training.get_market_tracks(run["run_id"]))["tracks"]
            return next(track["adapter_session_id"] for track in tracks if track["track_id"] == track_id)

        session_id = await trade_session(run)
        await trade(run)
        (parent_trade,) = (await training.training_results(run["run_id"], limit=10))["items"]
        child = (await training.fork_run(run["run_id"], event_id=parent_trade["review_event_id"]))["run"]
        session_id = await trade_session(child)
        await _acquire(service, run_id=child["run_id"],
                       selected_session_id=session_id, command_id="acquire")
        await trade(child)

        new, inherited = (await training.training_results(child["run_id"], limit=10))["items"]
        assert new["track_id"] == inherited["track_id"] == track_id
        assert inherited["fill_id"] == parent_trade["fill_id"]
        assert inherited["review_event_id"] is None
        frame = await training.start_review(child["run_id"], event_id=new["review_event_id"])
        assert frame["projection"]["fills"][-1]["fill_id"] == new["fill_id"]
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("legacy_traded_track", [False, True])
async def test_track_ordinals_are_not_reused_after_detach_and_restart(
    tmp_path: Path, legacy_traded_track: bool,
) -> None:
    database = tmp_path / "track-ordinal.db"

    def metadata(exchange, market_type, symbol):
        return {"exchange": exchange, "marketType": market_type, "symbol": symbol,
                "baseAsset": symbol.removesuffix("USDT"), "quoteAsset": "USDT"}

    async def start():
        return await _service(database, symbols=("ETHUSDT", "SOLUSDT"),
                              instrument_metadata_resolver=metadata)

    async def send(service, session_id, command_id, kind, payload):
        return await _send(service, run_id=run_id, session_id=session_id, command_id=command_id,
                           command_type=kind, payload=payload)

    async def add(service, symbol, tier):
        plan = await service.training.market_track_plan(
            run_id, exchange="binance", market_type="spot", symbol=symbol,
            subscription_tier=tier,
        )
        added = await send(service, root_id, f"add-{symbol}", ReplayV2CommandType.ADD_TRACK,
                           {"plan_id": plan["plan_id"]})
        return added["data"]["track"]

    service = await start()
    try:
        created = await service.training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        root_id = created["run"]["adapter_session_id"]
        eth = await add(service, "ETHUSDT", "FULL" if legacy_traded_track else "NONE")
        assert eth["track_id"] == "track-2"
        if legacy_traded_track:
            selected = await send(service, root_id, "select-eth", ReplayV2CommandType.SELECT_TRACK,
                                  {"track_id": "track-2", "expected_viewer_revision": 0})
            eth_id = selected["session_id"]
            await send(service, eth_id, "open-eth", ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                       {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"})
            await send(service, eth_id, "step", ReplayV2CommandType.STEP_BASE, {"count": 2})
            await send(service, eth_id, "close-eth", ReplayV2CommandType.CLOSE_POSITION,
                       {"quantity": None})
            await send(service, eth_id, "select-btc", ReplayV2CommandType.SELECT_TRACK,
                       {"track_id": "track-1", "expected_viewer_revision": 1})
            # Reproduce the persisted state left by an old failed adapter delete.
            with sqlite3.connect(database) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                for table in ("replay_training_market_track", "replay_archive_pin", "replay_data_segment_ref"):
                    connection.execute(f"DELETE FROM {table} WHERE run_id = ? AND track_id = 'track-2'",
                                       (run_id,))
                connection.execute(
                    "DELETE FROM replay_training_pin WHERE run_id = ? AND pin_id = 'track-2-dataset'", (run_id,),
                )
        else:
            await send(service, root_id, "remove-eth", ReplayV2CommandType.REMOVE_UNOWNED_TRACK,
                       {"track_id": "track-2"})
    finally:
        await service.shutdown(step_timeout=1.0)

    if legacy_traded_track:
        with sqlite3.connect(database) as connection:
            connection.execute("DROP TABLE IF EXISTS replay_training_track_ordinal")
            connection.execute("UPDATE replay_training_schema_version SET version = 29")

    service = await start()
    service._session_id_factory = lambda: "replacement-adapter"
    try:
        if legacy_traded_track:
            detached = await service.training.training_results(run_id, limit=10)
            assert detached["items"][0]["symbol"] == "ETHUSDT"
            assert detached["summary"]["max_drawdown"] is None
        sol = await add(service, "SOLUSDT", "FULL" if legacy_traded_track else "NONE")
        assert sol["track_id"] == "track-3"
        if legacy_traded_track:
            results = await service.training.training_results(run_id, limit=10)
            assert [(item["track_id"], item["symbol"]) for item in results["items"]] == [
                ("track-2", "ETHUSDT"),
            ]
            sol_id = sol["adapter_session_id"]
            await send(service, root_id, "select-sol", ReplayV2CommandType.SELECT_TRACK,
                       {"track_id": "track-3", "expected_viewer_revision": 2})
            await send(service, sol_id, "open-sol", ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                       {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"})
            with sqlite3.connect(database) as connection:
                fills = connection.execute(
                    "SELECT track_id, fill_id FROM replay_training_contract_fill "
                    "WHERE run_id = ? ORDER BY track_id, fill_id", (run_id,),
                ).fetchall()
            assert [track_id for track_id, _ in fills] == ["track-2", "track-2", "track-3"]
            assert fills[0][1] == fills[2][1]
            event_id = results["items"][0]["review_event_id"]
            review = await service.training.start_review(run_id, event_id=event_id)
            service._session_id_factory = SessionIdFactory("recovered-fork")
            service.training._run_id_factory = SessionIdFactory("recovered-run")
            fork = await service.training.fork_run(run_id, event_id=event_id)
            assert [(track["track_id"], track["symbol"]) for track in fork["tracks"]] == [
                ("track-1", "BTCUSDT"), ("track-2", "ETHUSDT"),
            ]
            eth_child = fork["tracks"][1]["adapter_session_id"]
            eth_frame = review["projection"]["tracks"][1]
            child_snapshot = (await service.get_session(eth_child))["snapshot"]
            assert child_snapshot["state_hash"] == eth_frame["state_hash"]
            assert child_snapshot["components"]["position"]["quantity"] == "0"
            assert (await service.training.get_market_tracks(run_id))["tracks"][1]["track_id"] == "track-3"
            await service.training.delete_run(fork["run"]["run_id"])
            deleted = await service.training.delete_run(run_id)
            assert eth_id in deleted["session_ids"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_trade_plan_is_sized_logged_and_projected_into_training_results(
    tmp_path: Path,
) -> None:
    database = tmp_path / "p2-training-results.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        snapshot = session["snapshot"]
        cursor = snapshot["cursor"]
        mark = Decimal(str(snapshot["components"]["position"]["mark_price"]))
        draft = {
            "sizing_mode": "RISK_AMOUNT",
            "risk_amount": "10",
            "risk_percent": None,
            "invalidation_price": format(mark - Decimal("10"), "f"),
            "target_price": format(mark + Decimal("20"), "f"),
            "reason": "breakout retest with a fixed invalidation",
        }
        order = {
            "client_order_id": "planned-entry",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
            "leverage": "3",
        }
        preview = await service.training.preview_order(  # type: ignore[union-attr]
            run_id,
            expected_revision=int(snapshot["revision"]),
            expected_cursor=TrainingCursor(
                virtual_time_ms=int(cursor["virtual_time_ms"]),
                source_sequence=int(cursor["source_sequence"]),
                revision=int(snapshot["revision"]),
            ),
            position_intent="OPEN",
            order=order,
            trade_plan=draft,
        )
        assert preview["schema_version"] == "replay.order-preview.v2"
        plan = preview["trade_plan"]
        assert isinstance(plan, dict)
        assert Decimal(str(plan["quantity"])) > 0
        assert plan["risk_amount"] == "10"

        placed = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "planned-place",
                ReplayV2CommandType.PLACE_ORDER,
                session,
                {
                    **order,
                    "quantity": plan["quantity"],
                    "trade_plan": draft,
                },
            ),
        )
        assert placed["data"]["orders"][0]["client_order_id"] == "planned-entry"

        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "advance-planned-position",
                ReplayV2CommandType.STEP_BASE,
                session,
                {"count": 2},
            ),
        )
        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "close-planned-position",
                ReplayV2CommandType.CLOSE_POSITION,
                session,
                {"quantity": None},
            ),
        )

        results = await service.training.training_results(run_id, limit=100)  # type: ignore[union-attr]
        assert results["summary"]["trade_count"] == 1
        assert results["summary"]["planned_trade_count"] == 1
        item = results["items"][0]
        assert Decimal(str(item["initial_risk_amount"])) == (
            Decimal(str(plan["risk_per_unit"])) * Decimal(str(plan["quantity"]))
        )
        assert Decimal(str(item["initial_risk_amount"])) <= Decimal("10")
        assert item["r_multiple"] is not None
        assert Decimal(str(item["mae"])) <= 0
        assert Decimal(str(item["mfe"])) >= 0
        assert int(item["holding_duration_ms"]) > 0
        assert item["review_event_id"] is not None
        assert item["settlement_asset"] == "USDT"
        assert item["plans"][0]["reason"] == draft["reason"]
        assert Decimal(str(results["summary"]["fees_paid"])) > 0
        assert Decimal(str(results["summary"]["net_realized_pnl"])) == (
            Decimal(str(results["summary"]["gross_realized_pnl"]))
            - Decimal(str(results["summary"]["fees_paid"]))
        )

        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                """
                SELECT plan_hash, previous_plan_hash, plan_json
                FROM replay_training_trade_plan WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            assert row is not None
            assert str(row["plan_hash"]).startswith("sha256:")
            assert str(row["previous_plan_hash"]) == "sha256:" + ("0" * 64)
            assert "breakout retest" in str(row["plan_json"])
            connection.execute(
                """
                UPDATE replay_training_trade_plan SET reason = 'tampered'
                WHERE run_id = ?
                """,
                (run_id,),
            )
            connection.commit()
        with pytest.raises(Exception, match="hash chain verification failed"):
            await service.training.training_results(run_id, limit=100)  # type: ignore[union-attr]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_account_risk_percent_preview_rejects_wrong_price_side(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "p2-plan-validation.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        snapshot = session["snapshot"]
        cursor = snapshot["cursor"]
        mark = Decimal(str(snapshot["components"]["position"]["mark_price"]))
        with pytest.raises(Exception, match="bracket entry"):
            await service.training.preview_order(  # type: ignore[union-attr]
                run_id,
                expected_revision=int(snapshot["revision"]),
                expected_cursor=TrainingCursor(
                    virtual_time_ms=int(cursor["virtual_time_ms"]),
                    source_sequence=int(cursor["source_sequence"]),
                    revision=int(snapshot["revision"]),
                ),
                position_intent="OPEN",
                order={
                    "client_order_id": "bad-plan",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
                trade_plan={
                    "sizing_mode": "ACCOUNT_RISK_PERCENT",
                    "risk_amount": None,
                    "risk_percent": "1",
                    "invalidation_price": format(mark + Decimal("1"), "f"),
                    "target_price": format(mark + Decimal("2"), "f"),
                    "reason": "invalid long stop",
                },
            )
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("side,direction", [("BUY", 1), ("SELL", -1)])
async def test_one_way_limit_trade_plan_preview_capacity_and_placement(tmp_path, side, direction):
    database = tmp_path / "limit-plan.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(await _request(service))
        run = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        session = await service.get_session(session_id)
        mark = Decimal(session["snapshot"]["components"]["position"]["mark_price"])
        limit = mark - direction * 5
        order = {
            "client_order_id": "limit-plan",
            "side": side,
            "order_type": "LIMIT",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": format(limit, "f"),
            "stop_price": None,
        }
        draft = {
            "sizing_mode": "RISK_AMOUNT",
            "risk_amount": "20",
            "risk_percent": None,
            "invalidation_price": format(limit - direction * 10, "f"),
            "target_price": format(limit + direction * 20, "f"),
            "reason": "resting entry",
        }

        async def read_checks(current_order, current_draft=draft):
            current_session = await service.get_session(session_id)
            command = _command(run, "cursor", ReplayV2CommandType.PLACE_ORDER, current_session, {})
            args = dict(expected_revision=command.expected_revision,
                        expected_cursor=command.expected_cursor, position_intent="OPEN")
            context = {key: value for key, value in current_order.items()
                       if key not in {"quantity", "client_order_id"}}
            return [
                service.training.preview_order(run, **args, order=current_order, trade_plan=current_draft),
                service.training.order_capacity(run, **args, context=context),
            ]

        preview_call, capacity_call = await read_checks(order)
        preview, capacity = await asyncio.gather(preview_call, capacity_call)
        plan = preview["trade_plan"]
        assert Decimal(plan["entry_price"]) == limit
        assert plan["quantity"] == "2"
        assert Decimal(capacity["reference_price"]) == limit
        assert Decimal(capacity["max_quantity"]) >= Decimal(plan["quantity"])
        placed = await service.training.command(run, _command(
            run, "place-limit-plan", ReplayV2CommandType.PLACE_ORDER, session,
            {**order, "quantity": plan["quantity"], "trade_plan": draft},
        ))
        assert placed["data"]["orders"][0]["client_order_id"] == "limit-plan"
        with sqlite3.connect(database) as connection:
            assert connection.execute(
                "SELECT order_type, entry_price, quantity FROM replay_training_trade_plan WHERE run_id = ?", (run,)
            ).fetchone() == ("LIMIT", plan["entry_price"], plan["quantity"])

        stop = {**order, "order_type": "STOP_MARKET", "limit_price": None,
                "stop_price": format(mark + direction * 5, "f")}
        for call in await read_checks(stop, None):
            with pytest.raises(TrainingRunError, match="non-reduce-only"):
                await call
        with pytest.raises(TrainingRunError) as refused_stop:
            await _send(service, run_id=run, session_id=session_id, command_id="place-stop-plan",
                        command_type=ReplayV2CommandType.PLACE_ORDER,
                        payload={**stop, "client_order_id": "stop-plan", "trade_plan": draft})
        assert refused_stop.value.code == "TRADE_PLAN_INVALID"

        opposite = "SELL" if side == "BUY" else "BUY"
        await _send(service, run_id=run, session_id=session_id, command_id="open-opposite",
                    command_type=ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                    payload={"intent": "OPEN", "side": opposite, "quantity": "1", "leverage": "3"})
        for call in await read_checks(order):
            with pytest.raises(TrainingRunError, match="cannot reduce or reverse"):
                await call
        for quantity, risk_amount in (("0.5", "5"), ("2", "20")):
            with pytest.raises(TrainingRunError) as refused_opposite:
                await _send(service, run_id=run, session_id=session_id, command_id=f"place-opposing-{quantity}",
                            command_type=ReplayV2CommandType.PLACE_ORDER,
                            payload={**order, "quantity": quantity, "client_order_id": f"opposing-{quantity}",
                                     "trade_plan": {**draft, "risk_amount": risk_amount}})
            assert refused_opposite.value.code == "TRADE_PLAN_REVERSE_REQUIRES_EXPLICIT_ACTION"
    finally:
        await service.shutdown(step_timeout=1.0)
