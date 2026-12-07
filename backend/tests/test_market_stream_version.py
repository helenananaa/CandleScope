from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from app.api.v1.klines import _history_contract_payload, _history_page_finality_ready
from app.api.v1.stream_klines import _serialize_kline_event
from app.data_engine.data_manager import DataManager
from app.data_engine.data_manager.event_bus import DataEventBus
from app.data_engine.data_manager.models import BarData, DataEvent, DataEventType, QueryResult, SeriesKey
from app.data_engine.data_manager.stream_version import StreamVersionClock


KEY = SeriesKey("ETHUSDT", "1m")


def event(kind=DataEventType.BAR_UPDATED, key=KEY, time=180):
    return DataEvent(kind, key, BarData(time=time, open=10, high=20, low=0, close=12, volume=1))


def publish(clock, value):
    ticket = clock.begin(value)
    clock.finish(ticket)
    return value.detail["stream_version"]


def test_forming_coalescence_and_critical_gaps_have_distinct_watermarks():
    clock = StreamVersionClock()
    first = publish(clock, event(DataEventType.BAR_CREATED))
    for _ in range(5):
        last = publish(clock, event())
    final = publish(clock, event(DataEventType.BAR_CLOSED))
    assert first["sequence"] == first["barrier"] == 1
    assert last["sequence"] == 6 and last["barrier"] == 1
    assert final["sequence"] == 7 and final["barrier"] == 2


def test_versions_scope_all_semantics_and_change_generation_after_bounded_eviction():
    clock = StreamVersionClock(capacity=1)
    original = clock.snapshot(KEY)
    adjusted = clock.snapshot(replace(KEY, price_adjustment="split"))
    restored = clock.snapshot(KEY)
    assert adjusted["series"]["price_adjustment"] == "split"
    assert restored["generation"] > adjusted["generation"] > original["generation"]
    assert StreamVersionClock().snapshot(KEY)["epoch"] != original["epoch"]


def test_snapshot_crossing_a_close_or_pending_publication_cannot_claim_stability():
    clock = StreamVersionClock()
    before = clock.snapshot(KEY)
    ticket = clock.begin(event(DataEventType.BAR_CLOSED))
    assert clock.snapshot(KEY)["stable"] is False
    assert clock.finish_snapshot(KEY, before, final_only=True)["stable"] is False
    clock.finish(ticket)
    assert clock.finish_snapshot(KEY, before, final_only=True)["stable"] is False
    current = clock.snapshot(KEY)
    assert clock.finish_snapshot(KEY, current)["stable"] is True


def test_durable_publication_fence_survives_eviction_and_retires_failed_generation():
    clock = StreamVersionClock(capacity=1)
    before = clock.snapshot(KEY)
    other = replace(KEY, symbol="BTCUSDT")
    with pytest.raises(OSError, match="commit outcome unknown"):
        with clock.durable_publication(KEY):
            assert clock.snapshot(other)["stable"] is True
            in_flight = clock.snapshot(KEY)
            assert in_flight["generation"] > before["generation"]
            assert in_flight["stable"] is False
            raise OSError("commit outcome unknown")
    after = clock.snapshot(KEY)
    assert after["stable"] is True
    assert after["generation"] > in_flight["generation"]
    assert clock.finish_snapshot(KEY, before, final_only=True)["stable"] is False


def test_closed_history_can_link_across_forming_updates_without_claiming_a_newer_snapshot():
    clock = StreamVersionClock()
    before = clock.snapshot(KEY)
    publish(clock, event())
    assert clock.finish_snapshot(KEY, before)["stable"] is False
    final_only = clock.finish_snapshot(KEY, before, final_only=True)
    assert final_only["stable"] is True
    assert final_only["sequence"] == before["sequence"]


def test_private_correction_fence_ignores_forming_append_and_duplicate_backfill():
    from app.data_engine.storage.revisions import StaleAcquisition
    clock = StreamVersionClock(capacity=1)
    original = clock.correction_cursor(KEY)
    wire_fields = set(clock.snapshot(KEY))
    for kind in (DataEventType.BAR_UPDATED,DataEventType.BAR_CREATED,DataEventType.BAR_CLOSED,
                 DataEventType.BACKFILL_COMPLETED,DataEventType.BACKFILL_COMPLETED):
        publish(clock,event(kind))
    with clock.correction_guard(KEY,original):pass
    publish(clock,event(DataEventType.BAR_AMENDED))
    assert set(clock.snapshot(KEY)) == wire_fields
    with pytest.raises(StaleAcquisition):
        with clock.correction_guard(KEY,original):pytest.fail('amendment must fence publication')
    current = clock.correction_cursor(KEY)
    clock.snapshot(replace(KEY,symbol='OTHER'))
    with pytest.raises(StaleAcquisition):
        with clock.correction_guard(KEY,current):pytest.fail('evicted history cannot certify continuity')


