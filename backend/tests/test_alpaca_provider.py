"""Built-in Alpaca US-equity history (ADR-DATA-002 §7.6, D7a1)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI

from app.data_engine.backfill.fetcher import HistoricalFetcher
from app.data_engine.backfill.models import BackfillTask, FetchedBar
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import (
    DataSource,
    RawMessage,
    StreamDescriptor,
    StreamType,
    TransportRequest,
)
from app.data_sources import credentials as credentials_module
from app.data_sources.api import router
from app.exchanges.catalog_http import CatalogHttpError
from app.exchanges.plugins.alpaca import adapter as adapter_module
from app.exchanges.plugins.alpaca import credential_check as check_module
from app.exchanges.plugins.alpaca import protocol as protocol_module
from app.exchanges.plugins.alpaca.adapter import AlpacaConfigurationError, AlpacaExchangeAdapter
from app.exchanges.plugins.alpaca.credential_check import AlpacaCheckError, check_alpaca_key
from app.exchanges.plugins.alpaca.identity import identity_for_venue
from app.exchanges.plugins.alpaca.normalizer import AlpacaNormalizer
from app.exchanges.plugins.alpaca.plugin import AlpacaPlugin
from app.exchanges.plugins.alpaca.protocol import AlpacaExchangeProtocol
from app.exchanges.plugins.alpaca.symbols import parse_assets_payload
from app.exchanges.plugins.alpaca.timeline import SIP_DELAY_MS
from app.exchanges.rate_limits import HistoricalRequest
from app.plugin_security_v2.management import LocalManagementGuard
from tests.test_data_source_credentials import service

KEYS = IngestionConfig(alpaca_api_key_id="AKTESTKEYID00000", alpaca_api_secret_key="server-secret-0000")
MINUTE = 60_000


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _descriptor(interval: str = "1m", symbol: str = "AAPL", *, identity=None) -> StreamDescriptor:
    return StreamDescriptor(symbol, StreamType.KLINE, interval=interval, exchange="alpaca", market_type="stock",
                            series_identity=identity or identity_for_venue("xnas"))


def _request(interval: str, start: str | None, end: str | None, *, limit: int = 20_000) -> TransportRequest:
    return TransportRequest(
        descriptor=_descriptor(interval),
        limit=limit,
        start_ms=_ms(start) if start else None,
        end_ms=_ms(end) if end else None,
        history=True,
    )


def _now(monkeypatch, value: str) -> None:
    monkeypatch.setattr(protocol_module.time, "time", lambda: _ms(value) / 1000)


def _bar(t: str, **fields) -> dict:
    return {"t": t, "o": 10.0, "h": 11.0, "l": 9.0, "c": 10.5, "v": 1200, "n": 30, "vw": 10.2, **fields}


def _parse(interval: str, row: dict, received: str):
    return AlpacaNormalizer(KEYS, _descriptor(interval)).parse(RawMessage(
        payload=row, source=DataSource.HTTP_BACKFILL, stream_type=StreamType.KLINE,
        received_at_ms=_ms(received),
    ))


# ── Keys ─────────────────────────────────────────────────────


def test_requests_fail_closed_without_both_keys_and_snapshots_redact_them() -> None:
    protocol = AlpacaExchangeProtocol()
    for config in (IngestionConfig(), IngestionConfig(alpaca_api_key_id="AKTESTKEYID00000")):
        with pytest.raises(AlpacaConfigurationError, match="INGESTION_ALPACA_API_SECRET_KEY"):
            protocol.rest_request(_request("1d", "2025-01-02T00:00:00", "2025-01-31T00:00:00"), config)

    snapshot = KEYS.snapshot()
    assert snapshot["alpaca_api_key_id"] == "***" and snapshot["alpaca_api_secret_key"] == "***"
    assert "server-secret" not in repr(KEYS)


# ── Requests ─────────────────────────────────────────────────


def test_bars_request_is_header_authenticated_raw_sip_and_newest_first(monkeypatch) -> None:
    _now(monkeypatch, "2025-06-02T20:00:00")
    spec = AlpacaExchangeProtocol().rest_request(
        _request("1m", "2025-05-01T13:30:00", "2025-05-30T20:00:00"),
        IngestionConfig(
            alpaca_api_key_id="AKTESTKEYID00000",
            alpaca_api_secret_key="server-secret-0000",
            alpaca_data_http_base_urls=["https://data.example/"],
        ),
    )

    assert spec.base_urls == ["https://data.example/"]
    assert spec.path == "/v2/stocks/bars"
    assert spec.headers == {
        "APCA-API-KEY-ID": "AKTESTKEYID00000",
        "APCA-API-SECRET-KEY": "server-secret-0000",
        "Accept-Encoding": "gzip, deflate",
    }
    assert spec.params == {
        "symbols": "AAPL",
        "timeframe": "1Min",
        "start": "2025-05-01T13:30:00.000Z",
        "end": "2025-05-30T20:00:00.000Z",
        "limit": 10_000,
        "feed": "sip",
        "adjustment": "raw",
        "sort": "desc",
    }


def test_requests_stop_at_the_last_final_bar(monkeypatch) -> None:
    protocol = AlpacaExchangeProtocol()
    _now(monkeypatch, "2025-06-02T15:00:00")  # 11:00 New York

    five = protocol.rest_request(_request("5m", "2025-06-02T13:30:00", None), KEYS)
    # Bars must have ended 16 minutes ago: the last one opens at 14:35 (10:35 New York).
    assert five.params["end"] == "2025-06-02T14:35:00.000Z"

    # Without a start the request still reaches back to the history start,
    # so the newest page is a full one.
    poll = protocol.rest_request(_request("1m", None, None, limit=5), KEYS)
    assert poll.params["start"] == "2016-01-01T00:00:00.000Z"
    assert poll.params["end"] == "2025-06-02T14:43:00.000Z"
    assert poll.params["limit"] == 5

    with pytest.raises(ValueError, match="no readable Alpaca bar"):
        protocol.rest_request(_request("1m", "2025-06-02T14:50:00", None), KEYS)


def test_daily_requests_map_utc_date_labels_to_new_york_midnights(monkeypatch) -> None:
    protocol = AlpacaExchangeProtocol()
    _now(monkeypatch, "2025-06-10T12:00:00")
    spec = protocol.rest_request(_request("1d", "2025-01-02T00:00:00", "2025-03-31T00:00:00"), KEYS)
    # EST in January, EDT in March.
    assert (spec.params["start"], spec.params["end"]) == (
        "2025-01-02T05:00:00.000Z", "2025-03-31T04:00:00.000Z",
    )

    # A start inside a date begins with the next date's bar.
    spec = protocol.rest_request(_request("1d", "2025-01-02T00:00:01", "2025-01-10T00:00:00"), KEYS)
    assert spec.params["start"] == "2025-01-03T05:00:00.000Z"

    # On 2025-06-10 a daily bar is final through 2025-06-09 (it takes
    # extended-hours volume until 20:00 New York).
    spec = protocol.rest_request(_request("1d", "2025-06-01T00:00:00", None), KEYS)
    assert spec.params["end"] == "2025-06-09T04:00:00.000Z"
    with pytest.raises(ValueError, match="no readable Alpaca bar"):
        protocol.rest_request(_request("1d", "2025-06-10T00:00:00", None), KEYS)


def test_requests_need_the_catalog_stock_identity(monkeypatch) -> None:
    """Without it the bars would be stored under the exchange's default (crypto) series."""
    from dataclasses import replace

    from app.data_engine.series_identity import KlineSeriesIdentity

    _now(monkeypatch, "2025-06-10T12:00:00")
    protocol = AlpacaExchangeProtocol()
    for identity in (None, KlineSeriesIdentity.for_exchange("alpaca"),
                     replace(identity_for_venue("xnas"), price_adjustment="split")):
        request = _request("1d", "2025-01-02T00:00:00", "2025-01-31T00:00:00")
        request.descriptor = replace(request.descriptor, series_identity=identity)
        with pytest.raises(ValueError, match="stock series identity"):
            protocol.rest_request(request, KEYS)


