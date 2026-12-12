from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
import time
from pathlib import Path

import pytest

from app.market_dataset.snapshot import MarketEvent
from app.simulation.cost_sensitivity import build_cost_sensitivity_matrix
from app.simulation.execution_realism import (
    BAR_PATH_SCENARIO,
    EXECUTION_REALISM_V2,
    parse_execution_realism,
)
from app.simulation.kernel import SimulationKernel
from app.simulation.trade_kernel import TradeSimulationKernel
from app.backtest.runtime import BacktestRuntime
from app.core.config import load_backtest_settings
from app.local_data.service import LocalDatasetService, LocalImportOptions


def _bar(sequence: int, volume: str = "10") -> MarketEvent:
    return MarketEvent(
        sequence=sequence,
        event_time_ms=sequence * 60_000,
        role="BARS",
        payload={
            "open": "100",
            "high": "101",
            "low": "99",
            "close": "100",
            "volume": volume,
        },
    )


def _trade(sequence: int, *, time_ms: int | None = None, qty: str = "2") -> MarketEvent:
    return MarketEvent(
        sequence=sequence,
        event_time_ms=sequence * 100 if time_ms is None else time_ms,
        role="TRADES",
        payload={
            "source_event_kind": "AGG_TRADE",
            "source_sequence": 10_000 + sequence,
            "tie_break": f"AGG_TRADE:{10_000 + sequence}",
            "price": "100",
            "qty": qty,
        },
    )


def _bar_v2(**values: object) -> SimulationKernel:
    return SimulationKernel(
        execution_model_revision=EXECUTION_REALISM_V2,
        participation_rate=Decimal(str(values.get("participation_rate") or "0.1")),
        bar_path_scenario=BAR_PATH_SCENARIO,
        order_end_policy=str(values.get("order_end_policy") or "CANCEL_AT_END"),
        slippage_bps=Decimal("0"),
    )


def _trade_v2(**values: object) -> TradeSimulationKernel:
    return TradeSimulationKernel(
        execution_model_revision=EXECUTION_REALISM_V2,
        participation_rate=Decimal(str(values.get("participation_rate") or "0.1")),
        latency_ms=int(values.get("latency_ms") or 0),
        latency_events=int(values.get("latency_events") or 0),
        order_end_policy=str(values.get("order_end_policy") or "CANCEL_AT_END"),
    )


def test_bar_volume_capacity_partially_fills_across_bars_and_traces_sources() -> None:
    events = tuple(_bar(index) for index in range(1, 5))
    result = _bar_v2().run(
        events,
        lambda _visible, event: (
            [{"side": "BUY", "type": "MARKET", "qty": "3"}]
            if event.sequence == 1
            else []
        ),
        finalize=True,
    )
    assert [fill["qty"] for fill in result.fills] == [
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
    ]
    assert [fill["source_sequence"] for fill in result.fills] == [2, 3, 4]
    assert all(
        str(fill["source_event_hash"]).startswith("sha256:") for fill in result.fills
    )
    states = [item["state"] for item in result.ledger["order_events"]]
    assert states == ["NEW", "ACCEPTED", "OPEN", "PARTIAL", "PARTIAL", "FILLED"]


def test_bar_capacity_is_shared_in_order_acceptance_order() -> None:
    result = _bar_v2(participation_rate="0.1").run(
        (_bar(1), _bar(2)),
        lambda _visible, event: (
            [
                {"side": "BUY", "type": "MARKET", "qty": "0.75"},
                {"side": "BUY", "type": "MARKET", "qty": "0.75"},
            ]
            if event.sequence == 1
            else []
        ),
        finalize=True,
    )
    assert [(fill["order_id"], fill["qty"]) for fill in result.fills] == [
        ("ord-1", Decimal("0.75")),
        ("ord-2", Decimal("0.25")),
    ]


