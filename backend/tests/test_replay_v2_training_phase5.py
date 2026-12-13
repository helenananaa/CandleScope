from __future__ import annotations

from app.replay.training.persistence import portfolio as portfolio_ops

import asyncio
import json
import os
import random
import sqlite3
import subprocess
import sys
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from app.replay.service import ReplayService
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.data_engine.storage.raw_trade_archive import (
    ParquetRawAggTradeArchive,
    VerifiedRawAggTradeDay,
)
from app.replay.constants import REPLAY_PROTOCOL, CommandType
from app.replay.internal_commands import InternalCommandType
from app.replay.storage import ReplaySQLiteStore
from app.replay.models import ReplayCommand
from app.replay.training.commands import ReplayV2Command
from app.replay.training.errors import TrainingRunError
from app.replay.training.models import (
    ReplayV2CommandType,
    TrainingCursor,
    TrainingRunCreateRequest,
)
from app.replay.training.multitrack import StableMarketEvent, stable_market_event_order
from app.replay.training.service import TrainingRunService
from tests.fixtures.replay.fakes import FakeKlinesRepo, FixtureIdentity, make_bar
from tests.fixtures.replay.service_fakes import (
    INTERVAL_MS,
    NOW_MS,
    ROW_COUNT,
    START_MS,
    SessionIdFactory,
    replay_repository,
    replay_settings,
)
from tests.fixtures.replay.trade_service_fakes import (
    TRADE_NOW_MS,
    TRADE_REPLAY_MINUTES,
    TRADE_REPLAY_START_MS,
)


pytestmark = pytest.mark.anyio


async def test_order_capacity_is_clamped_by_shared_run_equity() -> None:
    maximum = TrainingRunService._shared_order_capacity_quantity(
        adapter_max_quantity="10",
        reference_price="100",
        payload={"reduce_only": False, "leverage": "2"},
        selected_track={"track_id": "track-1"},
        portfolio={
            "margin_mode": "CROSS",
            "available_equity": "100",
            "instrument_rules": [],
        },
        binding={"adapter_config": {"max_leverage": "5"}},
    )

    assert maximum == "2"


def _multi_repository(*symbols: str):
    repository = replay_repository()
    for offset, symbol in enumerate(symbols, start=1):
        repository.add_rows(
            FixtureIdentity("binance", "spot", symbol),
            "1m",
            [
                make_bar(
                    START_MS + index * INTERVAL_MS,
                    price=str(100 * (offset + 1) + index),
                )
                for index in range(ROW_COUNT)
            ],
        )
    return repository


async def _service(
    path: Path,
    *,
    symbols: tuple[str, ...] = ("ETHUSDT",),
    controller_ttl_seconds: float | None = None,
    instrument_metadata_resolver=None,
) -> ReplayService:
    settings = replay_settings(path)
    service = ReplayService(
        settings=replace(
            settings,
            controller_ttl_seconds=(
                settings.controller_ttl_seconds
                if controller_ttl_seconds is None
                else controller_ttl_seconds
            ),
        ),
        store=ReplaySQLiteStore(path, now_ms=lambda: NOW_MS),
        repository=_multi_repository(*symbols),
        now_ms=lambda: NOW_MS,
        session_id_factory=SessionIdFactory("adapter"),
        training_run_id_factory=SessionIdFactory("run"),
        native_intervals=lambda _identity: ("1m",),
        instrument_metadata_resolver=instrument_metadata_resolver,
    )
    await service.start()
    assert service.training is not None
    return service


def _multi_trade_sources(
    root: Path,
    symbols: tuple[str, ...],
    *,
    coalesce_trade_timestamps: bool = False,
    symbol_time_offset_ms: int = 0,
    constant_prices: bool = False,
    trades_per_minute: int = 2,
    trades_per_timestamp: int = 1,
) -> tuple[FakeKlinesRepo, ParquetRawAggTradeArchive]:
    repository = replay_repository()
    archive = ParquetRawAggTradeArchive(
        root,
        max_rows_per_file=3,
        max_scan_rows=100_000,
        max_physical_scan_rows=100_000,
    )
    for symbol_index, symbol in enumerate(symbols):
        price_base = 100 * (symbol_index + 1)
        identity = FixtureIdentity("binance", "futures", symbol)
        bars: list[dict[str, object]] = []
        trades: list[dict[str, object]] = []
        for minute in range(-2, TRADE_REPLAY_MINUTES + 2):
            open_ms = TRADE_REPLAY_START_MS + minute * INTERVAL_MS
            price = price_base if constant_prices else price_base + minute
            active = minute >= 0
            bars.append(
                {
                    "open_time": open_ms,
                    "close_time": open_ms + INTERVAL_MS - 1,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": trades_per_minute if active else 0,
                    "quote_volume": price * trades_per_minute if active else 0,
                    "trades": trades_per_minute if active else 0,
                    "taker_buy_base": trades_per_minute - 1 if active else 0,
                    "taker_buy_quote": price * (trades_per_minute - 1) if active else 0,
                    "source": "verified_fixture",
                }
            )
        repository.add_rows(identity, "1m", bars)
        first_agg_trade_id = (symbol_index + 1) * 100_000
        for minute in range(TRADE_REPLAY_MINUTES):
            price = price_base if constant_prices else price_base + minute
            for within in range(trades_per_minute):
                index = minute * trades_per_minute + within
                timestamp = (
                    TRADE_REPLAY_START_MS
                    + minute * INTERVAL_MS
                    + 1_000
                    + (0 if coalesce_trade_timestamps else within // trades_per_timestamp)
                    + symbol_index * symbol_time_offset_ms
                )
                trades.append(
                    {
                        "exchange": "binance",
                        "market_type": "futures",
                        "symbol": symbol,
                        "agg_trade_id": first_agg_trade_id + index,
                        "first_trade_id": first_agg_trade_id * 10 + index,
                        "last_trade_id": first_agg_trade_id * 10 + index,
                        "price": price,
                        "quantity": 1,
                        "quote_quantity": price,
                        "trade_time_ms": timestamp,
                        "event_time_ms": timestamp,
                        "received_at_ms": timestamp,
                        "is_buyer_maker": within == 0,
                        "source": "binance_public",
                    }
                )
        metadata = VerifiedRawAggTradeDay(
            exchange="binance",
            market_type="futures",
            symbol=symbol,
            date="2026-06-01",
            source_url=f"https://data.binance.vision/{symbol}.zip",
            source_file=f"{symbol}.zip",
            source_checksum_sha256=sha256(symbol.encode("utf-8")).hexdigest(),
            row_count=len(trades),
            first_agg_trade_id=first_agg_trade_id,
            last_agg_trade_id=first_agg_trade_id + len(trades) - 1,
            first_trade_time_ms=int(trades[0]["trade_time_ms"]),
            last_trade_time_ms=int(trades[-1]["trade_time_ms"]),
        )
        archive.import_verified_day(trades, metadata)
    return repository, archive


async def _trade_service(
    path: Path,
    *,
    archive_root: Path,
    symbols: tuple[str, ...],
    symbol_time_offset_ms: int = 0,
    constant_prices: bool = False,
) -> ReplayService:
    repository, archive = _multi_trade_sources(archive_root, symbols, symbol_time_offset_ms=symbol_time_offset_ms, constant_prices=constant_prices)
    service = ReplayService(
        settings=replay_settings(path),
        store=ReplaySQLiteStore(path, now_ms=lambda: TRADE_NOW_MS),
        repository=repository,
        raw_trade_archive=archive,
        now_ms=lambda: TRADE_NOW_MS,
        session_id_factory=SessionIdFactory("trade-adapter"),
        training_run_id_factory=SessionIdFactory("trade-run"),
        native_intervals=lambda _identity: ("1m",),
    )
    await service.start()
    assert service.training is not None
    return service


async def _trade_request(service: ReplayService) -> TrainingRunCreateRequest:
    catalog = await service.catalog(
        warmup_bars=2,
        horizon_ms=TRADE_REPLAY_MINUTES * INTERVAL_MS,
        quality_mode="exact",
        blind_mode=False,
        source_kind="AGG_TRADE",
    )
    return TrainingRunCreateRequest.from_dict(
        {
            "protocol": "replay.v3",
            "catalog_epoch": catalog["catalog_epoch"],
            "name": "Phase 5 AGG multi market",
            "source_kind": "AGG_TRADE",
            "start_mode": "MANUAL",
            "exchange": "binance",
            "market_type": "futures",
            "symbol": "BTCUSDT",
            "settlement_asset": "USDT",
            "base_interval": "1m",
            "display_interval": "1m",
            "requested_start_ms": TRADE_REPLAY_START_MS,
            "warmup_bars": 2,
            "forward_cache_ms": TRADE_REPLAY_MINUTES * INTERVAL_MS,
            "random_seed": 7,
            "initial_equity": "10000",
            "max_leverage": "3",
            "maker_fee_bps": "2",
            "taker_fee_bps": "5",
            "market_slippage_bps": "1",
            "integrity_mode": "CHALLENGE",
            "time_disclosure_policy": "NONE",
            "book_mode": "OFF",
            "margin_mode": "CROSS",
            "position_mode": "ONE_WAY",
            "account_data_mode": "APPROX_PROXY",
            "funding_mode": "OFF",
            "allow_rule_changes": False,
        }
    )


async def _request(service: ReplayService) -> TrainingRunCreateRequest:
    catalog = await service.catalog(
        warmup_bars=2,
        horizon_ms=12 * INTERVAL_MS,
        quality_mode="exact",
        blind_mode=False,
    )
    return TrainingRunCreateRequest.from_dict(
        {
            "protocol": "replay.v3",
            "catalog_epoch": catalog["catalog_epoch"],
            "name": "Phase 5 multi market",
            "source_kind": "BAR",
            "start_mode": "MANUAL",
            "exchange": "binance",
            "market_type": "spot",
            "symbol": "BTCUSDT",
            "settlement_asset": "USDT",
            "base_interval": "1m",
            "display_interval": "1m",
            "requested_start_ms": START_MS + 4 * INTERVAL_MS,
            "warmup_bars": 2,
            "forward_cache_ms": 12 * INTERVAL_MS,
            "random_seed": 42,
            "initial_equity": "10000",
            "max_leverage": "3",
            "maker_fee_bps": "2",
            "taker_fee_bps": "5",
            "market_slippage_bps": "1",
            "integrity_mode": "CHALLENGE",
            "time_disclosure_policy": "NONE",
            "book_mode": "OFF",
            "margin_mode": "CROSS",
            "position_mode": "ONE_WAY",
            "account_data_mode": "APPROX_PROXY",
            "funding_mode": "OFF",
            "allow_rule_changes": False,
        }
    )


def _command(
    run_id: str,
    command_id: str,
    command_type: ReplayV2CommandType,
    session: dict[str, object],
    payload: dict[str, object],
) -> ReplayV2Command:
    snapshot = session["snapshot"]
    assert isinstance(snapshot, dict)
    cursor = snapshot["cursor"]
    assert isinstance(cursor, dict)
    revision = int(snapshot["revision"])
    return ReplayV2Command(
        protocol="replay.v3",
        run_id=run_id,
        command_id=command_id,
        client_instance_id="phase5-browser",
        expected_revision=revision,
        expected_cursor=TrainingCursor(
            virtual_time_ms=int(cursor["virtual_time_ms"]),
            source_sequence=int(cursor["source_sequence"]),
            revision=revision,
        ),
        type=command_type,
        payload=payload,
    )


async def _add_track(
    service: ReplayService,
    *,
    run_id: str,
    selected_session_id: str,
    symbol: str,
    tier: str,
    command_id: str,
) -> dict[str, object]:
    selected = await service.get_session(selected_session_id)
    return await service.training.command(  # type: ignore[union-attr]
        run_id,
        _command(
            run_id,
            command_id,
            ReplayV2CommandType.ADD_TRACK,
            selected,
            {
                "exchange": "binance",
                "market_type": "spot",
                "symbol": symbol,
                "settlement_asset": "USDT",
                "subscription_tier": tier,
            },
        ),
    )


async def _acquire(
    service: ReplayService,
    *,
    run_id: str,
    selected_session_id: str,
    command_id: str,
) -> dict[str, object]:
    selected = await service.get_session(selected_session_id)
    return await service.training.command(  # type: ignore[union-attr]
        run_id,
        _command(
            run_id,
            command_id,
            ReplayV2CommandType.ACQUIRE_CONTROLLER,
            selected,
            {"takeover": False},
        ),
    )


async def _place_limit(
    service: ReplayService,
    *,
    run_id: str,
    selected_session_id: str,
    command_id: str,
    client_order_id: str,
    quantity: str,
    limit_price: str,
) -> dict[str, object]:
    selected = await service.get_session(selected_session_id)
    return await service.training.command(  # type: ignore[union-attr]
        run_id,
        _command(
            run_id,
            command_id,
            ReplayV2CommandType.PLACE_ORDER,
            selected,
            {
                "client_order_id": client_order_id,
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": quantity,
                "reduce_only": False,
                "limit_price": limit_price,
                "stop_price": None,
            },
        ),
    )


async def test_authoritative_order_preview_is_cursor_bound_and_non_mutating(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "order-preview.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        before = await service.get_session(session_id)
        snapshot = before["snapshot"]
        assert isinstance(snapshot, dict)
        cursor = snapshot["cursor"]
        assert isinstance(cursor, dict)
        revision = int(snapshot["revision"])
        expected_cursor = TrainingCursor(
            virtual_time_ms=int(cursor["virtual_time_ms"]),
            source_sequence=int(cursor["source_sequence"]),
            revision=revision,
        )
        order = {
            "client_order_id": "preview-then-place",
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
            expected_revision=revision,
            expected_cursor=expected_cursor,
            position_intent="OPEN",
            order=order,
        )
        after = await service.get_session(session_id)
        assert after["snapshot"]["revision"] == revision  # type: ignore[index]
        assert after["snapshot"]["state_hash"] == snapshot["state_hash"]  # type: ignore[index]
        assert preview["accepted"] is True
        assert preview["cursor"] == expected_cursor.to_dict()
        assert Decimal(str(preview["reserved_margin"])) > 0
        assert Decimal(str(preview["estimated_fee"])) > 0

        placed = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "place-after-preview",
                ReplayV2CommandType.PLACE_ORDER,
                after,
                order,
            ),
        )
        assert placed["data"]["orders"][0]["client_order_id"] == "preview-then-place"

        with pytest.raises(TrainingRunError) as stale:
            await service.training.preview_order(  # type: ignore[union-attr]
                run_id,
                expected_revision=revision,
                expected_cursor=expected_cursor,
                position_intent="OPEN",
                order={**order, "client_order_id": "stale-preview"},
            )
        assert stale.value.code == "REVISION_CONFLICT"
    finally:
        await service.shutdown(step_timeout=1.0)