def test_extract_keeps_regular_session_rows_of_the_requested_symbol() -> None:
    protocol = AlpacaExchangeProtocol()
    payload = {"bars": {
        "AAPL": [
            _bar("2025-11-28T19:59:00Z"),  # after the 13:00 early close
            _bar("2025-11-28T17:59:00Z"),  # 12:59 New York, the last regular minute
            _bar("2025-11-28T14:30:00Z"),  # the open
            _bar("2025-11-28T14:29:00Z"),  # pre-market
            _bar("2025-11-27T15:00:00Z"),  # Thanksgiving
        ],
        "MSFT": [_bar("2025-11-28T15:00:00Z")],
    }, "next_page_token": None}

    rows = protocol.extract_http_rows(payload, _descriptor("1m"))
    assert [row["t"] for row in rows] == ["2025-11-28T17:59:00Z", "2025-11-28T14:30:00Z"]

    thirty = {"bars": {"AAPL": [_bar("2025-06-02T14:00:00Z"), _bar("2025-06-02T13:30:00Z"),
                                _bar("2025-06-02T13:00:00Z")]}}
    assert [row["t"] for row in protocol.extract_http_rows(thirty, _descriptor("30m"))] == [
        "2025-06-02T14:00:00Z", "2025-06-02T13:30:00Z",
    ]

    assert protocol.extract_http_rows({"bars": {}, "next_page_token": None}, _descriptor()) == []
    assert protocol.extract_http_rows({"bars": None}, _descriptor()) == []
    for malformed in ([], {"message": "upstream unavailable"}, {"bars": []}, {"bars": {"AAPL": {}}},
                      {"bars": {"AAPL": ["row"]}}):
        with pytest.raises(ValueError):
            protocol.extract_http_rows(malformed, _descriptor())


def test_extract_daily_rows_need_new_york_midnight_on_a_trading_date() -> None:
    protocol = AlpacaExchangeProtocol()
    rows = protocol.extract_http_rows(
        {"bars": {"AAPL": [_bar("2025-11-28T05:00:00Z"), _bar("2025-11-27T05:00:00Z")]}},
        _descriptor("1d"),
    )
    assert [row["t"] for row in rows] == ["2025-11-28T05:00:00Z"]
    with pytest.raises(ValueError, match="New York midnight"):
        protocol.extract_http_rows({"bars": {"AAPL": [_bar("2025-11-28T00:00:00Z")]}}, _descriptor("1d"))


# ── Normalized bars ──────────────────────────────────────────


def test_intraday_bars_close_on_the_session_grid() -> None:
    event = _parse("30m", _bar("2025-11-28T17:30:00Z"), "2025-12-01T00:00:00")
    assert event is not None
    data = event.data
    assert data["open_time"] == _ms("2025-11-28T17:30:00")
    assert data["close_time"] == _ms("2025-11-28T18:00:00") - 1  # the 13:00 early close
    assert (data["open"], data["high"], data["low"], data["close"], data["volume"]) == (10.0, 11.0, 9.0, 10.5, 1200.0)
    assert data["volume_available"] is True and data["is_closed"] is True
    assert data["provider_meta"] == {"feed": "sip", "trade_count": 30, "vwap": 10.2}
    assert event.symbol == "AAPL" and event.exchange == "alpaca"


def test_bars_are_final_only_once_the_free_plan_can_read_them() -> None:
    # A 1m bar opening at 14:30 ends at 14:31; SIP is readable 16 minutes later.
    late = _parse("1m", _bar("2025-06-02T14:30:00Z"), "2025-06-02T14:47:00")
    early = _parse("1m", _bar("2025-06-02T14:30:00Z"), "2025-06-02T14:46:59")
    assert late.data["is_closed"] is True and early.data["is_closed"] is False


def test_daily_bars_are_labelled_by_date_and_close_with_the_cash_session() -> None:
    received = "2025-12-01T05:16:00"  # Monday 00:16 New York
    event = _parse("1d", _bar("2025-11-28T05:00:00Z"), received)
    assert event.data["open_time"] == _ms("2025-11-28T00:00:00")
    assert event.data["close_time"] == _ms("2025-11-28T18:00:00") - 1  # 13:00 early close
    assert event.data["is_closed"] is True

    regular = _parse("1d", _bar("2025-06-02T04:00:00Z"), "2025-06-03T04:16:00")
    assert regular.data["open_time"] == _ms("2025-06-02T00:00:00")
    assert regular.data["close_time"] == _ms("2025-06-02T20:00:00") - 1
    assert regular.data["is_closed"] is True
    # Before the following New York midnight (plus the delay) the bar can
    # still take extended-hours volume.
    assert _parse("1d", _bar("2025-06-02T04:00:00Z"), "2025-06-03T04:15:59").data["is_closed"] is False


def test_normalizer_rejects_rows_without_prices_or_volume() -> None:
    assert _parse("1m", _bar("2025-06-02T14:30:00Z", v=None), "2025-06-03T00:00:00") is None
    assert _parse("1m", _bar("2025-06-02T14:30:00Z", c=float("nan")), "2025-06-03T00:00:00") is None
    assert _parse("1m", _bar("2025-06-02T14:30:00Z", v=-1), "2025-06-03T00:00:00") is None
    assert _parse("1m", _bar("2025-06-02T08:00:00Z"), "2025-06-03T00:00:00") is None