@pytest.mark.parametrize(
    ("kind", "order_type", "has_step", "volume", "filled"),
    [
        ("bar", "MARKET", True, "0.015", "0.001"),
        ("tape", "MARKET", True, "0.015", "0.001"),
        ("tape", "LIMIT", True, "0.015", "0.001"),
        ("tape", "STOP", True, "0.015", "0.001"),
        ("tape", "STOP_LIMIT", True, "0.015", "0.001"),
        ("bar", "MARKET", True, "0.005", "0"),
        ("tape", "MARKET", True, "0.005", "0"),
        ("bar", "MARKET", False, "0.015", "0.0015"),
        ("tape", "MARKET", False, "0.015", "0.0015"),
    ],
)
def test_participation_fill_respects_the_quantity_step(
    kind, order_type, has_step, volume, filled
):
    from tests.test_backtest_account_v2_m4 import event, rules

    is_bar = kind == "bar"
    options = dict(execution_model_revision=EXECUTION_REALISM_V2,
                   participation_rate=Decimal("0.1"))
    if is_bar:
        options["bar_path_scenario"] = BAR_PATH_SCENARIO
    bootstrap = ()
    if has_step:
        options.update(account_model="LINEAR_PERP_ONE_WAY_V2", funding_mode="HISTORICAL_REQUIRED")
        instrument = rules()
        bootstrap = (
            replace(instrument, payload={**instrument.payload, "min_notional": "0.01"}),
            event("MARK_INDEX", 2, mark_price="100", index_price="100"),
        )
    kernel = (SimulationKernel if is_bar else TradeSimulationKernel)(**options)
    start = 3 if has_step else 1
    rows = tuple(
        _bar(sequence, size) if is_bar else _trade(sequence, qty=size)
        for sequence, size in enumerate(("10", volume, "10"), start=start)
    )
    opening = {"side": "BUY", "type": order_type, "qty": "0.1", "tif": "IOC"}
    if order_type in {"LIMIT", "STOP_LIMIT"}:
        opening["limit_price"] = "100"
    if order_type in {"STOP", "STOP_LIMIT"}:
        opening["stop_price"] = "100"

    def strategy(_, row):
        if row.sequence == 1:
            return [opening]
        if row.sequence == 2 and kernel.account.position_qty:
            return [{"side": "SELL", "type": "MARKET", "reduce_only": True,
                     "qty": str(kernel.account.position_qty)}]
        return []

    result = kernel.run((*bootstrap, *rows), strategy, finalize=True)
    assert result.orders[0]["status"] == "EXPIRED"
    assert [fill["qty"] for fill in result.fills] == ([Decimal(filled)] * 2 if Decimal(filled) else [])
    assert kernel.account.position_qty == 0
    if Decimal(filled):
        assert result.orders[1]["status"] == "FILLED"


@pytest.mark.parametrize(
    ("latency_ms", "latency_events", "fill_time", "fill_price"),
    [(1000, 0, 61_000, "120"), (0, 0, 60_000, "110"), (0, 1, 61_000, "120")],
)
def test_boundary_order_latency_starts_at_bar_close(
    monkeypatch, latency_ms, latency_events, fill_time, fill_price
):
    from app.simulation.dual_clock_kernel import DualClockSimulationKernel
    from tests.test_backtest_dual_clock import _trade as _print

    tape = (_print(1, 1_000, "100", "2"), _print(2, 60_000, "110", "2"),
            _print(3, 61_000, "120", "2"))
    kernel = DualClockSimulationKernel(
        "1m", execution_model_revision=EXECUTION_REALISM_V2,
        participation_rate=Decimal("1"), latency_ms=latency_ms,
        latency_events=latency_events, taker_fee_bps=Decimal("0"),
        maker_fee_bps=Decimal("0"), slippage_bps=Decimal("0"),
    )
    primary = kernel.run(
        tape, lambda *_: [{"side": "BUY", "type": "MARKET", "qty": "1"}], finalize=True
    )
    assert [(fill["event_time_ms"], fill["price"]) for fill in primary.fills] == [
        (fill_time, Decimal(fill_price))
    ]
    monkeypatch.setenv("BACKTEST_FUSED_DUAL_SENSITIVITY_ENABLED", "1")
    fused = build_cost_sensitivity_matrix(kernel, tape, primary)
    assert fused["scenarios"][-1]["hashes"] == fused["scenarios"][0]["hashes"]
    monkeypatch.setenv("BACKTEST_FUSED_DUAL_SENSITIVITY_ENABLED", "0")
    assert fused == build_cost_sensitivity_matrix(kernel, tape, primary)


def _v2_bar_kernel():
    from tests.test_backtest_account_v2_m4 import event, rules

    instrument = rules()
    bootstrap = (
        replace(instrument, payload={**instrument.payload, "min_notional": "0.01"}),
        event("MARK_INDEX", 2, mark_price="100", index_price="100"),
    )
    kernel = SimulationKernel(
        execution_model_revision=EXECUTION_REALISM_V2, participation_rate=Decimal("0.1"),
        bar_path_scenario=BAR_PATH_SCENARIO, account_model="LINEAR_PERP_ONE_WAY_V2",
        funding_mode="HISTORICAL_REQUIRED",
    )
    return kernel, bootstrap, instrument