def _cursor(session: dict[str, object]) -> TrainingCursor:
    snapshot = session["snapshot"]
    assert isinstance(snapshot, dict)
    cursor = snapshot["cursor"]
    assert isinstance(cursor, dict)
    return TrainingCursor(
        virtual_time_ms=int(cursor["virtual_time_ms"]),
        source_sequence=int(cursor["source_sequence"]),
        revision=int(snapshot["revision"]),
    )


def _selected_risk_position(projection: dict[str, object]) -> dict[str, object]:
    portfolio = projection["portfolio"]
    assert isinstance(portfolio, dict)
    selected = projection["viewer_state"]["selected_track_id"]  # type: ignore[index]
    return next(
        item for item in portfolio["positions"] if item["track_id"] == selected
    )


async def test_one_way_order_leverage_must_match_the_booked_run_leverage(
    tmp_path: Path,
) -> None:
    """A ONE_WAY order cannot ask for a leverage the account will not book.

    Regression for the packaged 1.0.1 report: a spot BUY sent with
    ``leverage: "1"`` in a 3x run was accepted, reserved at 1x, and then booked
    at 3x because ONE_WAY positions always use the run leverage.
    """

    service = await _service(tmp_path / "one-way-order-leverage.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        before_hash = session["snapshot"]["state_hash"]  # type: ignore[index]
        order = {
            "client_order_id": "one-way-1x",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
            "leverage": "1",
        }

        with pytest.raises(TrainingRunError) as previewed:
            await service.training.preview_order(  # type: ignore[union-attr]
                run_id,
                expected_revision=_cursor(session).revision,
                expected_cursor=_cursor(session),
                position_intent="OPEN",
                order=order,
            )
        assert previewed.value.code == "ORDER_REJECTED"
        assert dict(previewed.value.details) == {
            "position_mode": "ONE_WAY",
            "requested_leverage": "1",
            "run_leverage": "3",
        }
        with pytest.raises(TrainingRunError) as capacity:
            await service.training.order_capacity(  # type: ignore[union-attr]
                run_id,
                expected_revision=_cursor(session).revision,
                expected_cursor=_cursor(session),
                position_intent="OPEN",
                context={
                    key: order[key]
                    for key in (
                        "side",
                        "order_type",
                        "reduce_only",
                        "limit_price",
                        "stop_price",
                        "leverage",
                    )
                },
            )
        assert capacity.value.code == "ORDER_REJECTED"
        for command_type, payload in (
            (ReplayV2CommandType.PLACE_ORDER, order),
            (
                ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "1"},
            ),
        ):
            with pytest.raises(TrainingRunError) as placed:
                await service.training.command(  # type: ignore[union-attr]
                    run_id,
                    _command(run_id, f"refused-{command_type.value}", command_type, session, payload),
                )
            assert placed.value.code == "ORDER_REJECTED"
            assert placed.value.details["run_leverage"] == "3"
        session = await service.get_session(session_id)
        assert session["snapshot"]["state_hash"] == before_hash  # type: ignore[index]

        without_leverage = {key: value for key, value in order.items() if key != "leverage"}
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "one-way-default",
                ReplayV2CommandType.PLACE_ORDER,
                session,
                {**without_leverage, "client_order_id": "one-way-default"},
            ),
        )
        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "one-way-run-leverage",
                ReplayV2CommandType.PLACE_ORDER,
                session,
                {**order, "client_order_id": "one-way-3x", "leverage": "3"},
            ),
        )
        position = _selected_risk_position(
            await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        )
        assert position["position"]["quantity"] == "2"
        assert position["leverage"] == "3"
        initial_margin = Decimal(str(position["initial_margin"]))
        assert initial_margin == (
            Decimal(str(position["position"]["notional"])) / 3
        ).quantize(initial_margin, rounding=ROUND_CEILING)

        # Leverage on an exit cannot change the booked position, so it is not checked.
        session = await service.get_session(session_id)
        closed = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "one-way-reduce",
                ReplayV2CommandType.PLACE_ORDER,
                session,
                {
                    **order,
                    "client_order_id": "one-way-reduce",
                    "side": "SELL",
                    "reduce_only": True,
                },
            ),
        )
        assert closed["data"]["orders"][0]["client_order_id"] == "one-way-reduce"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_one_x_spot_run_books_positions_without_leverage(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "spot-one-x.db")
    try:
        request = replace(await _request(service), max_leverage="1")
        created = await service.training.create_run(request)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "spot-buy",
                ReplayV2CommandType.PLACE_ORDER,
                session,
                {
                    "client_order_id": "spot-buy",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                    "leverage": "1",
                },
            ),
        )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        position = _selected_risk_position(projection)
        assert position["leverage"] == "1"
        assert Decimal(str(position["initial_margin"])) == Decimal(
            str(position["position"]["notional"])
        )
        assert Decimal(str(projection["portfolio"]["margin_used"])) == Decimal(  # type: ignore[index]
            str(position["position"]["notional"])
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_market_position_intent_and_atomic_protection_flow(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "position-workflows.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        opened = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "intent-open",
                ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                session,
                {
                    "intent": "OPEN",
                    "side": "BUY",
                    "quantity": "1",
                    "leverage": "3",
                },
            ),
        )
        assert opened["data"]["position"]["quantity"] == "1"

        mark = Decimal(str(opened["data"]["position"]["mark_price"]))
        session = await service.get_session(session_id)
        protected = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "protect-position",
                ReplayV2CommandType.SET_POSITION_PROTECTION,
                session,
                {
                    "quantity": None,
                    "stop_loss_price": format(mark - Decimal("1"), "f"),
                    "take_profit_price": format(mark + Decimal("1"), "f"),
                },
            ),
        )
        assert [order["order_type"] for order in protected["data"]["orders"]] == [
            "STOP_MARKET",
            "TAKE_PROFIT_MARKET",
        ]

        session = await service.get_session(session_id)
        reversed_result = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "intent-reverse",
                ReplayV2CommandType.EXECUTE_POSITION_INTENT,
                session,
                {
                    "intent": "REVERSE",
                    "side": "SELL",
                    "quantity": "2",
                    "leverage": "3",
                },
            ),
        )
        assert reversed_result["data"]["position"]["quantity"] == "-2"
        assert len(reversed_result["data"]["orders"]) == 2
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        selected = next(
            track
            for track in projection["tracks"]
            if track["track_id"] == projection["viewer_state"]["selected_track_id"]
        )
        assert selected["position"]["quantity"] == "-2"
        assert not any(
            order["status"] in {"OPEN", "PARTIALLY_FILLED"}
            for order in projection["portfolio"]["orders"]
            if order["track_id"] == selected["track_id"]
        )
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("track_count", (1, 2, 4, 8))
def test_stable_market_event_order_is_input_order_independent(track_count: int) -> None:
    events = [
        StableMarketEvent(
            actual_event_time_ms=START_MS + (index % 2) * INTERVAL_MS,
            event_phase=20,
            market_track_stable_id=f"track-{index + 1:02d}",
            source_sequence=(index // 2) + 1,
        )
        for index in range(track_count)
    ]
    expected = stable_market_event_order(events)
    shuffled = list(events)
    random.Random(42).shuffle(shuffled)
    assert stable_market_event_order(shuffled) == expected
    assert list(expected) == sorted(events, key=lambda event: event.ordering_key)


def test_global_ordering_hash_is_cross_process_and_hash_seed_stable() -> None:
    program = """
import json
from app.replay.training.multitrack import StableMarketEvent, global_ordering_hash
events = [
    StableMarketEvent(1710000000000, 20, 'track-02', 2),
    StableMarketEvent(1710000000000, 20, 'track-01', 2),
    StableMarketEvent(1710000000000, 20, 'track-01', 1),
]
print(json.dumps({'hash': global_ordering_hash(events)}))
"""
    hashes = []
    for seed in ("1", "777"):
        completed = subprocess.run(
            [sys.executable, "-c", program],
            cwd=Path(__file__).parents[1],
            env={**dict(os.environ), "PYTHONHASHSEED": seed},
            check=True,
            capture_output=True,
            text=True,
        )
        hashes.append(json.loads(completed.stdout)["hash"])
    assert hashes == [hashes[0], hashes[0]]


async def test_prepared_event_blocks_match_scalar_storage_and_retry(tmp_path: Path):
    from app.replay.training.multitrack import PreparedGlobalEventHashes, global_ordering_hash

    database = tmp_path / "global-blocks.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        store = service.training.store
        events = tuple(
            StableMarketEvent(START_MS + seq, 20, f"track-{track}", seq)
            for seq in range(1, 68) for track in (1, 2)
        )
        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            def write(batch):
                return store._record_global_events_in_transaction(
                    connection, run_id=run_id, ordered=batch, materialize_portfolio=False,
                    checkpoint_boundary=False, prepared_hashes=PreparedGlobalEventHashes.prepare(batch),
                )

            write(events[:2])
            statements = []
            connection.set_trace_callback(statements.append)
            assert write(events[2:])["inserted"] == 132
            connection.set_trace_callback(None)
            assert sum("INTO replay_training_global_event" in sql for sql in statements) == 6
            assert write(events)["inserted"] == 0
            changed = (*events[:-1], replace(events[-1], actual_event_time_ms=START_MS + 68))
            with pytest.raises(TrainingRunError) as error:
                write(changed)
            assert error.value.code == "GLOBAL_EVENT_IDENTITY_MISMATCH"
            rows = connection.execute(
                "SELECT global_sequence, actual_event_time_ms, event_phase, track_id, source_sequence, "
                "ordering_hash FROM replay_training_global_event WHERE run_id=? ORDER BY global_sequence",
                (run_id,),
            )
            assert list(map(tuple, rows)) == [
                (i, *event.ordering_key, global_ordering_hash((event,))) for i, event in enumerate(events, 1)
            ]
    finally:
        await service.shutdown(step_timeout=5)


async def test_global_block_constraint_failure_rolls_back_whole_transaction(tmp_path: Path):
    from app.replay.training.multitrack import PreparedGlobalEventHashes

    service = await _service(tmp_path / "block-rollback.db")
    try:
        created = await service.training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        store = service.training.store
        events = tuple(StableMarketEvent(START_MS + i, 20, "track-1", i) for i in range(1, 129))
        prepared = PreparedGlobalEventHashes.prepare(events)

        def inject_failure(connection):
            # Conflict in the middle of the second block, after a complete
            # first block and the first rows of the next one were inserted.
            connection.execute(
                "CREATE UNIQUE INDEX fail_mid_block ON replay_training_global_event(run_id) "
                "WHERE global_sequence >= 90"
            )
            store._record_global_events_in_transaction(
                connection, run_id=run_id, ordered=events, materialize_portfolio=False,
                checkpoint_boundary=False, prepared_hashes=prepared,
            )

        with pytest.raises(sqlite3.IntegrityError):
            await store.base_store.run_extension_write(inject_failure)
        assert await store.base_store.run_extension_read(
            lambda c: c.execute("SELECT count(*) FROM replay_training_global_event WHERE run_id=?", (run_id,)).fetchone()[0]
        ) == 0
    finally:
        await service.shutdown(step_timeout=5)


async def test_global_event_retry_probes_only_requested_track_ranges(tmp_path: Path):
    database = tmp_path / "multi-track-retry.db"
    service = await _service(database)
    try:
        created = await service.training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        store = service.training.store
        events = tuple(
            StableMarketEvent(START_MS + sequence, 20, f"track-{track}", sequence)
            for sequence in range(1, 1025) for track in range(1, 9)
        )
        await store.record_global_events(run_id, events, materialize_portfolio=False)
        # Count SQLite VM work instead of wall time. Eight point lookups
        # stay far below even one step per unrelated historical event.
        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            connection.set_progress_handler(lambda: 1, len(events))
            result = store._record_global_events_in_transaction(
                connection, run_id=run_id, ordered=events[-8:],
                materialize_portfolio=False, checkpoint_boundary=False,
            )
            assert result["inserted"] == 0 and result["global_sequence"] == len(events)
        changed = replace(events[-1], actual_event_time_ms=START_MS + 1025)
        with pytest.raises(TrainingRunError) as error:
            await store.record_global_events(run_id, (*events[-8:-1], changed))
        assert error.value.code == "GLOBAL_EVENT_IDENTITY_MISMATCH"
    finally:
        await service.shutdown(step_timeout=5)


async def test_global_event_store_rejects_cross_batch_order_regression_atomically(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "global-order-regression.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        store = service.training.store  # type: ignore[union-attr]
        durable = StableMarketEvent(START_MS + 100, 20, "track-1", 1)
        await store.record_global_events(run_id, (durable,))
        later = StableMarketEvent(START_MS + 100, 30, "account:track-1", 1)
        appended = await store.record_global_events(run_id, (durable, later))
        assert appended["inserted"] == 1
        before_events = await store.global_events(run_id)
        assert [
            (
                event["actual_event_time_ms"],
                event["event_phase"],
                event["track_id"],
                event["source_sequence"],
            )
            for event in before_events
        ] == [durable.ordering_key, later.ordering_key]
        with sqlite3.connect(tmp_path / "global-order-regression.db") as connection:
            before_checkpoints = int(
                connection.execute(
                    "SELECT COUNT(*) FROM replay_training_global_checkpoint "
                    "WHERE run_id = ?",
                    (run_id,),
                ).fetchone()[0]
            )

        with pytest.raises(TrainingRunError) as exc_info:
            await store.record_global_events(
                run_id,
                (StableMarketEvent(START_MS + 99, 20, "track-1", 2),),
            )
        assert exc_info.value.code == "GLOBAL_EVENT_ORDER_VIOLATION"
        assert await store.global_events(run_id) == before_events
        with sqlite3.connect(tmp_path / "global-order-regression.db") as connection:
            assert int(
                connection.execute(
                    "SELECT COUNT(*) FROM replay_training_global_checkpoint "
                    "WHERE run_id = ?",
                    (run_id,),
                ).fetchone()[0]
            ) == before_checkpoints

        with pytest.raises(TrainingRunError) as identity_error:
            await store.record_global_events(
                run_id,
                (StableMarketEvent(START_MS + 101, 20, "track-1", 1),),
            )
        assert identity_error.value.code == "GLOBAL_EVENT_IDENTITY_MISMATCH"
        assert await store.global_events(run_id) == before_events
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_none_track_performs_zero_history_reads_then_selects_atomically(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "none-select.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_session = str(created["run"]["adapter_session_id"])
        before_calls = len(service._catalog._repository.calls)  # type: ignore[attr-defined]
        primary = await service.get_session(primary_session)
        added = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "add-eth-none",
                ReplayV2CommandType.ADD_TRACK,
                primary,
                {
                    "exchange": "binance",
                    "market_type": "spot",
                    "symbol": "ETHUSDT",
                    "settlement_asset": "USDT",
                    "subscription_tier": "NONE",
                },
            ),
        )
        assert added["data"]["track"]["subscription_tier"] == "NONE"
        assert added["data"]["track"]["adapter_session_id"] is None
        assert len(service._catalog._repository.calls) == before_calls  # type: ignore[attr-defined]

        selected = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "select-eth",
                ReplayV2CommandType.SELECT_TRACK,
                primary,
                {"track_id": "track-2", "expected_viewer_revision": 0},
            ),
        )
        assert selected["session_id"] == "adapter-2"
        assert selected["viewer_state"]["selected_track_id"] == "track-2"
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        by_id = {track["track_id"]: track for track in tracks["tracks"]}
        assert by_id["track-2"]["subscription_tier"] == "FULL"
        assert by_id["track-2"]["forced_full_reasons"] == ["VIEWED"]
        assert by_id["track-1"]["subscription_tier"] == "WARM"
        assert tracks["viewer_state"]["selected_track_id"] == "track-2"
        assert (
            by_id["track-2"]["cursor"]["virtual_time_ms"]
            == by_id["track-1"]["cursor"]["virtual_time_ms"]
        )
        selected_session = await service.get_session("adapter-2")
        with pytest.raises(TrainingRunError) as stale_view:
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    "stale-track-display-grid",
                    ReplayV2CommandType.ADVANCE,
                    selected_session,
                    {
                        "basis": "DISPLAY_BAR",
                        "count": 1,
                        "display_interval": "1m",
                        "viewer_revision": 0,
                    },
                ),
            )
        assert stale_view.value.code == "VIEWER_REVISION_CONFLICT"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_market_track_plan_uses_authoritative_instrument_scope(
    tmp_path: Path,
) -> None:
    metadata = {
        "BTCUSDT": {
            "exchange": "binance",
            "marketType": "spot",
            "symbol": "BTCUSDT",
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
        },
        "ETHUSDT": {
            "exchange": "binance",
            "marketType": "spot",
            "symbol": "ETHUSDT",
            "baseAsset": "ETH",
            "quoteAsset": "USDT",
        },
        "ETHBTC": {
            "exchange": "binance",
            "marketType": "spot",
            "symbol": "ETHBTC",
            "baseAsset": "ETH",
            "quoteAsset": "BTC",
        },
    }

    def resolve(exchange: str, market_type: str, symbol: str):
        candidate = metadata.get(symbol)
        if candidate is None:
            return None
        if candidate["exchange"] != exchange or candidate["marketType"] != market_type:
            return None
        return candidate

    service = await _service(
        tmp_path / "authoritative-track-plan.db",
        symbols=("ETHUSDT", "ETHBTC"),
        instrument_metadata_resolver=resolve,
    )
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_session = str(created["run"]["adapter_session_id"])
        primary = await service.get_session(primary_session)

        plan = await service.training.market_track_plan(  # type: ignore[union-attr]
            run_id,
            exchange="binance",
            market_type="spot",
            symbol="ETHUSDT",
            subscription_tier="NONE",
        )
        assert plan["schema_version"] == "replay.market-track-plan.v1"
        assert plan["identity"] == {
            "exchange": "binance",
            "market_type": "spot",
            "symbol": "ETHUSDT",
            "base_asset": "ETH",
            "settlement_asset": "USDT",
        }
        assert "target_virtual_time_ms" not in plan

        with pytest.raises(TrainingRunError) as unplanned:
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    "legacy-add",
                    ReplayV2CommandType.ADD_TRACK,
                    primary,
                    {
                        "exchange": "binance",
                        "market_type": "spot",
                        "symbol": "ETHUSDT",
                        "settlement_asset": "USDT",
                        "subscription_tier": "NONE",
                    },
                ),
            )
        assert unplanned.value.code == "MARKET_TRACK_PLAN_REQUIRED"

        added = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "planned-add",
                ReplayV2CommandType.ADD_TRACK,
                primary,
                {"plan_id": plan["plan_id"]},
            ),
        )
        assert added["data"]["track"]["symbol"] == "ETHUSDT"
        assert added["data"]["track"]["settlement_asset"] == "USDT"

        with pytest.raises(TrainingRunError) as wrong_settlement:
            await service.training.market_track_plan(  # type: ignore[union-attr]
                run_id,
                exchange="binance",
                market_type="spot",
                symbol="ETHBTC",
                subscription_tier="NONE",
            )
        assert wrong_settlement.value.code == "MARKET_SCOPE_MISMATCH"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_market_track_projection_subscription_is_gap_free_and_coalescing(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "market-track-stream.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_session = str(created["run"]["adapter_session_id"])
        initial, queue = await service.training.subscribe_market_tracks(run_id)  # type: ignore[union-attr]
        assert initial["run_id"] == run_id
        assert len(initial["tracks"]) == 1
        assert queue.empty()

        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=primary_session,
            symbol="ETHUSDT",
            tier="NONE",
            command_id="stream-add-track",
        )
        await asyncio.wait_for(queue.get(), timeout=0.1)
        updated = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert [track["symbol"] for track in updated["tracks"]] == [
            "BTCUSDT",
            "ETHUSDT",
        ]

        service.training._notify_market_tracks(run_id)  # type: ignore[union-attr]
        service.training._notify_market_tracks(run_id)  # type: ignore[union-attr]
        assert queue.qsize() == 1
        service.training.unsubscribe_market_tracks(run_id, queue)  # type: ignore[union-attr]
        assert run_id not in service.training._market_track_subscribers  # type: ignore[union-attr]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_market_track_projection_materializes_each_track_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = await _service(tmp_path / "market-track-projection-once.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_session = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=primary_session,
            symbol="ETHUSDT",
            tier="NONE",
            command_id="projection-once-add-track",
        )
        store = service.training.store  # type: ignore[union-attr]
        original = portfolio_ops.market_track_from_row
        materializations = 0

        def observed(row: sqlite3.Row) -> dict[str, object]:
            nonlocal materializations
            materializations += 1
            return original(row)

        monkeypatch.setattr(portfolio_ops, 'market_track_from_row', observed)
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]

        assert len(projection["tracks"]) == 2
        assert materializations == 2
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_global_step_keeps_full_tracks_aligned_and_persists_ordering(
    tmp_path: Path,
) -> None:
    service = await _service(
        tmp_path / "global-step.db", symbols=("ETHUSDT", "SOLUSDT")
    )
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        selected = await service.get_session(selected_id)
        for index, symbol in enumerate(("ETHUSDT", "SOLUSDT"), start=1):
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    f"add-full-{index}",
                    ReplayV2CommandType.ADD_TRACK,
                    selected,
                    {
                        "exchange": "binance",
                        "market_type": "spot",
                        "symbol": symbol,
                        "settlement_asset": "USDT",
                        "subscription_tier": "FULL",
                    },
                ),
            )
        selected = await service.get_session(selected_id)
        acquired = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "acquire-all",
                ReplayV2CommandType.ACQUIRE_CONTROLLER,
                selected,
                {"takeover": False},
            ),
        )
        selected = await service.get_session(selected_id)
        stepped = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "step-all",
                ReplayV2CommandType.STEP_BASE,
                selected,
                {"count": 1},
            ),
        )
        assert acquired["data"]["full_track_count"] == 3
        assert stepped["data"]["ordering_version"] == "replay.global-order.v1"
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        full = [
            track for track in tracks["tracks"] if track["subscription_tier"] == "FULL"
        ]
        assert len({track["cursor"]["virtual_time_ms"] for track in full}) == 1
        events = await service.training.store.global_events(run_id)  # type: ignore[union-attr]
        assert [event["track_id"] for event in events] == [
            "track-1",
            "track-2",
            "track-3",
        ]
        assert (
            len({(event["track_id"], event["source_sequence"]) for event in events})
            == 3
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_ordered_playback_uses_one_global_lane_and_pauses_aligned(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "global-play.db", symbols=("ETHUSDT",))
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            symbol="ETHUSDT",
            tier="FULL",
            command_id="add-play-track",
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-play-tracks",
        )
        selected = await service.get_session(selected_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "speed-play-tracks",
                ReplayV2CommandType.SET_SPEED,
                selected,
                # One BAR per second. The run has 11 BARs left, so PAUSE lands
                # long before the end. At 600 BARs per second the lane already
                # waited at the penultimate close when the two-track wave was
                # seen, and PAUSE had to win a ~2 ms race against the final step.
                {"speed": 1},
            ),
        )
        selected = await service.get_session(selected_id)
        playing = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "play-tracks",
                ReplayV2CommandType.PLAY,
                selected,
                {},
            ),
        )
        assert playing["state"] == "PLAYING"
        assert playing["data"]["global_clock"]["mode"] == "ORDERED"

        deadline = asyncio.get_running_loop().time() + 15
        while True:
            events = await service.training.store.global_events(run_id)  # type: ignore[union-attr]
            if len(events) >= 4:
                break
            if asyncio.get_running_loop().time() >= deadline:
                pytest.fail("ordered playback did not publish a two-track wave")
            await asyncio.sleep(0.02)

        stale_but_safe = selected
        paused = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "pause-tracks",
                ReplayV2CommandType.PAUSE,
                stale_but_safe,
                {},
            ),
        )
        assert paused["state"] == "PAUSED"
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert tracks["global_clock"]["state"] == "PAUSED"
        full = [
            track for track in tracks["tracks"] if track["subscription_tier"] == "FULL"
        ]
        assert len({track["cursor"]["virtual_time_ms"] for track in full}) == 1
        assert len({track["cursor"]["source_sequence"] for track in full}) == 1
        for track in full:
            adapter = await service.get_session(str(track["adapter_session_id"]))
            assert adapter["snapshot"]["state"] == "PAUSED"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_ordered_playback_refreshes_full_track_controller_leases(
    tmp_path: Path,
) -> None:
    service = await _service(
        tmp_path / "global-play-heartbeat.db",
        symbols=("ETHUSDT",),
        controller_ttl_seconds=0.5,
    )
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            symbol="ETHUSDT",
            tier="FULL",
            command_id="add-heartbeat-track",
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-heartbeat-tracks",
        )
        selected = await service.get_session(selected_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "play-heartbeat-tracks",
                ReplayV2CommandType.PLAY,
                selected,
                {},
            ),
        )

        await asyncio.sleep(0.8)
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert tracks["global_clock"]["state"] == "PLAYING"
        for track in tracks["tracks"]:
            if track["subscription_tier"] != "FULL":
                continue
            adapter = await service.get_session(str(track["adapter_session_id"]))
            assert adapter["snapshot"]["controller_client_id"] == "phase5-browser"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_global_clock_fail_closes_when_adapter_controller_lease_is_lost(
    tmp_path: Path,
) -> None:
    service = await _service(
        tmp_path / "global-play-expiry.db",
        controller_ttl_seconds=0.03,
    )
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-expiring-track",
        )
        selected = await service.get_session(selected_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "play-expiring-track",
                ReplayV2CommandType.PLAY,
                selected,
                {},
            ),
        )

        await asyncio.sleep(0.08)
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert tracks["global_clock"]["state"] == "PAUSED"
        assert tracks["global_clock"]["reason"] == "CONTROLLER_LEASE_LOST"
        adapter = await service.get_session(selected_id)
        assert adapter["snapshot"]["state"] == "PAUSED"
        assert adapter["snapshot"]["controller_client_id"] is None
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_direct_trade_reacquires_an_expired_unowned_controller(
    tmp_path: Path,
) -> None:
    path = tmp_path / "direct-trade-reacquire.db"
    service = await _service(
        path,
        controller_ttl_seconds=0.03,
    )
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="direct-trade-expiring-acquire",
        )

        await asyncio.sleep(0.08)
        expired = await service.get_session(selected_id)
        assert expired["snapshot"]["controller_client_id"] is None
        opened = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "direct-trade-after-expiry",
                ReplayV2CommandType.PLACE_ORDER,
                expired,
                {
                    "client_order_id": "direct-trade-after-expiry",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
            ),
        )
        assert opened["data"]["orders"]
        with sqlite3.connect(path) as connection:
            accepted_commands = [
                json.loads(str(row[0]))
                for row in connection.execute(
                    """
                    SELECT command_json
                    FROM replay_command_log
                    WHERE session_id = ? AND accepted = 1
                    ORDER BY log_offset
                    """,
                    (selected_id,),
                )
            ]
        assert [
            command["type"] for command in accepted_commands[-2:]
        ] == [
            "acquire_controller",
            "place_order",
        ]
        assert (
            sum(
                command["type"] == "acquire_controller"
                for command in accepted_commands
            )
            == 2
        )
        assert accepted_commands[-2]["client_instance_id"] == "phase5-browser"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_shutdown_persists_active_global_playback_as_shutdown_pause(
    tmp_path: Path,
) -> None:
    path = tmp_path / "global-play-shutdown.db"
    service = await _service(path, symbols=("ETHUSDT",))
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        added = await _add_track(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            symbol="ETHUSDT",
            tier="FULL",
            command_id="add-shutdown-track",
        )
        added_track = added["data"]["track"]
        assert isinstance(added_track, dict)
        added_session_id = str(added_track["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-shutdown-tracks",
        )
        selected = await service.get_session(selected_id)
        playing = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "play-before-service-shutdown",
                ReplayV2CommandType.PLAY,
                selected,
                {},
            ),
        )
        assert playing["state"] == "PLAYING"

        await service.shutdown(step_timeout=0.5)

        with sqlite3.connect(path) as connection:
            rows = connection.execute(
                """
                SELECT session_id, state, status_reason
                FROM replay_session
                WHERE session_id IN (?, ?)
                ORDER BY session_id
                """,
                (selected_id, added_session_id),
            ).fetchall()
        assert len(rows) == 2
        assert {(state, reason) for _, state, reason in rows} == {
            ("PAUSED", "shutdown_pause")
        }
    finally:
        if not service.store.closed:
            await service.shutdown(step_timeout=0.5)