def test_fetched_bar_keeps_the_task_series_identity() -> None:
    identity = identity_for_venue("xnas")
    task = BackfillTask(
        symbol="AAPL", interval="1d", start_ms=_ms("2025-06-02T00:00:00"), end_ms=_ms("2025-06-02T00:00:00"),
        exchange="alpaca", market_type="stock", metadata={"series_identity": identity.to_dict()},
    )
    event = _parse("1d", _bar("2025-06-02T04:00:00Z"), "2025-06-04T00:00:00")
    bar = HistoricalFetcher._event_to_bar(event, task)
    assert bar is not None and bar.series_identity == identity


# ── Pagination ───────────────────────────────────────────────


def _task(interval: str, start: str, end: str | None) -> BackfillTask:
    return BackfillTask(symbol="AAPL", interval=interval, start_ms=_ms(start),
                        end_ms=_ms(end) if end else None, exchange="alpaca", market_type="stock")


def test_pagination_ends_at_the_last_final_bar_and_moves_backward() -> None:
    policy = AlpacaPlugin().pagination_policy(KEYS)
    now = _ms("2025-06-02T15:00:00")
    task = _task("1m", "2025-05-01T13:30:00", "2025-06-02T15:00:00")

    first = policy.first_request(task, batch_size=10_000, now_ms=now)
    assert first.start_ms == task.start_ms
    assert first.end_ms == now - SIP_DELAY_MS - MINUTE

    oldest = FetchedBar(symbol="AAPL", interval="1m", open_time=_ms("2025-05-20T13:30:00"),
                        close_time=_ms("2025-05-20T13:31:00") - 1, open=1, high=1, low=1, close=1,
                        volume=1, exchange="alpaca", market_type="stock")
    second = policy.next_request(task, first, [oldest], batch_size=10_000)
    assert (second.start_ms, second.end_ms) == (task.start_ms, oldest.open_time - 1)

    # Nothing readable yet in range, or the range ends before Alpaca's
    # history starts: no request at all.
    assert policy.first_request(_task("1d", "2015-06-01T00:00:00", "2015-12-31T00:00:00"),
                                batch_size=10, now_ms=now) is None
    assert policy.first_request(_task("1m", "2025-06-02T14:50:00", None), batch_size=10, now_ms=now) is None
    assert policy.first_request(_task("1d", "2025-06-02T00:00:00", None), batch_size=10, now_ms=now) is None
    daily = policy.first_request(_task("1d", "2025-05-01T00:00:00", None), batch_size=10, now_ms=now)
    assert daily.end_ms == _ms("2025-05-30T00:00:00")  # Friday; Monday's bar is still open


def test_host_right_edges_stop_at_the_readable_bar() -> None:
    """Window selection, gap planning and repairs use the same edge as the requests."""
    from app.api.v1.klines import _last_closed_open_ms
    from app.data_engine.history import HistoryAvailability, HistoryRequest, HistoryRequestPlanner, HistorySeriesKey
    from app.data_engine.history.calendar import latest_closed_expected_open_ms
    from app.data_engine.history.us_equity_calendar import UsEquityCalendar
    from app.exchanges.plugins.alpaca.timeline import ALPACA_CALENDAR_ID, calendar

    alpaca = calendar()
    now = _ms("2025-06-02T15:00:00")  # 11:00 New York
    assert latest_closed_expected_open_ms(UsEquityCalendar(calendar_id="test.xnys"), now, "1m") == _ms("2025-06-02T14:59:00")
    assert latest_closed_expected_open_ms(alpaca, now, "1m") == _ms("2025-06-02T14:43:00")
    assert _last_closed_open_ms("1m", now, alpaca) == _ms("2025-06-02T14:43:00")
    assert latest_closed_expected_open_ms(alpaca, now, "1d") == _ms("2025-05-30T00:00:00")
    assert latest_closed_expected_open_ms(alpaca, _ms("2025-06-03T04:16:00"), "1d") == _ms("2025-06-02T00:00:00")

    plan = HistoryRequestPlanner(alpaca).plan(
        HistoryRequest(HistorySeriesKey("alpaca", "stock", "AAPL", "kline", "1m"), "1m",
                       _ms("2025-06-02T14:30:00"), now),
        HistoryAvailability(calendar_id=ALPACA_CALENDAR_ID),
        now_ms=now,
    )
    assert plan.fetch_ranges[-1].end_ms == _ms("2025-06-02T14:43:00")


# ── Built intervals (D7a3) ───────────────────────────────────


def _page(*rows: dict, token: str | None = None) -> dict:
    return {"bars": {"AAPL": list(rows)}, "next_page_token": token}


def test_built_intervals_request_whole_buckets_of_their_base_bars(monkeypatch) -> None:
    protocol = AlpacaExchangeProtocol()
    _now(monkeypatch, "2025-06-10T12:00:00")

    hourly = protocol.rest_request(_request("1h", "2025-06-02T13:30:00", "2025-06-02T20:00:00", limit=5), KEYS)
    # The last 1h bar of the session opens at 15:30 New York and ends at the close.
    assert (hourly.params["timeframe"], hourly.params["start"], hourly.params["end"]) == (
        "30Min", "2025-06-02T13:30:00.000Z", "2025-06-02T19:59:59.999Z",
    )
    # Always a full page of base bars, whatever the host's batch size.
    assert hourly.params["limit"] == 10_000
    # A start inside a bucket begins with the next bucket.
    assert protocol.rest_request(
        _request("1h", "2025-06-02T14:00:00", "2025-06-02T20:00:00"), KEYS,
    ).params["start"] == "2025-06-02T14:30:00.000Z"
    four = protocol.rest_request(_request("4h", "2025-06-02T00:00:00", "2025-06-02T23:59:00"), KEYS)
    assert (four.params["start"], four.params["end"]) == ("2025-06-02T13:30:00.000Z", "2025-06-02T19:59:59.999Z")

    monthly = protocol.rest_request(_request("1M", "2025-01-15T00:00:00", "2025-03-01T00:00:00"), KEYS)
    assert (monthly.params["timeframe"], monthly.params["start"], monthly.params["end"]) == (
        "1Day", "2025-02-01T05:00:00.000Z", "2025-03-31T04:00:00.000Z",
    )
    # The week of 2025-06-09 is still forming on 2025-06-10.
    weekly = protocol.rest_request(_request("1w", "2025-06-02T00:00:00", None), KEYS)
    assert (weekly.params["start"], weekly.params["end"]) == ("2025-06-02T04:00:00.000Z", "2025-06-08T04:00:00.000Z")
    with pytest.raises(ValueError, match="no readable Alpaca bar"):
        protocol.rest_request(_request("1w", "2025-06-09T00:00:00", None), KEYS)

    # At 11:00 New York the 10:30 bar is not over; the 9:30 bar was read 16 minutes after 10:30.
    _now(monkeypatch, "2025-06-02T15:00:00")
    assert protocol.rest_request(
        _request("1h", "2025-06-02T13:30:00", None), KEYS,
    ).params["end"] == "2025-06-02T14:29:59.999Z"


