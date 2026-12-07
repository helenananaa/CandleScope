from __future__ import annotations

import argparse
import errno
import json
import os
import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from app.replay.service import ReplayService
from app.replay.storage import ReplaySQLiteStore
from app.replay.training.account_history import (
    EXACT_ACCOUNT_FIDELITY,
    verify_account_history_archive,
)
from app.replay.training import account_history as account_history_module
from app.replay.training.errors import TrainingRunError
from app.replay.training.models import (
    ReplayV2CommandType,
    TrainingRunCreateRequest,
)
from app.replay.training.service import TrainingRunService
from scripts.import_replay_account_history import _run as import_account_history
from tests.fixtures.replay.account_history import (
    account_rule_fixture,
    build_account_history_archive,
)
from tests.fixtures.replay.fakes import FixtureIdentity, make_bar
from tests.fixtures.replay.service_fakes import (
    INTERVAL_MS,
    NOW_MS,
    ROW_COUNT,
    START_MS,
    ImmutableReplayHistoryFake,
    SessionIdFactory,
    replay_settings,
)
from tests.fixtures.replay.trade_service_fakes import (
    TRADE_NOW_MS,
    TRADE_REPLAY_MINUTES,
    TRADE_REPLAY_START_MS,
)
from tests.test_replay_v2_training_phase5 import (
    _acquire,
    _command,
    _multi_trade_sources,
    _trade_request,
)


pytestmark = pytest.mark.anyio

REPLAY_START = START_MS + 4 * INTERVAL_MS
ARCHIVE_END = REPLAY_START + 20 * INTERVAL_MS


def test_exact_hedge_order_filter_counts_both_legs_gross_notional() -> None:
    rule = {
        "quantity_step": "1",
        "min_quantity": "1",
        "max_quantity": "100",
        "price_tick": "0.1",
        "min_notional": "10",
        "max_notional": "1000",
        "contract_size": "1",
    }
    portfolio = {
        "account_history": {"mode": "HISTORICAL_EXACT", "status": "ACTIVE"},
        "instrument_rules": [
            {"track_id": "track-1", "revision": 1, "rule": rule}
        ],
    }
    selected_track = {
        "track_id": "track-1",
        "position": {
            "position_mode": "HEDGE",
            "long": {"quantity": "6", "mark_price": "100", "notional": "600"},
            "short": {"quantity": "-3", "mark_price": "100", "notional": "300"},
        },
    }
    payload = {
        "quantity": "2",
        "position_side": "LONG",
        "reduce_only": False,
        "limit_price": None,
        "stop_price": None,
    }
    # Existing gross is 600 + 300.  The new 2 * 100 * 1 = 200 order must be
    # rejected at 1100 even though either leg considered alone is below 1000.
    with pytest.raises(TrainingRunError) as rejected:
        TrainingRunService._assert_exact_account_order_filters(
            payload=payload,
            selected_track=selected_track,
            portfolio=portfolio,
        )
    assert rejected.value.code == "ACCOUNT_HISTORY_NOTIONAL_FILTER"
    assert rejected.value.details["order_notional"] == "200"

    selected_track["position"]["short"]["notional"] = "100"
    TrainingRunService._assert_exact_account_order_filters(
        payload=payload,
        selected_track=selected_track,
        portfolio=portfolio,
    )


async def test_operator_account_history_import_cli_contract(tmp_path: Path) -> None:
    database = tmp_path / "operator-import.db"
    archive = tmp_path / "operator-source.sqlite3"
    build_account_history_archive(
        archive,
        archive_id="operator-import-fixture",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    result = await import_account_history(
        argparse.Namespace(
            replay_db=database,
            archive=archive,
            archive_root=None,
            max_archive_bytes=64 * 1024 * 1024,
        )
    )
    assert result["protocol"] == "replay.account-history.import.v1"
    assert result["archive"]["archive_id"] == "operator-import-fixture"
    assert result["archive"]["health"] == "READY"
    assert str(result["archive"]["proof_hash"]).startswith("sha256:")
    assert result["inventory_summary"] == {
        "feature_enabled": True,
        "max_archive_bytes": 64 * 1024 * 1024,
        "archive_count": 1,
        "ready_archive_count": 1,
        "total_bytes": archive.stat().st_size,
    }
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            """
            SELECT trusted_origin
            FROM replay_account_history_archive
            WHERE archive_id = 'operator-import-fixture'
            """
        ).fetchone() == ("OPERATOR_VERIFIED_CAPTURE",)
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def _repository(*symbols: str) -> ImmutableReplayHistoryFake:
    repository = ImmutableReplayHistoryFake()
    for offset, symbol in enumerate(symbols):
        repository.add_rows(
            FixtureIdentity("binance", "futures", symbol),
            "1m",
            [
                make_bar(
                    START_MS + index * INTERVAL_MS,
                    price=str(100 + offset * 100 + index),
                )
                for index in range(ROW_COUNT)
            ],
        )
    return repository


async def _service(
    database: Path,
    *,
    enabled: bool = True,
    symbols: tuple[str, ...] = ("BTCUSDT",),
    max_archive_bytes: int = 64 * 1024 * 1024,
) -> ReplayService:
    settings = replay_settings(database)
    service = ReplayService(
        settings=replace(
            settings,
            replay_account_history_enabled=enabled,
            replay_account_history_max_archive_bytes=max_archive_bytes,
        ),
        store=ReplaySQLiteStore(database, now_ms=lambda: NOW_MS),
        repository=_repository(*symbols),
        now_ms=lambda: NOW_MS,
        session_id_factory=SessionIdFactory("phase16-adapter"),
        training_run_id_factory=SessionIdFactory("phase16-run"),
        native_intervals=lambda _identity: ("1m",),
    )
    await service.start()
    assert service.training is not None
    return service


async def _agg_service(
    database: Path,
    archive_root: Path,
    *,
    symbols: tuple[str, ...] = ("BTCUSDT",),
) -> ReplayService:
    repository, raw_trade_archive = _multi_trade_sources(archive_root, symbols)
    settings = replay_settings(database)
    service = ReplayService(
        settings=replace(
            settings,
            replay_account_history_enabled=True,
            replay_account_history_max_archive_bytes=64 * 1024 * 1024,
        ),
        store=ReplaySQLiteStore(database, now_ms=lambda: TRADE_NOW_MS),
        repository=repository,
        raw_trade_archive=raw_trade_archive,
        now_ms=lambda: TRADE_NOW_MS,
        session_id_factory=SessionIdFactory("phase16-agg-adapter"),
        training_run_id_factory=SessionIdFactory("phase16-agg-run"),
        native_intervals=lambda _identity: ("1m",),
    )
    await service.start()
    assert service.training is not None
    return service


async def _base_request(service: ReplayService) -> TrainingRunCreateRequest:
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
            "name": "Phase 16 exact account",
            "source_kind": "BAR",
            "start_mode": "MANUAL",
            "exchange": "binance",
            "market_type": "futures",
            "symbol": "BTCUSDT",
            "settlement_asset": "USDT",
            "base_interval": "1m",
            "display_interval": "1m",
            "requested_start_ms": REPLAY_START,
            "warmup_bars": 2,
            "forward_cache_ms": 12 * INTERVAL_MS,
            "random_seed": 16,
            "initial_equity": "10000",
            "max_leverage": "8",
            "maker_fee_bps": "2",
            "taker_fee_bps": "5",
            "market_slippage_bps": "0",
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


def _exact_request(
    base: TrainingRunCreateRequest,
    *,
    reference: object | None = None,
    funding: bool = True,
    initial_equity: str | None = None,
    margin_mode: str = "CROSS",
) -> TrainingRunCreateRequest:
    payload = base.to_dict()
    payload.update(
        {
            "account_data_mode": "HISTORICAL_EXACT",
            "account_history_ref": reference,
            "funding_mode": "HISTORICAL_EXACT" if funding else "OFF",
            "margin_mode": margin_mode,
            "position_mode": "ONE_WAY",
        }
    )
    if initial_equity is not None:
        payload["initial_equity"] = initial_equity
    return TrainingRunCreateRequest.from_dict(payload)


async def _import_and_plan(
    service: ReplayService,
    archive: Path,
    request: TrainingRunCreateRequest,
) -> tuple[TrainingRunCreateRequest, dict[str, object]]:
    assert service.training is not None
    imported = await service.training.account_history.import_archive(archive)
    plan = await service.training.segment_plan(request)
    account_plan = plan["account_history"]
    assert isinstance(account_plan, dict)
    assert account_plan["capability_state"] == "AVAILABLE_EXACT"
    reference = account_plan["account_history_ref"]
    assert isinstance(reference, dict)
    return _exact_request(
        request,
        reference=reference,
        funding=request.funding_mode.value == "HISTORICAL_EXACT",
        initial_equity=request.initial_equity,
        margin_mode=request.margin_mode.value,
    ), imported


async def _send(
    service: ReplayService,
    *,
    run_id: str,
    session_id: str,
    command_id: str,
    command_type: ReplayV2CommandType,
    payload: dict[str, object],
) -> dict[str, object]:
    session = await service.get_session(session_id)
    return await service.training.command(  # type: ignore[union-attr]
        run_id,
        _command(run_id, command_id, command_type, session, payload),
    )


