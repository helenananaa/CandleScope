"""History availability planning for non-default series identities (ADR-DATA-002 §7.6).

The query engine skipped availability planning for every identity but the
exchange's legacy default. Learned boundaries were then read under a key
without the identity while backfill wrote them under a key with it, so
planning a stock series could have applied the edge the exchange's default
series of the same symbol had learned. Skipping planning avoided that, but
an Alpaca chart scrolled left past 2016-01-04 then stayed "pending" forever:
``available_from_ms`` never applied. Query, backfill and policy resolution
now build one key that includes a non-default identity.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.data_engine.data_manager.backfill_contracts import RepairRequest
from app.data_engine.data_manager.backfill_history import BackfillHistoryPlanner
from app.data_engine.data_manager.cache import BarCache
from app.data_engine.data_manager.models import SeriesKey
from app.data_engine.data_manager.query import QueryEngine
from app.data_engine.history import (
    BoundaryReason,
    BoundarySide,
    BoundaryState,
    ExchangeHistoryPolicyResolver,
    HistoryAvailabilityService,
    HistorySeriesKey,
    get_history_calendar_registry,
)
from app.data_engine.history.repository import HistoryBoundaryRepository
from app.data_engine.series_identity import KlineSeriesIdentity
from app.exchanges import bootstrap_default_adapters
from app.exchanges.plugins.alpaca.identity import identity_for_venue
from app.exchanges.plugins.alpaca.timeline import HISTORY_START_MS

STOCK = identity_for_venue("xnas")


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


class _EmptyStorage:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def fetch_before(self, *args, **kwargs):
        self.calls.append(kwargs)
        return []

    def query_time_range(self, *args, **kwargs):
        self.calls.append(kwargs)
        return []

    def query_bars(self, *args, **kwargs):
        self.calls.append(kwargs)
        return []


def _policy(tmp_path, metadata=None) -> ExchangeHistoryPolicyResolver:
    bootstrap_default_adapters()
    service = HistoryAvailabilityService(
        calendars=get_history_calendar_registry(),
        boundaries=HistoryBoundaryRepository(tmp_path / "klines.db"),
    )
    return ExchangeHistoryPolicyResolver(service, symbol_lookup=lambda *_: metadata)


@pytest.fixture
def policy(tmp_path) -> ExchangeHistoryPolicyResolver:
    return _policy(tmp_path)


def _engine(policy, storage, triggered) -> QueryEngine:
    return QueryEngine(
        cache=BarCache(),
        storage=storage,  # type: ignore[arg-type]
        backfill_trigger=lambda *args: triggered.append(args),
        history_policy=policy,  # type: ignore[arg-type]
    )


def _repair(identity: KlineSeriesIdentity | None, start: str, end: str) -> RepairRequest:
    return RepairRequest(
        "AAPL", "1d", _ms(start), _ms(end), exchange="alpaca", market_type="stock",
        metadata={"series_identity": identity.to_dict()} if identity is not None else {},
    )


def _learn_left_edge(policy, key: HistorySeriesKey, value_ms: int) -> None:
    revision = policy.resolve(key).availability.revision
    policy.service.record_boundary(
        key, BoundarySide.LEFT, value_ms=value_ms,
        reason=BoundaryReason.SOURCE_EXHAUSTED, state=BoundaryState.CONFIRMED,
        revision=revision,
    )


def test_query_and_backfill_build_the_same_boundary_key() -> None:
    default_key = HistorySeriesKey.for_kline(
        exchange="alpaca", market_type="stock", symbol="AAPL", interval="1d",
    )
    explicit_default = HistorySeriesKey.for_kline(
        exchange="alpaca", market_type="stock", symbol="AAPL", interval="1d",
        identity=KlineSeriesIdentity.for_exchange("alpaca"),
    )
    stock_key = HistorySeriesKey.for_kline(
        exchange="alpaca", market_type="stock", symbol="AAPL", interval="1d", identity=STOCK,
    )

    # The default series keeps the key its learned boundaries already use.
    assert default_key.params_hash == "" and explicit_default == default_key
    assert stock_key.params_hash and stock_key != default_key
    query_key = QueryEngine._history_series_key(
        SeriesKey("AAPL", "1d", exchange="alpaca", market_type="stock", **STOCK.to_dict()),
    )
    assert query_key == stock_key
    assert BackfillHistoryPlanner.series_key(_repair(STOCK, "2020-01-02", "2020-01-03")) == stock_key
    assert BackfillHistoryPlanner.series_key(
        _repair(KlineSeriesIdentity.for_exchange("alpaca"), "2020-01-02", "2020-01-03"),
    ) == default_key


def test_alpaca_chart_scrolled_before_2016_is_exhausted_not_pending(policy) -> None:
    storage, triggered = _EmptyStorage(), []
    result = _engine(policy, storage, triggered).query_before(
        "AAPL", "1d", before_ms=_ms("2016-01-04"), limit=50,
        exchange="alpaca", market_type="stock", series_identity=STOCK,
    )

    assert triggered == []
    assert result.missing_ranges == []
    assert result.history_state == "exhausted"
    assert result.has_more is False
    assert result.terminal_reason == BoundaryReason.UPSTREAM_START.value
    assert result.earliest_available_ms == HISTORY_START_MS


def test_alpaca_page_across_2016_only_repairs_from_the_first_session(policy) -> None:
    storage, triggered = _EmptyStorage(), []
    result = _engine(policy, storage, triggered).query_before(
        "AAPL", "1d", before_ms=_ms("2016-01-15"), limit=50,
        exchange="alpaca", market_type="stock", series_identity=STOCK,
    )

    assert result.history_state == "pending"
    assert [(item.start_ms, item.end_ms) for item in result.missing_ranges] == [
        (_ms("2016-01-04"), _ms("2016-01-14")),
    ]
    assert triggered and all(args[2] >= _ms("2016-01-04") for args in triggered)


def test_stock_series_plans_with_its_own_learned_edge_only(policy) -> None:
    default_key = HistorySeriesKey.for_kline(
        exchange="alpaca", market_type="stock", symbol="AAPL", interval="1d",
    )
    stock_key = HistorySeriesKey.for_kline(
        exchange="alpaca", market_type="stock", symbol="AAPL", interval="1d", identity=STOCK,
    )
    stock = SeriesKey("AAPL", "1d", exchange="alpaca", market_type="stock", **STOCK.to_dict())
    engine = _engine(policy, _EmptyStorage(), [])
    backfill = BackfillHistoryPlanner(
        policy.service,
        # The runtime's resolver (app/data_engine/runtime.py).
        lambda repair: policy.resolve(BackfillHistoryPlanner.series_key(repair)),
    )
    start, end = _ms("2019-06-03"), _ms("2019-06-28")

    # An edge the default series of the same symbol learned is not the stock series' edge.
    _learn_left_edge(policy, default_key, _ms("2020-01-02"))
    plan, _ = engine._plan_history_range(stock, start, end)
    assert plan.has_fetch_work and plan.fetch_ranges[0].start_ms == start
    plan, _ = backfill.plan(_repair(STOCK, "2019-06-03", "2019-06-28"))
    assert plan.has_fetch_work and plan.fetch_ranges[0].start_ms == start

    # Its own learned edge applies to the query and to backfill alike.
    _learn_left_edge(policy, stock_key, _ms("2020-01-02"))
    plan, _ = engine._plan_history_range(stock, start, end)
    assert plan.terminal and not plan.has_fetch_work
    plan, _ = backfill.plan(_repair(STOCK, "2019-06-03", "2019-06-28"))
    assert plan.terminal and not plan.has_fetch_work


def test_default_series_keeps_reading_its_existing_learned_edge(policy) -> None:
    key = HistorySeriesKey.for_kline(
        exchange="binance", market_type="spot", symbol="BTCUSDT", interval="1d",
    )
    _learn_left_edge(policy, key, _ms("2020-01-02"))
    engine = _engine(policy, _EmptyStorage(), [])
    plan, _ = engine._plan_history_range(
        SeriesKey("BTCUSDT", "1d", exchange="binance", market_type="spot"),
        _ms("2019-06-03"), _ms("2019-06-28"),
    )

    assert plan.terminal and not plan.has_fetch_work


DELISTED_AT = _ms("2020-06-15T20:00:00")


def test_page_after_a_delisting_pages_back_from_the_last_bar(tmp_path) -> None:
    """A right bound must not end left pagination (a v2 provider row may carry delistedAtMs)."""
    storage, triggered = _EmptyStorage(), []
    engine = _engine(_policy(tmp_path, {"delistedAtMs": DELISTED_AT}), storage, triggered)
    result = engine.query_before(
        "AAPL", "1d", before_ms=_ms("2021-01-04"), limit=5,
        exchange="alpaca", market_type="stock", series_identity=STOCK,
    )

    assert result.history_state == "pending" and result.has_more is True
    assert [(item.start_ms, item.end_ms) for item in result.missing_ranges] == [
        (_ms("2020-06-09"), _ms("2020-06-15")),
    ]
    assert triggered


def test_cold_latest_page_of_a_delisted_series_ends_at_its_last_bar(tmp_path) -> None:
    storage, triggered = _EmptyStorage(), []
    engine = _engine(_policy(tmp_path, {"delistedAtMs": DELISTED_AT}), storage, triggered)
    result = engine.query(
        "AAPL", "1d", limit=5, exchange="alpaca", market_type="stock", series_identity=STOCK,
    )

    assert result.history_state == "pending"
    assert [(item.start_ms, item.end_ms) for item in result.missing_ranges] == [
        (_ms("2020-06-09"), _ms("2020-06-15")),
    ]
    assert triggered