def test_hourly_bars_are_built_on_the_session_grid() -> None:
    rows = AlpacaExchangeProtocol().extract_http_rows(_page(
        _bar("2025-06-02T20:00:00Z"),  # 16:00 New York: after the close
        _bar("2025-06-02T19:30:00Z", o=12.0, h=12.5, l=11.5, c=12.2, v=300, n=10, vw=12.1),
        _bar("2025-06-02T14:30:00Z"),  # 10:30; no trades in the 11:00 bar
        _bar("2025-06-02T14:00:00Z", o=10.4, h=10.9, l=10.1, c=10.6, v=500, n=20, vw=10.5),
        _bar("2025-06-02T13:30:00Z", o=10.0, h=10.8, l=9.8, c=10.4, v=1000, n=40, vw=10.3),
        _bar("2025-06-02T13:00:00Z"),  # 9:00: before the open
    ), _descriptor("1h"))
    assert [row["open_ms"] for row in rows] == [
        _ms("2025-06-02T19:30:00"), _ms("2025-06-02T14:30:00"), _ms("2025-06-02T13:30:00"),
    ]
    first = rows[-1]
    assert {key: first[key] for key in ("o", "h", "l", "c", "v", "n")} == {
        "o": 10.0, "h": 10.9, "l": 9.8, "c": 10.6, "v": 1500, "n": 60,
    }
    assert first["vw"] == pytest.approx((10.3 * 1000 + 10.5 * 500) / 1500)

    event = _parse("1h", first, "2025-06-03T00:00:00")
    assert (event.data["open_time"], event.data["close_time"]) == (
        _ms("2025-06-02T13:30:00"), _ms("2025-06-02T14:30:00") - 1,
    )
    assert event.data["provider_meta"]["built_from"] == "30m"
    # The last bar of the session ends at the close, and is read 16 minutes later.
    last = _parse("1h", rows[0], "2025-06-02T20:16:00")
    assert last.data["close_time"] == _ms("2025-06-02T20:00:00") - 1 and last.data["is_closed"] is True
    assert _parse("1h", rows[0], "2025-06-02T20:15:59").data["is_closed"] is False

    capabilities = AlpacaPlugin().capabilities()
    for interval, row in (("1h", first), ("1h", rows[0])):
        built = _parse(interval, row, "2025-06-03T00:00:00")
        capabilities.bar_spec("stock", interval, "history").validate(
            built.data["open_time"], built.data["close_time"],
        )


def test_four_hour_bars_stop_at_an_early_close() -> None:
    # 2025-11-28 closes at 13:00 New York (18:00 UTC).
    rows = AlpacaExchangeProtocol().extract_http_rows(_page(
        _bar("2025-11-28T18:00:00Z"),
        *(_bar(f"2025-11-28T{hour}:{minute}:00Z", h=10.0 + index)
          for index, (hour, minute) in enumerate(
              [("17", "30"), ("17", "00"), ("16", "30"), ("16", "00"), ("15", "30"), ("15", "00"), ("14", "30")]
          )),
    ), _descriptor("4h"))
    assert len(rows) == 1 and rows[0]["h"] == 16.0 and rows[0]["v"] == 7 * 1200
    event = _parse("4h", rows[0], "2025-11-28T18:16:00")
    assert (event.data["open_time"], event.data["close_time"]) == (
        _ms("2025-11-28T14:30:00"), _ms("2025-11-28T18:00:00") - 1,
    )
    assert event.data["is_closed"] is True
    AlpacaPlugin().capabilities().bar_spec("stock", "4h", "history").validate(
        event.data["open_time"], event.data["close_time"],
    )


def test_a_page_cut_short_leaves_out_its_oldest_bar_for_the_next_page() -> None:
    protocol = AlpacaExchangeProtocol()
    page = _page(
        _bar("2025-06-02T15:00:00Z"), _bar("2025-06-02T14:30:00Z"), _bar("2025-06-02T14:00:00Z"),
        token="more",
    )
    # The page begins at 10:00, so the 9:30 bucket may lack its 9:30 bar.
    rows = protocol.extract_http_rows(page, _descriptor("1h"))
    assert [row["open_ms"] for row in rows] == [_ms("2025-06-02T14:30:00")]
    # Without the token the page holds the whole range.
    page["next_page_token"] = None
    assert len(protocol.extract_http_rows(page, _descriptor("1h"))) == 2
    # A page cut before the open holds the whole 9:30 bucket.
    early = protocol.extract_http_rows(_page(
        _bar("2025-06-02T14:00:00Z"), _bar("2025-06-02T13:30:00Z"), _bar("2025-06-02T13:00:00Z"), token="more",
    ), _descriptor("1h"))
    assert [row["open_ms"] for row in early] == [_ms("2025-06-02T13:30:00")] and early[0]["v"] == 2 * 1200

    # The next page ends just before the oldest bar returned, which reads
    # the left-out bucket whole.
    policy = AlpacaPlugin().pagination_policy(KEYS)
    previous = TransportRequest(descriptor=_descriptor("1h"), limit=1_000,
                                start_ms=_ms("2025-06-02T13:30:00"), end_ms=_ms("2025-06-02T19:30:00"))
    oldest = FetchedBar(symbol="AAPL", interval="1h", open_time=rows[0]["open_ms"],
                        close_time=_ms("2025-06-02T15:30:00") - 1, open=1, high=1, low=1, close=1,
                        volume=1, exchange="alpaca", market_type="stock")
    following = policy.next_request(_task("1h", "2025-06-02T13:30:00", None), previous, [oldest], batch_size=1_000)
    following.descriptor = _descriptor("1h")
    spec = protocol.rest_request(following, KEYS)
    assert (spec.params["start"], spec.params["end"]) == ("2025-06-02T13:30:00.000Z", "2025-06-02T14:29:59.999Z")



def test_a_page_cut_short_without_a_whole_bar_is_unusable_not_empty() -> None:
    """Alpaca may cut a page short before the limit. An empty page would end the history."""
    protocol = AlpacaExchangeProtocol()
    pages = [
        ("1h", _page(_bar("2025-06-02T14:00:00Z"), token="more")),  # inside the 9:30 bucket
        ("30m", _page(_bar("2025-06-02T21:00:00Z"), _bar("2025-06-02T20:30:00Z"), token="more")),  # after the close
        ("1d", _page(token="more")),
    ]
    for interval, page in pages:
        rows = protocol.extract_http_rows(page, _descriptor(interval))
        assert len(rows) == 1 and "whole regular-session bar" in rows[0]["error"]
        assert _parse(interval, rows[0], "2025-06-03T00:00:00") is None
    # Without a token the same rows are the whole range: empty is the answer.
    assert protocol.extract_http_rows(_page(_bar("2025-06-02T21:00:00Z")), _descriptor("30m")) == []


