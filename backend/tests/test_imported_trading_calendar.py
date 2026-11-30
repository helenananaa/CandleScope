"""ADR-DATA-002 D2e: imported daily datasets on an exchange trading calendar."""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from app.backtest.chart_context import ChartBacktestContextResolver
from app.backtest.errors import BacktestError
from app.backtest.native import PROTOCOL, timeframe
from app.backtest.runtime import BacktestRuntime
from app.core.config import load_backtest_settings
from app.data_engine.history.calendar import CalendarRegistry, get_history_calendar_registry
from app.data_engine.history.exchange_date_calendar import (
    CN_A_SHARE_DAILY_CALENDAR_ID,
    ExchangeDateCalendar,
    build_cn_a_share_calendar,
)
from app.data_engine.history.expected_bars import calendar_by_id, follows, session_calendar
from app.data_engine.interval_policy import parse_interval_spec
from app.local_data import LocalDatasetError, LocalDatasetService, LocalImportOptions


DAY_MS = 86_400_000
CN = CN_A_SHARE_DAILY_CALENDAR_ID


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _day(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()


def _write_csv(path: Path, dates: list[str], *, start: float = 10.0) -> Path:
    rows = ["time,open,high,low,close,volume"]
    price = start
    for index, value in enumerate(dates):
        step = 0.4 if (index // 4) % 2 == 0 else -0.4
        close = price + step
        rows.append(f"{value},{price:.2f},{max(price, close) + 0.1:.2f},{min(price, close) - 0.1:.2f},{close:.2f},{100 + index}")
        price = close
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _import(service: LocalDatasetService, path: Path, **overrides) -> dict:
    options = {
        "name": "A-share fixture",
        "symbol": "SH600000",
        "interval": "1d",
        "timezone_name": "UTC",
        "timestamp_unit": "iso",
        "calendar_id": CN,
        **overrides,
    }
    return service.import_csv(path, LocalImportOptions(**options))


# --- the calendar ------------------------------------------------------------


def test_a_share_calendar_follows_shanghai_trading_dates() -> None:
    calendar = build_cn_a_share_calendar()
    assert calendar.calendar_id == CN
    assert calendar.first_session == date(1990, 12, 19)
    assert calendar.known_through >= date(2026, 12, 31)
    # 2024 had 242 sessions; the Spring Festival closed 2024-02-09..2024-02-18.
    assert calendar.count_expected(_ms("2024-01-01"), _ms("2024-12-31"), "1d") == 242
    assert _day(calendar.next_expected_open(_ms("2024-02-08"), "1d")) == "2024-02-19"
    assert _day(calendar.previous_expected_open(_ms("2024-02-19"), "1d")) == "2024-02-08"
    assert follows(calendar, "1d", _ms("2024-01-05"), _ms("2024-01-08"))
    assert calendar.first_expected_open(_ms("2024-02-10"), _ms("2024-02-18"), "1d") is None
    assert calendar.previous_expected_open(_ms("1990-12-19"), "1d") is None
    segments = calendar.open_segments(_ms("2024-01-01"), _ms("2024-01-14"), "1d")
    assert [(_day(item.start_ms), _day(item.end_ms)) for item in segments] == [
        ("2024-01-02", "2024-01-05"),
        ("2024-01-08", "2024-01-12"),
    ]
    assert calendar.bucket_end_ms(_ms("2024-01-02"), "1d") == _ms("2024-01-03")


def test_a_suspension_follows_on_the_a_share_calendar() -> None:
    calendar = build_cn_a_share_calendar()
    assert follows(calendar, "1d", _ms("2024-02-08"), _ms("2024-02-19"))
    assert follows(calendar, "1d", _ms("2024-01-02"), _ms("2024-01-05"))
    assert not follows(calendar, "1d", _ms("2024-01-05"), _ms("2024-01-02"))
    assert not follows(calendar, "1d", _ms("2024-01-05"), _ms("2024-01-06"))
    crypto = get_history_calendar_registry().get("crypto.24x7.utc")
    assert not follows(crypto, "1d", _ms("2024-01-02"), _ms("2024-01-05"))


def test_the_calendar_refuses_dates_it_does_not_know_and_intraday_bars() -> None:
    calendar = build_cn_a_share_calendar()
    beyond = calendar.known_end_ms
    last = calendar.last_expected_open(beyond - 30 * DAY_MS, beyond - 1, "1d")
    assert last is not None
    with pytest.raises(ValueError, match="known only through"):
        calendar.next_expected_open(last, "1d")
    with pytest.raises(ValueError, match="known only through"):
        calendar.count_expected(beyond - DAY_MS, beyond + 10 * DAY_MS, "1d")
    with pytest.raises(ValueError, match="known only through"):
        calendar.first_expected_open(beyond, beyond + 10 * DAY_MS, "1d")
    with pytest.raises(ValueError, match="daily"):
        calendar.first_expected_open(_ms("2024-01-02"), _ms("2024-01-03"), "1h")
    # A session inside the known schedule is still found from a range past it.
    assert calendar.first_expected_open(last, beyond + DAY_MS, "1d") == last


def test_any_process_resolves_the_calendar_from_the_default_registry() -> None:
    calendar = calendar_by_id(CN)
    assert isinstance(calendar, ExchangeDateCalendar)
    assert session_calendar(calendar) is calendar
    assert CN in get_history_calendar_registry().ids()
    assert CalendarRegistry(include_defaults=False).get(CN) is None


def test_registered_factories_are_built_once() -> None:
    built: list[int] = []
    sessions = (date(2024, 1, 2), date(2024, 1, 3))

    def factory() -> ExchangeDateCalendar:
        built.append(1)
        return ExchangeDateCalendar(calendar_id="test.dates", sessions=sessions, known_through=date(2024, 1, 31), source="test")

    registry = CalendarRegistry(include_defaults=False)
    registry.register_factory("test.dates", factory)
    assert "test.dates" in registry.ids()
    assert registry.get("test.dates") is registry.get("test.dates")
    assert built == [1]
    with pytest.raises(ValueError, match="already registered"):
        registry.register_factory("test.dates", factory)


# --- importing -----------------------------------------------------------------


def test_closures_are_not_gaps_but_a_missing_session_is(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    # 02-09..02-18 is the Spring Festival; 02-20 is a session left out (a suspension).
    path = _write_csv(tmp_path / "bars.csv", ["2024-02-07", "2024-02-08", "2024-02-19", "2024-02-21", "2024-02-22"])
    manifest = _import(service, path)
    assert manifest["calendar_id"] == CN
    assert manifest["excluded_range_count"] == 1
    details = service.revision_details(manifest["dataset_id"], manifest["data_epoch"])
    assert details["quality"]["excluded_ranges"] == [
        {"start_ms": _ms("2024-02-20"), "end_ms": _ms("2024-02-21"), "reason": "source_gap", "missing_bars": 1},
    ]
    assert details["receipt"]["calendar"]["calendar_id"] == CN
    assert details["receipt"]["calendar"]["source"].startswith("exchange_calendars ")


def test_rows_off_the_calendar_are_refused(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    weekend = _write_csv(tmp_path / "weekend.csv", ["2024-02-08", "2024-02-10"])
    with pytest.raises(LocalDatasetError, match="Row 3: 2024-02-10T00:00:00Z is not a trading day") as raised:
        _import(service, weekend)
    assert raised.value.code == "calendar_session_mismatch"

    # Dates read as Shanghai midnight open at 16:00 UTC the day before.
    shanghai = _write_csv(tmp_path / "shanghai.csv", ["2024-02-07", "2024-02-08"])
    with pytest.raises(LocalDatasetError) as raised:
        _import(service, shanghai, timezone_name="Asia/Shanghai")
    assert raised.value.code == "calendar_session_mismatch"

    known = build_cn_a_share_calendar().known_through
    future = _write_csv(tmp_path / "future.csv", [date.fromordinal(known.toordinal() + 5).isoformat()])
    with pytest.raises(LocalDatasetError) as raised:
        _import(service, future)
    assert raised.value.code == "calendar_range_unavailable"


def test_the_calendar_must_be_known_and_fit_the_interval(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    path = _write_csv(tmp_path / "bars.csv", ["2024-02-07", "2024-02-08"])
    with pytest.raises(LocalDatasetError) as raised:
        _import(service, path, calendar_id="xnys.regular")
    assert raised.value.code == "calendar_unknown"
    with pytest.raises(LocalDatasetError) as raised:
        _import(service, path, interval="1h")
    assert raised.value.code == "calendar_interval_unsupported"


def test_datasets_without_a_calendar_keep_their_epoch(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    path = tmp_path / "golden.csv"
    path.write_text(
        "time,open,high,low,close,volume\n"
        "2024-02-07,10,11,9,10.5,100\n2024-02-08,10.5,11,10,10.8,120\n"
        "2024-02-19,10.8,12,10.6,11.9,300\n2024-02-21,11.9,12.2,11.5,12,90\n",
        encoding="utf-8",
    )
    plain = _import(service, path, symbol="SH600000", name="g", calendar_id=None)
    # Epoch of this file before D2e (integration/multi-asset-data 620d3f6d7).
    assert plain["data_epoch"] == "sha256:6b4cc78443ec3db3f3f390006ce49cdadda2aab4a60578d7fbebbacfb530dd10"
    assert "calendar_id" not in plain
    assert plain["excluded_range_count"] == 2
    on_calendar = _import(service, path, symbol="SH600000", name="g")
    assert on_calendar["data_epoch"] != plain["data_epoch"]
    assert on_calendar["excluded_range_count"] == 1


def test_a_revision_keeps_the_dataset_calendar(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    first = _import(service, _write_csv(tmp_path / "a.csv", ["2024-02-07", "2024-02-08"]))
    revised = _import(
        service,
        _write_csv(tmp_path / "b.csv", ["2024-02-07", "2024-02-08", "2024-02-19"]),
        dataset_id=first["dataset_id"],
        calendar_id=None,
    )
    assert revised["calendar_id"] == CN
    plain = _import(service, _write_csv(tmp_path / "c.csv", ["2024-02-07", "2024-02-08"]), calendar_id=None)
    with pytest.raises(LocalDatasetError) as raised:
        _import(service, _write_csv(tmp_path / "d.csv", ["2024-02-07"]), dataset_id=plain["dataset_id"])
    assert raised.value.code == "dataset_identity_mismatch"


def test_calendar_datasets_derive_no_fixed_multi_day_grid(tmp_path: Path) -> None:
    # Weeks and months of trading days are derived (D2i, test_calendar_weeks_months.py).
    service = LocalDatasetService(tmp_path / "local")
    manifest = _import(service, _write_csv(tmp_path / "bars.csv", ["2024-02-07", "2024-02-08", "2024-02-19"]))
    rows = service.query(manifest["dataset_id"], interval="1d", limit=10)
    assert rows["count"] == 3
    with pytest.raises(LocalDatasetError) as raised:
        service.query(manifest["dataset_id"], interval="2d", limit=10)
    assert raised.value.code == "interval_not_composable"
    # Host snapshots on a session calendar keep their derived intervals.
    snapshot = {"interval": "1m", "alignment_offset_ms": 0, "calendar_id": "twelvedata.exchange-date.weekdays.utc"}
    assert service.resolve_interval(snapshot, "5m").derived


# --- strategy runs ---------------------------------------------------------------


def _trading_days(start: str, count: int) -> list[str]:
    calendar = build_cn_a_share_calendar()
    opens = list(calendar.expected_opens(_ms(start), _ms(start) + 500 * DAY_MS, "1d"))[:count]
    return [_day(value) for value in opens]


def _start_runtime(tmp_path: Path, *, environment: dict[str, str] | None = None) -> BacktestRuntime:
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1", **(environment or {})},
        data_dir=tmp_path,
        klines_db_path=tmp_path / "candlescope.db",
        replay_db_path=tmp_path / "replay.db",
    )
    return BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")


def test_the_snapshot_lists_suspensions_and_keeps_sequences(tmp_path: Path) -> None:
    dates = _trading_days("2024-01-02", 12)
    service = LocalDatasetService(tmp_path / "local")
    manifest = _import(service, _write_csv(tmp_path / "bars.csv", dates[:4] + dates[6:]))
    runtime = _start_runtime(tmp_path)
    try:
        preview = runtime.preview_snapshot(
            dataset_id=manifest["dataset_id"],
            data_epoch=manifest["data_epoch"],
            start_time_ms=int(manifest["first_open_ms"]),
            end_time_ms=int(manifest["last_open_ms"]) + DAY_MS - 1,
            interval="1d",
        )
        assert preview["first_sequence"] == 1
        assert preview["last_sequence"] == 10
        assert preview["quality"]["suspensions"] == [
            {"first_session_ms": _ms(dates[4]), "last_session_ms": _ms(dates[5]), "sessions": 2},
        ]
    finally:
        runtime.shutdown()


def test_a_native_run_records_the_suspensions_of_its_range(tmp_path: Path) -> None:
    dates = _trading_days("2024-01-02", 12)
    service = LocalDatasetService(tmp_path / "local")
    manifest = _import(service, _write_csv(tmp_path / "bars.csv", dates[:4] + dates[6:]))
    runtime = _start_runtime(tmp_path)
    try:
        start_ms = int(manifest["first_open_ms"])
        end_ms = int(manifest["last_open_ms"]) + DAY_MS - 1
        snapshot = runtime.preview_snapshot(
            dataset_id=manifest["dataset_id"],
            data_epoch=manifest["data_epoch"],
            start_time_ms=start_ms,
            end_time_ms=end_ms,
            interval="1d",
            exchange="local",
            market_type="spot",
        )
        payload = {
            "language": "pine",
            "source": '//@version=6\nstrategy("t")\n',
            "dataset_id": manifest["dataset_id"],
            "data_epoch": manifest["data_epoch"],
            "snapshot_hash": snapshot["snapshot_hash"],
            "start_time_ms": start_ms,
            "end_time_ms": end_ms,
            "interval": "1d",
            "exchange": "local",
            "market_type": "spot",
            "context": {"symbol": manifest["symbol"], "timeframe": timeframe("1d")},
        }
        runtime.native.resolver = lambda language: {
            "command": ["python", "-m", "fake.native_strategy"], "installation": None,
        }
        entered, release = threading.Event(), threading.Event()
        identity = {"protocol": PROTOCOL}

        def runner(plugin, wire, **kwargs):
            if wire.get("operation") == "describe":
                return {"identity": identity}
            entered.set()
            release.wait(5)
            return {"identity": identity, "execution_mode": "NATIVE", "account_authority": "pine-compat-runtime"}

        runtime.native.runner = runner
        record = runtime.native.create(payload, "suspended")
        assert runtime.native.get(record["run_id"])["suspensions"] == [
            {"first_session_ms": _ms(dates[4]), "last_session_ms": _ms(dates[5]), "sessions": 2},
        ]
        assert entered.wait(3)
        assert runtime.native.cancel(record["run_id"])["state"] == "CANCELLED"
        release.set()
        runtime.native.pool.shutdown(wait=True)
        assert runtime.native.get(record["run_id"])["result"] is None
    finally:
        runtime.shutdown()


def test_suspensions_at_the_range_edges_are_clipped(tmp_path: Path) -> None:
    dates = _trading_days("2024-01-02", 12)
    service = LocalDatasetService(tmp_path / "local")
    manifest = _import(service, _write_csv(tmp_path / "bars.csv", dates[:4] + dates[6:]))
    runtime = _start_runtime(tmp_path)
    try:
        preview = runtime.preview_snapshot(
            dataset_id=manifest["dataset_id"],
            data_epoch=manifest["data_epoch"],
            start_time_ms=_ms(dates[5]),
            end_time_ms=int(manifest["last_open_ms"]) + DAY_MS - 1,
            interval="1d",
        )
        assert preview["quality"]["suspensions"] == [
            {"first_session_ms": _ms(dates[5]), "last_session_ms": _ms(dates[5]), "sessions": 1},
        ]
        assert preview["first_sequence"] == 1

        preview = runtime.preview_snapshot(
            dataset_id=manifest["dataset_id"],
            data_epoch=manifest["data_epoch"],
            start_time_ms=int(manifest["first_open_ms"]),
            end_time_ms=_ms(dates[4]) + DAY_MS - 1,
            interval="1d",
        )
        assert preview["quality"]["suspensions"] == [
            {"first_session_ms": _ms(dates[4]), "last_session_ms": _ms(dates[4]), "sessions": 1},
        ]
    finally:
        runtime.shutdown()


def test_research_context_on_an_import_calendar_is_not_gapped(tmp_path: Path) -> None:
    dates = _trading_days("2024-01-02", 12)
    service = LocalDatasetService(tmp_path / "local")
    path = _write_csv(tmp_path / "bars.csv", dates[:4] + dates[6:])
    with_calendar = _import(service, path, calendar_id=CN)
    without_calendar = _import(service, path, name="A-share fixture without a calendar", calendar_id=None)
    runtime = _start_runtime(tmp_path)
    try:
        context = runtime.freeze_imported_research_context(
            dataset_id=with_calendar["dataset_id"],
            data_epoch=with_calendar["data_epoch"],
            interval="1d",
            start_time_ms=int(with_calendar["first_open_ms"]),
            end_time_ms=int(with_calendar["last_open_ms"]) + DAY_MS - 1,
            symbol=with_calendar["symbol"],
        )
        assert context.quality_summary.status == "ok"
        assert context.quality_summary.excluded_range_count == 1

        context = runtime.freeze_imported_research_context(
            dataset_id=without_calendar["dataset_id"],
            data_epoch=without_calendar["data_epoch"],
            interval="1d",
            start_time_ms=int(without_calendar["first_open_ms"]),
            end_time_ms=int(without_calendar["last_open_ms"]) + DAY_MS - 1,
            symbol=without_calendar["symbol"],
        )
        assert context.quality_summary.status == "gap"
    finally:
        runtime.shutdown()


def _run_sma(tmp_path: Path, calendar_id: str | None, dates: list[str]) -> tuple[dict, dict | None]:
    service = LocalDatasetService(tmp_path / "local")
    path = _write_csv(tmp_path / "bars.csv", dates)
    manifest = _import(service, path, calendar_id=calendar_id)
    runtime = _start_runtime(tmp_path)
    try:
        end_ms = int(manifest["last_open_ms"]) + DAY_MS - 1
        preview = runtime.preview_snapshot(
            dataset_id=manifest["dataset_id"],
            data_epoch=manifest["data_epoch"],
            start_time_ms=int(manifest["first_open_ms"]),
            end_time_ms=end_ms,
            interval="1d",
        )
        created = runtime.service.create_run(
            {
                "strategy_revision_id": "builtin-sma-cross-v1",
                "dataset_id": manifest["dataset_id"],
                "data_epoch": manifest["data_epoch"],
                "snapshot_hash": preview["snapshot_hash"],
                "fidelity_mode": "BAR_APPROX",
                "start_time_ms": int(manifest["first_open_ms"]),
                "end_time_ms": end_ms,
                "interval": "1d",
                "parameters": {"fast": 3, "slow": 5},
            },
            idempotency_key=f"d2e-{calendar_id}",
        )
        deadline = time.monotonic() + 30
        run_id = str(created["run_id"])
        record = created
        while time.monotonic() < deadline:
            record = runtime.service.get_run(run_id)
            if record["state"] in {"COMPLETED", "FAILED"}:
                break
            time.sleep(0.05)
        report = runtime.service.get_report(run_id) if record["state"] == "COMPLETED" else None
        return record, report
    finally:
        runtime.shutdown()


def test_a_strategy_runs_across_market_closures(tmp_path: Path) -> None:
    record, _ = _run_sma(tmp_path, CN, _trading_days("2024-01-02", 60))
    assert record["state"] == "COMPLETED", record


def test_a_daily_run_can_span_more_than_a_year(tmp_path: Path) -> None:
    dates = _trading_days("2023-01-03", 300)
    assert _ms(dates[-1]) - _ms(dates[0]) > 365 * DAY_MS
    record, report = _run_sma(tmp_path, CN, dates)
    assert record["state"] == "COMPLETED", record
    assert report["fills"]


def test_trade_runs_keep_the_horizon_ceiling(tmp_path: Path) -> None:
    runtime = _start_runtime(tmp_path)
    try:
        with pytest.raises(BacktestError, match="^BUDGET_EXCEEDED"):
            runtime.service._identity_from_payload(
                {
                    "fidelity_mode": "AGG_TRADE_EXECUTION",
                    "start_time_ms": 0,
                    "end_time_ms": 400 * DAY_MS,
                },
            )
    finally:
        runtime.shutdown()


def test_time_bound_bar_runs_keep_the_horizon_ceiling(tmp_path: Path) -> None:
    window = {"fidelity_mode": "BAR_APPROX", "start_time_ms": 0, "end_time_ms": 400 * DAY_MS}
    runtime = _start_runtime(tmp_path)
    try:
        with pytest.raises(BacktestError, match="^BUDGET_EXCEEDED"):
            runtime.service._identity_from_payload({**window, "funding_mode": "FIXED_SCENARIO"})
        with pytest.raises(BacktestError, match="^BUDGET_EXCEEDED"):
            runtime.service._identity_from_payload({**window, "contract_data_mode": "HISTORICAL_CONTRACT_V1"})
        # The legacy account applies a nonzero rate every interval even with funding_mode left out.
        with pytest.raises(BacktestError, match="^BUDGET_EXCEEDED"):
            runtime.service._identity_from_payload({**window, "funding_rate": "0.0001"})
        # Without synthetic funding the window passes the time check and stops at the next one.
        with pytest.raises(BacktestError, match="^SCHEMA_UNKNOWN_FIELD"):
            runtime.service._identity_from_payload({**window, "funding_mode": "OFF"})
    finally:
        runtime.shutdown()


def test_bar_runs_stay_within_the_bar_row_ceiling(tmp_path: Path) -> None:
    dates = _trading_days("2024-01-02", 60)
    service = LocalDatasetService(tmp_path / "local")
    manifest = _import(service, _write_csv(tmp_path / "bars.csv", dates), calendar_id=CN)
    runtime = _start_runtime(tmp_path, environment={"BACKTEST_MAX_BAR_ROWS": "50"})
    try:
        with pytest.raises(BacktestError, match="^BUDGET_EXCEEDED: Snapshot currently supports at most 50 bars$"):
            runtime.preview_snapshot(
                dataset_id=manifest["dataset_id"],
                data_epoch=manifest["data_epoch"],
                start_time_ms=int(manifest["first_open_ms"]),
                end_time_ms=int(manifest["last_open_ms"]) + DAY_MS - 1,
                interval="1d",
            )
    finally:
        runtime.shutdown()


def test_a_strategy_runs_through_a_suspension(tmp_path: Path) -> None:
    dates = _trading_days("2024-01-02", 60)
    record, report = _run_sma(tmp_path, CN, dates[:20] + dates[25:])
    assert record["state"] == "COMPLETED", record
    assert report is not None
    suspensions = report["data_quality"]["suspensions"]
    assert len(suspensions) == 1
    assert suspensions[0]["sessions"] == 5
    assert report["fills"]
    assert all(
        not _ms(dates[20]) <= int(fill["event_time_ms"]) < _ms(dates[24]) + DAY_MS
        for fill in report["fills"]
    )


def test_without_a_calendar_closures_still_stop_the_run(tmp_path: Path) -> None:
    record, _ = _run_sma(tmp_path, None, _trading_days("2024-01-02", 60))
    assert record["state"] == "FAILED"
    assert "DATA_GAP_REJECTED" in str(record.get("error_code") or record.get("error_message") or record)


def test_imported_stock_bars_are_complete_across_a_suspension() -> None:
    start_ms = _ms("2024-01-02")
    end_ms = _ms("2024-01-06") - 1
    preview = {
        "market_row_count": 3,
        "first_sequence": 1,
        "last_sequence": 3,
        "coverage_start_ms": start_ms,
        "coverage_end_ms": end_ms,
        "quality": {"excluded_ranges": [{"start_ms": _ms("2024-01-03"), "end_ms": _ms("2024-01-04")}]},
    }
    interval = parse_interval_spec("1d")
    assert ChartBacktestContextResolver._preview_is_complete(
        preview, interval, start_ms, end_ms, calendar=build_cn_a_share_calendar(),
    )
    assert not ChartBacktestContextResolver._preview_is_complete(
        preview, interval, start_ms, end_ms, calendar=None,
    )
