"""Workbench downloads write the series the chart reads for each symbol."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import config as core_config
from app.data_engine.backfill.fetcher import HistoricalFetcher
from app.data_engine.backfill.models import BackfillTask
from app.data_engine.bar_basis import GATE_INVERSE_CONTRACTS
from app.data_engine.data_manager import DataManager
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import DataSource, RawMessage, StreamDescriptor, StreamType
from app.data_engine.manual_history.identity import resolve_catalog_series_identities
from app.data_engine.manual_history.models import ManualHistoryError
from app.data_engine.manual_history.planner import ManualHistoryPlanner, PlanErrorCode
from app.data_engine.manual_history.repository import (
    MANUAL_HISTORY_SCHEMA_SQL,
    ManualHistoryRepository,
    init_manual_history_storage,
)
from app.data_engine.manual_history.service import ManualHistoryService
from app.data_engine.series_identity import KlineSeriesIdentity
from app.data_engine.storage import klines_repo
from app.data_engine.storage.klines_repo import KlinesRepoAdapter
from app.exchanges.plugins.twelvedata.identity import identity_for_instrument
from app.exchanges.plugins.twelvedata.normalizer import TwelveDataNormalizer


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp() * 1000)


DAY = 86_400_000
FIRST_DAY = _ms("2026-08-24T00:00:00")  # Monday
LAST_DAY = _ms("2026-08-28T00:00:00")  # Friday
AAPL = "AAPL:NASDAQ"
# What the chart asks for: the identity on AAPL's Twelve Data catalog row.
CHART_STOCK = identity_for_instrument(market_type="stock", venue="XNGS")


def _setup(monkeypatch, tmp_path):
    db_path = tmp_path / "klines.db"
    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", db_path)
    monkeypatch.setattr(core_config, "KLINES_DB_PATH", db_path)
    klines_repo.init_klines_storage()
    repo = ManualHistoryRepository(db_path)
    dm = DataManager()
    dm.set_storage(KlinesRepoAdapter())
    return db_path, repo, dm


def _stock_plan() -> dict:
    # The planner refuses stock markets for now (market_type_unsupported), so
    # this is the plan it would make once they are served: the runner must
    # already write the series the plan names.
    return {
        "can_start": True,
        "plan_hash": "sha256:stock-series",
        "selection": {
            "exchange": "twelvedata",
            "market_type": "stock",
            "symbols": [AAPL],
            "intervals": ["1d"],
            "requested_start_ms": FIRST_DAY,
            "target_count": 1,
        },
        "targets": [{
            "symbol": AAPL,
            "requested_interval": "1d",
            "canonical_interval": "1d",
            "route_kind": "NATIVE",
            "source_interval": "1d",
            "effective_start_ms": FIRST_DAY,
            "initial_end_open_ms": LAST_DAY,
            "source_strategy": "REST",
            "estimated_target_rows": 5,
            "estimated_source_rows": 5,
            "existing_coverage": "NONE",
            "error": None,
            "boundary_reason": None,
            "series_identity": CHART_STOCK.to_dict(),
        }],
        "storage": {"estimated_db_growth_bytes": 1000, "estimated_temp_bytes": 100},
    }


class _TwelveDataBackfill:
    """Runs a submitted repair through the backfill's own identity steps.

    The task carries the request metadata, the Twelve Data normalizer parses
    provider rows, ``HistoricalFetcher._event_to_bar`` stamps each bar with the
    task's identity, and the bars are stored under that identity, as the
    reconciler does.
    """

    def __init__(self) -> None:
        self.requests = []

    async def request_and_wait(self, request):
        self.requests.append(request)
        task = BackfillTask(
            symbol=request.symbol, interval=request.interval,
            start_ms=request.start_ms, end_ms=request.end_ms,
            exchange=request.exchange, market_type=request.market_type,
            metadata=request.metadata,
        )
        descriptor = StreamDescriptor(
            request.symbol, StreamType.KLINE, interval=request.interval,
            exchange=request.exchange, market_type=request.market_type,
        )
        normalizer = TwelveDataNormalizer(IngestionConfig(twelve_data_api_key="test"), descriptor)
        bars = []
        for open_ms in range(FIRST_DAY, LAST_DAY + 1, DAY):
            day = datetime.fromtimestamp(open_ms / 1000, tz=UTC).strftime("%Y-%m-%d")
            event = normalizer.parse(RawMessage(
                payload={"datetime": day, "open": "100", "high": "101", "low": "99",
                         "close": "100.5", "volume": "123"},
                source=DataSource.HTTP_BACKFILL, stream_type=StreamType.KLINE,
                received_at_ms=LAST_DAY + 2 * DAY,
            ))
            bar = HistoricalFetcher._event_to_bar(event, task)
            assert bar is not None
            bars.append(bar)
        identity = bars[0].series_identity
        KlinesRepoAdapter().upsert_bars(
            request.symbol, request.interval, [bar.to_storage_dict() for bar in bars],
            source="backfill_rest_verified", exchange=request.exchange,
            market_type=request.market_type,
            **({"series_identity": identity} if identity is not None else {}),
        )
        return SimpleNamespace(status="completed", verified_contiguous=True, error=None)


@pytest.mark.anyio
async def test_workbench_stock_download_lands_in_the_chart_series(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    backfill = _TwelveDataBackfill()
    service = ManualHistoryService(
        repository=repo, data_manager=dm, coordinator=backfill,
        storage=KlinesRepoAdapter(), enabled=True,
        clock_ms=lambda: _ms("2026-08-29T12:00:00"),
    )
    created = service.create_from_plan(_stock_plan(), idempotency_key="aapl-1d")
    assert repo.list_collection_targets(created.collection.collection_id)[0].series_identity == CHART_STOCK

    result = await service.run_job(created.job.job_id)

    assert result.state.value == "SUCCEEDED", result.last_error
    metadata = backfill.requests[0].metadata
    assert metadata["series_identity"] == CHART_STOCK.to_dict()
    assert metadata["requires_trusted_finality"] is True
    # The seal needs every calendar bar, so the repair verifies exactly and
    # retries gaps instead of trusting the provider's sparse history.
    assert "history_verification" not in metadata
    chart_rows = klines_repo.query_klines(
        AAPL, "1d", exchange="twelvedata", market_type="stock", series_identity=CHART_STOCK,
    )
    assert [row["open_time"] for row in chart_rows] == list(range(FIRST_DAY, LAST_DAY + 1, DAY))
    assert klines_repo.query_klines(AAPL, "1d", exchange="twelvedata", market_type="stock") == []
    target = repo.list_job_targets(created.job.job_id)[0]
    assert target.sealed_end_open_ms == LAST_DAY
    assert target.verified_rows == 5


def test_a_plan_target_without_a_series_is_refused(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = ManualHistoryService(repository=repo, data_manager=dm, enabled=True)
    plan = _stock_plan()
    del plan["targets"][0]["series_identity"]
    with pytest.raises(ValueError, match=PlanErrorCode.SERIES_IDENTITY_UNRESOLVED):
        service.create_from_plan(plan, idempotency_key="no-series")
    assert repo.list_jobs() == ()


def _planner(**kwargs) -> ManualHistoryPlanner:
    defaults = dict(
        clock_ms=lambda: _ms("2026-12-06T00:00:00"),
        archive_enabled=False,
        disk_snapshot=lambda: {"free_bytes": 10**12, "physical_size_bytes": 0},
        get_bounds=lambda *args, **kwargs: {"total_count": 0},
    )
    defaults.update(kwargs)
    return ManualHistoryPlanner(**defaults)


@pytest.mark.parametrize("market_type", ["stock", "etf", "forex", "index", "commodity"])
def test_session_markets_are_refused_with_their_own_reason(market_type) -> None:
    def resolve(*_args):
        raise AssertionError("an unsupported market never reaches identity resolution")

    plan = _planner(resolve_series_identities=resolve).plan(
        exchange="twelvedata", market_type=market_type, symbols=[AAPL], intervals=["1d"],
        start_ms=_ms("2026-11-01T00:00:00"),
    )
    assert plan["can_start"] is False
    assert plan["blocking_reasons"] == [PlanErrorCode.MARKET_TYPE_UNSUPPORTED]
    assert plan["targets"] == []


def test_unresolved_series_is_refused() -> None:
    plan = _planner(resolve_series_identities=lambda exchange, market, symbols: {}).plan(
        exchange="binance", market_type="spot", symbols=["BTCUSDT"], intervals=["1h"],
        start_ms=_ms("2026-11-01T00:00:00"),
    )
    assert plan["can_start"] is False
    assert plan["blocking_reasons"] == [PlanErrorCode.SERIES_IDENTITY_UNRESOLVED]
    assert plan["targets"][0]["error"] == PlanErrorCode.SERIES_IDENTITY_UNRESOLVED
    assert plan["targets"][0]["series_identity"] is None


def _gate_inverse_row(**overrides) -> dict:
    return {
        "symbol": "BTC/USD:BTC", "exchange": "gate", "marketType": "swap.inverse",
        **GATE_INVERSE_CONTRACTS.to_camel_dict(), **overrides,
    }


def test_gate_inverse_download_plans_the_catalog_series() -> None:
    bounds_calls = []

    def bounds(*args, **kwargs):
        bounds_calls.append(kwargs)
        return {"total_count": 0}

    def resolve(exchange, market_type, symbols):
        return resolve_catalog_series_identities(
            exchange, market_type, symbols,
            lookup=lambda *_: _gate_inverse_row(),
            market_rows=lambda *_: [_gate_inverse_row()],
        )

    kwargs = dict(exchange="gate", market_type="swap.inverse", symbols=["BTC/USD:BTC"],
                  intervals=["5m"], start_ms=_ms("2026-12-04T00:00:00"))
    plan = _planner(resolve_series_identities=resolve, get_bounds=bounds).plan(**kwargs)
    assert plan["can_start"] is True, plan["blocking_reasons"]
    assert plan["targets"][0]["series_identity"] == GATE_INVERSE_CONTRACTS.to_dict()
    assert bounds_calls[0]["series_identity"] == GATE_INVERSE_CONTRACTS

    # The chart's Gate inverse 5m series needs contract counts; the exchange's
    # own series has no history route there and is refused, not downloaded.
    own = _planner(
        resolve_series_identities=lambda exchange, market, symbols: {
            symbol: KlineSeriesIdentity.for_exchange(exchange) for symbol in symbols
        },
    ).plan(**kwargs)
    assert own["blocking_reasons"] == [PlanErrorCode.SERIES_IDENTITY_UNSUPPORTED]
    assert own["plan_hash"] != plan["plan_hash"]


def test_catalog_resolution_never_assumes_the_exchange_series() -> None:
    own = KlineSeriesIdentity.for_exchange("binance")
    own_row = {"symbol": "ETHUSDT", **own.to_camel_dict()}

    def resolve(lookup, rows, exchange="binance"):
        return resolve_catalog_series_identities(
            exchange, "spot", ["BTCUSDT"], lookup=lookup, market_rows=lambda *_: rows,
        )["BTCUSDT"]

    # A symbol's own row names its series.
    assert resolve(lambda *_: {"symbol": "BTCUSDT", **own.to_camel_dict()}, []) == own
    # A malformed row is unresolved, not the exchange's own series.
    assert resolve(lambda *_: {"symbol": "BTCUSDT", "volumeSemantics": 5}, [own_row]) is None
    # A symbol missing from a loaded catalog that lists only the exchange's
    # own series has no other series it could be.
    assert resolve(lambda *_: None, [own_row]) == own
    # No catalog loaded, or a market that lists other series: unresolved.
    assert resolve(lambda *_: None, []) is None
    assert resolve(lambda *_: None, [_gate_inverse_row()], exchange="gate") is None
    # An exchange id no series can have is unresolved, not an error.
    assert resolve(lambda *_: None, [own_row], exchange="x" * 65) is None


def test_oversized_exchange_is_a_blocked_plan_not_an_error() -> None:
    plan = _planner().plan(
        exchange="x" * 65, market_type="spot", symbols=["BTCUSDT"], intervals=["1h"],
        start_ms=_ms("2026-11-01T00:00:00"),
    )
    assert plan["can_start"] is False
    assert plan["targets"][0]["error"] == PlanErrorCode.INTERVAL_UNROUTABLE


def test_identity_column_is_added_to_existing_targets(tmp_path) -> None:
    db_path = tmp_path / "klines.db"
    with sqlite3.connect(db_path) as conn:
        # A database written before identities: no series_identity_json column.
        conn.executescript(MANUAL_HISTORY_SCHEMA_SQL.replace("    series_identity_json TEXT,\n", ""))
        conn.execute(
            "INSERT INTO manual_history_collections VALUES ('col', 'binance', 'spot', 0, 'ACTIVE', 1, 1, NULL, 0)"
        )
        conn.execute(
            "INSERT INTO manual_history_collection_targets (collection_id, exchange, market_type, symbol,"
            " requested_interval, canonical_interval, route_kind, source_interval, effective_start_ms,"
            " status, updated_at_ms) VALUES ('col', 'binance', 'spot', 'BTCUSDT', '1m', '1m', 'NATIVE',"
            " '1m', 0, 'READY', 1)"
        )
    repo = ManualHistoryRepository(db_path)
    repo.init_storage()
    (target,) = repo.list_collection_targets("col")
    # NULL is the exchange's own series, which is what this target was written as.
    assert target.series_identity is None

    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE manual_history_collection_targets SET series_identity_json = '{\"venue\": 1}'")
    with pytest.raises(ManualHistoryError, match="series_identity_json"):
        repo.list_collection_targets("col")


def test_identity_column_migration_is_idempotent(tmp_path) -> None:
    with sqlite3.connect(tmp_path / "klines.db") as conn:
        init_manual_history_storage(conn)
        init_manual_history_storage(conn)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(manual_history_collection_targets)")]
    assert columns.count("series_identity_json") == 1


@pytest.mark.anyio
async def test_plan_loads_the_symbol_catalog_only_for_served_markets(monkeypatch) -> None:
    from app.api.v1 import manual_history as api
    from app.exchanges import symbol_catalog

    loads = []

    async def ensure(exchange, market_type):
        loads.append((exchange, market_type))
        if exchange == "offline":
            raise symbol_catalog.SymbolCatalogError(
                "symbol_catalog_unavailable", "down", retryable=True, retry_after_seconds=1,
            )
        if exchange == "broken":
            raise symbol_catalog.SymbolCatalogError("provider_symbol_search_unavailable", "bad")

    monkeypatch.setattr(symbol_catalog, "ensure_catalog", ensure)
    monkeypatch.setattr(
        symbol_catalog, "catalog_lists_market", lambda exchange, market: exchange != "unlisted",
    )

    def body(exchange, market_type):
        return api.ManualHistoryPlanRequest(
            exchange=exchange, market_type=market_type, symbols=["X"], intervals=["1d"], start_ms=0,
        )

    await api._load_symbol_catalog(body("Binance", "perp"))
    await api._load_symbol_catalog(body("twelvedata", "stock"))
    # A catalog that has not loaded yet is a retryable error, as in symbol search.
    with pytest.raises(HTTPException) as raised:
        await api._load_symbol_catalog(body("offline", "spot"))
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "symbol_catalog_unavailable"
    assert raised.value.headers == {"Retry-After": "1"}
    # Any other catalog failure leaves the symbols unresolved: the plan refuses them.
    await api._load_symbol_catalog(body("broken", "spot"))
    # An exchange market with no catalog: nothing to load, the planner refuses it.
    await api._load_symbol_catalog(body("unlisted", "option"))
    assert loads == [("binance", "futures"), ("offline", "spot"), ("broken", "spot")]


def test_catalog_lists_only_advertised_exchange_markets() -> None:
    from app.exchanges.symbol_catalog import catalog_lists_market

    assert catalog_lists_market("binance", "spot") is True
    assert catalog_lists_market("binance", "option") is False
    assert catalog_lists_market("no-such-exchange", "spot") is False


def test_exact_history_repairs_never_share_a_sparse_repair() -> None:
    from app.data_engine.data_manager.backfill_contracts import (
        RepairRequest,
        series_identity_repair_metadata,
    )
    from app.data_engine.data_manager.backfill_scheduler import BackfillScheduler

    def repair(**options):
        return RepairRequest(
            symbol="BTC/USD:BTC", interval="5m", start_ms=0, end_ms=3_600_000,
            exchange="gate", market_type="swap.inverse",
            metadata=series_identity_repair_metadata("gate", GATE_INVERSE_CONTRACTS, **options),
        )

    chart, download, other_download = repair(), repair(exact_history=True), repair(exact_history=True)
    assert chart.metadata["history_verification"] == "provider_authoritative_sparse"
    assert "history_verification" not in download.metadata
    assert chart.series_key == download.series_key
    # A Workbench download never runs under, or absorbs, a sparse chart repair.
    assert not BackfillScheduler._can_coalesce(chart, download)
    assert not BackfillScheduler._can_coalesce(download, chart)
    assert not BackfillScheduler._should_merge(chart, download)
    assert BackfillScheduler._can_coalesce(download, other_download)
    # The exchange's own series carries no identity metadata either way.
    assert series_identity_repair_metadata("gate", None, exact_history=True) == {}


def test_capabilities_list_only_served_market_types() -> None:
    from app.api.v1.manual_history import manual_history_capabilities_payload

    served = manual_history_capabilities_payload()["market_types"]
    assert {"spot", "futures", "swap.linear", "swap.inverse", "option"} <= set(served)
    assert not {"stock", "etf", "forex", "index", "commodity"} & set(served)



def test_legacy_swap_plans_the_venue_perpetual_market() -> None:
    from app.data_engine.manual_history.identity import catalog_market_type

    asked = []

    def resolve(exchange, market_type, symbols):
        asked.append(market_type)
        return {symbol: KlineSeriesIdentity.for_exchange(exchange) for symbol in symbols}

    # OKX has no "swap" market: "swap" is the legacy name of its perpetuals,
    # as the interval resolver reads it. The plan, its catalog lookup, the
    # fetch and the stored rows all use "futures", where the chart reads.
    plan = _planner(resolve_series_identities=resolve).plan(
        exchange="okx", market_type="swap", symbols=["BTC-USDT-SWAP"], intervals=["1m"],
        start_ms=_ms("2026-12-05T00:00:00"),
    )
    assert plan["can_start"] is True, plan["blocking_reasons"]
    assert plan["selection"]["market_type"] == "futures"
    assert asked == ["futures"]
    # A venue that declares its own market keeps it.
    assert catalog_market_type("gate", "swap.linear") == "swap.linear"
    assert catalog_market_type("binance", "spot") == "spot"