def test_weekly_and_monthly_bars_are_built_from_daily_bars() -> None:
    protocol = AlpacaExchangeProtocol()
    page = _page(*(_bar(f"2025-{day}T05:00:00Z", c=float(index))
                   for index, day in enumerate(["12-01", "11-28", "11-26", "11-25", "11-24"])))
    weekly = protocol.extract_http_rows(page, _descriptor("1w"))
    assert [row["open_ms"] for row in weekly] == [_ms("2025-12-01T00:00:00"), _ms("2025-11-24T00:00:00")]
    # Thanksgiving week: four sessions, the close of Friday 2025-11-28.
    assert weekly[1]["v"] == 4 * 1200 and weekly[1]["c"] == 1.0
    event = _parse("1w", weekly[1], "2025-12-01T05:16:00")  # Monday 00:16 New York
    assert (event.data["open_time"], event.data["close_time"]) == (
        _ms("2025-11-24T00:00:00"), _ms("2025-12-01T00:00:00") - 1,
    )
    assert event.data["is_closed"] is True and event.data["provider_meta"]["built_from"] == "1d"
    assert _parse("1w", weekly[1], "2025-12-01T05:15:59").data["is_closed"] is False

    monthly = protocol.extract_http_rows(page, _descriptor("1M"))
    assert [row["open_ms"] for row in monthly] == [_ms("2025-12-01T00:00:00"), _ms("2025-11-01T00:00:00")]
    november = _parse("1M", monthly[1], "2025-12-02T00:00:00")
    assert november.data["close_time"] == _ms("2025-12-01T00:00:00") - 1

    capabilities = AlpacaPlugin().capabilities()
    for interval, built in (("1w", event), ("1M", november)):
        capabilities.bar_spec("stock", interval, "history").validate(
            built.data["open_time"], built.data["close_time"],
        )


@pytest.mark.parametrize("bad", [{"v": None}, {"c": None}, {"h": float("nan")}, {"v": -1}])
def test_a_bad_base_bar_rejects_its_built_bar_without_emptying_the_page(bad) -> None:
    # The bad bar opens the bucket, so its close and high are not the built bar's.
    rows = AlpacaExchangeProtocol().extract_http_rows(_page(
        _bar("2025-06-02T14:00:00Z"), _bar("2025-06-02T13:30:00Z", **bad),
    ), _descriptor("1h"))
    # Rejected like a bad Alpaca bar: an unusable page, not the end of the history.
    assert len(rows) == 1 and "error" in rows[0]
    assert _parse("1h", rows[0], "2025-06-03T00:00:00") is None


def test_backfill_pages_through_cut_short_pages_to_whole_hourly_bars(monkeypatch) -> None:
    """The real fetcher, protocol, normalizer and pagination against a server capped at 36 rows.

    The first page is cut at 18:00 UTC on 2025-06-03, inside the 17:30 bucket.
    """
    from datetime import timedelta

    from app.exchanges.plugins.alpaca.timeline import bucket_open_ms

    monkeypatch.setattr(protocol_module, "MAX_PAGE_SIZE", 36)
    protocol = AlpacaExchangeProtocol()
    quiet = _ms("2025-06-03T15:00:00")  # 11:00 New York: no trades
    server_rows = []
    for day in ("2025-06-02", "2025-06-03", "2025-06-04"):
        stamp = datetime.fromisoformat(f"{day}T08:00:00+00:00")  # 4:00 New York, extended hours
        while stamp.hour < 24 and stamp.date().isoformat() == day:
            open_ms = int(stamp.timestamp() * 1000)
            if open_ms != quiet:
                price = float(open_ms // 1_800_000 % 1000)
                server_rows.append(_bar(stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), o=price, h=price + 1,
                                        l=price - 1, c=price + 0.5, v=1))
            stamp += timedelta(minutes=30)

    class Transport:
        def __init__(self) -> None:
            self.pages = 0

        async def http_fetch(self, req):
            spec = protocol.rest_request(req, KEYS)
            assert spec.params["timeframe"] == "30Min"
            start, end = (datetime.fromisoformat(spec.params[key].replace("Z", "+00:00")) for key in ("start", "end"))
            eligible = sorted(
                (row for row in server_rows
                 if start <= datetime.fromisoformat(row["t"].replace("Z", "+00:00")) <= end),
                key=lambda row: row["t"], reverse=True,
            )
            limit = spec.params["limit"]
            payload = {"bars": {"AAPL": eligible[:limit]},
                       "next_page_token": "more" if len(eligible) > limit else None}
            self.pages += 1
            return [
                RawMessage(payload=row, source=DataSource.HTTP, stream_type=StreamType.KLINE,
                           received_at_ms=_ms("2025-06-10T00:00:00"))
                for row in protocol.extract_http_rows(payload, req.descriptor)
            ]

    from app.data_engine.backfill.config import BackfillConfig

    transport = Transport()
    fetcher = HistoricalFetcher(BackfillConfig(fetch_batch_size=1_000, fetch_rate_limit_delay=0, fetch_concurrency=1),
                                transport, IngestionConfig())
    task = BackfillTask(
        symbol="AAPL", interval="1h", start_ms=_ms("2025-06-02T13:30:00"), end_ms=_ms("2025-06-04T19:30:00"),
        exchange="alpaca", market_type="stock",
        metadata={"series_identity": identity_for_venue("xnas").to_dict()},
    )
    [result] = asyncio.run(fetcher.fetch([task]))

    # What one uncut page would build.
    regular = [(open_ms, row) for row in server_rows
               if (open_ms := protocol_module.bar_open_ms("30m", row["t"])) is not None]
    expected: dict[int, float] = {}
    for open_ms, _row in regular:
        bucket = bucket_open_ms("1h", open_ms)
        expected[bucket] = expected.get(bucket, 0) + 1
    assert not result.errors and transport.pages >= 3
    assert {bar.open_time: bar.volume for bar in result.bars} == expected
    assert len(expected) == 21 and expected[_ms("2025-06-03T14:30:00")] == 1


def test_built_intervals_resolve_to_alpacas_own_series() -> None:
    from app.data_engine.interval_resolution import IntervalResolutionError, IntervalResolver, IntervalRouteKind

    capabilities = AlpacaPlugin().capabilities()

    class Registry:
        def get_capabilities(self, exchange):
            return capabilities

    resolver = IntervalResolver(Registry())
    for interval in ("1h", "2h", "4h", "1w", "1M"):
        route = resolver.resolve(exchange="alpaca", market_type="stock", interval=interval, purpose="history")
        assert (route.kind, route.native_interval) == (IntervalRouteKind.NATIVE, interval)
    # Session bars are not tiled into other intervals.
    with pytest.raises(IntervalResolutionError):
        resolver.resolve(exchange="alpaca", market_type="stock", interval="8h", purpose="history")


