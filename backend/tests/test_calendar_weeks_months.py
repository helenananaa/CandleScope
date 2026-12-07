"""ADR-DATA-002 D2i: weekly and monthly bars from daily bars on a trading calendar."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.core.config import load_backtest_settings
from app.backtest.errors import BacktestError
from app.backtest.runtime import BacktestRuntime
from app.data_engine.history.exchange_date_calendar import CN_A_SHARE_DAILY_CALENDAR_ID, build_cn_a_share_calendar
from app.data_engine.history.expected_bars import follows
from app.data_engine.history.models import TimeRange
from app.local_data import LocalDatasetError, LocalDatasetService, LocalImportOptions


DAY_MS = 86_400_000
CN = CN_A_SHARE_DAILY_CALENDAR_ID


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _day(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()


def _sessions(start: str, end: str) -> list[str]:
    return [_day(value) for value in build_cn_a_share_calendar().expected_opens(_ms(start), _ms(end), "1d")]


def _import(tmp_path: Path, dates: list[str], *, calendar_id: str | None = CN,
            last_bar_closed: bool = True) -> tuple[LocalDatasetService, dict]:
    # Day i opens at 10+i, closes at 10.5+i, trades 100+i shares.
    rows = ["time,open,high,low,close,volume"]
    rows += [f"{value},{10 + index},{11 + index},{9 + index},{10.5 + index},{100 + index}"
             for index, value in enumerate(dates)]
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "bars.csv"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    service = LocalDatasetService(tmp_path / "local")
    manifest = service.import_csv(path, LocalImportOptions(
        name="A-share fixture", symbol="SH600000", interval="1d", timezone_name="UTC",
        timestamp_unit="iso", calendar_id=calendar_id, last_bar_closed=last_bar_closed))
    return service, manifest


def _bars(service: LocalDatasetService, manifest: dict, interval: str) -> list[tuple]:
    rows = service.query(manifest["dataset_id"], interval=interval, limit=100)["data"]
    return [(_day(row["time"] * 1000), row["open"], row["high"], row["low"], row["close"], row["volume"])
            for row in rows]


# --- the calendar ------------------------------------------------------------


def test_weeks_and_months_exist_when_they_hold_a_session() -> None:
    calendar = build_cn_a_share_calendar()
    # Spring Festival 2024 closed the week of 12 February; the Dragon Boat Monday (10 June)
    # still opens its week, which trades from Tuesday.
    weeks = [_day(value) for value in calendar.expected_opens(_ms("2024-02-01"), _ms("2024-06-30"), "1w")]
    assert weeks[:3] == ["2024-02-05", "2024-02-19", "2024-02-26"]
    assert "2024-06-10" in weeks and "2024-02-12" not in weeks
    assert calendar.is_session_open(_ms("2024-06-10"), "1w") and not calendar.is_session_open(_ms("2024-06-10"))
    assert follows(calendar, "1w", _ms("2024-02-05"), _ms("2024-02-19"))
    assert calendar.open_segments(_ms("2024-01-29"), _ms("2024-02-26"), "1w") == (
        TimeRange(_ms("2024-01-29"), _ms("2024-02-05")), TimeRange(_ms("2024-02-19"), _ms("2024-02-26")))
    months = [_day(value) for value in calendar.expected_opens(_ms("2024-01-01"), _ms("2024-03-31"), "1M")]
    assert months == ["2024-01-01", "2024-02-01", "2024-03-01"]
    assert calendar.bucket_end_ms(_ms("2024-02-01"), "1M") == _ms("2024-03-01")
    assert calendar.bucket_end_ms(_ms("2024-02-05"), "1w") == _ms("2024-02-12")
    with pytest.raises(ValueError, match="daily, weekly and monthly"):
        calendar.expected_opens(_ms("2024-01-01"), _ms("2024-03-31"), "2d")


# --- derived bars ----------------------------------------------------------------


def test_a_week_holds_its_sessions_and_a_closed_week_has_no_bar(tmp_path: Path) -> None:
    service, manifest = _import(tmp_path, _sessions("2024-02-01", "2024-02-23"))
    # Sessions: 1-2, 5-8, then 19-23 February (index 0..10).
    assert _bars(service, manifest, "1w") == [
        ("2024-01-29", 10, 12, 9, 11.5, 201),
        ("2024-02-05", 12, 16, 11, 15.5, 414),
        ("2024-02-19", 16, 21, 15, 20.5, 540),
    ]


def test_a_suspension_leaves_the_sessions_traded(tmp_path: Path) -> None:
    dates = _sessions("2024-06-03", "2024-06-21")
    traded = [value for value in dates if value not in {"2024-06-12", "2024-06-13", "2024-06-14"}]
    service, manifest = _import(tmp_path, traded)
    weeks = _bars(service, manifest, "1w")
    # The week of 10 June (Monday a holiday) trades only on the 11th; the next week is whole.
    assert [row[0] for row in weeks] == ["2024-06-03", "2024-06-10", "2024-06-17"]
    assert weeks[1] == ("2024-06-10", 15, 16, 14, 15.5, 105)


def test_an_unfinished_last_week_or_month_is_left_out(tmp_path: Path) -> None:
    service, manifest = _import(tmp_path, _sessions("2024-01-29", "2024-02-20"))
    assert [row[0] for row in _bars(service, manifest, "1w")] == ["2024-01-29", "2024-02-05"]
    assert [row[0] for row in _bars(service, manifest, "1M")] == ["2024-01-01"]
    # Through the last session of February, the month is final.
    service, manifest = _import(tmp_path / "whole", _sessions("2024-01-29", "2024-02-29"))
    months = _bars(service, manifest, "1M")
    assert [row[0] for row in months] == ["2024-01-01", "2024-02-01"]
    assert months[1][1] == 13 and months[1][4] == 10.5 + len(_sessions("2024-01-29", "2024-02-29")) - 1


def test_only_weeks_and_months_are_derived_on_a_trading_calendar(tmp_path: Path) -> None:
    service, manifest = _import(tmp_path, _sessions("2024-02-01", "2024-02-29"))
    assert service.query(manifest["dataset_id"], interval="1d", limit=10)["count"] == 10
    for interval in ("2d", "1w~c1~UTC", "4h"):
        with pytest.raises(LocalDatasetError) as raised:
            service.query(manifest["dataset_id"], interval=interval, limit=10)
        assert raised.value.code == "interval_not_composable", interval
    assert service.query(manifest["dataset_id"], interval="2w", limit=10)["count"] > 0
    # Without a calendar, weeks keep their fixed-grid refusal.
    plain_service, plain = _import(tmp_path / "plain", _sessions("2024-02-01", "2024-02-29"), calendar_id=None)
    with pytest.raises(LocalDatasetError):
        plain_service.query(plain["dataset_id"], interval="1w", limit=10)


# --- strategy runs ---------------------------------------------------------------


def _run(tmp_path: Path, interval: str, dates: list[str]) -> tuple[dict, dict | None]:
    service, manifest = _import(tmp_path, dates)
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"},
        data_dir=tmp_path, klines_db_path=tmp_path / "candlescope.db", replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    try:
        end_ms = int(manifest["last_open_ms"]) + DAY_MS - 1
        preview = runtime.preview_snapshot(
            dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"],
            start_time_ms=int(manifest["first_open_ms"]), end_time_ms=end_ms, interval=interval,
        )
        created = runtime.service.create_run(
            {
                "strategy_revision_id": "builtin-sma-cross-v1",
                "dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
                "snapshot_hash": preview["snapshot_hash"], "fidelity_mode": "BAR_APPROX",
                "start_time_ms": int(manifest["first_open_ms"]), "end_time_ms": end_ms,
                "interval": interval, "parameters": {"fast": 3, "slow": 5},
            },
            idempotency_key=f"d2i-{interval}",
        )
        deadline = time.monotonic() + 30
        record = created
        while time.monotonic() < deadline:
            record = runtime.service.get_run(str(created["run_id"]))
            if record["state"] in {"COMPLETED", "FAILED"}:
                break
            time.sleep(0.05)
        return preview, record
    finally:
        runtime.shutdown()


def test_a_weekly_run_crosses_holiday_weeks_and_lists_a_suspended_week(tmp_path: Path) -> None:
    dates = _sessions("2024-01-02", "2024-06-28")
    # Suspended for the whole week of 15 April.
    traded = [value for value in dates if not "2024-04-15" <= value <= "2024-04-19"]
    preview, record = _run(tmp_path, "1w", traded)
    assert record["state"] == "COMPLETED", record
    # The report counts the suspended trading days, as for daily runs.
    assert preview["quality"]["suspensions"] == [
        {"first_session_ms": _ms("2024-04-15"), "last_session_ms": _ms("2024-04-19"), "sessions": 5}]


def test_a_suspended_week_at_the_range_start_reports_its_days_in_the_range(tmp_path: Path) -> None:
    dates = [value for value in _sessions("2024-04-01", "2024-05-31") if not "2024-04-15" <= value <= "2024-04-19"]
    _, manifest = _import(tmp_path, dates)
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"},
        data_dir=tmp_path, klines_db_path=tmp_path / "candlescope.db", replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    try:
        snapshot = runtime.snapshots.open(runtime._dataset_ref(
            dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"], snapshot_hash="",
            start_time_ms=_ms("2024-04-17"), end_time_ms=_ms("2024-05-31") + DAY_MS - 1, interval="1w",
            exchange="local", market_type="spot"))
        try:
            assert snapshot.quality["suspensions"] == [
                {"first_session_ms": _ms("2024-04-17"), "last_session_ms": _ms("2024-04-19"), "sessions": 3}]
        finally:
            snapshot.close()
    finally:
        runtime.shutdown()


def test_a_monthly_run_completes(tmp_path: Path) -> None:
    _, record = _run(tmp_path, "1M", _sessions("2021-01-04", "2024-06-28"))
    assert record["state"] == "COMPLETED", record


def test_native_pine_takes_the_weeks_and_months_of_the_dataset_range(tmp_path: Path) -> None:
    from app.backtest.native import timeframe

    # The data starts on Tuesday 2 January (New Year's Monday is closed) and ends on Friday 28 June:
    # every bucket spans past the range, yet each one is a final bar.
    service, manifest = _import(tmp_path, _sessions("2024-01-02", "2024-06-28"))
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"},
        data_dir=tmp_path, klines_db_path=tmp_path / "candlescope.db", replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    try:
        start_ms, end_ms = int(manifest["first_open_ms"]), int(manifest["last_open_ms"]) + DAY_MS - 1
        for interval, first, last, count in (("1w", "2024-01-01", "2024-06-24", 25), ("1M", "2024-01-01", "2024-06-01", 6)):
            range_ = {"dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
                      "start_time_ms": start_ms, "end_time_ms": end_ms, "interval": interval,
                      "exchange": "local", "market_type": "spot"}
            snapshot = runtime.preview_snapshot(**range_)
            bars, _, _ = runtime.native._freeze_with_quality({
                **range_, "snapshot_hash": snapshot["snapshot_hash"],
                "context": {"symbol": manifest["symbol"], "timeframe": timeframe(interval)}})
            days = [_day(bar["time"] * 1000) for bar in bars]
            assert (days[0], days[-1], len(days)) == (first, last, count), interval
        # Ending at noon on the last Friday, or starting at noon on the first Tuesday, a week is
        # not whole, as a daily bar would not be.
        for start, end in ((start_ms, _ms("2024-06-28") + DAY_MS // 2), (start_ms + DAY_MS // 2, end_ms)):
            range_ = {"dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
                      "start_time_ms": start, "end_time_ms": end, "interval": "1w",
                      "exchange": "local", "market_type": "spot"}
            snapshot = runtime.preview_snapshot(**range_)
            with pytest.raises(BacktestError, match="whole confirmed bars"):
                runtime.native._freeze_with_quality({**range_, "snapshot_hash": snapshot["snapshot_hash"]})
    finally:
        runtime.shutdown()


def test_a_run_takes_only_weeks_whose_sessions_lie_in_its_range(tmp_path: Path) -> None:
    service, manifest = _import(tmp_path, _sessions("2024-02-26", "2024-04-12"))
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"},
        data_dir=tmp_path, klines_db_path=tmp_path / "candlescope.db", replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    try:
        def weeks(start: str, end: str) -> list[str]:
            snapshot = runtime.snapshots.open(runtime._dataset_ref(
                dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"], snapshot_hash="",
                start_time_ms=_ms(start), end_time_ms=_ms(end) + DAY_MS - 1, interval="1w",
                exchange="local", market_type="spot"))
            try:
                bars = [event for event in snapshot.events if event.role == "BARS"]
                # A week closes at the end of its calendar week, like every 1w bar.
                assert all(event.event_time_ms == event.payload["close_time_ms"] for event in bars)
                return [_day(event.payload["open_time_ms"]) for event in bars]
            finally:
                snapshot.close()

        assert weeks("2024-02-26", "2024-03-29") == ["2024-02-26", "2024-03-04", "2024-03-11", "2024-03-18", "2024-03-25"]
        # Ending on Tuesday 19 March, the week of the 18th would bring Wednesday to Friday's prices.
        assert weeks("2024-02-26", "2024-03-19") == ["2024-02-26", "2024-03-04", "2024-03-11"]
        # Starting on Wednesday 28 February, the first week would bring Monday and Tuesday's.
        assert weeks("2024-02-28", "2024-03-29") == ["2024-03-04", "2024-03-11", "2024-03-18", "2024-03-25"]
        # The Qingming week trades Monday to Wednesday.
        assert weeks("2024-04-01", "2024-04-03") == ["2024-04-01"]
    finally:
        runtime.shutdown()


def test_a_history_cursor_inside_a_week_reads_the_week_whole(tmp_path: Path) -> None:
    service, manifest = _import(tmp_path, _sessions("2024-03-04", "2024-03-15"))
    whole = service.query(manifest["dataset_id"], interval="1w", limit=10)["data"]
    page = service.query(manifest["dataset_id"], interval="1w", limit=10, before_ms=_ms("2024-03-13"))["data"]
    assert page == whole


def test_the_last_week_is_final_by_the_schedule_recorded_at_import(tmp_path: Path) -> None:
    import json

    service, manifest = _import(tmp_path, _sessions("2024-02-19", "2024-02-23"))
    assert manifest["calendar_tail"] == {"session_after_data": "2024-02-26"}
    assert [row[0] for row in _bars(service, manifest, "1w")] == ["2024-02-19"]
    revision = tmp_path / "local" / manifest["dataset_id"] / manifest["data_epoch"].removeprefix("sha256:")

    def recorded(tail: dict | None, known_through: str | None = None) -> list[tuple]:
        stored = json.loads((revision / "manifest.json").read_text(encoding="utf-8"))
        if tail is None:
            stored.pop("calendar_tail", None)
        else:
            stored["calendar_tail"] = tail
        (revision / "manifest.json").write_text(json.dumps(stored), encoding="utf-8")
        if known_through is not None:
            receipt = json.loads((revision / "import-receipt.json").read_text(encoding="utf-8"))
            receipt["calendar"]["known_through"] = known_through
            (revision / "import-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        return _bars(service, manifest, "1w")

    # The revision's own facts decide, whatever the installed calendar says later.
    assert recorded({"session_after_data": "2024-02-24"}) == []
    assert recorded({"session_after_data": None, "known_through": "2024-02-23"}) == []
    assert [row[0] for row in recorded({"session_after_data": None, "known_through": "2024-02-25"})] == ["2024-02-19"]
    # Revisions imported before these facts were kept still respect the receipt's horizon.
    assert recorded(None, known_through="2024-02-23") == []


def test_an_unconfirmed_last_day_leaves_its_week_out(tmp_path: Path) -> None:
    service, manifest = _import(tmp_path, _sessions("2024-02-19", "2024-02-23"), last_bar_closed=False)
    assert _bars(service, manifest, "1w") == []
    assert service.load_canonical_bars(manifest["dataset_id"], data_epoch=manifest["data_epoch"], interval="1w")[1] == []


def test_a_suspended_week_after_a_holiday_monday_is_reported_from_its_first_session(tmp_path: Path) -> None:
    dates = [value for value in _sessions("2024-05-27", "2024-06-28") if not "2024-06-10" <= value <= "2024-06-14"]
    _, manifest = _import(tmp_path, dates)
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"},
        data_dir=tmp_path, klines_db_path=tmp_path / "candlescope.db", replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    try:
        # The run starts on Tuesday 11 June, the week's first session after the Dragon Boat Monday.
        snapshot = runtime.snapshots.open(runtime._dataset_ref(
            dataset_id=manifest["dataset_id"], data_epoch=manifest["data_epoch"], snapshot_hash="",
            start_time_ms=_ms("2024-06-11"), end_time_ms=_ms("2024-06-28") + DAY_MS - 1, interval="1w",
            exchange="local", market_type="spot"))
        try:
            assert snapshot.quality["suspensions"] == [
                {"first_session_ms": _ms("2024-06-11"), "last_session_ms": _ms("2024-06-14"), "sessions": 4}]
        finally:
            snapshot.close()
    finally:
        runtime.shutdown()


def test_pine_requested_data_takes_weekly_contexts_of_the_dataset_range(tmp_path: Path) -> None:
    from app.backtest.pine_requested_data import load_contexts

    _, manifest = _import(tmp_path, _sessions("2024-01-02", "2024-06-28"))
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"},
        data_dir=tmp_path, klines_db_path=tmp_path / "candlescope.db", replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    try:
        range_ = {"dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
                  "start_time_ms": int(manifest["first_open_ms"]),
                  "end_time_ms": int(manifest["last_open_ms"]) + DAY_MS - 1, "interval": "1w",
                  "exchange": "local", "market_type": "spot"}
        snapshot = runtime.preview_snapshot(**range_)
        contexts = load_contexts(tmp_path / "local", [{**range_, "snapshot_hash": snapshot["snapshot_hash"],
                                                       "symbol": manifest["symbol"], "timeframe": "1W"}])
        assert len(contexts) == 1
    finally:
        runtime.shutdown()


def test_the_tail_fact_is_part_of_the_revision_identity(tmp_path: Path, monkeypatch) -> None:
    service, manifest = _import(tmp_path, _sessions("2024-02-19", "2024-02-21"))
    path = tmp_path / "bars.csv"
    options = LocalImportOptions(name="A-share fixture", symbol="SH600000", interval="1d", timezone_name="UTC",
                                 timestamp_unit="iso", calendar_id=CN, dataset_id=manifest["dataset_id"])
    # The same file under the same schedule is the same revision.
    assert service.import_csv(path, options)["data_epoch"] == manifest["data_epoch"]
    # A schedule that settles the last week differently makes a new one.
    monkeypatch.setattr(LocalDatasetService, "_calendar_tail",
                        staticmethod(lambda calendar, last_open_ms: {"session_after_data": "2024-02-26"}))
    assert service.import_csv(path, options)["data_epoch"] != manifest["data_epoch"]


def test_capabilities_advertise_calendar_weeks_and_months(tmp_path: Path, monkeypatch) -> None:
    from tests.test_local_data_api import _client

    resampling = _client(tmp_path, monkeypatch).get("/api/v1/local/capabilities").json()["resampling"]
    assert resampling["import_calendar_source_interval"] == "1d"
    assert resampling["import_calendar_alignments"] == ["weekly_monday", "calendar_month"]