def test_http_and_ws_expose_the_same_clock_and_backend_calendar_predecessor(monkeypatch):
    manager = DataManager()
    sample = event(DataEventType.BAR_CREATED)
    asyncio.run(manager.event_bus.emit(sample))
    monkeypatch.setattr(manager.query_engine, "query_latest", lambda *args, **kwargs: QueryResult(
        symbol="ETHUSDT", interval="1m", metadata={"all_rows_final": True}))
    result = manager.query_latest("ETHUSDT", "1m", auto_backfill=False)
    http = _history_contract_payload(result)["stream_version"]
    ws = _serialize_kline_event(sample)
    assert {k: v for k, v in http.items() if k != "stable"} == ws["stream_version"]
    assert http["stable"] is True
    assert ws["previous_open_ms"] == 120_000
    assert ws["affected_range"] == {"from_ms": 180_000, "to_ms": 180_000}


@pytest.mark.parametrize("during_read,final_only,stable", [
    (None, True, True),
    (DataEventType.BAR_UPDATED, True, True),
    (DataEventType.BAR_CLOSED, True, False),
    (DataEventType.BAR_UPDATED, False, False),
])
def test_materialized_history_preserves_snapshot_clock_without_admitting_repairs(
    monkeypatch, during_read, final_only, stable,
):
    manager = DataManager()
    clock = manager.event_bus.stream_versions
    before = clock.snapshot(KEY)

    def read(*args, **kwargs):
        assert kwargs["_materialized_only"] is True
        assert kwargs["auto_backfill"] is False
        if during_read is not None:
            publish(clock, event(during_read))
        return QueryResult(symbol="ETHUSDT", interval="1m",
                           metadata={"all_rows_final": final_only})

    monkeypatch.setattr(manager.query_engine, "query", read)
    result = manager.query_materialized("ETHUSDT", "1m", start_ms=0,
                                        end_ms=180_000, limit=3)
    version = _history_contract_payload(result)["stream_version"]
    assert version == {**before, "stable": stable}
    assert result.metadata["target_materialized_only"] is True


def test_racing_http_history_cannot_claim_completion_from_valid_rows():
    result = QueryResult(symbol=KEY.symbol, interval=KEY.interval, complete=True,
                         metadata={"all_rows_final": True, "stream_version": {"stable": False}})
    payload = _history_contract_payload(result, verified_contiguous=True)
    assert payload["all_rows_final"] is True
    assert payload["history_state"] == "pending"
    assert payload["complete"] is False
    assert payload["retryable"] is True
    assert not _history_page_finality_ready(result)


def test_backfill_range_is_versioned_even_when_delivery_is_internal():
    clock = StreamVersionClock()
    value = DataEvent(DataEventType.BACKFILL_COMPLETED, KEY, audience="internal",
                      detail={"request_start_ms": 60_000, "request_end_ms": 120_000})
    version = publish(clock, value)
    assert version["barrier"] == 1
    assert value.detail["affected_range"] == {"from_ms": 60_000, "to_ms": 120_000}


def test_awaited_middleware_keeps_snapshot_unstable_until_publication_finishes():
    async def run():
        bus = DataEventBus()
        entered, release = asyncio.Event(), asyncio.Event()
        async def middleware(value):
            entered.set()
            await release.wait()
            return value
        bus.add_middleware(middleware)
        task = asyncio.create_task(bus.emit(event()))
        await entered.wait()
        assert bus.stream_versions.snapshot(KEY)["stable"] is False
        release.set()
        await task
        assert bus.stream_versions.snapshot(KEY)["stable"] is True
        await bus.close()
    asyncio.run(run())


def test_explicit_cache_invalidation_and_clear_revoke_server_incarnations():
    manager = DataManager()
    before = manager.event_bus.stream_versions.snapshot(KEY)
    manager.cache_invalidate("ETHUSDT", "1m")
    after = manager.event_bus.stream_versions.snapshot(KEY)
    assert after["epoch"] == before["epoch"]
    assert after["generation"] > before["generation"]
    manager.cache_clear()
    assert manager.event_bus.stream_versions.snapshot(KEY)["epoch"] != before["epoch"]


# ── Session markets: the predecessor comes from the series' calendar ──────

def _utc_ms(text):
    from datetime import datetime, timezone
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _stock_key(interval="1m"):
    from app.exchanges.plugins.alpaca.identity import identity_for_venue
    return SeriesKey.create("AAPL", interval, exchange="alpaca", market_type="stock",
                            identity=identity_for_venue("xnas"))


def _stock_event(kind, interval, open_text, at_text=None, *, closed=False):
    bar = BarData(time=_utc_ms(open_text) // 1000, open=10, high=11, low=9, close=10, volume=1,
                  is_closed=closed)
    value = DataEvent(kind, _stock_key(interval), bar)
    if at_text is not None:
        value.timestamp_ms = _utc_ms(at_text)
    return value