async def test_global_command_reacquires_nonselected_controller_lease(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "global-controller.db", symbols=("ETHUSDT",))
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            symbol="ETHUSDT",
            tier="FULL",
            command_id="add-controller-track",
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-controller-tracks",
        )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        secondary_id = str(projection["tracks"][1]["adapter_session_id"])
        secondary = await service.get_session(secondary_id)
        secondary_snapshot = secondary["snapshot"]
        await service.command(
            secondary_id,
            ReplayCommand(
                protocol=REPLAY_PROTOCOL,
                command_id="release-secondary-controller",
                client_instance_id="phase5-browser",
                expected_revision=int(secondary_snapshot["revision"]),
                type=CommandType.RELEASE_CONTROLLER,
                payload={},
            ),
        )
        assert (await service.get_session(secondary_id))["snapshot"][
            "controller_client_id"
        ] is None

        selected = await service.get_session(selected_id)
        changed = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "speed-after-secondary-expiry",
                ReplayV2CommandType.SET_SPEED,
                selected,
                {"speed": 30},
            ),
        )
        assert changed["data"]["full_track_count"] == 2
        recovered = await service.get_session(secondary_id)
        assert recovered["snapshot"]["controller_client_id"] == "phase5-browser"
        assert recovered["snapshot"]["speed"] == 30
        secondary_track = await service.training.store.get_market_track(  # type: ignore[union-attr]
            run_id,
            "track-2",
        )
        assert secondary_track["degraded_reason"] is None
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_multi_track_end_finalizes_every_prepared_adapter(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "global-end.db", symbols=("ETHUSDT",))
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            symbol="ETHUSDT",
            tier="FULL",
            command_id="add-end-track",
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-end-tracks",
        )
        selected = await service.get_session(selected_id)
        ended = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "end-all-tracks",
                ReplayV2CommandType.END,
                selected,
                {
                    "open_order_disposition": "expire",
                    "position_disposition": "keep",
                },
            ),
        )
        assert ended["state"] == "ENDED"
        assert ended["data"]["ended_track_count"] == 2
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert tracks["global_clock"]["state"] == "ENDED"
        for track in tracks["tracks"]:
            adapter = await service.get_session(str(track["adapter_session_id"]))
            assert adapter["snapshot"]["state"] == "ENDED"
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("track_count", (2, 4, 8))
async def test_bar_full_track_matrix_persists_stable_total_order(
    tmp_path: Path,
    track_count: int,
) -> None:
    symbols = (
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "XRPUSDT",
        "ADAUSDT",
        "BNBUSDT",
        "DOGEUSDT",
        "AVAXUSDT",
    )[:track_count]
    service = await _service(
        tmp_path / f"bar-{track_count}.db",
        symbols=symbols[1:],
    )
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        for index, symbol in enumerate(symbols[1:], start=2):
            await _add_track(
                service,
                run_id=run_id,
                selected_session_id=selected_id,
                symbol=symbol,
                tier="FULL",
                command_id=f"add-bar-full-{index}",
            )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id=f"acquire-bar-{track_count}",
        )
        selected = await service.get_session(selected_id)
        stepped = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                f"step-bar-{track_count}",
                ReplayV2CommandType.STEP_BASE,
                selected,
                {"count": 1},
            ),
        )
        expected_ids = [f"track-{index}" for index in range(1, track_count + 1)]
        assert [
            event["market_track_stable_id"] for event in stepped["data"]["stable_order"]
        ] == expected_ids
        persisted = await service.training.store.global_events(run_id)  # type: ignore[union-attr]
        assert [event["track_id"] for event in persisted] == expected_ids
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("track_count", (2, 4, 8))
async def test_agg_trade_full_track_matrix_uses_the_same_stable_total_order(
    tmp_path: Path,
    track_count: int,
) -> None:
    symbols = (
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "XRPUSDT",
        "ADAUSDT",
        "BNBUSDT",
        "DOGEUSDT",
        "AVAXUSDT",
    )[:track_count]
    service = await _trade_service(
        tmp_path / f"agg-{track_count}.db",
        archive_root=tmp_path / f"agg-archive-{track_count}",
        symbols=symbols,
    )
    try:
        created = await service.training.create_run(await _trade_request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        for index, symbol in enumerate(symbols[1:], start=2):
            selected = await service.get_session(selected_id)
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    f"add-agg-full-{index}",
                    ReplayV2CommandType.ADD_TRACK,
                    selected,
                    {
                        "exchange": "binance",
                        "market_type": "futures",
                        "symbol": symbol,
                        "settlement_asset": "USDT",
                        "subscription_tier": "FULL",
                    },
                ),
            )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id=f"acquire-agg-{track_count}",
        )
        selected = await service.get_session(selected_id)
        stepped = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                f"step-agg-{track_count}",
                ReplayV2CommandType.STEP_EVENT,
                selected,
                {"count": 1},
            ),
        )
        expected_ids = [f"track-{index}" for index in range(1, track_count + 1)]
        stable = stepped["data"]["stable_order"]
        assert [event["market_track_stable_id"] for event in stable] == expected_ids
        assert {event["actual_event_time_ms"] for event in stable} == {
            TRADE_REPLAY_START_MS + 1_000
        }
        persisted = await service.training.store.global_events(run_id)  # type: ignore[union-attr]
        assert [event["track_id"] for event in persisted] == expected_ids
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert (
            len({track["cursor"]["virtual_time_ms"] for track in tracks["tracks"]}) == 1
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_cross_scope_and_missing_coverage_fail_without_switching_viewer(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "fail-closed.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        session = await service.get_session(session_id)
        for command_id, payload in (
            (
                "wrong-settlement",
                {
                    "exchange": "binance",
                    "market_type": "spot",
                    "symbol": "ETHBTC",
                    "settlement_asset": "BTC",
                    "subscription_tier": "NONE",
                },
            ),
            (
                "missing-coverage",
                {
                    "exchange": "binance",
                    "market_type": "spot",
                    "symbol": "MISSINGUSDT",
                    "settlement_asset": "USDT",
                    "subscription_tier": "FULL",
                },
            ),
        ):
            with pytest.raises(TrainingRunError):
                await service.training.command(  # type: ignore[union-attr]
                    run_id,
                    _command(
                        run_id,
                        command_id,
                        ReplayV2CommandType.ADD_TRACK,
                        session,
                        payload,
                    ),
                )
        viewer = await service.training.get_viewer_state(run_id)  # type: ignore[union-attr]
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert viewer["selected_track_id"] == "track-1"
        assert tracks["portfolio"]["equity"] == "10000"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_warm_track_stays_frozen_while_full_track_advances(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "warm-frozen.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        added = await _add_track(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            symbol="ETHUSDT",
            tier="WARM",
            command_id="add-eth-warm",
        )
        warm_session_id = str(added["data"]["track"]["adapter_session_id"])
        before = await service.get_session(warm_session_id)
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-primary",
        )
        selected = await service.get_session(selected_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "step-primary-only",
                ReplayV2CommandType.STEP_BASE,
                selected,
                {"count": 2},
            ),
        )
        after = await service.get_session(warm_session_id)
        assert after["snapshot"]["cursor"] == before["snapshot"]["cursor"]
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        warm = next(
            track for track in tracks["tracks"] if track["track_id"] == "track-2"
        )
        assert warm["subscription_tier"] == "WARM"
        assert warm["cursor"] == {
            "virtual_time_ms": before["snapshot"]["cursor"]["virtual_time_ms"],
            "source_sequence": before["snapshot"]["cursor"]["source_sequence"],
            "revision": before["snapshot"]["revision"],
        }
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_run_level_trade_commands_force_full_and_share_available_equity(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "shared-account.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_id = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            symbol="ETHUSDT",
            tier="NONE",
            command_id="add-eth-none-account",
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            command_id="acquire-account",
        )
        first = await _place_limit(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            command_id="reserve-primary",
            client_order_id="primary-large-order",
            quantity="180",
            limit_price="100",
        )
        assert first["data"]["account_contract"] == "TOUCH_OR_TAPE_V2_CONTRACT_ACCOUNT"
        assert Decimal(str(first["data"]["portfolio"]["reserved_margin"])) == Decimal(
            "6009"
        )

        primary = await service.get_session(primary_id)
        selected = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "select-eth-account",
                ReplayV2CommandType.SELECT_TRACK,
                primary,
                {"track_id": "track-2", "expected_viewer_revision": 0},
            ),
        )
        eth_id = str(selected["session_id"])
        tracks = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        primary_track = next(
            track for track in tracks["tracks"] if track["track_id"] == "track-1"
        )
        assert primary_track["subscription_tier"] == "FULL"
        assert primary_track["forced_full_reasons"] == ["OPEN_ORDER"]
        assert tracks["portfolio"]["available_equity"] == "3991"

        with pytest.raises(TrainingRunError) as insufficient:
            await _place_limit(
                service,
                run_id=run_id,
                selected_session_id=eth_id,
                command_id="reserve-eth-too-large",
                client_order_id="eth-large-order",
                quantity="90",
                limit_price="200",
            )
        assert insufficient.value.code == "RUN_ACCOUNT_MARGIN_EXCEEDED"
        unchanged = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert unchanged["portfolio"]["reserved_margin"] == "6009"
        assert unchanged["portfolio"]["available_equity"] == "3991"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_withdrawal_preserves_selected_track_cash(tmp_path: Path) -> None:
    service = await _service(tmp_path / "local-withdrawal.db")
    try:
        request = replace(
            await _request(service),
            integrity_mode="PRACTICE",
            allow_rule_changes=True,
            allowed_mutations=("deposit", "withdraw"),
        )
        created = await service.training.create_run(request)
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")
        await _add_track(service, run_id=run, selected_session_id=session,
                         symbol="ETHUSDT", tier="FULL", command_id="add-eth")

        async def send(cid, kind, payload):
            current = await service.get_session(session)
            return await service.training.command(run, _command(run, cid, kind, current, payload))

        await send("deposit-btc", mode.DEPOSIT, {"amount": "12000", "reason": "deposit"})
        selected = await send("select-eth", mode.SELECT_TRACK,
                              {"track_id": "track-2", "expected_viewer_revision": 0})
        session = selected["session_id"]
        with pytest.raises(TrainingRunError) as rejected:
            await send("withdraw-eth", mode.WITHDRAW, {"amount": "12000", "reason": "withdraw"})
        assert rejected.value.code == "RISK_LIMIT_EXCEEDED"
        assert (await service.training.get_market_tracks(run))["portfolio"]["cash_balance"] == "22000"

        order = await send("open-eth", mode.EXECUTE_POSITION_INTENT,
                           {"intent": "OPEN", "side": "BUY", "quantity": "1", "leverage": "3"})
        assert order["data"]["position"]["quantity"] == "1"
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("previously_pinned", (False, True), ids=("live", "saved"))
async def test_withdrawal_respects_other_tracks_positions_and_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previously_pinned: bool,
) -> None:
    path = tmp_path / "shared-withdrawal.db"
    service = await _service(path)
    try:
        request = replace(
            await _request(service),
            integrity_mode="PRACTICE",
            allow_rule_changes=True,
            allowed_mutations=("deposit", "withdraw"),
        )
        created = await service.training.create_run(request)
        run = created["run"]["run_id"]
        session = created["run"]["adapter_session_id"]
        mode = ReplayV2CommandType
        await _acquire(service, run_id=run, selected_session_id=session, command_id="acquire")
        await _add_track(service, run_id=run, selected_session_id=session,
                         symbol="ETHUSDT", tier="FULL", command_id="add-eth")

        async def send(cid, kind, payload):
            current = await service.get_session(session)
            return await service.training.command(run, _command(run, cid, kind, current, payload))

        await send("open", mode.EXECUTE_POSITION_INTENT,
                   {"intent": "OPEN", "side": "SELL", "quantity": "10", "leverage": "3"})
        await _place_limit(service, run_id=run, selected_session_id=session,
                           command_id="resting", client_order_id="resting",
                           quantity="90", limit_price="60")
        selected = await send("select-eth", mode.SELECT_TRACK,
                              {"track_id": "track-2", "expected_viewer_revision": 0})
        session = selected["session_id"]
        before = (await service.training.get_market_tracks(run))["portfolio"]
        assert Decimal(before["margin_used"]) > 0
        assert Decimal(before["reserved_margin"]) > 0
        available = Decimal(before["available_equity"])
        assert available < Decimal(before["cash_balance"])

        too_much = _command(
            run, "too-much", mode.WITHDRAW, await service.get_session(session),
            {"amount": format(available + Decimal("0.01"), "f"), "reason": "withdraw"},
        )
        with pytest.raises(TrainingRunError) as rejected:
            await service.training.command(run, too_much)
        assert rejected.value.code == "RISK_LIMIT_EXCEEDED"
        assert (await service.training.get_market_tracks(run))["portfolio"] == before

        selected = await send("select-btc", mode.SELECT_TRACK,
                              {"track_id": "track-1", "expected_viewer_revision": 1})
        session = selected["session_id"]
        deposit = 3000 if previously_pinned else 1000
        await send("deposit-on-peer", mode.DEPOSIT, {"amount": str(deposit), "reason": "deposit"})
        selected = await send("select-eth-again", mode.SELECT_TRACK,
                              {"track_id": "track-2", "expected_viewer_revision": 2})
        session = selected["session_id"]
        with pytest.raises(TrainingRunError) as retried:
            await service.training.command(run, too_much)
        assert retried.value.code == "RISK_LIMIT_EXCEEDED"

        amount = str(available + deposit)
        if previously_pinned:
            # Save the input an older service sent to the adapter using only the shared limit.
            snapshot = (await service.get_session(session))["snapshot"]
            withdrawal = await service.command(
                session,
                ReplayCommand(
                    protocol=REPLAY_PROTOCOL,
                    command_id="exact",
                    client_instance_id=too_much.client_instance_id,
                    expected_revision=snapshot["revision"],
                    type=InternalCommandType.ADJUST_CAPITAL,
                    payload={
                        "kind": "withdraw", "amount": amount, "reason": "withdraw",
                        "withdrawal_limit": amount,
                    },
                ),
                _training_internal=True,
            )
            assert Decimal(withdrawal["data"]["account"]["cash_balance"]) < 0
        else:
            withdrawal = await send("exact", mode.WITHDRAW,
                                    {"amount": amount, "reason": "withdraw"})
            assert Decimal(withdrawal["data"]["account"]["cash_balance"]) >= 0
        after = (await service.training.get_market_tracks(run))["portfolio"]
        assert after["available_equity"] == "0"
        assert after["reserved_margin"] == before["reserved_margin"]
        assert after["margin_used"] == before["margin_used"]
    finally:
        await service.shutdown(step_timeout=1.0)

    load_checkpoints = ReplaySQLiteStore.load_valid_checkpoints

    async def load_before_withdrawal(store, session_id):
        checkpoints = await load_checkpoints(store, session_id)
        if session_id == session:
            return tuple(checkpoint for checkpoint in checkpoints if checkpoint.is_initial)
        return checkpoints

    with monkeypatch.context() as patch:
        patch.setattr(ReplaySQLiteStore, "load_valid_checkpoints", load_before_withdrawal)
        recovered = await _service(path)
        try:
            snapshot = (await recovered.get_session(session))["snapshot"]
            assert snapshot["state_hash"] == withdrawal["state_hash"]
        finally:
            await recovered.shutdown(step_timeout=1.0)