def test_bar_stop_keeps_its_trigger_when_capacity_rounds_to_zero():
    kernel, bootstrap, _ = _v2_bar_kernel()
    quiet = replace(_bar(5), payload={**_bar(5).payload, "high": "100.2"})
    rows = (_bar(3), _bar(4, "0.005"), quiet)

    def strategy(_, row):
        if row.sequence == 1:
            return [{"side": "BUY", "type": "STOP", "qty": "0.001", "stop_price": "100.5"}]
        return []

    result = kernel.run((*bootstrap, *rows), strategy, finalize=True)
    # The second bar crosses the stop with too little volume for one step. The third does not
    # cross it and fills the triggered stop at its open plus the default 1 bps slippage.
    assert [(fill["sequence"], fill["price"], fill["qty"]) for fill in result.fills] == [
        (3, Decimal("100.01"), Decimal("0.001"))
    ]


def test_tape_fills_without_realism_v2_keep_the_print_quantity():
    from tests.test_backtest_account_v2_m4 import event, rules

    instrument = rules()
    bootstrap = (
        replace(instrument, payload={**instrument.payload, "min_notional": "0.01"}),
        event("MARK_INDEX", 2, mark_price="100", index_price="100"),
    )
    kernel = TradeSimulationKernel(account_model="LINEAR_PERP_ONE_WAY_V2", funding_mode="HISTORICAL_REQUIRED")
    rows = tuple(_trade(sequence, qty=size) for sequence, size in enumerate(("10", "0.0015"), start=3))
    result = kernel.run((*bootstrap, *rows),
                        lambda _, row: [{"side": "BUY", "type": "MARKET", "qty": "0.1"}] if row.sequence == 1 else [])
    assert [fill["qty"] for fill in result.fills] == [Decimal("0.0015")]


def test_a_triggered_oco_stop_fills_at_the_next_open_before_new_touches():
    kernel, bootstrap, _ = _v2_bar_kernel()

    def priced(sequence, open_, high, low, volume="10"):
        bar = _bar(sequence, volume)
        return replace(bar, payload={**bar.payload, "open": open_, "high": high, "low": low, "close": open_})

    rows = (_bar(3), _bar(4), priced(5, "100", "100", "94", "0.015"), priced(6, "100", "106", "94"))

    def strategy(_, row):
        if row.sequence == 1:
            return [{"side": "BUY", "type": "MARKET", "qty": "0.002"}]
        if row.sequence == 2:
            return [{"side": "SELL", "type": "STOP", "qty": "0.002", "stop_price": "95", "reduce_only": True},
                    {"side": "SELL", "type": "LIMIT", "qty": "0.002", "limit_price": "105", "reduce_only": True}]
        return []

    result = kernel.run((*bootstrap, *rows), strategy, finalize=True)
    # The third bar triggers the stop with room for one step; the rest is a market order at the
    # fourth bar's open, though that bar also reaches the stop and the target.
    assert [(fill["sequence"], fill["side"], fill["price"], fill["qty"]) for fill in result.fills] == [
        (2, "BUY", Decimal("100.01"), Decimal("0.002")),
        (3, "SELL", Decimal("94.9905"), Decimal("0.001")),
        (4, "SELL", Decimal("99.99"), Decimal("0.001")),
    ]


def test_an_accepted_close_fills_whole_after_the_quantity_step_grows():
    kernel, bootstrap, instrument = _v2_bar_kernel()
    wider = replace(instrument, sequence=5, event_time_ms=5 * 60_000 - 1, payload={
        **instrument.payload, "rule_version": "r2", "quantity_step": "0.002", "min_notional": "0.01",
    })
    rows = (_bar(3), _bar(4), wider, _bar(6))

    def strategy(_, row):
        if row.sequence == 1:
            return [{"side": "BUY", "type": "MARKET", "qty": "0.003"}]
        if row.sequence == 2:
            return [{"side": "SELL", "type": "MARKET", "qty": "0.003", "reduce_only": True}]
        return []

    result = kernel.run((*bootstrap, *rows), strategy, finalize=True)
    assert [fill["qty"] for fill in result.fills] == [Decimal("0.003")] * 2
    assert kernel.account.position_qty == 0


def test_trade_requires_both_latency_dimensions_before_partial_fill() -> None:
    events = tuple(_trade(index) for index in range(1, 6))
    result = _trade_v2(latency_ms=250, latency_events=2).run(
        events,
        lambda _visible, event: (
            [{"side": "BUY", "type": "MARKET", "qty": "1"}]
            if event.sequence == 1
            else []
        ),
        finalize=True,
    )
    assert result.fills[0]["sequence"] == 4
    assert result.fills[0]["qty"] == Decimal("0.2")
    assert all(fill["sequence"] >= 4 for fill in result.fills)
    assert all(fill["source_event_kind"] == "AGG_TRADE" for fill in result.fills)