# ── Calendar ─────────────────────────────────────────────────


def test_alpaca_calendar_follows_xnys_sessions() -> None:
    from app.data_engine.history import get_history_calendar_registry
    from app.exchanges.plugins.alpaca.timeline import ALPACA_CALENDAR_ID

    AlpacaPlugin()  # registers its calendar
    calendar = get_history_calendar_registry().require(ALPACA_CALENDAR_ID)
    assert calendar.calendar_id == ALPACA_CALENDAR_ID
    # A stock with no daily bar on a session date has a gap, not a suspension.
    assert getattr(calendar, "missing_sessions_are_suspensions", False) is False

    daily = list(calendar.expected_opens(_ms("2025-11-24T00:00:00"), _ms("2025-11-30T00:00:00"), "1d"))
    assert daily == [_ms(f"2025-11-{day}T00:00:00") for day in (24, 25, 26, 28)]
    assert calendar.next_expected_open(_ms("2025-11-26T00:00:00"), "1d") == _ms("2025-11-28T00:00:00")
    assert calendar.previous_expected_open(_ms("2025-11-28T00:00:00"), "1d") == _ms("2025-11-26T00:00:00")
    # Weekly and monthly buckets exist for weeks and months that hold a session.
    assert list(calendar.expected_opens(_ms("2025-11-24T00:00:00"), _ms("2025-12-08T00:00:00"), "1w")) == [
        _ms("2025-11-24T00:00:00"), _ms("2025-12-01T00:00:00"), _ms("2025-12-08T00:00:00"),
    ]
    assert calendar.cash_session_end_ms(_ms("2025-11-28T00:00:00")) == _ms("2025-11-28T18:00:00")
    assert calendar.cash_session_end_ms(_ms("2025-11-27T00:00:00")) is None

    minutes = list(calendar.expected_opens(_ms("2025-11-28T14:00:00"), _ms("2025-11-28T19:00:00"), "30m"))
    assert minutes[0] == _ms("2025-11-28T14:30:00") and minutes[-1] == _ms("2025-11-28T17:30:00")
    assert calendar.bucket_end_ms(_ms("2025-11-28T17:30:00"), "30m") == _ms("2025-11-28T18:00:00")


def test_declared_bar_boundaries_validate_against_the_calendar() -> None:
    capabilities = AlpacaPlugin().capabilities()
    daily = capabilities.bar_spec("stock", "1d", "history")
    assert daily.calendar_id == "alpaca.us-equity.sip.utc" and daily.qualification == "declared"
    daily.validate(_ms("2025-11-28T00:00:00"), _ms("2025-11-28T18:00:00") - 1)
    with pytest.raises(ValueError, match="native_bar_boundary_mismatch"):
        daily.validate(_ms("2025-11-28T00:00:00"), _ms("2025-11-29T00:00:00") - 1)
    minute = capabilities.bar_spec("stock", "5m", "history")
    minute.validate(_ms("2025-06-02T13:30:00"), _ms("2025-06-02T13:35:00") - 1)
    with pytest.raises(ValueError, match="native_bar_boundary_mismatch"):
        minute.validate(_ms("2025-06-02T13:25:00"), _ms("2025-06-02T13:30:00") - 1)


# ── Plugin ───────────────────────────────────────────────────


def test_plugin_owns_only_its_raw_regular_session_series() -> None:
    plugin = AlpacaPlugin()
    stock = identity_for_venue("xnys")
    assert plugin.supports_history_identity(market_type="stock", interval="1m", identity=stock)
    assert plugin.supports_history_identity(market_type="stock", interval="1d", identity=stock)
    assert plugin.supports_history_identity(market_type="stock", interval="1h", identity=stock)
    assert not plugin.supports_history_identity(market_type="stock", interval="8h", identity=stock)
    assert not plugin.supports_history_identity(market_type="etf", interval="1d", identity=stock)
    for venue in ("otcm", "xlon"):
        with pytest.raises(ValueError):
            identity_for_venue(venue)
    from dataclasses import replace
    assert not plugin.supports_history_identity(
        market_type="stock", interval="1d", identity=replace(stock, price_adjustment="split"),
    )


def test_market_data_and_trading_have_separate_budgets() -> None:
    policy = AlpacaPlugin().rate_limit_policy(KEYS)

    def rule(endpoint: str):
        return policy.rule_for(HistoricalRequest(exchange="alpaca", market_type="stock", endpoint=endpoint,
                                                 symbol="AAPL", params={}))

    bars, latest, assets = rule("/v2/stocks/bars"), rule("/v2/stocks/bars/latest"), rule("/v2/assets")
    assert bars.bucket_key == latest.bucket_key == "alpaca:market-data:key"
    assert assets.bucket_key == "alpaca:trading:key"
    assert bars.capacity == assets.capacity == 160  # 200/min at the 0.8 safety factor
    assert bars.refill_interval_seconds == 60.0


# ── Catalog ──────────────────────────────────────────────────


def _asset(symbol: str, exchange: str, **fields) -> dict:
    return {"id": f"id-{symbol}", "class": "us_equity", "exchange": exchange, "symbol": symbol,
            "name": f"{symbol} Inc.", "status": "active", "tradable": True, "fractionable": True, **fields}


def test_assets_become_whole_share_cash_stocks_on_their_listing_venue() -> None:
    symbols = parse_assets_payload([
        _asset("AAPL", "NASDAQ"),
        _asset("BRK.B", "NYSE"),
        _asset("SPY", "ARCA"),
        _asset("IWM", "NYSEARCA"),
        _asset("CRMD", "AMEX"),
        _asset("CBOE", "BATS"),
        _asset("TCEHY", "OTC"),
        _asset("BTC/USD", "CRYPTO", **{"class": "crypto"}),
        _asset("OLD", "NYSE", status="inactive"),
        _asset("AAPL", "NASDAQ"),
        "not-an-asset",
    ])

    assert [(item.symbol, item.venue) for item in symbols] == [
        ("AAPL", "xnas"), ("BRK.B", "xnys"), ("SPY", "arcx"), ("IWM", "arcx"),
        ("CRMD", "xase"), ("CBOE", "bats"),
    ]
    apple = symbols[0]
    assert apple.exchange == "alpaca" and apple.market_type == "stock" and apple.quote_asset == "USD"
    assert apple.provider_id == "alpaca" and apple.asset_class == "stock"
    assert apple.price_adjustment == "raw" and apple.session_variant == "regular"
    assert apple.volume_semantics == "shares" and apple.venue_mic == "XNAS"
    assert apple.account_model == "cash" and apple.quantity_step == "1" and apple.min_quantity == "1"
    assert apple.display_name == "AAPL Inc." and apple.provider_instrument_id == "id-AAPL"
    with pytest.raises(ValueError):
        parse_assets_payload({"message": "forbidden"})