async def test_forced_full_downgrade_rejects_then_risk_release_checkpoints(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "forced-full.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_id = str(created["run"]["adapter_session_id"])
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            symbol="ETHUSDT",
            tier="NONE",
            command_id="add-risk-track",
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            command_id="acquire-risk",
        )
        primary = await service.get_session(primary_id)
        selected_eth = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "select-risk-eth",
                ReplayV2CommandType.SELECT_TRACK,
                primary,
                {"track_id": "track-2", "expected_viewer_revision": 0},
            ),
        )
        eth_id = str(selected_eth["session_id"])
        order = await _place_limit(
            service,
            run_id=run_id,
            selected_session_id=eth_id,
            command_id="place-risk-order",
            client_order_id="risk-order",
            quantity="1",
            limit_price="100",
        )
        order_id = str(order["data"]["orders"][0]["order_id"])
        eth = await service.get_session(eth_id)
        selected_primary = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "select-risk-primary",
                ReplayV2CommandType.SELECT_TRACK,
                eth,
                {"track_id": "track-1", "expected_viewer_revision": 1},
            ),
        )
        primary = await service.get_session(str(selected_primary["session_id"]))
        with pytest.raises(TrainingRunError) as forced:
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    "downgrade-risk-rejected",
                    ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
                    primary,
                    {"track_id": "track-2", "subscription_tier": "WARM"},
                ),
            )
        assert forced.value.code == "MARKET_TRACK_FORCED_FULL"
        assert forced.value.details["forced_full_reasons"] == ["OPEN_ORDER"]

        selected_eth = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "select-risk-eth-again",
                ReplayV2CommandType.SELECT_TRACK,
                primary,
                {"track_id": "track-2", "expected_viewer_revision": 2},
            ),
        )
        eth = await service.get_session(str(selected_eth["session_id"]))
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "cancel-risk-order",
                ReplayV2CommandType.CANCEL_ORDER,
                eth,
                {"order_id": order_id},
            ),
        )
        eth = await service.get_session(str(selected_eth["session_id"]))
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "select-primary-after-risk",
                ReplayV2CommandType.SELECT_TRACK,
                eth,
                {"track_id": "track-1", "expected_viewer_revision": 3},
            ),
        )
        released = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        eth_track = next(
            track for track in released["tracks"] if track["track_id"] == "track-2"
        )
        assert eth_track["forced_full_reasons"] == []
        assert eth_track["subscription_tier"] == "WARM"
        with sqlite3.connect(tmp_path / "forced-full.db") as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM replay_training_global_checkpoint WHERE run_id = ?",
                    (run_id,),
                ).fetchone()[0]
                >= 4
            )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_remove_selected_track_preserves_running_adapter_and_controller_lease(tmp_path: Path) -> None:
    service = await _service(tmp_path / "remove-selected-market.db")
    try:
        training = service.training
        assert training is not None
        created = await training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        root_id = created["run"]["adapter_session_id"]
        await _add_track(service, run_id=run_id, selected_session_id=root_id,
                         symbol="ETHUSDT", tier="FULL", command_id="add-eth")
        selected = await training.command(run_id, _command(
            run_id, "select-eth", ReplayV2CommandType.SELECT_TRACK, await service.get_session(root_id),
            {"track_id": "track-2", "expected_viewer_revision": 0},
        ))
        eth_id = selected["session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=eth_id, command_id="acquire")
        before = await service.get_session(eth_id)
        handle = service._sessions[eth_id]
        assert before["snapshot"]["controller_client_id"] == "phase5-browser"
        with pytest.raises(TrainingRunError) as refused:
            await training.command(run_id, _command(
                run_id, "remove-selected", ReplayV2CommandType.REMOVE_UNOWNED_TRACK,
                before, {"track_id": "track-2"},
            ))
        assert refused.value.code == "MARKET_TRACK_FORCED_FULL"
        after = await service.get_session(eth_id)
        assert after["snapshot"]["controller_client_id"] == "phase5-browser"
        assert service._sessions[eth_id] is handle
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_remove_previously_selected_track_preserves_review_and_registration(tmp_path: Path) -> None:
    database = tmp_path / "remove-reviewed-market.db"
    service = await _service(database)
    try:
        training = service.training
        assert training is not None
        created = await training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        root_id = created["run"]["adapter_session_id"]
        await _add_track(service, run_id=run_id, selected_session_id=root_id,
                         symbol="ETHUSDT", tier="WARM", command_id="add-eth")
        selected = await training.command(run_id, _command(
            run_id, "select-eth", ReplayV2CommandType.SELECT_TRACK, await service.get_session(root_id),
            {"track_id": "track-2", "expected_viewer_revision": 0},
        ))
        eth_id = selected["session_id"]
        await training.command(run_id, _command(
            run_id, "select-btc", ReplayV2CommandType.SELECT_TRACK, await service.get_session(eth_id),
            {"track_id": "track-1", "expected_viewer_revision": 1},
        ))
        eth_track = await training.store.get_market_track(run_id, "track-2")
        assert not eth_track["forced_full_reasons"]
        handle = service._sessions[eth_id]
        with pytest.raises((TrainingRunError, ReplayDomainError)) as refused:
            await training.command(run_id, _command(
                run_id, "remove-eth", ReplayV2CommandType.REMOVE_UNOWNED_TRACK,
                await service.get_session(root_id), {"track_id": "track-2"},
            ))
        assert await training.store.get_market_track(run_id, "track-2") == eth_track
        assert refused.value.code == "MARKET_TRACK_REVIEW_RETAINED"
        assert service._sessions.get(eth_id) is handle
        assert await service.store.get_session(eth_id) is not None
        with sqlite3.connect(database) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM replay_archive_pin WHERE run_id = ? AND track_id = 'track-2'",
                (run_id,),
            ).fetchone()[0] > 0
        review = await training.start_review(run_id, event_id=None)
        assert review["immutability_proof"]["verified"]
        deleted = await training.delete_run(run_id)
        assert eth_id in deleted["session_ids"]
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("tier", ["WARM", "FULL"])
async def test_add_track_retries_after_registered_adapter_catch_up_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str,
) -> None:
    def resolve(exchange, market_type, symbol):
        return {"exchange": exchange, "marketType": market_type, "symbol": symbol,
                "baseAsset": symbol.removesuffix("USDT"), "quoteAsset": "USDT"}

    service = await _service(tmp_path / "add-track-catch-up.db", instrument_metadata_resolver=resolve)
    try:
        training = service.training
        created = await training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        root_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=root_id, command_id="own-root")
        await training.command(run_id, _command(
            run_id, "step-root", ReplayV2CommandType.STEP_BASE,
            await service.get_session(root_id), {"count": 1},
        ))
        failure = TrainingRunError("GLOBAL_CLOCK_DIVERGED", "injected catch-up failure")

        async def fail_catch_up(session_id, **kwargs):
            track = await training.store.get_market_track(run_id, "track-2")
            assert track["adapter_session_id"] == session_id
            assert session_id in service._sessions
            raise failure

        async def add(command_id):
            plan = await training.market_track_plan(
                run_id, exchange="binance", market_type="spot", symbol="ETHUSDT",
                subscription_tier=tier,
            )
            return await training.command(run_id, _command(
                run_id, command_id, ReplayV2CommandType.ADD_TRACK,
                await service.get_session(root_id), {"plan_id": plan["plan_id"]},
            ))

        with monkeypatch.context() as patch:
            patch.setattr(service, "plan_source_chunk", fail_catch_up)
            with pytest.raises(TrainingRunError) as raised:
                await add("add-eth")
        assert raised.value is failure
        failed = await training.store.get_market_track(run_id, "track-2")
        assert failed["state"] == "ERROR"
        await service.release_session_to_hub(failed["adapter_session_id"])
        assert (await training.store.get_market_track(run_id, "track-2"))["state"] == "ERROR"

        retried = (await add("retry-add-eth"))["data"]["track"]
        assert retried["adapter_session_id"] == failed["adapter_session_id"]
        assert retried["state"] == "READY"
        assert retried["subscription_tier"] == tier
        assert retried["degraded_reason"] is None
        root = (await service.get_session(root_id))["snapshot"]
        assert retried["cursor"]["virtual_time_ms"] == root["cursor"]["virtual_time_ms"]
        with pytest.raises(TrainingRunError) as duplicate:
            await add("duplicate-add-eth")
        assert duplicate.value.code == "MARKET_TRACK_CONFLICT"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_remove_unanchored_track_waits_for_a_successful_adapter_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = await _service(tmp_path / "remove-unanchored-market.db")
    try:
        training = service.training
        assert training is not None
        created = await training.create_run(await _request(service))
        run_id = created["run"]["run_id"]
        root_id = created["run"]["adapter_session_id"]
        recorder = training.store._review
        sync = recorder.sync

        def sync_without_initial(connection, session_id, context, *args):
            if context["kind"] != "INITIAL":
                sync(connection, session_id, context, *args)

        # Simulate a stored adapter created without an initial Review anchor.
        with monkeypatch.context() as patch:
            patch.setattr(recorder, "sync", sync_without_initial)
            added = await _add_track(service, run_id=run_id, selected_session_id=root_id,
                                     symbol="ETHUSDT", tier="FULL", command_id="add-eth")
        eth_id = added["data"]["track"]["adapter_session_id"]
        command = _command(run_id, "remove-eth", ReplayV2CommandType.REMOVE_UNOWNED_TRACK,
                           await service.get_session(root_id), {"track_id": "track-2"})
        async with service._lease_handle(eth_id):
            with pytest.raises(ReplayDomainError) as busy:
                await training.command(run_id, command)
            assert busy.value.code is ReplayErrorCode.REVISION_CONFLICT
            assert (await training.store.get_market_track(run_id, "track-2"))["adapter_session_id"] == eth_id
        removed = await training.command(run_id, command)
        assert removed["data"]["removed_track_id"] == "track-2"
        assert await service.store.get_session(eth_id) is None
        assert len((await training.get_market_tracks(run_id))["tracks"]) == 1
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_full_track_preflight_failure_pauses_without_partial_wave_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = await _service(tmp_path / "global-failure.db")
    try:
        created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        selected_id = str(created["run"]["adapter_session_id"])
        added = await _add_track(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            symbol="ETHUSDT",
            tier="FULL",
            command_id="add-failing-full",
        )
        failed_session_id = str(added["data"]["track"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=selected_id,
            command_id="acquire-failure",
        )
        before = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        before_cursors = {
            track["track_id"]: track["cursor"] for track in before["tracks"]
        }
        original_plan = service.plan_source_chunk

        async def fail_second(session_id: str, **kwargs: object):
            if session_id == failed_session_id:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "injected frozen-history gap",
                )
            return await original_plan(session_id, **kwargs)

        monkeypatch.setattr(service, "plan_source_chunk", fail_second)
        selected = await service.get_session(selected_id)
        with pytest.raises(TrainingRunError) as paused:
            await service.training.command(  # type: ignore[union-attr]
                run_id,
                _command(
                    run_id,
                    "step-with-gap",
                    ReplayV2CommandType.STEP_BASE,
                    selected,
                    {"count": 1},
                ),
            )
        assert paused.value.code == "MULTI_TRACK_PAUSED"
        failed = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert {
            track["track_id"]: track["cursor"] for track in failed["tracks"]
        } == before_cursors
        degraded = next(
            track for track in failed["tracks"] if track["track_id"] == "track-2"
        )
        assert degraded["state"] == "DEGRADED"
        assert degraded["forced_full_reasons"] == ["REVIEW_REQUIRED"]

        # Older tier writers could restore READY without clearing the review lock.
        stale_ready = await service.training.store.set_market_track_tier(  # type: ignore[union-attr]
            run_id=run_id,
            track_id="track-2",
            subscription_tier="FULL",
        )
        assert stale_ready["state"] == "READY"
        assert stale_ready["forced_full_reasons"] == ["REVIEW_REQUIRED"]

        monkeypatch.setattr(service, "plan_source_chunk", original_plan)
        selected = await service.get_session(selected_id)
        recovered = await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "recover-full-track",
                ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
                selected,
                {"track_id": "track-2", "subscription_tier": "FULL"},
            ),
        )
        assert recovered["data"]["recovered_from_degradation"] is True
        selected = await service.get_session(selected_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "step-after-gap-recovery",
                ReplayV2CommandType.STEP_BASE,
                selected,
                {"count": 1},
            ),
        )
        events = await service.training.store.global_events(run_id)  # type: ignore[union-attr]
        assert [event["track_id"] for event in events] == ["track-1", "track-2"]
        assert (
            len({(event["track_id"], event["source_sequence"]) for event in events})
            == 2
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_restart_restores_all_track_cursors_reasons_and_portfolio(
    tmp_path: Path,
) -> None:
    path = tmp_path / "restart.db"
    service = await _service(path)
    created = await service.training.create_run(await _request(service))  # type: ignore[union-attr]
    run_id = str(created["run"]["run_id"])
    primary_id = str(created["run"]["adapter_session_id"])
    await _add_track(
        service,
        run_id=run_id,
        selected_session_id=primary_id,
        symbol="ETHUSDT",
        tier="FULL",
        command_id="add-restart-full",
    )
    await _acquire(
        service,
        run_id=run_id,
        selected_session_id=primary_id,
        command_id="acquire-restart",
    )
    await _place_limit(
        service,
        run_id=run_id,
        selected_session_id=primary_id,
        command_id="restart-open-order",
        client_order_id="restart-order",
        quantity="1",
        limit_price="100",
    )
    before = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
    await service.shutdown(step_timeout=1.0)

    restored = await _service(path)
    try:
        after = await restored.training.get_market_tracks_by_session(primary_id)  # type: ignore[union-attr]
        assert after["tracks"] == before["tracks"]
        assert after["portfolio"] == before["portfolio"]
        with sqlite3.connect(path) as connection:
            payload = json.loads(
                connection.execute(
                    """
                    SELECT tracks_json FROM replay_training_global_checkpoint
                    WHERE run_id = ? ORDER BY checkpoint_sequence DESC LIMIT 1
                    """,
                    (run_id,),
                ).fetchone()[0]
            )
        assert payload["portfolio"] == before["portfolio"]
        assert payload["tracks"][0]["forced_full_reasons"] == ["OPEN_ORDER", "VIEWED"]
    finally:
        await restored.shutdown(step_timeout=1.0)


async def test_market_catalog_rejects_other_settlement_before_add(tmp_path):
    def metadata(exchange, market_type, symbol):
        return {"exchange": exchange, "marketType": market_type, "symbol": symbol,
                "baseAsset": "DOGE", "quoteAsset": "USDC" if symbol.endswith("USDC") else "USDT"}
    service = await _service(tmp_path / "catalog-settlement.db", instrument_metadata_resolver=metadata)
    try:
        settings = {"settlement_asset": "USDT", "forward_cache_ms": INTERVAL_MS}
        def entry(symbol):
            return {"identity": {"exchange": "binance", "market_type": "futures", "symbol": symbol},
                    "selected_base_interval": "1m"}
        incompatible = service.training._setup_market_compatibility(
            settings, entry("DOGEUSDC"), capability_admission={}, committed_start_ms=None)
        assert incompatible["state"] == "UNSUPPORTED"
        assert incompatible["code"] == "MARKET_SCOPE_MISMATCH"
        compatible = service.training._setup_market_compatibility(
            settings, entry("DOGEUSDT"), capability_admission={}, committed_start_ms=None)
        assert compatible["state"] == "READY"
    finally:
        await service.shutdown(step_timeout=1.0)