@pytest.mark.parametrize(("side", "trigger", "later"), [("BUY", "110", "90"), ("SELL", "90", "110")])
@pytest.mark.parametrize("exhausted", [False, True])
def test_gtc_tape_stop_keeps_its_trigger_across_prints_and_checkpoint(side, trigger, later, exhausted):
    stop = {"side": side, "type": "STOP", "qty": "2", "stop_price": "100"}
    orders = ([{"side": "BUY", "type": "MARKET", "qty": "1"}] if exhausted else []) + [stop]
    events = (_trade(1), _trade(2, qty="1"), _trade(3))
    events = (events[0], replace(events[1], payload={**events[1].payload, "price": trigger}),
              replace(events[2], payload={**events[2].payload, "price": later}))

    def strategy(_, event):
        return orders if event.sequence == 1 else []

    full = _trade_v2(participation_rate="1").run(events, strategy)
    kernel = _trade_v2(participation_rate="1")
    first = kernel.run(events[:2], strategy)
    stop_id = first.orders[-1]["order_id"]
    expected = [(3, Decimal(later), 2 if exhausted else 1)]
    if not exhausted:
        expected.insert(0, (2, Decimal(trigger), 1))
    assert [(fill["sequence"], fill["price"], fill["qty"]) for fill in full.fills
            if fill["order_id"] == stop_id] == expected
    assert first.orders[-1]["status"] == ("OPEN" if exhausted else "PARTIAL")
    assert first.orders[-1]["activated"] is True
    resumed = _trade_v2(participation_rate="1")
    resumed.restore(kernel.snapshot())
    assert resumed.run(events[2:], strategy) == full


def test_tape_stop_limit_remembers_trigger_when_an_earlier_order_uses_all_print_capacity():
    events = (_trade(1), _trade(2, qty="1"), _trade(3))
    events = (events[0], replace(events[1], payload={**events[1].payload, "price": "110"}),
              replace(events[2], payload={**events[2].payload, "price": "99"}))
    orders = [{"side": "BUY", "type": "MARKET", "qty": "1"},
              {"side": "BUY", "type": "STOP_LIMIT", "qty": "1", "stop_price": "105", "limit_price": "100"}]
    result = _trade_v2(participation_rate="1").run(events, lambda _, event: orders if event.sequence == 1 else [])
    assert [(fill["sequence"], fill["order_id"], fill["price"]) for fill in result.fills] == [
        (2, "ord-1", Decimal("110")), (3, "ord-2", Decimal("100"))]


def test_ioc_expires_remainder_after_first_eligible_event() -> None:
    result = _trade_v2().run(
        (_trade(1), _trade(2), _trade(3)),
        lambda _visible, event: (
            [{"side": "BUY", "type": "MARKET", "qty": "1", "tif": "IOC"}]
            if event.sequence == 1
            else []
        ),
        finalize=True,
    )
    assert len(result.fills) == 1
    assert result.fills[0]["qty"] == Decimal("0.2")
    assert result.orders[0]["status"] == "EXPIRED"
    assert [item["state"] for item in result.ledger["order_events"]][-2:] == [
        "PARTIAL",
        "EXPIRED",
    ]


def test_keep_open_end_policy_is_explicit_and_checkpoint_exact() -> None:
    kernel = _trade_v2(order_end_policy="KEEP_OPEN", latency_events=100)
    kernel.run(
        (_trade(1), _trade(2)),
        lambda _visible, event: (
            [{"side": "BUY", "type": "MARKET", "qty": "1"}]
            if event.sequence == 1
            else []
        ),
    )
    restored = _trade_v2(order_end_policy="KEEP_OPEN", latency_events=100)
    restored.restore(kernel.snapshot())
    result = restored.run((_trade(3),), lambda *_args: [], finalize=True)
    assert result.orders[0]["status"] == "OPEN"
    assert result.ledger["open_order_count"] == 1