@pytest.mark.parametrize(("key_id", "configured", "host"), [
    ("PKTESTKEYID00000", "", "https://paper-api.alpaca.markets"),
    ("AKTESTKEYID00000", "", "https://api.alpaca.markets"),
    ("PKTESTKEYID00000", "https://broker.example", "https://broker.example"),
])
def test_catalog_reads_assets_from_the_trading_host_for_the_key(monkeypatch, key_id, configured, host) -> None:
    calls = []

    async def fake_fetch(**kwargs):
        calls.append(kwargs)
        return [_asset("AAPL", "NASDAQ")]

    monkeypatch.setattr(adapter_module, "fetch_catalog_json", fake_fetch)
    config = IngestionConfig(alpaca_api_key_id=key_id, alpaca_api_secret_key="server-secret-0000",
                             alpaca_trading_http_base_url=configured)
    symbols = asyncio.run(AlpacaExchangeAdapter().list_symbols("stock", config=config))

    assert [item.symbol for item in symbols] == ["AAPL"]
    (call,) = calls
    assert call["base_urls"] == [host] and call["path"] == "/v2/assets"
    assert call["params"] == {"status": "active", "asset_class": "us_equity"}
    assert call["headers"]["APCA-API-SECRET-KEY"] == "server-secret-0000"
    assert asyncio.run(AlpacaExchangeAdapter().list_symbols("etf", config=config)) == []


# ── Connection check ─────────────────────────────────────────


def test_check_reads_one_latest_iex_bar_with_the_given_keys(monkeypatch) -> None:
    calls = []

    async def fake_fetch(**kwargs):
        calls.append(kwargs)
        return {"bars": {"SPY": _bar("2025-06-02T19:59:00Z")}}

    monkeypatch.setattr(check_module, "fetch_catalog_json", fake_fetch)
    usage = asyncio.run(check_alpaca_key("AKCHECKKEYID0000", "check-secret-0000"))

    assert usage == {"plan": None, "minuteCredits": {"used": None, "limit": 200},
                     "dailyCredits": None, "websocketSymbols": 30}
    (call,) = calls
    assert call["path"] == "/v2/stocks/bars/latest"
    assert call["params"] == {"symbols": "SPY", "feed": "iex"}
    assert call["headers"]["APCA-API-KEY-ID"] == "AKCHECKKEYID0000"
    assert call["headers"]["APCA-API-SECRET-KEY"] == "check-secret-0000"


@pytest.mark.parametrize(("status", "body", "code"), [
    (401, '{"message": "unauthorized."}', "DATA_SOURCE_KEY_REJECTED"),
    (403, '{"message": "forbidden"}', "DATA_SOURCE_KEY_REJECTED"),
    (500, '{"message": "internal error"}', "DATA_SOURCE_UNREACHABLE"),
    (200, '{"bars": {}}', "DATA_SOURCE_RESPONSE_INVALID"),
])
def test_check_answers_from_the_http_response(status, body, code) -> None:
    """Through the real catalog HTTP path: its wrapper must keep the status."""
    from aiohttp import web

    seen = []

    async def latest(request):
        seen.append((request.headers.get("APCA-API-KEY-ID"), request.query.get("feed")))
        return web.Response(status=status, text=body, content_type="application/json")

    async def run():
        app = web.Application()
        app.router.add_get("/v2/stocks/bars/latest", latest)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            config = IngestionConfig(alpaca_data_http_base_urls=[f"http://127.0.0.1:{port}"], http_proxy=None)
            with pytest.raises(AlpacaCheckError) as raised:
                await check_alpaca_key("AKCHECKKEYID0000", "check-secret-0000", config)
            return raised.value.code
        finally:
            await runner.cleanup()

    assert asyncio.run(run()) == code
    assert seen == [("AKCHECKKEYID0000", "iex")]


@pytest.mark.parametrize(("failure", "code"), [
    (CatalogHttpError("HTTP 429", status_code=429), "DATA_SOURCE_RATE_LIMITED"),
    (OSError("offline"), "DATA_SOURCE_UNREACHABLE"),
])
def test_check_failures_carry_a_data_source_code(monkeypatch, failure, code) -> None:
    async def fake_fetch(**kwargs):
        raise failure

    monkeypatch.setattr(check_module, "fetch_catalog_json", fake_fetch)
    with pytest.raises(AlpacaCheckError) as raised:
        asyncio.run(check_alpaca_key("AKCHECKKEYID0000", "check-secret-0000"))
    assert raised.value.code == code


def test_settings_check_sends_both_keys_and_needs_both(tmp_path, monkeypatch) -> None:
    checked = []

    async def fake_check(key_id, secret_key, config=None):
        checked.append((key_id, secret_key))
        return {"plan": None, "minuteCredits": {"used": None, "limit": 200},
                "dailyCredits": None, "websocketSymbols": 30}

    monkeypatch.setattr(check_module, "check_alpaca_key", fake_check)

    async def run(environment):
        owner, _, _ = service(tmp_path / str(len(checked)) / str(len(environment)), environment=environment)
        credentials_module.activate(owner)
        try:
            app = FastAPI()
            guard = LocalManagementGuard(["http://127.0.0.1:61234"])
            app.state.plugin_platform_v2_management_guard = guard
            app.state.data_source_credentials = owner
            app.include_router(router, prefix="/api/v1")
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 61235))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as api:
                return await api.post("/api/v1/data-sources/alpaca/check",
                                      headers=guard.trusted_headers(user_action="data-sources.check"))
        finally:
            credentials_module.activate(None)

    missing = asyncio.run(run({"INGESTION_ALPACA_API_KEY_ID": "AKENVKEYID000000"}))
    assert missing.status_code == 409 and missing.json()["error"]["code"] == "DATA_SOURCE_KEY_MISSING"
    assert checked == []

    response = asyncio.run(run({"INGESTION_ALPACA_API_KEY_ID": "AKENVKEYID000000",
                                "INGESTION_ALPACA_API_SECRET_KEY": "env-secret-00000000"}))
    assert response.status_code == 200 and response.json()["source"] == "environment"
    assert checked == [("AKENVKEYID000000", "env-secret-00000000")]
    assert "env-secret" not in response.text