@pytest.mark.parametrize("first_rule", ["AGG_TRADE", "BOTH"], ids=["initial", "future"])
async def test_exact_bar_plan_skips_smaller_source_incompatible_archive(tmp_path, first_rule):
    from app.replay.training.models import TrainingRunMarketSelectionRequest, TrainingRunSetupRequest

    service = await _service(tmp_path / "source-kind.db")
    try:
        exact = _exact_request(await _base_request(service), funding=False)
        small = tmp_path / "small.sqlite3"
        build_account_history_archive(
            small, archive_id="smaller-incompatible", range_start_ms=REPLAY_START,
            range_end_ms=ARCHIVE_END, mark_interval_ms=60_000, funding_interval_ms=0,
            rule_changes=[
                account_rule_fixture(sequence=1, effective_time_ms=REPLAY_START, source_kind=first_rule),
                account_rule_fixture(sequence=2, effective_time_ms=REPLAY_START + 5 * INTERVAL_MS,
                                     source_kind="AGG_TRADE"),
            ],
        )
        incompatible = await service.training.account_history.import_archive(small)
        shell = await service.training.create_empty_run(TrainingRunSetupRequest.from_market_request(exact))
        run_id = shell["run"]["run_id"]
        selection = {
            "catalog_epoch": exact.catalog_epoch, "exchange": exact.exchange,
            "market_type": exact.market_type, "symbol": exact.symbol,
            "base_interval": exact.base_interval, "display_interval": exact.display_interval,
            "account_history_ref": None, "hedge_public_history_ref": None,
            "simulation_manifest_ref": None,
        }
        without_match = await service.training.initial_market_plan(
            run_id, TrainingRunMarketSelectionRequest.from_dict(selection)
        )
        assert without_match["account_history"]["capability_state"] == "UNSUPPORTED_NO_HISTORY"
        assert without_match["account_history"]["account_history_ref"] is None

        large = tmp_path / "large.sqlite3"
        build_account_history_archive(
            large, archive_id="larger-bar", range_start_ms=REPLAY_START, range_end_ms=ARCHIVE_END,
            source_kind="BAR", mark_interval_ms=1_000, funding_interval_ms=0,
            rule_changes=[
                account_rule_fixture(sequence=1, effective_time_ms=REPLAY_START, source_kind="BAR"),
                account_rule_fixture(sequence=2, effective_time_ms=REPLAY_START + exact.forward_cache_ms + 30_000,
                                     source_kind="AGG_TRADE"),
            ],
        )
        compatible = await service.training.account_history.import_archive(large)
        assert incompatible["byte_size"] < compatible["byte_size"]
        with_match = await service.training.initial_market_plan(
            run_id, TrainingRunMarketSelectionRequest.from_dict(selection)
        )
        account_plan = with_match["account_history"]
        assert account_plan["capability_state"] == "AVAILABLE_EXACT"
        assert account_plan["account_history_ref"]["archive_id"] == compatible["archive_id"]
        selection["account_history_ref"] = {
            **account_plan["account_history_ref"],
            **{key: incompatible[key] for key in ("archive_id", "dataset_epoch", "checksum_sha256")},
        }
        with pytest.raises(TrainingRunError) as rejected:
            await service.training.select_initial_market(
                run_id, TrainingRunMarketSelectionRequest.from_dict(selection)
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_SOURCE_UNSUPPORTED"
        selection["account_history_ref"] = account_plan["account_history_ref"]
        created = await service.training.select_initial_market(
            run_id, TrainingRunMarketSelectionRequest.from_dict(selection)
        )
        assert created["run"]["adapter_session_id"]
    finally:
        await service.shutdown(step_timeout=1)


def test_account_archive_verifier_is_stable_and_rejects_component_drift(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "account.sqlite3"
    metadata = build_account_history_archive(
        archive,
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    first = verify_account_history_archive(archive)
    second = verify_account_history_archive(archive)
    assert first == second
    assert first.dataset_epoch == metadata["dataset_epoch"]
    assert first.event_chain_tail == metadata["event_chain_tail"]
    assert first.rule_count == 2
    assert first.mark_count == 41
    assert first.funding_count == 5

    bad_decimal = tmp_path / "bad-decimal.sqlite3"
    build_account_history_archive(
        bad_decimal,
        archive_id="bad-decimal",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    with sqlite3.connect(bad_decimal) as connection:
        connection.execute(
            "UPDATE mark_index_event SET mark_price = '100.0' WHERE sequence = 1"
        )
    with pytest.raises(ValueError, match="canonical Decimal"):
        verify_account_history_archive(bad_decimal)

    bad_gap = tmp_path / "bad-gap.sqlite3"
    build_account_history_archive(
        bad_gap,
        archive_id="bad-gap",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    with sqlite3.connect(bad_gap) as connection:
        connection.execute(
            """
            UPDATE mark_index_event
            SET event_time_ms = event_time_ms + 1000
            WHERE sequence = 2
            """
        )
    with pytest.raises(ValueError, match="max_mark_gap_ms"):
        verify_account_history_archive(bad_gap)

    bad_funding = tmp_path / "bad-funding.sqlite3"
    build_account_history_archive(
        bad_funding,
        archive_id="bad-funding",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    with sqlite3.connect(bad_funding) as connection:
        connection.execute(
            "UPDATE funding_event SET mark_price = '1' WHERE sequence = 1"
        )
    with pytest.raises(ValueError, match="funding_event mark"):
        verify_account_history_archive(bad_funding)

    bad_chain = tmp_path / "bad-chain.sqlite3"
    build_account_history_archive(
        bad_chain,
        archive_id="bad-chain",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    with sqlite3.connect(bad_chain) as connection:
        connection.execute(
            """
            UPDATE archive_event
            SET event_hash = 'sha256:' || printf('%064x', 1)
            WHERE event_sequence = 3
            """
        )
    with pytest.raises(ValueError, match="hash mismatch"):
        verify_account_history_archive(bad_chain)


def test_account_archive_verifier_rejects_schema_sequence_tier_and_proxy_drift(
    tmp_path: Path,
) -> None:
    column_drift = tmp_path / "column-drift.sqlite3"
    build_account_history_archive(
        column_drift,
        archive_id="column-drift",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    with sqlite3.connect(column_drift) as connection:
        connection.execute("ALTER TABLE mark_index_event ADD COLUMN proxy_close TEXT")
    with pytest.raises(ValueError, match="columns drifted"):
        verify_account_history_archive(column_drift)

    missing_index = tmp_path / "missing-index.sqlite3"
    build_account_history_archive(
        missing_index,
        archive_id="missing-index",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    with sqlite3.connect(missing_index) as connection:
        connection.execute(
            "UPDATE mark_index_event SET index_price = '' WHERE sequence = 1"
        )
    with pytest.raises(ValueError, match="mark.index_price"):
        verify_account_history_archive(missing_index)

    sequence_gap = tmp_path / "sequence-gap.sqlite3"
    build_account_history_archive(
        sequence_gap,
        archive_id="sequence-gap",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        rule_changes=(
            account_rule_fixture(
                sequence=1,
                effective_time_ms=REPLAY_START,
                source_kind="BAR",
            ),
            account_rule_fixture(
                sequence=3,
                effective_time_ms=REPLAY_START + 5 * INTERVAL_MS,
                source_kind="BAR",
            ),
        ),
    )
    with pytest.raises(ValueError, match="sequence is not contiguous"):
        verify_account_history_archive(sequence_gap)

    tier_gap_rule = account_rule_fixture(
        sequence=1,
        effective_time_ms=REPLAY_START,
        source_kind="BAR",
        max_notional="100000",
    )
    tiers = tier_gap_rule["maintenance_tiers"]
    assert isinstance(tiers, list)
    tiers[-1] = {**tiers[-1], "notional_cap": "99999"}
    tier_gap = tmp_path / "tier-gap.sqlite3"
    build_account_history_archive(
        tier_gap,
        archive_id="tier-gap",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        rule_changes=(tier_gap_rule,),
    )
    with pytest.raises(ValueError, match="tiers do not cover max_notional"):
        verify_account_history_archive(tier_gap)

    public_proxy = tmp_path / "public-kline-proxy.sqlite3"
    build_account_history_archive(
        public_proxy,
        archive_id="public-kline-proxy",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        source="OPERATOR_CAPTURED_PUBLIC_KLINE_PROXY",
        provenance="BINANCE_PUBLIC_KLINE_DERIVED",
    )
    with pytest.raises(ValueError, match="public K-line proxy"):
        verify_account_history_archive(public_proxy)

    unverified = tmp_path / "unverified.sqlite3"
    build_account_history_archive(
        unverified,
        archive_id="unverified",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    with pytest.raises(ValueError, match="trusted_origin"):
        verify_account_history_archive(unverified, trusted_origin="PUBLIC_API")


async def test_exact_plan_create_binding_ordering_funding_and_restart(
    tmp_path: Path,
) -> None:
    database = tmp_path / "phase16.db"
    archive = tmp_path / "source-account.sqlite3"
    build_account_history_archive(
        archive,
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        funding_anchor_ms=REPLAY_START + 2 * INTERVAL_MS - 1,
    )
    service = await _service(database)
    run_id = ""
    session_id = ""
    funding_count = 0
    try:
        base = await _base_request(service)
        exact_without_ref = _exact_request(base)
        exact, imported = await _import_and_plan(
            service,
            archive,
            exact_without_ref,
        )
        assert imported["health"] == "READY"
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="phase16-acquire",
        )
        initial = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        portfolio = initial["portfolio"]
        assert portfolio["account_history"]["mode"] == "HISTORICAL_EXACT"
        assert portfolio["account_history"]["status"] == "ACTIVE"
        assert portfolio["fidelity"]["mark"] == "HISTORICAL_EXACT_ARCHIVE_MARK"
        assert portfolio["positions"] == []
        assert initial["tracks"][0]["position"]["mark_price"] == "100"

        with pytest.raises(TrainingRunError) as bad_step:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="bad-quantity-step",
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={
                    "client_order_id": "bad-quantity-step",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "0.15",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
            )
        assert bad_step.value.code == "ACCOUNT_HISTORY_QUANTITY_FILTER"

        opened = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="exact-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "exact-open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        assert (
            opened["data"]["portfolio"]["account_history"]["auditor"]["status"]
            == "PASS"
        )
        for index in range(2):
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id=f"exact-step-{index}",
                command_type=ReplayV2CommandType.STEP_BASE,
                payload={"count": 1},
            )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        portfolio = projection["portfolio"]
        assert float(portfolio["funding_cashflow"]) < 0
        assert portfolio["ledger"]["reconciliation_delta"] == "0"
        assert portfolio["account_history"]["auditor"]["status"] == "PASS"
        assert (
            portfolio["liquidation_channels"]["simulated_account"]["source"]
            == "MODELLED_ACCOUNT"
        )
        assert (
            portfolio["liquidation_channels"]["historical_market"]["fidelity"]
            == "UNSUPPORTED_NO_HISTORY"
        )
        events = await service.training.store.global_events(run_id)  # type: ignore[union-attr]
        settlement = [
            event
            for event in events
            if event["actual_event_time_ms"] == REPLAY_START + 2 * INTERVAL_MS - 1
        ]
        assert [event["event_phase"] for event in settlement] == [20, 30, 40]
        assert any(
            event["event_phase"] == 30
            and event["actual_event_time_ms"] == REPLAY_START + 30_000
            for event in events
        )
        with sqlite3.connect(database) as connection:
            funding_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM replay_training_funding_settlement
                    WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchone()[0]
            )
            assert funding_count == 1
            assert (
                connection.execute(
                    """
                    SELECT COUNT(*) FROM replay_account_history_ref
                    WHERE run_id = ? AND active = 1
                    """,
                    (run_id,),
                ).fetchone()[0]
                == 1
            )
    finally:
        await service.shutdown(step_timeout=1.0)
    restored = await _service(database)
    try:
        projection = await restored.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert projection["portfolio"]["account_history"]["status"] == "ACTIVE"
        audit = await restored.training.audit_account(run_id)  # type: ignore[union-attr]
        assert audit["status"] == "PASS", audit
        with sqlite3.connect(database) as connection:
            assert (
                connection.execute(
                    """
                    SELECT COUNT(*) FROM replay_training_funding_settlement
                    WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchone()[0]
                == funding_count
            )
    finally:
        await restored.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("funding", [True, False], ids=["funding", "rule"])
async def test_stop_on_event_checkpoints_exact_account_cohort(
    tmp_path: Path, funding: bool,
) -> None:
    boundary = REPLAY_START + 90_000
    archive = tmp_path / "stop-account.sqlite3"
    build_account_history_archive(
        archive,
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        funding_interval_ms=240_000 if funding else 0,
        funding_anchor_ms=boundary,
        rule_changes=None if funding else (
            account_rule_fixture(sequence=1, effective_time_ms=REPLAY_START, source_kind="BAR"),
            account_rule_fixture(
                sequence=2, effective_time_ms=boundary, source_kind="BAR", price_tick="0.5",
            ),
        ),
    )
    service = await _service(tmp_path / "stop-account.db")
    try:
        assert service.training is not None
        exact, _ = await _import_and_plan(
            service, archive, _exact_request(await _base_request(service), funding=funding),
        )
        created = await service.training.create_run(exact)
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "open", "side": "BUY", "order_type": "MARKET",
                "quantity": "1", "reduce_only": False, "limit_price": None, "stop_price": None,
            },
        )
        first_bar = await _send(
            service, run_id=run_id, session_id=session_id, command_id="first-bar",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        stopped = await _send(
            service, run_id=run_id, session_id=session_id, command_id="advance",
            command_type=ReplayV2CommandType.ADVANCE_TO,
            payload={"virtual_time_ms": REPLAY_START + 3 * INTERVAL_MS - 1, "stop_on_event": True},
        )
        assert stopped["data"]["event_stop"] == {
            "reason": "ACCOUNT_EVENT", "virtual_time_ms": boundary,
        }
        assert stopped["data"]["target_reached"] is False
        assert stopped["cursor"]["virtual_time_ms"] == boundary
        assert stopped["cursor"]["source_sequence"] == first_bar["cursor"]["source_sequence"]
        phases = [
            event["event_phase"] for event in await service.training.store.global_events(run_id)
            if event["actual_event_time_ms"] == boundary
        ]
        assert phases == ([30, 40] if funding else [10, 30])
        if funding:
            projection = await service.training.get_market_tracks(run_id)
            assert Decimal(projection["portfolio"]["funding_cashflow"]) < 0
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_exact_funding_review_projects_public_receipts_and_can_fork(tmp_path: Path) -> None:
    archive = tmp_path / "funding-review.sqlite3"
    archive_id = "private-review-funding-source"
    settlement_ms = REPLAY_START + 2 * INTERVAL_MS - 1
    build_account_history_archive(
        archive, archive_id=archive_id, range_start_ms=REPLAY_START, range_end_ms=ARCHIVE_END,
        funding_anchor_ms=settlement_ms, price_at=lambda _: "100",
    )
    service = await _service(tmp_path / "funding-review.db")
    try:
        training = service.training
        assert training is not None
        exact, _ = await _import_and_plan(service, archive, _exact_request(await _base_request(service)))
        created = await training.create_run(exact)
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id,
                       command_id="funding-review-controller")
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="hold-through-funding",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "funding-review-long", "side": "BUY",
                     "order_type": "MARKET", "quantity": "1", "reduce_only": False,
                     "limit_price": None, "stop_price": None},
        )
        before = await training.start_review(run_id, event_id=None)
        assert not any(entry["kind"] == "FUNDING_SETTLEMENT"
                       for entry in before["projection"]["ledger"])
        for index in range(2):
            await _send(
                service, run_id=run_id, session_id=session_id, command_id=f"funding-step-{index}",
                command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
            )
        await training.record_review_marker(run_id, command_id="post-funding", text="After funding")
        opened = await training.start_review(run_id, event_id=None)
        assert opened["events"][-1]["category"] == "MARKER"
        event_id = opened["selected_event_id"]
        before = await training.start_review(run_id, event_id=before["selected_event_id"])
        jumped = await training.control_review(
            run_id, before["review_id"], action="JUMP", event_id=event_id,
            expected_cursor_revision=before["cursor_revision"], playback_rate=None,
        )
        for frame in (opened, jumped):
            receipt, = [entry for entry in frame["projection"]["ledger"]
                        if entry["kind"] == "FUNDING_SETTLEMENT"]
            assert receipt["cash_delta"] == "-0.1"
            assert receipt["metadata"]["rate"] == "0.001"
            assert receipt["metadata"]["mark_price"] == "100"
            assert receipt["virtual_time_ms"] == settlement_ms
            assert archive_id not in json.dumps(frame["projection"])
            assert str(settlement_ms) not in receipt["posting_id"]
            assert "actual_settlement_time_ms" not in receipt["metadata"]
            assert frame["immutability_proof"]["verified"]

        forked = await training.fork_run(run_id, event_id=event_id)
        assert (await training.audit_account(forked["run"]["run_id"]))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_exact_account_only_waves_batch_until_market_barrier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "account-wave-batching.db"
    archive = tmp_path / "account-wave-batching.sqlite3"
    build_account_history_archive(
        archive,
        archive_id="account-wave-batching",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        funding_interval_ms=0,
        price_at=lambda timestamp: str(100 + (timestamp - REPLAY_START) // INTERVAL_MS),
    )
    service = await _service(database)
    try:
        base = await _base_request(service)
        exact, _ = await _import_and_plan(
            service,
            archive,
            _exact_request(base, funding=False),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="account-wave-batching-acquire",
        )
        before = await service.get_session(session_id)
        audit_calls = 0
        real_audit_account = service.training._ordered_playback.audit_account  # type: ignore[union-attr]

        async def counted_audit_account(target_run_id: str) -> dict[str, object]:
            nonlocal audit_calls
            audit_calls += 1
            return await real_audit_account(target_run_id)

        monkeypatch.setattr(
            service.training._ordered_playback,
            "audit_account",
            counted_audit_account,
        )
        stepped = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="account-wave-batching-step",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 1},
        )

        # A 30-second exact mark exists between two 1-minute BAR events. It is
        # durably applied and globally ordered, but does not create a separate
        # adapter ADVANCE_BY transaction. The target BAR is the sole barrier.
        assert stepped["revision"] == before["snapshot"]["revision"] + 1
        stable = stepped["data"]["stable_order"]
        assert stable == sorted(
            stable,
            key=lambda event: (
                event["actual_event_time_ms"],
                event["event_phase"],
                event["market_track_stable_id"],
                event["source_sequence"],
            ),
        )
        assert any(
            event["event_phase"] == 30
            and before["snapshot"]["cursor"]["virtual_time_ms"]
            < event["actual_event_time_ms"]
            < stepped["cursor"]["virtual_time_ms"]
            for event in stable
        )
        assert sum(event["event_phase"] == 20 for event in stable) == 1
        assert audit_calls == 1
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert (
            projection["portfolio"]["account_history"]["auditor"]["status"] == "PASS"
        ), projection["portfolio"]["account_history"]["auditor"]
        with sqlite3.connect(database) as connection:
            command_types = [
                json.loads(row[0])["type"]
                for row in connection.execute(
                    """
                    SELECT command_json FROM replay_command_log
                    WHERE session_id = ? ORDER BY result_sequence
                    """,
                    (session_id,),
                ).fetchall()
            ]
        assert "advance_by" not in command_types
        assert command_types.count("step") == 1

        # Two distinct BAR timestamps require multiple internal waves, but the
        # exhaustive history proof belongs to the command acknowledgement
        # barrier and therefore runs only once more.
        before_multi_wave = await service.get_session(session_id)
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="account-wave-batching-two-bars",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 2},
        )
        after_multi_wave = await service.get_session(session_id)
        assert (
            after_multi_wave["snapshot"]["cursor"]["virtual_time_ms"]
            > before_multi_wave["snapshot"]["cursor"]["virtual_time_ms"]
        )
        assert audit_calls == 2
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_exact_create_fail_closed_for_flag_random_ref_and_budget(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "account.sqlite3"
    build_account_history_archive(
        archive,
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    disabled = await _service(tmp_path / "disabled.db", enabled=False)
    try:
        base = await _base_request(disabled)
        exact = _exact_request(base)
        plan = await disabled.training.segment_plan(exact)  # type: ignore[union-attr]
        assert plan["account_history"]["feature_enabled"] is False
        with pytest.raises(TrainingRunError) as rejected:
            await disabled.training.create_run(exact)  # type: ignore[union-attr]
        assert rejected.value.code == "ACCOUNT_HISTORY_DISABLED"
    finally:
        await disabled.shutdown(step_timeout=1.0)

    budget = await _service(
        tmp_path / "budget.db",
        max_archive_bytes=1024,
    )
    try:
        with pytest.raises(TrainingRunError) as rejected:
            await budget.training.account_history.import_archive(archive)  # type: ignore[union-attr]
        assert rejected.value.code == "ACCOUNT_HISTORY_ARCHIVE_BUDGET_EXCEEDED"
    finally:
        await budget.shutdown(step_timeout=1.0)

    enabled = await _service(tmp_path / "stale.db")
    try:
        base = await _base_request(enabled)
        exact = _exact_request(base)
        await enabled.training.account_history.import_archive(archive)  # type: ignore[union-attr]
        plan = await enabled.training.segment_plan(exact)  # type: ignore[union-attr]
        reference = dict(plan["account_history"]["account_history_ref"])
        stale = {**reference, "checksum_sha256": "sha256:" + "f" * 64}
        with pytest.raises(TrainingRunError) as rejected:
            await enabled.training.create_run(_exact_request(base, reference=stale))  # type: ignore[union-attr]
        assert rejected.value.code == "ACCOUNT_HISTORY_REF_STALE"
        random_payload = base.to_dict()
        random_payload.update(
            {
                "start_mode": "RANDOM",
                "requested_start_ms": None,
                "account_data_mode": "HISTORICAL_EXACT",
                "account_history_ref": reference,
            }
        )
        random_request = TrainingRunCreateRequest.from_dict(random_payload)
        with pytest.raises(TrainingRunError) as rejected:
            await enabled.training.create_run(random_request)  # type: ignore[union-attr]
        assert rejected.value.code == "ACCOUNT_HISTORY_MANUAL_START_REQUIRED"
    finally:
        await enabled.shutdown(step_timeout=1.0)


async def test_exact_create_rejects_coverage_identity_and_public_proxy(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "identity.db")
    try:
        base = await _base_request(service)

        short = tmp_path / "short.sqlite3"
        build_account_history_archive(
            short,
            archive_id="short-coverage",
            range_start_ms=REPLAY_START,
            range_end_ms=REPLAY_START + 6 * INTERVAL_MS,
            rule_changes=(
                account_rule_fixture(
                    sequence=1,
                    effective_time_ms=REPLAY_START,
                    source_kind="BAR",
                ),
                account_rule_fixture(
                    sequence=2,
                    effective_time_ms=REPLAY_START + 5 * INTERVAL_MS,
                    source_kind="BAR",
                    price_tick="0.5",
                    max_leverage="5",
                ),
            ),
        )
        await service.training.account_history.import_archive(short)  # type: ignore[union-attr]
        plan = await service.training.segment_plan(_exact_request(base))  # type: ignore[union-attr]
        assert plan["account_history"]["capability_state"] == "UNSUPPORTED_NO_HISTORY"
        assert plan["account_history"]["account_history_ref"] is None

        wrong_symbol = tmp_path / "eth.sqlite3"
        build_account_history_archive(
            wrong_symbol,
            archive_id="wrong-symbol",
            symbol="ETHUSDT",
            range_start_ms=REPLAY_START,
            range_end_ms=ARCHIVE_END,
        )
        imported_symbol = await service.training.account_history.import_archive(  # type: ignore[union-attr]
            wrong_symbol
        )
        wrong_ref = {
            "schema_version": "replay.account-history-ref.v1",
            "archive_id": imported_symbol["archive_id"],
            "dataset_epoch": imported_symbol["dataset_epoch"],
            "checksum_sha256": imported_symbol["checksum_sha256"],
        }
        with pytest.raises(TrainingRunError) as rejected:
            await service.training.create_run(  # type: ignore[union-attr]
                _exact_request(base, reference=wrong_ref, funding=False)
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_IDENTITY_MISMATCH"

        wrong_settlement = tmp_path / "usdc.sqlite3"
        build_account_history_archive(
            wrong_settlement,
            archive_id="wrong-settlement",
            settlement_asset="USDC",
            range_start_ms=REPLAY_START,
            range_end_ms=ARCHIVE_END,
        )
        imported_settlement = (
            await service.training.account_history.import_archive(wrong_settlement)  # type: ignore[union-attr]
        )
        settlement_ref = {
            "schema_version": "replay.account-history-ref.v1",
            "archive_id": imported_settlement["archive_id"],
            "dataset_epoch": imported_settlement["dataset_epoch"],
            "checksum_sha256": imported_settlement["checksum_sha256"],
        }
        with pytest.raises(TrainingRunError) as rejected:
            await service.training.create_run(  # type: ignore[union-attr]
                _exact_request(base, reference=settlement_ref, funding=False)
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_IDENTITY_MISMATCH"

        public_proxy = tmp_path / "public-proxy.sqlite3"
        build_account_history_archive(
            public_proxy,
            archive_id="public-proxy",
            range_start_ms=REPLAY_START,
            range_end_ms=ARCHIVE_END,
            source="OPERATOR_CAPTURED_PUBLIC_KLINE_PROXY",
            provenance="PUBLIC_KLINE_RECONSTRUCTED_ACCOUNT",
        )
        with pytest.raises(ValueError, match="public K-line proxy"):
            await service.training.account_history.import_archive(public_proxy)  # type: ignore[union-attr]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_owned_archive_tamper_degrades_without_proxy_fallback(
    tmp_path: Path,
) -> None:
    database = tmp_path / "tamper.db"
    source = tmp_path / "source.sqlite3"
    build_account_history_archive(
        source,
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    service = await _service(database)
    try:
        base = await _base_request(service)
        exact, _ = await _import_and_plan(
            service,
            source,
            _exact_request(base),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="tamper-acquire",
        )
        owned = next(
            (service.training.account_history.root / "objects").glob("*.sqlite3")  # type: ignore[union-attr]
        )
        original_stat = owned.stat()
        with sqlite3.connect(owned) as connection:
            connection.execute(
                "UPDATE mark_index_event SET mark_price = '999' WHERE sequence = 2"
            )
        os.utime(
            owned,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )
        with pytest.raises(TrainingRunError) as rejected:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="tamper-step",
                command_type=ReplayV2CommandType.STEP_BASE,
                payload={"count": 1},
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_ARCHIVE_DEGRADED"
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert projection["portfolio"]["account_history"]["status"] == "DEGRADED"
        assert projection["tracks"][0]["state"] == "DEGRADED"
        assert projection["tracks"][0]["position"]["mark_price"] != "999"
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("damaged_cursor", [False, True], ids=["verified", "damaged-cursor"])
async def test_rehydrate_exact_archive_recovers_only_verified_saved_run(tmp_path, damaged_cursor):
    from tests.test_replay_v2_training_api import _app, _request as http_request

    database = tmp_path / "rehydrate-run.db"
    source = tmp_path / "source.sqlite3"
    build_account_history_archive(source, range_start_ms=REPLAY_START, range_end_ms=ARCHIVE_END)
    service = await _service(database)
    try:
        exact, archive = await _import_and_plan(service, source, _exact_request(await _base_request(service)))
        created = await service.training.create_run(exact)
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="held-position",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "held", "side": "BUY", "order_type": "MARKET",
                     "quantity": "1", "reduce_only": False, "limit_price": None, "stop_price": None},
        )
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="before-loss",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 3},
        )
        owned = service.training.account_history.root / "objects" / f"{archive['archive_id']}.sqlite3"
        owned.unlink()
        with pytest.raises(TrainingRunError) as unavailable:
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="detect-loss",
                command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
            )
        assert unavailable.value.code == "ACCOUNT_HISTORY_ARCHIVE_DEGRADED"
        state = await service.get_session_state(session_id)

        def history(c):
            return [
                tuple(tuple(row) for row in c.execute(f"SELECT * FROM {table} WHERE run_id = ?", (run_id,)))
                for table in ("replay_account_history_ref", "replay_account_history_applied_event",
                              "replay_training_contract_ledger", "replay_training_global_event")
            ]

        committed = await service.store.run_extension_read(history)
        if damaged_cursor:
            await service.store.run_extension_write(lambda c: c.execute(
                "UPDATE replay_account_history_projection SET last_event_sequence = last_event_sequence + 1 WHERE run_id = ?",
                (run_id,),
            ))
        response = await http_request(
            _app(service), "POST", f"/api/v1/replay/runs/account-history/{archive['archive_id']}/rehydrate",
        )
        assert response.status_code == 200, response.text
        assert response.json()["health"] == "READY"
        assert await service.store.run_extension_read(history) == committed
        if damaged_cursor:
            binding = await service.training.store.run_binding(run_id)
            assert binding["account_history_status"] == "DEGRADED"
            return
    finally:
        await service.shutdown(step_timeout=1)

    restarted = await _service(database)
    try:
        assert (await restarted.get_session_state(session_id))["state_hash"] == state["state_hash"]
        run = await restarted.training.get_run(run_id)
        assert run["compatibility"] == "READY"
        assert run["state"] == "PAUSED"
        audit = await restarted.training.audit_account(run_id)
        assert audit["status"] == "PASS", audit
        await _acquire(restarted, run_id=run_id, selected_session_id=session_id, command_id="reacquire")
        after = await _send(
            restarted, run_id=run_id, session_id=session_id, command_id="after-rehydrate",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        assert after["cursor"]["source_sequence"] == state["cursor"]["source_sequence"] + 1
    finally:
        await restarted.shutdown(step_timeout=1)


@pytest.mark.parametrize("rule_offset_ms", [0, -1], ids=["next-open", "final-close"])
async def test_exact_bar_admission_checks_rules_through_final_close(tmp_path, rule_offset_ms):
    service = await _service(tmp_path / "bar-rule-boundary.db")
    try:
        base = await _base_request(service)
        next_open_ms = REPLAY_START + base.forward_cache_ms
        archive = tmp_path / "bar-rule-boundary.sqlite3"
        build_account_history_archive(
            archive, range_start_ms=REPLAY_START, range_end_ms=next_open_ms + INTERVAL_MS,
            funding_interval_ms=0,
            rule_changes=[
                account_rule_fixture(sequence=1, effective_time_ms=REPLAY_START, source_kind="BAR"),
                account_rule_fixture(sequence=2, effective_time_ms=next_open_ms + rule_offset_ms,
                                     source_kind="AGG_TRADE"),
            ],
        )
        imported = await service.training.account_history.import_archive(archive)
        reference = {
            "schema_version": "replay.account-history-ref.v1",
            **{key: imported[key] for key in ("archive_id", "dataset_epoch", "checksum_sha256")},
        }
        exact = _exact_request(base, reference=reference, funding=False)
        plan = await service.training.segment_plan(exact)
        if rule_offset_ms == 0:
            assert plan["account_history"]["account_history_ref"] == reference
            created = await service.training.create_run(exact)
            run_id = created["run"]["run_id"]
            session_id = created["run"]["adapter_session_id"]
            await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
            stepped = await _send(
                service, run_id=run_id, session_id=session_id, command_id="through-final-close",
                command_type=ReplayV2CommandType.STEP_BASE, payload={"count": base.forward_cache_ms // INTERVAL_MS},
            )
            assert stepped["cursor"]["virtual_time_ms"] == next_open_ms - 1
        else:
            assert plan["account_history"]["capability_state"] == "UNSUPPORTED_NO_HISTORY"
            with pytest.raises(TrainingRunError) as rejected:
                await service.training.create_run(exact)
            assert rejected.value.code == "ACCOUNT_HISTORY_SOURCE_UNSUPPORTED"
    finally:
        await service.shutdown(step_timeout=1)


async def test_exact_trade_admission_ignores_bar_rule_after_final_bucket(tmp_path: Path) -> None:
    service = await _agg_service(tmp_path / "next-bucket.db", tmp_path / "trades")
    try:
        base = await _trade_request(service)
        next_open_ms = TRADE_REPLAY_START_MS + base.forward_cache_ms
        archive = tmp_path / "next-bucket.sqlite3"
        build_account_history_archive(
            archive, range_start_ms=TRADE_REPLAY_START_MS,
            range_end_ms=next_open_ms + INTERVAL_MS,
            source_kind="AGG_TRADE", funding_interval_ms=0,
            rule_changes=[
                account_rule_fixture(sequence=1, effective_time_ms=TRADE_REPLAY_START_MS,
                                     source_kind="AGG_TRADE"),
                account_rule_fixture(sequence=2, effective_time_ms=next_open_ms, source_kind="BAR"),
            ],
        )
        imported = await service.training.account_history.import_archive(archive)
        reference = {
            "schema_version": "replay.account-history-ref.v1",
            **{key: imported[key] for key in ("archive_id", "dataset_epoch", "checksum_sha256")},
        }
        exact = _exact_request(base, reference=reference, funding=False)
        plan = await service.training.segment_plan(exact)
        assert plan["account_history"]["account_history_ref"] == reference
        created = await service.training.create_run(exact)
        assert created["run"]["run_id"]
    finally:
        await service.shutdown(step_timeout=1)


async def test_exact_trade_admission_rejects_bar_rule_in_final_bucket(tmp_path: Path) -> None:
    service = await _agg_service(
        tmp_path / "final-bucket.db", tmp_path / "trades", symbols=("BTCUSDT", "ETHUSDT"),
    )
    try:
        manager = service.training.account_history
        base = await _trade_request(service)
        final_open_ms = TRADE_REPLAY_START_MS + base.forward_cache_ms - INTERVAL_MS
        for symbol in ("BTCUSDT", "ETHUSDT"):
            archive = tmp_path / f"{symbol}.sqlite3"
            build_account_history_archive(
                archive, archive_id=f"final-bucket-{symbol}", symbol=symbol,
                range_start_ms=TRADE_REPLAY_START_MS,
                range_end_ms=TRADE_REPLAY_START_MS + 6 * INTERVAL_MS,
                source_kind="AGG_TRADE", funding_interval_ms=0,
                rule_changes=None if symbol == "BTCUSDT" else [
                    account_rule_fixture(sequence=1, effective_time_ms=TRADE_REPLAY_START_MS,
                                         source_kind="AGG_TRADE"),
                    account_rule_fixture(sequence=2, effective_time_ms=final_open_ms + 1,
                                         source_kind="BAR"),
                ],
            )
            imported = await manager.import_archive(archive)

        eth = _exact_request(replace(base, symbol="ETHUSDT"), funding=False)
        plan = await service.training.segment_plan(eth)
        assert plan["account_history"]["capability_state"] == "UNSUPPORTED_NO_HISTORY"
        reference = {
            "schema_version": "replay.account-history-ref.v1",
            **{key: imported[key] for key in ("archive_id", "dataset_epoch", "checksum_sha256")},
        }
        with pytest.raises(TrainingRunError) as rejected:
            await service.training.create_run(_exact_request(eth, reference=reference, funding=False))
        assert rejected.value.code == "ACCOUNT_HISTORY_SOURCE_UNSUPPORTED"

        btc = _exact_request(base, funding=False)
        plan = await service.training.segment_plan(btc)
        created = await service.training.create_run(_exact_request(
            btc, reference=plan["account_history"]["account_history_ref"], funding=False,
        ))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
        with pytest.raises(TrainingRunError) as rejected:
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="add-eth",
                command_type=ReplayV2CommandType.ADD_TRACK,
                payload={"exchange": "binance", "market_type": "futures", "symbol": "ETHUSDT",
                         "settlement_asset": "USDT", "subscription_tier": "FULL"},
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_COVERAGE_UNAVAILABLE"
    finally:
        await service.shutdown(step_timeout=1)


@pytest.mark.parametrize(
    "legacy_step_offset", [None, -1, 1],
    ids=["new-pin", "legacy-before-final-open", "legacy-after-final-open"],
)
async def test_exact_warm_trade_track_requires_archive_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_step_offset: int | None,
) -> None:
    database = tmp_path / "warm-trades.db"
    trades = tmp_path / "trades"
    symbols = ("BTCUSDT", "ETHUSDT")
    service = await _agg_service(database, trades, symbols=symbols)
    try:
        manager = service.training.account_history
        base = await _trade_request(service)
        next_open_ms = TRADE_REPLAY_START_MS + base.forward_cache_ms
        final_open_ms = next_open_ms - INTERVAL_MS
        for symbol, end_ms in (("BTCUSDT", next_open_ms + INTERVAL_MS), ("ETHUSDT", final_open_ms)):
            archive = tmp_path / f"{symbol}.sqlite3"
            build_account_history_archive(
                archive, archive_id=f"warm-trades-{symbol}", symbol=symbol,
                range_start_ms=TRADE_REPLAY_START_MS, range_end_ms=end_ms,
                source_kind="AGG_TRADE", funding_interval_ms=0,
                rule_changes=[account_rule_fixture(
                    sequence=1, effective_time_ms=TRADE_REPLAY_START_MS, source_kind="AGG_TRADE",
                )],
            )
            await manager.import_archive(archive)
        exact = _exact_request(base, funding=False)
        plan = await service.training.segment_plan(exact)
        created = await service.training.create_run(_exact_request(
            exact, reference=plan["account_history"]["account_history_ref"], funding=False,
        ))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")

        async def add_warm_track() -> None:
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="add-eth",
                command_type=ReplayV2CommandType.ADD_TRACK,
                payload={"exchange": "binance", "market_type": "futures", "symbol": "ETHUSDT",
                         "settlement_asset": "USDT", "subscription_tier": "WARM"},
            )

        if legacy_step_offset is None:
            with pytest.raises(TrainingRunError) as rejected:
                await add_warm_track()
            assert rejected.value.code == "ACCOUNT_HISTORY_COVERAGE_UNAVAILABLE"
            return

        select = manager._select_archive

        async def select_using_legacy_coverage(**kwargs):
            return await select(**{**kwargs, "range_end_ms": final_open_ms})

        with monkeypatch.context() as patch:
            patch.setattr(manager, "_select_archive", select_using_legacy_coverage)
            await add_warm_track()
        stepped = await _send(
            service, run_id=run_id, session_id=session_id, command_id="before-promotion",
            command_type=ReplayV2CommandType.STEP_EVENT,
            payload={"count": 2 * (TRADE_REPLAY_MINUTES - 1) + legacy_step_offset},
        )
        expected_ms = final_open_ms + 1_000 - (INTERVAL_MS if legacy_step_offset == -1 else 0)
        assert stepped["cursor"]["virtual_time_ms"] == expected_ms
        saved = await service.get_session_state(session_id)
    finally:
        await service.shutdown(step_timeout=1)

    service = await _agg_service(database, trades, symbols=symbols)
    try:
        assert (await service.get_session_state(session_id))["state_hash"] == saved["state_hash"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="reacquire")
        with pytest.raises(TrainingRunError) as rejected:
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="promote-eth",
                command_type=ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
                payload={"track_id": "track-2", "subscription_tier": "FULL"},
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_COVERAGE_UNAVAILABLE"
        track = await service.training.store.get_market_track(run_id, "track-2")
        assert track["subscription_tier"] == "WARM"
    finally:
        await service.shutdown(step_timeout=1)


async def test_rehydrate_exact_trade_archive_after_final_bucket_open(tmp_path: Path) -> None:
    database = tmp_path / "rehydrate-trade-run.db"
    trades = tmp_path / "trades"
    source = tmp_path / "trade-account.sqlite3"
    build_account_history_archive(
        source,
        source_kind="AGG_TRADE",
        range_start_ms=TRADE_REPLAY_START_MS,
        range_end_ms=TRADE_REPLAY_START_MS + 6 * INTERVAL_MS,
        mark_interval_ms=1_000,
        funding_interval_ms=0,
    )
    service = await _agg_service(database, trades)
    try:
        base = await _trade_request(service)
        exact, archive = await _import_and_plan(service, source, _exact_request(base, funding=False))
        created = await service.training.create_run(exact)
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
        stepped = await _send(
            service, run_id=run_id, session_id=session_id, command_id="first-final-bucket-trade",
            command_type=ReplayV2CommandType.STEP_EVENT, payload={"count": 2 * TRADE_REPLAY_MINUTES - 1},
        )
        assert not stepped["cursor"]["at_end"]
        with sqlite3.connect(database) as connection:
            bound_end, mark_time = connection.execute(
                """
                SELECT ref.bound_range_end_ms, p.as_of_actual_time_ms
                FROM replay_account_history_ref ref
                JOIN replay_account_history_projection p USING(run_id, track_id)
                WHERE ref.run_id = ? AND ref.active = 1
                """,
                (run_id,),
            ).fetchone()
        assert bound_end == TRADE_REPLAY_START_MS + (TRADE_REPLAY_MINUTES - 1) * INTERVAL_MS
        assert mark_time == bound_end + 1_000

        manager = service.training.account_history
        owned = manager.root / "objects" / f"{archive['archive_id']}.sqlite3"
        owned.unlink()
        with pytest.raises(TrainingRunError) as unavailable:
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="detect-loss",
                command_type=ReplayV2CommandType.STEP_EVENT, payload={"count": 1},
            )
        assert unavailable.value.code == "ACCOUNT_HISTORY_ARCHIVE_DEGRADED"
        assert (await service.training.store.run_binding(run_id))["account_history_status"] == "DEGRADED"
        saved = await service.get_session_state(session_id)
        restored = await manager.rehydrate_archive(archive["archive_id"])
        assert restored["health"] == "READY"
        assert (await service.training.store.run_binding(run_id))["account_history_status"] == "ACTIVE"
    finally:
        await service.shutdown(step_timeout=1)

    restarted = await _agg_service(database, trades)
    try:
        assert (await restarted.get_session_state(session_id))["state_hash"] == saved["state_hash"]
        run = await restarted.training.get_run(run_id)
        assert run["state"] == "PAUSED"
        assert run["compatibility"] == "READY"
        await _acquire(restarted, run_id=run_id, selected_session_id=session_id, command_id="reacquire")
        resumed = await _send(
            restarted, run_id=run_id, session_id=session_id, command_id="after-rehydrate",
            command_type=ReplayV2CommandType.STEP_EVENT, payload={"count": 1},
        )
        assert resumed["cursor"]["source_sequence"] == saved["cursor"]["source_sequence"] + 1
    finally:
        await restarted.shutdown(step_timeout=1)


async def test_account_auditor_detects_ledger_tamper(tmp_path: Path) -> None:
    database = tmp_path / "audit.db"
    source = tmp_path / "source.sqlite3"
    build_account_history_archive(
        source,
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
    )
    service = await _service(database)
    try:
        base = await _base_request(service)
        exact, _ = await _import_and_plan(
            service,
            source,
            _exact_request(base, funding=False),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="audit-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="audit-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "audit-open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        clean = await service.training.audit_account(run_id)  # type: ignore[union-attr]
        assert clean["status"] == "PASS"
        assert (
            clean["snapshot"]["authoritative_projection_verification"]
            == "VERIFIED_PINNED_ARCHIVE"
        )
        with sqlite3.connect(database) as connection:
            original_mark = connection.execute(
                """
                SELECT mark_price FROM replay_account_history_projection
                WHERE run_id = ? AND track_id = 'track-1'
                """,
                (run_id,),
            ).fetchone()[0]
            original_fee = connection.execute(
                """
                SELECT configured_fee FROM replay_training_contract_fill
                WHERE run_id = ? AND track_id = 'track-1'
                """,
                (run_id,),
            ).fetchone()[0]
            connection.execute(
                """
                UPDATE replay_account_history_projection SET mark_price = '999'
                WHERE run_id = ? AND track_id = 'track-1'
                """,
                (run_id,),
            )
        projection_failed = await service.training.audit_account(run_id)  # type: ignore[union-attr]
        assert projection_failed["status"] == "FAIL"
        assert "projection[track-1].mark_price" in {
            str(item["field"]) for item in projection_failed["differences"]
        }
        with sqlite3.connect(database) as connection:
            connection.execute(
                """
                UPDATE replay_account_history_projection SET mark_price = ?
                WHERE run_id = ? AND track_id = 'track-1'
                """,
                (original_mark, run_id),
            )
            connection.execute(
                """
                UPDATE replay_training_contract_fill SET configured_fee = '0'
                WHERE run_id = ? AND track_id = 'track-1'
                """,
                (run_id,),
            )
        fill_failed = await service.training.audit_account(run_id)  # type: ignore[union-attr]
        assert fill_failed["status"] == "FAIL"
        assert any(
            str(item["field"]).endswith(".configured_fee")
            for item in fill_failed["differences"]
        )
        with sqlite3.connect(database) as connection:
            connection.execute(
                """
                UPDATE replay_training_contract_fill SET configured_fee = ?
                WHERE run_id = ? AND track_id = 'track-1'
                """,
                (original_fee, run_id),
            )
            connection.execute(
                """
                UPDATE replay_training_contract_ledger
                SET cash_delta = '999'
                WHERE run_id = ? AND ledger_sequence = 1
                """,
                (run_id,),
            )
        failed = await service.training.audit_account(run_id)  # type: ignore[union-attr]
        assert failed["status"] == "FAIL"
        assert {str(item["field"]) for item in failed["differences"]} & {
            "ledger[1].entry_hash",
            "cash_balance",
        }
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_exact_mark_drives_modelled_liquidation_not_market_feed(
    tmp_path: Path,
) -> None:
    database = tmp_path / "liquidation.db"
    source = tmp_path / "liquidation-source.sqlite3"
    build_account_history_archive(
        source,
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        rule_changes=(
            account_rule_fixture(
                sequence=1,
                effective_time_ms=REPLAY_START,
                source_kind="BAR",
                contract_size="10",
            ),
        ),
        price_at=lambda timestamp: "100" if timestamp == REPLAY_START else "1",
    )
    service = await _service(database)
    try:
        base = await _base_request(service)
        exact, _ = await _import_and_plan(
            service,
            source,
            _exact_request(
                base,
                funding=False,
                initial_equity="989",
            ),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="liquidation-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="liquidation-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "liquidation-open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="liquidation-step",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 1},
        )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        portfolio = projection["portfolio"]
        assert portfolio["liquidations"]
        assert portfolio["liquidations"][0]["state"] == "COMPLETED"
        liquidation = portfolio["liquidations"][0]
        assert liquidation["trigger_virtual_time_ms"] == REPLAY_START + 30_000
        fill_page = await service.training.account_record_page(  # type: ignore[union-attr]
            run_id,
            record_type="FILLS",
            order_scope="ALL",
            track_id=None,
            cursor=None,
            limit=50,
        )
        entry_fill = next(fill for fill in fill_page["items"] if fill["side"] == "BUY")
        assert len(liquidation["legs"]) == 1
        leg = liquidation["legs"][0]
        risk_snapshot = next(
            snapshot
            for snapshot in portfolio["hedge_state"]["risk_snapshots"]
            if snapshot["snapshot_id"] == liquidation["trigger_snapshot_id"]
        )
        proof = next(
            item
            for item in portfolio["hedge_state"]["liquidation_leg_price_proofs"]
            if item["liquidation_leg_id"] == leg["liquidation_leg_id"]
        )
        assert Decimal(leg["bankruptcy_price"]) == Decimal(proof["bankruptcy_price"])
        raw_bankruptcy = Decimal(proof["mark_price"]) - Decimal(
            proof["scope_equity"]
        ) / (Decimal(leg["trigger_quantity"]) * Decimal("10"))
        assert Decimal(leg["bankruptcy_price"]) <= raw_bankruptcy
        assert raw_bankruptcy - Decimal(leg["bankruptcy_price"]) < Decimal(
            proof["price_tick"]
        ), (entry_fill, risk_snapshot, liquidation)
        assert (
            portfolio["liquidation_channels"]["simulated_account"]["fidelity"]
            == EXACT_ACCOUNT_FIDELITY
        )
        assert (
            portfolio["liquidation_channels"]["historical_market"]["fidelity"]
            == "UNSUPPORTED_NO_HISTORY"
        )
        assert portfolio["ledger"]["reconciliation_delta"] == "0"
        assert portfolio["account_history"]["auditor"]["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_agg_exact_stable_order_retry_and_missing_global_event_repair(
    tmp_path: Path,
) -> None:
    database = tmp_path / "agg.db"
    source = tmp_path / "agg-account.sqlite3"
    build_account_history_archive(
        source,
        archive_id="agg-account",
        source_kind="AGG_TRADE",
        range_start_ms=TRADE_REPLAY_START_MS,
        range_end_ms=TRADE_REPLAY_START_MS + 6 * INTERVAL_MS,
        mark_interval_ms=1_000,
        funding_interval_ms=0,
        price_at=lambda timestamp: str(
            100 + (timestamp - TRADE_REPLAY_START_MS) // INTERVAL_MS
        ),
    )
    service = await _agg_service(
        database,
        tmp_path / "agg-trades",
    )
    try:
        base = await _trade_request(service)
        exact, _ = await _import_and_plan(
            service,
            source,
            _exact_request(base, funding=False),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="agg-exact-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="agg-exact-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "agg-exact-open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        before = await service.get_session(session_id)
        command = _command(
            run_id,
            "agg-exact-step",
            ReplayV2CommandType.STEP_EVENT,
            before,
            {"count": 1},
        )
        first = await service.training.command(run_id, command)  # type: ignore[union-attr]
        retried = await service.training.command(run_id, command)  # type: ignore[union-attr]
        assert retried == first
        stable = first["data"]["stable_order"]
        same_time = [
            event
            for event in stable
            if event["actual_event_time_ms"] == TRADE_REPLAY_START_MS + 1_000
        ]
        assert [
            (event["event_phase"], event["market_track_stable_id"])
            for event in same_time
        ] == [(20, "track-1"), (30, "account:track-1")]

        with sqlite3.connect(database) as connection:
            deleted = connection.execute(
                """
                DELETE FROM replay_training_global_event
                WHERE run_id = ? AND track_id = 'account:track-1'
                  AND actual_event_time_ms = ?
                """,
                (run_id, TRADE_REPLAY_START_MS + 1_000),
            ).rowcount
        assert deleted == 1
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="agg-exact-next",
            command_type=ReplayV2CommandType.STEP_EVENT,
            payload={"count": 1},
        )
        events = await service.training.store.global_events(run_id)  # type: ignore[union-attr]
        repaired = [
            (event["event_phase"], event["track_id"])
            for event in events
            if event["actual_event_time_ms"] == TRADE_REPLAY_START_MS + 1_000
        ]
        assert repaired == [(20, "track-1"), (30, "account:track-1")]
        with sqlite3.connect(database) as connection:
            assert (
                connection.execute(
                    """
                    SELECT COUNT(*) FROM replay_training_command
                    WHERE run_id = ? AND command_id = 'agg-exact-step'
                    """,
                    (run_id,),
                ).fetchone()[0]
                == 1
            )
            assert (
                connection.execute(
                    """
                    SELECT COUNT(*) FROM replay_account_history_applied_event
                    WHERE run_id = ? AND track_id = 'track-1'
                      AND event_time_ms = ?
                    """,
                    (run_id, TRADE_REPLAY_START_MS + 1_000),
                ).fetchone()[0]
                == 1
            )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        assert projection["portfolio"]["account_history"]["auditor"]["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_exact_rule_revision_filters_new_orders_without_rewriting_old_fills(
    tmp_path: Path,
) -> None:
    database = tmp_path / "rules.db"
    source = tmp_path / "rules.sqlite3"
    build_account_history_archive(
        source,
        archive_id="rule-revisions",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        funding_interval_ms=0,
    )
    service = await _service(database)
    try:
        base = await _base_request(service)
        exact, _ = await _import_and_plan(
            service,
            source,
            _exact_request(base, funding=False),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="rules-acquire",
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="rules-fill-v1",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "rules-fill-v1",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="rules-step-boundary",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 6},
        )
        with pytest.raises(TrainingRunError) as rejected:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="rules-bad-tick",
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={
                    "client_order_id": "rules-bad-tick",
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": "100.1",
                    "stop_price": None,
                },
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_PRICE_FILTER"
        assert rejected.value.details["rule_revision"] == 2
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="rules-fill-v2",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "rules-fill-v2",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        with sqlite3.connect(database) as connection:
            rows = connection.execute(
                """
                SELECT fill_json, rule_revision, fee_policy_revision
                FROM replay_training_contract_fill
                WHERE run_id = ? ORDER BY created_at_ms, fill_id
                """,
                (run_id,),
            ).fetchall()
            rules = connection.execute(
                """
                SELECT revision, fidelity FROM replay_training_instrument_rule
                WHERE run_id = ? AND track_id = 'track-1' ORDER BY revision
                """,
                (run_id,),
            ).fetchall()
        assert [row[1] for row in rows] == [1, 2]
        assert [row[2] for row in rows] == [1, 1]
        assert [row[0] for row in rows]
        assert rules == [
            (1, "HISTORICAL_EXACT_VERSIONED_EXCHANGE_RULE"),
            (2, "HISTORICAL_EXACT_VERSIONED_EXCHANGE_RULE"),
        ]
        audit = await service.training.audit_account(run_id)  # type: ignore[union-attr]
        assert audit["status"] == "PASS", audit
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize(
    "case", ["warm-short-pin", "full-short-pin", "full-final-rule", "legacy-warm-final-rule"],
)
async def test_secondary_exact_bar_track_uses_final_close(tmp_path, monkeypatch, case):
    database = tmp_path / "secondary-bar-boundary.db"
    symbols = ("BTCUSDT", "ETHUSDT")
    service = await _service(database, symbols=symbols)
    try:
        manager = service.training.account_history
        exact = _exact_request(await _base_request(service), funding=False)
        next_open = REPLAY_START + exact.forward_cache_ms
        final_open = next_open - INTERVAL_MS
        rule_at_close = case.endswith("final-rule")
        for symbol, end in (
            (symbols[0], ARCHIVE_END),
            (symbols[1], next_open if rule_at_close else final_open),
        ):
            rules = [account_rule_fixture(sequence=1, effective_time_ms=REPLAY_START, source_kind="BAR")]
            if symbol == symbols[1] and rule_at_close:
                rules.append(account_rule_fixture(
                    sequence=2, effective_time_ms=next_open - 1, source_kind="AGG_TRADE",
                ))
            archive = tmp_path / f"{symbol}.sqlite3"
            build_account_history_archive(
                archive, archive_id=symbol, symbol=symbol,
                range_start_ms=REPLAY_START, range_end_ms=end, funding_interval_ms=0,
                rule_changes=rules,
            )
            await manager.import_archive(archive)
        if case == "warm-short-pin":
            covering = tmp_path / "covering.sqlite3"
            build_account_history_archive(
                covering, archive_id="covering-eth", symbol=symbols[1],
                range_start_ms=REPLAY_START - 1, range_end_ms=next_open - 1, funding_interval_ms=0,
                rule_changes=[account_rule_fixture(
                    sequence=1, effective_time_ms=REPLAY_START - 1, source_kind="BAR",
                )],
            )
            await manager.import_archive(covering)

        plan = await service.training.segment_plan(exact)
        created = await service.training.create_run(_exact_request(
            exact, reference=plan["account_history"]["account_history_ref"], funding=False,
        ))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")

        async def add_track(tier):
            return await _send(
                service, run_id=run_id, session_id=session_id, command_id="add-eth",
                command_type=ReplayV2CommandType.ADD_TRACK,
                payload={"exchange": "binance", "market_type": "futures", "symbol": symbols[1],
                         "settlement_asset": "USDT", "subscription_tier": tier},
            )

        if case.startswith("full"):
            with pytest.raises(TrainingRunError) as rejected:
                await add_track("FULL")
            assert rejected.value.code == "ACCOUNT_HISTORY_COVERAGE_UNAVAILABLE"
            return

        if case == "warm-short-pin":
            await add_track("WARM")
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="promote-eth",
                command_type=ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
                payload={"track_id": "track-2", "subscription_tier": "FULL"},
            )
            stepped = await _send(
                service, run_id=run_id, session_id=session_id, command_id="through-final-close",
                command_type=ReplayV2CommandType.STEP_BASE,
                payload={"count": exact.forward_cache_ms // INTERVAL_MS},
            )
            assert stepped["cursor"]["virtual_time_ms"] == next_open - 1
            return

        select = manager._select_archive

        async def select_using_legacy_boundary(**kwargs):
            return await select(**{**kwargs, "range_end_ms": final_open, "rule_range_end_ms": final_open})

        with monkeypatch.context() as patch:
            patch.setattr(manager, "_select_archive", select_using_legacy_boundary)
            await add_track("WARM")
        saved = await service.get_session_state(session_id)
    finally:
        await service.shutdown(step_timeout=1)

    service = await _service(database, symbols=symbols)
    try:
        assert (await service.get_session_state(session_id))["state_hash"] == saved["state_hash"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="reacquire")
        with pytest.raises(TrainingRunError) as rejected:
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="promote-eth",
                command_type=ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
                payload={"track_id": "track-2", "subscription_tier": "FULL"},
            )
        assert rejected.value.code == "ACCOUNT_HISTORY_SOURCE_UNSUPPORTED"
        assert (await service.training.store.get_market_track(run_id, "track-2"))["subscription_tier"] == "WARM"
    finally:
        await service.shutdown(step_timeout=1)


async def test_exact_warm_track_promotion_catches_up_without_old_funding(tmp_path):
    service = await _service(tmp_path / "warm.db", symbols=("BTCUSDT", "ETHUSDT"))
    try:
        for symbol in ("BTCUSDT", "ETHUSDT"):
            archive = tmp_path / f"{symbol}.sqlite3"
            build_account_history_archive(
                archive, archive_id=f"warm-{symbol}", symbol=symbol,
                range_start_ms=REPLAY_START, range_end_ms=ARCHIVE_END,
                funding_anchor_ms=REPLAY_START + INTERVAL_MS - 1,
                rule_changes=[
                    account_rule_fixture(sequence=1, effective_time_ms=REPLAY_START, source_kind="BAR"),
                    account_rule_fixture(sequence=2, effective_time_ms=REPLAY_START + INTERVAL_MS,
                                         source_kind="BAR", price_tick="0.5"),
                ],
                price_at=lambda time: str(100 + (time - REPLAY_START) // 30_000),
            )
            await service.training.account_history.import_archive(archive)
        exact = _exact_request(await _base_request(service))
        plan = await service.training.segment_plan(exact)
        created = await service.training.create_run(_exact_request(
            exact, reference=plan["account_history"]["account_history_ref"],
        ))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="warm-eth",
            command_type=ReplayV2CommandType.ADD_TRACK,
            payload={"exchange": "binance", "market_type": "futures", "symbol": "ETHUSDT",
                     "settlement_asset": "USDT", "subscription_tier": "WARM"},
        )
        stepped = await _send(
            service, run_id=run_id, session_id=session_id, command_id="before-promotion",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 2},
        )
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="promote",
            command_type=ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
            payload={"track_id": "track-2", "subscription_tier": "FULL"},
        )
        promoted = await service.training.get_market_tracks(run_id)
        tracks = {track["track_id"]: track for track in promoted["tracks"]}
        assert tracks["track-2"]["position"]["mark_price"] == "103"
        assert any(
            rule["track_id"] == "track-2" and rule["revision"] == 2
            and rule["rule"]["price_tick"] == "0.5"
            for rule in promoted["portfolio"]["instrument_rules"]
        )
        advanced = await _send(
            service, run_id=run_id, session_id=session_id, command_id="after-promotion",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        assert advanced["cursor"]["source_sequence"] == stepped["cursor"]["source_sequence"] + 1
        projection = await service.training.get_market_tracks(run_id)
        assert {track["cursor"]["virtual_time_ms"] for track in projection["tracks"]} == {
            advanced["cursor"]["virtual_time_ms"]
        }
        assert await service.store.run_extension_read(lambda c: c.execute(
            "SELECT COUNT(*) FROM replay_training_funding_settlement WHERE run_id = ? AND track_id = 'track-2'",
            (run_id,),
        ).fetchone()[0]) == 0
        audit = await service.training.audit_account(run_id)
        assert audit["status"] == "PASS", audit
    finally:
        await service.shutdown(step_timeout=1)


async def test_exact_warm_add_retry_applies_account_state_at_retry_cursor(tmp_path, monkeypatch):
    service = await _service(tmp_path / "warm-retry.db", symbols=("BTCUSDT", "ETHUSDT"))
    try:
        for symbol in ("BTCUSDT", "ETHUSDT"):
            archive = tmp_path / f"{symbol}.sqlite3"
            build_account_history_archive(
                archive, archive_id=f"retry-{symbol}", symbol=symbol,
                range_start_ms=REPLAY_START, range_end_ms=ARCHIVE_END,
                funding_anchor_ms=REPLAY_START + INTERVAL_MS - 1,
                rule_changes=[
                    account_rule_fixture(sequence=1, effective_time_ms=REPLAY_START, source_kind="BAR"),
                    account_rule_fixture(sequence=2, effective_time_ms=REPLAY_START + INTERVAL_MS,
                                         source_kind="BAR", price_tick="0.5"),
                ],
                price_at=lambda time: str(100 + (time - REPLAY_START) // 30_000),
            )
            await service.training.account_history.import_archive(archive)
        exact = _exact_request(await _base_request(service))
        plan = await service.training.segment_plan(exact)
        created = await service.training.create_run(_exact_request(
            exact, reference=plan["account_history"]["account_history_ref"],
        ))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="before-add",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        add = {"exchange": "binance", "market_type": "futures", "symbol": "ETHUSDT",
               "settlement_asset": "USDT", "subscription_tier": "WARM"}
        failure = TrainingRunError("GLOBAL_CLOCK_DIVERGED", "injected catch-up failure")

        async def fail_catch_up(*args, **kwargs):
            raise failure

        with monkeypatch.context() as patch:
            patch.setattr(service, "plan_source_chunk", fail_catch_up)
            with pytest.raises(TrainingRunError) as raised:
                await _send(service, run_id=run_id, session_id=session_id, command_id="warm-eth",
                            command_type=ReplayV2CommandType.ADD_TRACK, payload=add)
        assert raised.value is failure
        assert (await service.training.store.get_market_track(run_id, "track-2"))["state"] == "ERROR"
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="before-retry",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        await _send(service, run_id=run_id, session_id=session_id, command_id="retry-warm-eth",
                    command_type=ReplayV2CommandType.ADD_TRACK, payload=add)
        retried = await service.training.get_market_tracks(run_id)
        tracks = {track["track_id"]: track for track in retried["tracks"]}
        assert tracks["track-2"]["state"] == "READY"
        # The exact account state follows the retry cursor, not the failed attempt's.
        assert tracks["track-2"]["position"]["mark_price"] == "103"
        assert any(
            rule["track_id"] == "track-2" and rule["revision"] == 2
            and rule["rule"]["price_tick"] == "0.5"
            for rule in retried["portfolio"]["instrument_rules"]
        )
        audit = await service.training.audit_account(run_id)
        assert audit["status"] == "PASS", audit
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="promote",
            command_type=ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
            payload={"track_id": "track-2", "subscription_tier": "FULL"},
        )
        audit = await service.training.audit_account(run_id)
        assert audit["status"] == "PASS", audit
    finally:
        await service.shutdown(step_timeout=1)


async def test_exact_warm_track_passes_account_audit(tmp_path, monkeypatch):
    database = tmp_path / "warm-audit.db"
    service = await _service(database, symbols=("BTCUSDT", "ETHUSDT"))
    try:
        archives = {}
        for symbol in ("BTCUSDT", "ETHUSDT"):
            archive = tmp_path / f"{symbol}.sqlite3"
            build_account_history_archive(
                archive, archive_id=f"warm-audit-{symbol}", symbol=symbol,
                range_start_ms=REPLAY_START, range_end_ms=ARCHIVE_END,
                funding_anchor_ms=REPLAY_START + INTERVAL_MS - 1,
                price_at=lambda time: str(100 + (time - REPLAY_START) // 30_000),
            )
            archives[symbol] = await service.training.account_history.import_archive(archive)
        exact = _exact_request(await _base_request(service))
        plan = await service.training.segment_plan(exact)
        created = await service.training.create_run(_exact_request(
            exact, reference=plan["account_history"]["account_history_ref"],
        ))
        run_id = created["run"]["run_id"]
        session_id = created["run"]["adapter_session_id"]
        await _acquire(service, run_id=run_id, selected_session_id=session_id, command_id="acquire")
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="before-add",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="warm-eth",
            command_type=ReplayV2CommandType.ADD_TRACK,
            payload={"exchange": "binance", "market_type": "futures", "symbol": "ETHUSDT",
                     "settlement_asset": "USDT", "subscription_tier": "WARM"},
        )
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="after-add",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        # An order writes the in-process audit that the run panel shows.
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="warm-audit-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "warm-audit-open", "side": "BUY", "order_type": "MARKET",
                     "quantity": "1", "reduce_only": False, "limit_price": None, "stop_price": None},
        )
        projection = await service.training.get_market_tracks(run_id)
        tracks = {track["track_id"]: track for track in projection["tracks"]}
        assert tracks["track-2"]["subscription_tier"] == "WARM"
        assert projection["portfolio"]["account_history"]["auditor"]["status"] == "PASS", (
            projection["portfolio"]["account_history"]["auditor"]
        )
        audit = await service.training.audit_account(run_id)
        assert audit["status"] == "PASS", audit
        assert audit["snapshot"]["authoritative_projection_verification"] == "VERIFIED_PINNED_ARCHIVE"

        # The dormant pin's cursor does not move, so later audits reuse its rebuild.
        rebuilt = []
        rebuild = account_history_module._initial_projection

        def counting_rebuild(path, **kwargs):
            rebuilt.append(Path(path).name)
            return rebuild(path, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(account_history_module, "_initial_projection", counting_rebuild)
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="warm-audit-step",
                command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
            )
            assert (await service.training.audit_account(run_id))["status"] == "PASS"
        assert f"{archives['BTCUSDT']['archive_id']}.sqlite3" in rebuilt
        assert f"{archives['ETHUSDT']['archive_id']}.sqlite3" not in rebuilt

        # The dormant WARM pin is still checked against its archive.
        with sqlite3.connect(database) as connection:
            original_mark = connection.execute(
                "SELECT mark_price FROM replay_account_history_projection "
                "WHERE run_id = ? AND track_id = 'track-2'",
                (run_id,),
            ).fetchone()[0]
            connection.execute(
                "UPDATE replay_account_history_projection SET mark_price = '999' "
                "WHERE run_id = ? AND track_id = 'track-2'",
                (run_id,),
            )
        tampered = await service.training.audit_account(run_id)
        assert tampered["status"] == "FAIL"
        assert "projection[track-2].mark_price" in {
            str(item["field"]) for item in tampered["differences"]
        }
        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE replay_account_history_projection SET mark_price = ? "
                "WHERE run_id = ? AND track_id = 'track-2'",
                (original_mark, run_id),
            )
        # A transient read error fails only this audit; the archive stays READY.
        manager = service.training.account_history
        owned_file = manager._owned_file  # noqa: SLF001

        def too_many_open_files(row, verify_checksum):
            if row["archive_id"] == archives["ETHUSDT"]["archive_id"]:
                raise OSError(errno.EMFILE, "Too many open files")
            return owned_file(row, verify_checksum)

        with monkeypatch.context() as patch:
            patch.setattr(manager, "_owned_file", too_many_open_files)
            transient = await service.training.audit_account(run_id)
        assert transient["status"] == "FAIL"
        assert "projection[track-2].authoritative_archive" in {
            str(item["field"]) for item in transient["differences"]
        }
        assert (await service.training.audit_account(run_id))["status"] == "PASS"

        owned = (
            manager.root / "objects" / f"{archives['ETHUSDT']['archive_id']}.sqlite3"
        )
        moved = owned.with_suffix(".moved")
        audit_projection = manager._audit_projection  # noqa: SLF001

        def vanish_during_rebuild(row, path):
            if row["archive_id"] == archives["ETHUSDT"]["archive_id"]:
                owned.rename(moved)
                raise sqlite3.OperationalError("unable to open database file")
            return audit_projection(row, path)

        # Steps audit after their commit. An object that goes missing during
        # the step's rebuild fails the audit and is quarantined, but the
        # committed step is not turned into an error.
        with monkeypatch.context() as patch:
            patch.setattr(manager, "_audit_projection", vanish_during_rebuild)
            await _send(
                service, run_id=run_id, session_id=session_id, command_id="missing-warm-object",
                command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
            )
        assert not owned.exists()
        quarantines = []
        quarantine = manager._quarantine  # noqa: SLF001

        async def counting_quarantine(*args, **kwargs):
            quarantines.append(args)
            await quarantine(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(manager, "_quarantine", counting_quarantine)
            unavailable = await service.training.audit_account(run_id)
        # The archive is already quarantined, so the audit writes nothing more.
        assert quarantines == []
        assert unavailable["status"] == "FAIL"
        assert {
            "projection[track-2].authoritative_archive",
            "projection[track-2].status",
        } <= {str(item["field"]) for item in unavailable["differences"]}
        # The quarantine keeps the in-process audit failing until rehydrate.
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="warm-audit-close",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "warm-audit-close", "side": "SELL", "order_type": "MARKET",
                     "quantity": "1", "reduce_only": True, "limit_price": None, "stop_price": None},
        )
        auditor = (await service.training.get_market_tracks(run_id))["portfolio"]["account_history"]["auditor"]
        assert auditor["status"] == "FAIL", auditor
        await service.training.rehydrate_account_history_archive(archives["ETHUSDT"]["archive_id"])
        assert (await service.training.audit_account(run_id))["status"] == "PASS"

        # A track demoted to NONE keeps its pin dormant as well.
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="eth-none",
            command_type=ReplayV2CommandType.SET_SUBSCRIPTION_TIER,
            payload={"track_id": "track-2", "subscription_tier": "NONE"},
        )
        await _send(
            service, run_id=run_id, session_id=session_id, command_id="after-none",
            command_type=ReplayV2CommandType.STEP_BASE, payload={"count": 1},
        )
        audit = await service.training.audit_account(run_id)
        assert audit["status"] == "PASS", audit
    finally:
        await service.shutdown(step_timeout=1)


async def test_exact_multi_full_positions_share_clock_funding_and_audit(
    tmp_path: Path,
) -> None:
    database = tmp_path / "multi.db"
    service = await _service(
        database,
        symbols=("BTCUSDT", "ETHUSDT"),
    )
    try:
        for index, symbol in enumerate(("BTCUSDT", "ETHUSDT"), 1):
            archive = tmp_path / f"{symbol}.sqlite3"
            build_account_history_archive(
                archive,
                archive_id=f"multi-account-{index}",
                symbol=symbol,
                range_start_ms=REPLAY_START,
                range_end_ms=ARCHIVE_END,
                funding_anchor_ms=REPLAY_START + 2 * INTERVAL_MS - 1,
                price_at=lambda timestamp, offset=(index - 1) * 100: str(
                    100 + offset + (timestamp - REPLAY_START) // 30_000
                ),
            )
            await service.training.account_history.import_archive(archive)  # type: ignore[union-attr]
        base = await _base_request(service)
        plan = await service.training.segment_plan(_exact_request(base))  # type: ignore[union-attr]
        exact = _exact_request(
            base,
            reference=plan["account_history"]["account_history_ref"],
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        primary_id = str(created["run"]["adapter_session_id"])
        primary = await service.get_session(primary_id)
        await service.training.command(  # type: ignore[union-attr]
            run_id,
            _command(
                run_id,
                "multi-add-eth",
                ReplayV2CommandType.ADD_TRACK,
                primary,
                {
                    "exchange": "binance",
                    "market_type": "futures",
                    "symbol": "ETHUSDT",
                    "settlement_asset": "USDT",
                    "subscription_tier": "FULL",
                },
            ),
        )
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=primary_id,
            command_id="multi-exact-acquire",
        )
        order = {
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1",
            "reduce_only": False,
            "limit_price": None,
            "stop_price": None,
        }
        await _send(
            service,
            run_id=run_id,
            session_id=primary_id,
            command_id="multi-btc-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "multi-btc-open", **order},
        )
        selected = await _send(
            service,
            run_id=run_id,
            session_id=primary_id,
            command_id="multi-select-eth",
            command_type=ReplayV2CommandType.SELECT_TRACK,
            payload={"track_id": "track-2", "expected_viewer_revision": 0},
        )
        secondary_id = str(selected["session_id"])
        await _send(
            service,
            run_id=run_id,
            session_id=secondary_id,
            command_id="multi-eth-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={"client_order_id": "multi-eth-open", **order},
        )
        await _send(
            service,
            run_id=run_id,
            session_id=secondary_id,
            command_id="multi-exact-step",
            command_type=ReplayV2CommandType.STEP_BASE,
            payload={"count": 2},
        )
        projection = await service.training.get_market_tracks(run_id)  # type: ignore[union-attr]
        tracks = projection["tracks"]
        assert len(tracks) == 2
        assert len({track["cursor"]["virtual_time_ms"] for track in tracks}) == 1
        assert all(track["position"]["quantity"] == "1" for track in tracks)
        assert len(projection["portfolio"]["account_history"]["bindings"]) == 2
        assert (
            projection["portfolio"]["account_history"]["auditor"]["status"] == "PASS"
        ), projection["portfolio"]["account_history"]["auditor"]
        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            stored_equity = connection.execute(
                """
                SELECT current_equity FROM replay_training_run
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()["current_equity"]
            assert stored_equity == projection["portfolio"]["equity"]
            descriptor_domain = service.training.store._review._descriptor_domain(  # noqa: SLF001
                connection,
                run_id=run_id,
            )
            review_projection = service.training.store._review.projection(  # noqa: SLF001
                connection,
                run_id=run_id,
                virtual_time_ms=int(tracks[0]["cursor"]["virtual_time_ms"]),
                source_sequence=int(tracks[0]["cursor"]["source_sequence"]),
            )
            assert descriptor_domain == {
                key: review_projection["domain"][key] for key in descriptor_domain
            }
            event_types = {
                str(row["event_type"])
                for row in connection.execute(
                    """
                    SELECT event_type FROM replay_review_timeline_event
                    WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchall()
            }
            assert "STEP" not in event_types
            assert "ADVANCE_BY" not in event_types
            stored_command = json.loads(
                str(
                    connection.execute(
                        """
                        SELECT command_json FROM replay_training_command
                        WHERE run_id = ? AND command_id = 'multi-exact-step'
                        """,
                        (run_id,),
                    ).fetchone()["command_json"]
                )
            )
            assert stored_command["type"] == "step_base"
            assert (
                connection.execute(
                    """
                    SELECT COUNT(*) FROM replay_training_funding_settlement
                    WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchone()[0]
                == 2
            )
            assert (
                connection.execute(
                    """
                    SELECT COUNT(*) FROM replay_account_history_ref
                    WHERE run_id = ? AND active = 1
                    """,
                    (run_id,),
                ).fetchone()[0]
                == 2
            )
        settlement_events = [
            event
            for event in await service.training.store.global_events(run_id)  # type: ignore[union-attr]
            if event["actual_event_time_ms"] == REPLAY_START + 2 * INTERVAL_MS - 1
        ]
        assert [
            (event["event_phase"], event["track_id"]) for event in settlement_events
        ] == [
            (20, "track-1"),
            (20, "track-2"),
            (30, "account:track-1"),
            (30, "account:track-2"),
            (40, "account:track-1"),
            (40, "account:track-2"),
        ]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_exact_isolated_margin_and_review_fork_boundary(
    tmp_path: Path,
) -> None:
    source = tmp_path / "isolated.sqlite3"
    build_account_history_archive(
        source,
        archive_id="isolated-account",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        funding_interval_ms=0,
    )
    service = await _service(tmp_path / "isolated.db")
    try:
        base = await _base_request(service)
        exact, _ = await _import_and_plan(
            service,
            source,
            _exact_request(
                base,
                funding=False,
                margin_mode="ISOLATED",
            ),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="isolated-exact-acquire",
        )
        with pytest.raises(TrainingRunError) as missing:
            await _send(
                service,
                run_id=run_id,
                session_id=session_id,
                command_id="isolated-exact-missing",
                command_type=ReplayV2CommandType.PLACE_ORDER,
                payload={
                    "client_order_id": "isolated-exact-missing",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
            )
        assert missing.value.code == "ISOLATED_MARGIN_REQUIRED"
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="isolated-exact-allocate",
            command_type=ReplayV2CommandType.ALLOCATE_ISOLATED_MARGIN,
            payload={
                "track_id": "track-1",
                "position_side": None,
                "amount": "1000",
            },
        )
        await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="isolated-exact-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "isolated-exact-open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        closed = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="isolated-exact-close",
            command_type=ReplayV2CommandType.CLOSE_POSITION,
            payload={"quantity": None},
        )
        assert closed["data"]["portfolio"]["isolated_allocations"] == {}
        assert (
            closed["data"]["portfolio"]["account_history"]["auditor"]["status"]
            == "PASS"
        )
        review = await service.training.start_review(run_id, event_id=None)  # type: ignore[union-attr]
        assert review["run_id"] == run_id
        forked = await service.training.fork_run(  # type: ignore[union-attr]
            run_id,
            event_id=str(review["selected_event_id"]),
        )
        assert forked["parent_run_id"] == run_id
        assert forked["account_audit"]["status"] == "PASS"
        assert forked["run"]["run_id"] != run_id
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_exact_contract_size_leverage_partial_close_and_fee_decimal_golden(
    tmp_path: Path,
) -> None:
    database = tmp_path / "decimal-golden.db"
    source = tmp_path / "decimal-golden.sqlite3"
    tiered_rule = account_rule_fixture(
        sequence=1,
        effective_time_ms=REPLAY_START,
        source_kind="BAR",
        contract_size="10",
        max_leverage="2",
        quote_step="0.01",
        max_notional="100000",
    )
    tiered_rule["maintenance_tiers"] = [
        {
            "notional_cap": "500",
            "maintenance_rate": "0.005",
            "maintenance_deduction": "0",
        },
        {
            "notional_cap": "100000",
            "maintenance_rate": "0.01",
            "maintenance_deduction": "2.5",
        },
    ]
    build_account_history_archive(
        source,
        archive_id="decimal-golden",
        range_start_ms=REPLAY_START,
        range_end_ms=ARCHIVE_END,
        funding_interval_ms=0,
        rule_changes=(tiered_rule,),
        price_at=lambda _timestamp: "100",
    )
    service = await _service(database)
    try:
        base = await _base_request(service)
        exact, _ = await _import_and_plan(
            service,
            source,
            _exact_request(base, funding=False),
        )
        created = await service.training.create_run(exact)  # type: ignore[union-attr]
        run_id = str(created["run"]["run_id"])
        session_id = str(created["run"]["adapter_session_id"])
        await _acquire(
            service,
            run_id=run_id,
            selected_session_id=session_id,
            command_id="decimal-golden-acquire",
        )
        opened = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="decimal-golden-open",
            command_type=ReplayV2CommandType.PLACE_ORDER,
            payload={
                "client_order_id": "decimal-golden-open",
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": "1",
                "reduce_only": False,
                "limit_price": None,
                "stop_price": None,
            },
        )
        portfolio = opened["data"]["portfolio"]
        assert portfolio["positions"][0]["position"]["notional"] == "1000"
        assert portfolio["margin_used"] == "500"
        assert portfolio["maintenance_margin"] == "7.5"
        closed = await _send(
            service,
            run_id=run_id,
            session_id=session_id,
            command_id="decimal-golden-partial-close",
            command_type=ReplayV2CommandType.CLOSE_POSITION,
            payload={"quantity": "0.6"},
        )
        assert (
            closed["data"]["portfolio"]["positions"][0]["position"]["quantity"] == "0.4"
        )
        assert closed["data"]["portfolio"]["margin_used"] == "200"
        assert closed["data"]["portfolio"]["maintenance_margin"] == "2"
        before_finalize = closed["data"]["portfolio"]
        assert service.training is not None
        await service.training.store.finalize_account_history(run_id)
        await service.training.store.finalize_account_history(run_id)
        after_finalize = await service.training.get_market_tracks(run_id)
        assert after_finalize["portfolio"]["positions"] == before_finalize["positions"]
        assert (
            after_finalize["portfolio"]["cash_balance"]
            == before_finalize["cash_balance"]
        )
        with sqlite3.connect(database) as connection:
            fills = connection.execute(
                """
                SELECT fill_json, rule_revision, configured_fee, fee_fidelity
                FROM replay_training_contract_fill
                WHERE run_id = ? ORDER BY fill_id
                """,
                (run_id,),
            ).fetchall()
        assert len(fills) == 2
        decoded = [json.loads(row[0]) for row in fills]
        assert {fill["contract_size"] for fill in decoded} == {"10"}
        assert {fill["liquidity"] for fill in decoded} == {"TAKER"}
        assert [row[1] for row in fills] == [1, 1]
        assert sorted(row[2] for row in fills) == ["0.32", "0.52"]
        assert {row[3] for row in fills} == {"CONFIGURED_POLICY_EXACT"}
        audit = await service.training.audit_account(run_id)  # type: ignore[union-attr]
        assert audit["status"] == "PASS"
        assert audit["differences"] == []
    finally:
        await service.shutdown(step_timeout=1.0)