def test_cost_sensitivity_replays_frozen_intents_outside_primary_hash() -> None:
    events = tuple(_trade(index, qty="10") for index in range(1, 8))
    kernel = _trade_v2(participation_rate="0.5")
    result = kernel.run(
        events,
        lambda _visible, event: (
            [{"side": "BUY", "type": "MARKET", "qty": "4"}]
            if event.sequence == 1
            else []
        ),
        finalize=True,
    )
    matrix = build_cost_sensitivity_matrix(kernel, events, result)
    assert matrix["included_in_primary_config_hash"] is False
    assert [item["name"] for item in matrix["scenarios"]] == [
        "BASELINE",
        "COSTS_PLUS_25_PERCENT",
        "COSTS_PLUS_50_PERCENT",
        "LATENCY_PLUS_ONE_TIER",
        "PARTICIPATION_DOWN_ONE_TIER",
    ]
    assert str(matrix["matrix_hash"]).startswith("sha256:")
    assert matrix["scenarios"][3]["hashes"]["fill"] != result.fill_hash


def test_execution_identity_is_versioned_and_bar_scenario_is_frozen() -> None:
    config = parse_execution_realism(
        {
            "execution_model_revision": EXECUTION_REALISM_V2,
            "participation_rate": "0.2",
            "order_end_policy": "KEEP_OPEN",
        },
        fidelity_mode="BAR_APPROX",
    )
    assert config.identity(fidelity_mode="BAR_APPROX") == {
        "execution_model_revision": EXECUTION_REALISM_V2,
        "participation_rate": "0.2",
        "order_end_policy": "KEEP_OPEN",
        "tif_supported": ["GTC", "IOC"],
        "equity_curve_event_interval": 100,
        "fill_policy": "BAR_VOLUME_PARTICIPATION_WORST_CASE_V2",
        "bar_path_scenario": BAR_PATH_SCENARIO,
    }


def test_public_runtime_report_contains_v2_trace_lifecycle_and_sensitivity(
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-data"
    csv_path = tmp_path / "bars.csv"
    csv_path.write_text(
        "\n".join(
            ["time,open,high,low,close,volume"]
            + [f"{index * 60000},100,101,99,100,10" for index in range(12)]
        ),
        encoding="utf-8",
    )
    manifest = LocalDatasetService(local_root).import_csv(
        csv_path,
        LocalImportOptions(
            name="m6 runtime",
            symbol="BTCUSDT",
            interval="1m",
            timestamp_unit="ms",
        ),
    )
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"},
        data_dir=tmp_path,
        klines_db_path=tmp_path / "candlescope.db",
        replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=local_root)
    try:
        preview = runtime.preview_snapshot(
            dataset_id=manifest["dataset_id"],
            data_epoch=manifest["data_epoch"],
            start_time_ms=0,
            end_time_ms=720_000,
            interval="1m",
        )
        created = runtime.service.create_run(
            {
                "strategy_revision_id": "builtin-order-command-v1",
                "dataset_id": manifest["dataset_id"],
                "data_epoch": manifest["data_epoch"],
                "snapshot_hash": preview["snapshot_hash"],
                "fidelity_mode": "BAR_APPROX",
                "start_time_ms": 0,
                "end_time_ms": 720_000,
                "interval": "1m",
                "strategy_source": json.dumps(
                    {"commands": [{"sequence": 2, "action": "OPEN_LONG", "qty": "3"}]}
                ),
                "output_mode": "ORDER_INTENT",
                "execution_model_revision": EXECUTION_REALISM_V2,
                "participation_rate": "0.1",
                "bar_path_scenario": BAR_PATH_SCENARIO,
                "order_end_policy": "CANCEL_AT_END",
            },
            idempotency_key="m6-runtime",
        )
        deadline = time.monotonic() + 8
        record = created
        while time.monotonic() < deadline:
            record = runtime.service.get_run(str(created["run_id"]))
            if record["state"] in {"COMPLETED", "FAILED"}:
                break
            time.sleep(0.05)
        assert record["state"] == "COMPLETED", record
        stored_config = json.loads(str(record["config_json"]))
        assert stored_config["fill_policy"] == "BAR_VOLUME_PARTICIPATION_WORST_CASE_V2"
        assert stored_config["equity_curve_event_interval"] == 100
        report = runtime.service.get_report(str(created["run_id"]))
        assert report["identity"]["execution_model_revision"] == EXECUTION_REALISM_V2
        assert (
            report["identity"]["fill_policy"]
            == "BAR_VOLUME_PARTICIPATION_WORST_CASE_V2"
        )
        assert report["fill_trace"]["complete"] is True
        assert report["order_events"]
        assert len(report["cost_sensitivity"]["scenarios"]) == 5
        assert report["cost_sensitivity"]["included_in_primary_config_hash"] is False
        assert "volume participation" not in report["unmodeled"]
        assert "intrabar path" in report["unmodeled"]
    finally:
        runtime.shutdown()