def test_background_catalog_sweep_waits_for_both_keys(monkeypatch) -> None:
    from app.exchanges import discovery_catalog

    refreshed = []

    async def fake_refresh(adapter, market_type, **kwargs):
        refreshed.append((adapter.id, market_type))
        return 0

    registry = type("Registry", (), {"list": lambda self: [AlpacaExchangeAdapter()]})()
    monkeypatch.setattr(discovery_catalog.catalog, "bootstrap_default_adapters", lambda: None)
    monkeypatch.setattr(discovery_catalog.catalog, "get_exchange_registry", lambda: registry)
    monkeypatch.setattr(discovery_catalog.catalog, "refresh_market_catalog", fake_refresh)
    monkeypatch.setattr(discovery_catalog.catalog, "foreground_is_busy", lambda: False)

    monkeypatch.setenv("INGESTION_ALPACA_API_KEY_ID", "AKENVKEYID000000")
    monkeypatch.delenv("INGESTION_ALPACA_API_SECRET_KEY", raising=False)
    asyncio.run(discovery_catalog.refresh_discovery_catalogs())
    assert refreshed == []

    monkeypatch.setenv("INGESTION_ALPACA_API_SECRET_KEY", "env-secret-00000000")
    asyncio.run(discovery_catalog.refresh_discovery_catalogs())
    assert refreshed == [("alpaca", "stock")]


def test_saving_the_second_key_retries_a_failed_catalog(monkeypatch) -> None:
    """D7a2: a catalog opened before the keys were there does not wait out its backoff."""
    from app.exchanges import symbol_catalog as catalog

    registry = type("Registry", (), {"get": lambda self, exchange: AlpacaExchangeAdapter()})()
    monkeypatch.setattr(catalog, "bootstrap_default_adapters", lambda: None)
    monkeypatch.setattr(catalog, "get_exchange_registry", lambda: registry)
    launched = []
    monkeypatch.setattr(catalog, "_launch_market_auto_refresh",
                        lambda adapter, market_type, *, source: launched.append((adapter.id, market_type, source)))
    failed = catalog._MarketRefreshState(last_attempt_at=1.0, retry_at_ms=2**62,
                                         last_error="AlpacaConfigurationError: keys missing")
    monkeypatch.setattr(catalog, "_market_refresh_state", {("alpaca", "stock"): failed})

    monkeypatch.setenv("INGESTION_ALPACA_API_KEY_ID", "AKENVKEYID000000")
    monkeypatch.delenv("INGESTION_ALPACA_API_SECRET_KEY", raising=False)
    assert catalog.retry_failed_catalogs("alpaca") == []
    assert failed.retry_at_ms == 2**62 and launched == []

    monkeypatch.setenv("INGESTION_ALPACA_API_SECRET_KEY", "env-secret-00000000")
    assert catalog.retry_failed_catalogs("alpaca") == ["stock"]
    assert failed.retry_at_ms is None
    assert launched == [("alpaca", "stock", "credentials")]

    # A catalog that loaded, or was never opened, is left to the next open.
    launched.clear()
    monkeypatch.setattr(catalog, "_market_refresh_state", {
        ("alpaca", "stock"): catalog._MarketRefreshState(last_success_at=1.0, stale=False)})
    assert catalog.retry_failed_catalogs("alpaca") == []
    monkeypatch.setattr(catalog, "_market_refresh_state", {})
    assert catalog.retry_failed_catalogs("alpaca") == []
    assert launched == []


def test_saving_a_key_in_settings_retries_that_sources_catalogs(tmp_path, monkeypatch) -> None:
    from app.exchanges import symbol_catalog as catalog

    retried = []
    monkeypatch.setattr(catalog, "retry_failed_catalogs", lambda exchange: retried.append(exchange) or [])

    async def run():
        owner, _, _ = service(tmp_path)
        credentials_module.activate(owner)
        try:
            app = FastAPI()
            guard = LocalManagementGuard(["http://127.0.0.1:61234"])
            app.state.plugin_platform_v2_management_guard = guard
            app.state.data_source_credentials = owner
            app.include_router(router, prefix="/api/v1")
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 61235))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as api:
                saved = await api.post("/api/v1/data-sources/alpaca/credentials/secretKey",
                                       json={"value": "saved-secret-0000"},
                                       headers=guard.trusted_headers(user_action="data-sources.save"))
                refused = await api.post("/api/v1/data-sources/alpaca/credentials/secretKey",
                                         json={"value": "x"},
                                         headers=guard.trusted_headers(user_action="data-sources.save"))
                return saved, refused
        finally:
            credentials_module.activate(None)

    saved, refused = asyncio.run(run())
    assert saved.status_code == 200 and refused.status_code == 409
    assert retried == ["alpaca"]


def test_count_back_page_starts_at_the_last_readable_bar(monkeypatch) -> None:
    """A cold 10-bar page at 11:00 New York plans 10:34-10:43, not the unreadable 10:50-10:59."""
    from app.data_engine.data_manager import query as query_module
    from app.data_engine.data_manager.cache import BarCache
    from app.data_engine.data_manager.models import SeriesKey
    from app.data_engine.data_manager.query import QueryEngine
    from app.exchanges.plugins.alpaca.timeline import calendar

    now = _ms("2025-06-02T15:00:00")
    monkeypatch.setattr(query_module.time, "time", lambda: now / 1000)
    engine = QueryEngine(cache=BarCache())
    monkeypatch.setattr(engine, "_calendar_for", lambda _: calendar())
    key = SeriesKey("AAPL", "1m", exchange="alpaca", market_type="stock")

    assert engine._before_window(key, now, 10) == (_ms("2025-06-02T14:34:00"), _ms("2025-06-02T14:43:00"))
    # Older cursors are not moved.
    assert engine._before_window(key, _ms("2025-06-02T14:00:00"), 2) == (
        _ms("2025-06-02T13:58:00"), _ms("2025-06-02T13:59:00"),
    )
    result = engine.query_before("AAPL", "1m", now, limit=10, exchange="alpaca", market_type="stock")
    assert [(item.start_ms, item.end_ms) for item in result.missing_ranges] == [
        (_ms("2025-06-02T14:34:00"), _ms("2025-06-02T14:43:00")),
    ]


def test_backfill_and_catalog_callers_size_the_same_buckets() -> None:
    from app.data_engine.backfill.config import BackfillConfig

    def bars_rule(config):
        policy = AlpacaPlugin().rate_limit_policy(config)
        return policy.rule_for(HistoricalRequest(exchange="alpaca", market_type="stock",
                                                 endpoint="/v2/stocks/bars", symbol="AAPL", params={}))

    tighter = BackfillConfig(fetch_rate_limit_safety_factor=0.5, fetch_429_backoff_seconds=300.0)
    backfill, ingestion = bars_rule(tighter), bars_rule(IngestionConfig())
    assert (backfill.capacity, backfill.max_concurrency, backfill.cooldown_seconds) == (
        ingestion.capacity, ingestion.max_concurrency, ingestion.cooldown_seconds,
    )