def _previous_open(clock, value):
    publish(clock, value)
    previous = value.detail["previous_open_ms"]
    assert _serialize_kline_event(value)["previous_open_ms"] == previous
    return previous


@pytest.mark.parametrize("interval,open_text,previous_text", [
    ("1m", "2026-12-08T14:31", "2026-12-08T14:30"),   # within the session
    ("1m", "2026-12-08T14:30", "2026-12-07T20:59"),   # overnight closure
    ("30m", "2026-12-08T14:30", "2026-12-07T20:30"),
    ("1m", "2026-12-07T14:30", "2026-12-04T20:59"),   # weekend
    ("1m", "2026-11-27T14:30", "2026-11-25T20:59"),   # Thanksgiving
    ("1m", "2026-11-30T14:30", "2026-11-27T17:59"),   # after the 13:00 early close
])
def test_session_series_bars_name_their_calendar_predecessor_across_closures(interval, open_text, previous_text):
    from app.data_engine.history.us_equity_calendar import UsEquityCalendar

    sessions = UsEquityCalendar(calendar_id="test.us-equity")
    clock = StreamVersionClock()
    clock.set_calendar_resolver(lambda key: sessions if key == _stock_key(interval) else None)
    for kind, closed in ((DataEventType.BAR_CREATED, False), (DataEventType.BAR_CLOSED, True)):
        value = _stock_event(kind, interval, open_text, closed=closed)
        assert _previous_open(clock, value) == _utc_ms(previous_text)


def test_session_series_without_a_calendar_or_off_its_grid_prove_nothing():
    from app.data_engine.history.us_equity_calendar import UsEquityCalendar

    # No resolver, or none for this series: no predecessor, as before.
    assert _previous_open(StreamVersionClock(), _stock_event(
        DataEventType.BAR_CLOSED, "1m", "2026-12-08T14:31", closed=True)) is None
    clock = StreamVersionClock()
    clock.set_calendar_resolver(lambda key: None)
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_CLOSED, "1m", "2026-12-08T14:31", closed=True)) is None
    # A pre-market bar is no calendar open.
    sessions = UsEquityCalendar(calendar_id="test.us-equity")
    clock.set_calendar_resolver(lambda key: sessions)
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_UPDATED, "1m", "2026-12-08T13:00")) is None
    # Outside the calendar's known schedule.
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_CLOSED, "1m", "2050-01-04T14:31", closed=True)) is None


def test_a_forming_bar_on_a_delayed_source_expects_only_closes_due_by_now():
    from app.exchanges.plugins.alpaca.timeline import calendar

    # Alpaca's SIP bar replaces the IEX bar 16 minutes after the bucket ends,
    # so a forming bar's predecessor is still forming until then. A forming
    # bar names the newest bar readable two minutes (the delivery grace) ago.
    clock = StreamVersionClock()
    clock.set_calendar_resolver(lambda key: calendar())
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_CREATED, "1m", "2026-12-08T14:30", "2026-12-08T14:31")) == _utc_ms("2026-12-07T20:59")
    # 14:52 was readable at 15:09; 14:53 only at 15:10.
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_UPDATED, "1m", "2026-12-08T15:10", "2026-12-08T15:11")) == _utc_ms("2026-12-08T14:52")
    # Early in the session the newest readable bar is the last close.
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_UPDATED, "1m", "2026-12-08T14:45", "2026-12-08T14:46")) == _utc_ms("2026-12-07T20:59")
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_CREATED, "5m", "2026-12-08T14:30", "2026-12-08T14:31")) == _utc_ms("2026-12-07T20:55")
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_UPDATED, "5m", "2026-12-08T15:00", "2026-12-08T15:04")) == _utc_ms("2026-12-08T14:40")
    # A closed (SIP) bar always names its predecessor: coverage extends with it.
    assert _previous_open(clock, _stock_event(
        DataEventType.BAR_CLOSED, "1m", "2026-12-08T14:44", "2026-12-08T15:01", closed=True)) == _utc_ms("2026-12-08T14:43")


def test_data_manager_resolves_live_predecessors_from_the_series_calendar(monkeypatch):
    from app.data_engine.history.us_equity_calendar import UsEquityCalendar

    sessions = UsEquityCalendar(calendar_id="test.us-equity")
    manager = DataManager()
    monkeypatch.setattr(manager.query_engine, "_calendar_for",
                        lambda key: sessions if key.exchange == "alpaca" else None)
    stock = _stock_event(DataEventType.BAR_CLOSED, "1m", "2026-12-08T14:30", closed=True)
    asyncio.run(manager.event_bus.emit(stock))
    assert _serialize_kline_event(stock)["previous_open_ms"] == _utc_ms("2026-12-07T20:59")
    crypto = event(DataEventType.BAR_CREATED)
    asyncio.run(manager.event_bus.emit(crypto))
    assert crypto.detail["previous_open_ms"] == 120_000
