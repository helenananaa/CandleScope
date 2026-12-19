"""Backtest loop paths (#921): each faster path against the code it replaces.

Every case runs the same input twice, once through the new path and once
through the old one, and compares results, reports, checkpoints and hashes.
"""
from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal, Subnormal, localcontext
import json
import multiprocessing
import random
import shutil
import threading

import pytest

from app.backtest import colocated
from app.backtest.errors import BacktestError
from app.backtest.host_bar import _planning_context
from app.backtest.identity import canonical_encoded, canonical_json
from app.backtest.repository import BacktestRepository
from app.backtest.service import BacktestService
from app.backtest.strategy.host_planner import HostPlan
from app.core.config import load_backtest_settings
from app.market_dataset.snapshot import MarketEvent
from app.simulation import result_hashes
from app.simulation.pending_market import PendingMarketTotal
from app.simulation.trade_kernel import TradeSimulationKernel

START_MS = 28_333_333 * 60_000
SIZING = {
    "sizing_policy": "EQUITY_PERCENT_V1", "equity_percent": "10", "max_drawdown_percent": "60",
    "daily_loss_limit": "5000", "max_notional": "1000000", "cooldown_events": 3,
}


def _settings(root, interval=200):
    root.mkdir(parents=True, exist_ok=True)
    return load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1", "BACKTEST_TRADE_TAPE_ENABLED": "1",
         "BACKTEST_CHECKPOINT_EVENT_INTERVAL": str(interval)},
        data_dir=root, klines_db_path=root / "candles.db", replay_db_path=root / "replay.db",
    )


def _bars(count, seed=921):
    rng = random.Random(seed)
    price, rows = 68_000.0, []
    for i in range(count):
        open_ms = START_MS + i * 60_000
        close = max(1000.0, price + rng.gauss(0, 0.002) * price)
        high = max(price, close) + abs(rng.gauss(0, 0.0005)) * price
        low = min(price, close) - abs(rng.gauss(0, 0.0005)) * price
        rows.append(MarketEvent(i + 1, open_ms + 59_999, "BARS", {
            "open_time_ms": open_ms, "close_time_ms": open_ms + 59_999, "open": f"{price:.1f}",
            "high": f"{high:.1f}", "low": f"{low:.1f}", "close": f"{close:.1f}",
            "volume": f"{rng.lognormvariate(4, 0.8):.3f}"}))
        price = close
    return tuple(rows)


def _trades(count, per_bar=6, seed=921, scale=1):
    rng = random.Random(seed)
    tick, rows = 600_000, []
    for i in range(count):
        tick = max(1000, tick + rng.choice((-3, -1, 0, 0, 1, 3)))
        qty = max(1, int(rng.lognormvariate(2.3, 1.2))) * scale
        agg = 2_000_000_000 + i
        rows.append(MarketEvent(i + 1, START_MS + (i // per_bar) * 60_000 + (i % per_bar) * (60_000 // per_bar),
                                "TRADES", {
            "source_event_kind": "AGG_TRADE", "source_sequence": agg, "tie_break": f"AGG_TRADE:{agg}",
            "price": f"{tick // 10}.{tick % 10}", "qty": f"{qty // 1000}.{qty % 1000:03d}",
            "is_buyer_maker": bool(i % 3), "agg_trade_id": agg,
            "first_trade_id": 5_000_000_000 + 2 * i, "last_trade_id": 5_000_000_001 + 2 * i}))
    return tuple(rows)


def _body(kind, events, **extra):
    common = {
        "strategy_revision_id": "builtin-sma-cross-v1", "dataset_id": "synthetic-loop",
        "data_epoch": "sha256:" + "ab" * 32, "snapshot_hash": "sha256:" + "cd" * 32,
        "start_time_ms": START_MS, "end_time_ms": events[-1].event_time_ms + 1,
        "parameters": {"fast": 3, "slow": 8}, "warmup_bars": 8,
        "execution_model_revision": "EXECUTION_REALISM_V2", "initial_balance": "10000",
        "slippage_bps": "1", "taker_fee_bps": "4", "maker_fee_bps": "2", "checkpoint_interval": 200,
    }
    if kind == "bar":
        common.update(fidelity_mode="BAR_APPROX", source_event_kind="BAR", interval="1m",
                      output_mode="TARGET_POSITION", account_model="LINEAR_PERP_ONE_WAY_V1",
                      participation_rate="0.1", gap_policy="REJECT")
    elif kind == "trade":
        common.update(fidelity_mode="AGG_TRADE_TAPE", source_event_kind="AGG_TRADE")
    else:
        common.update(fidelity_mode="AGG_TRADE_EXECUTION", source_event_kind="AGG_TRADE",
                      signal_clock="DERIVED_BAR_CLOSE", signal_interval="1m", execution_clock="NEXT_AGG_TRADE",
                      bar_builder="TRADE_DERIVED_COMPLETE_BUCKETS_V1", timezone="UTC")
    common.update(extra)
    return common


def _create(root, body, interval=200):
    settings = _settings(root, interval)
    service = BacktestService.start(settings, now_ms=1)
    try:
        run_id = service.create_run(body, idempotency_key="loop", now_ms=2)["run_id"]
    finally:
        service.shutdown()
    return settings, run_id


def _worker(settings, run_id, events, revision="builtin-sma-cross-v1"):
    """The whole-run worker body, in this process, as the supervised child runs it."""
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    box = []
    reader = threading.Thread(target=lambda: box.append(parent.recv()))
    reader.start()
    colocated._worker(child, settings, run_id, {"kind": "builtin", "revision": revision, "call_timeout": 5.0},
                      events, {"now_ms": 3}, context.RawValue("d", 0.0), context.Value("Q", 0))
    reader.join()
    return box[0]


def _paired_runs(tmp_path, monkeypatch, body, events, variants):
    """Run one created run in copies of its database, once per variant."""
    settings, run_id = _create(tmp_path / "seed", body)
    saved = []
    original = BacktestRepository.save_checkpoint

    def record(self, payload):
        saved.append((payload["sequence"], payload["payload_json"], payload["state_hash"],
                      dict(payload.get("history_chunks") or {})))
        return original(self, payload)

    monkeypatch.setattr(BacktestRepository, "save_checkpoint", record)
    outcomes = []
    for index, prepare in enumerate(variants):
        root = tmp_path / f"variant-{index}"
        root.mkdir()
        shutil.copy2(settings.db_path, root / settings.db_path.name)
        saved.clear()
        with monkeypatch.context() as patch:
            prepare(patch)
            status, completed = _worker(_settings_at(settings, root), run_id, events)
        outcomes.append((status, completed, list(saved)))
    return outcomes


def _settings_at(settings, root):
    from dataclasses import replace
    return replace(settings, db_path=root / settings.db_path.name)


def _same(outcomes):
    status, completed, checkpoints = outcomes[0]
    assert status == "ok", completed
    for other_status, other, other_checkpoints in outcomes[1:]:
        assert other_status == "ok", other
        assert other["result"] == completed["result"]
        assert other["report"] == completed["report"]
        assert other_checkpoints == checkpoints
    assert checkpoints, "the runs saved no checkpoint"
    return completed


# B5: no strategy output, no PlanningContext ------------------------------------------------


def _reference_host_plan(planner, kernel, output, event):
    """The planning step before #921: a full context per event, a decision-less HostPlan."""
    if planner.config is None:
        return planner.plan(output)
    plan = planner.plan(output, context=_planning_context(kernel, event))
    if type(plan) is list and not plan:
        return HostPlan([])
    return plan


@pytest.mark.parametrize("kind", ["bar", "trade", "dual"])
def test_events_without_output_keep_decisions_risk_state_and_reports(tmp_path, monkeypatch, kind):
    import app.backtest.service as module
    import app.backtest.host_bar as host_bar

    events = _bars(900) if kind == "bar" else _trades(3000, per_bar=6 if kind == "dual" else 1)
    contexts = []
    real_context = host_bar._planning_context

    def counted(kernel, event):
        contexts.append(event.sequence)
        return real_context(kernel, event)

    def new_path(patch):
        patch.setattr(host_bar, "_planning_context", counted)

    def old_path(patch):
        patch.setattr(module, "_host_plan", _reference_host_plan)

    outcomes = _paired_runs(tmp_path, monkeypatch, _body(kind, events, **SIZING), events, [new_path, old_path])
    completed = _same(outcomes)
    planned = len(contexts)
    assert completed["result"]["fills"], "the strategy never traded"
    signal_events = len(events) if kind != "dual" else completed["result"]["signal_event_count"]
    assert 0 < planned < signal_events / 2
    assert completed["report"]["risk_policy"]["peak_equity"] is not None


def test_pine_fill_callback_still_labels_an_empty_plan(monkeypatch):
    import app.backtest.host_bar as host_bar
    from app.backtest.pine_callbacks import ChartFillCallbacks

    class Planner:
        def plan(self, output, *, context):
            return []

    class Kernel:
        execution = None

    callbacks = ChartFillCallbacks.__new__(ChartFillCallbacks)
    callbacks.planner = Planner()
    callbacks.kernel = Kernel()
    callbacks.session = type("S", (), {"last_sequence": 4, "provider": type("P", (), {"state_hash": "h"})()})()
    callbacks.adapter = type("A", (), {"observe": lambda self, **_: None})()
    callbacks.market, callbacks.warmup, callbacks.features = {}, 0, lambda bar: {}
    callbacks.control, callbacks.deadline = lambda: None, float("inf")
    monkeypatch.setattr(host_bar, "_planning_context", lambda kernel, event: None)
    monkeypatch.setattr(host_bar, "_pine_account_view", lambda kernel: {})
    plan = callbacks.observe(MarketEvent(1, 60_000, "BARS", {"signal_sequence": 1}), confirmed=True)
    assert type(plan) is HostPlan and plan == []
    assert plan.decision == {"sequence": 5, "kind": "NO_OUTPUT", "stateHash": "h"}


# B6: running total of working market quantities -----------------------------------------


class _Order:
    def __init__(self, order_id, side, kind, qty):
        self.order_id, self.side, self.type, self.qty, self.status = order_id, side, kind, qty, "OPEN"


def _scan(orders):
    return sum((order.qty if order.side == "BUY" else -order.qty for order in orders
                if order.type == "MARKET" and order.status in {"OPEN", "PARTIAL"}), Decimal("0"))


_QUANTITIES = ("1", "1.50", "2.000", "0.0012", "0.3", "7", "1E+1", "0.25", "12.5000", "0.001", "3.1415")


@pytest.mark.parametrize("seed", range(6))
def test_running_total_matches_the_scan_spelling(seed):
    rng = random.Random(seed)
    tracker = PendingMarketTotal()
    orders = []
    for step in range(1500):
        action = rng.random()
        if action < 0.45 or not orders:
            order = _Order(f"o{step}", rng.choice(("BUY", "SELL")), rng.choice(("MARKET",) * 4 + ("LIMIT",)),
                           Decimal(rng.choice(_QUANTITIES)))
            orders.append(order)
        else:
            order = rng.choice(orders)
            if action < 0.7 and order.status in {"OPEN", "PARTIAL"}:
                cut = min(order.qty, Decimal(rng.choice(_QUANTITIES)) / 10)
                order.qty -= cut
                order.status = "FILLED" if order.qty <= 0 else "PARTIAL"
            elif action < 0.85:
                order.status = rng.choice(("CANCELLED", "EXPIRED", "FILLED"))
            else:
                continue
        assert tracker.update(order)
        scan = _scan(orders)
        assert str(tracker.value()) == str(scan)
        with localcontext() as context:
            context.prec = 6
            value = tracker.value()
            if value is not None:
                assert str(value) == str(_scan(orders))
    with localcontext() as context:
        context.rounding = ROUND_FLOOR
        assert tracker.value() is None


def test_running_total_falls_back_where_a_scan_would_round():
    tracker = PendingMarketTotal()
    orders = [_Order("a", "BUY", "MARKET", Decimal("1E+20")), _Order("b", "SELL", "MARKET", Decimal("0.000000001"))]
    for order in orders:
        assert tracker.update(order)
    assert tracker.value() is None  # 30 digits do not fit the default precision
    orders[0].status = "FILLED"
    assert tracker.update(orders[0])
    assert str(tracker.value()) == str(_scan(orders)) == "-1E-9"
    orders[1].status = "CANCELLED"
    assert tracker.update(orders[1])
    assert str(tracker.value()) == str(_scan(orders)) == "0"
    buy, sell = _Order("c", "BUY", "MARKET", Decimal("1.50")), _Order("d", "SELL", "MARKET", Decimal("1.5"))
    orders += [buy, sell]
    assert tracker.update(buy) and tracker.update(sell)
    assert str(tracker.value()) == str(_scan(orders)) == "0.00"
    # A context that traps a signal on an exact sum still gets the scan's exception.
    small = _Order("e", "BUY", "MARKET", Decimal("0.001"))
    orders.append(small)
    assert tracker.update(small)
    with localcontext() as context:
        context.Emin, context.traps[Subnormal] = -2, True
        assert tracker.value() is None
        with pytest.raises(Subnormal):
            _scan(orders)
        context.Emin = -3
        assert str(tracker.value()) == str(_scan(orders)) == "0.001"
    assert not PendingMarketTotal().update(_Order("n", "BUY", "MARKET", Decimal("NaN")))


_PILE_UP = dict(execution_model_revision="EXECUTION_REALISM_V2", participation_rate=Decimal("0.05"),
                latency_events=1, checkpoint_event_interval=0, taker_fee_bps=Decimal("4"))


def _pile_up_kernel(seed, owned=True):
    kernel = TradeSimulationKernel(**_PILE_UP)
    if owned:
        kernel._enable_owned_market_queue()
    rng = random.Random(seed)
    seen = []

    def strategy(_visible, event):
        from app.backtest.host_bar import _active_order_count

        projected = kernel.projected_position_qty
        live = [o for o in kernel._working_orders() if o.status in {"OPEN", "PARTIAL"}]
        assert str(projected) == str(kernel.position_qty + _scan(live))
        assert _active_order_count(kernel) == len(live)
        seen.append((str(projected), kernel._pending_market is not None))
        roll = rng.random()
        if roll < 0.55:
            return [{"side": rng.choice(("BUY", "SELL")), "type": "MARKET", "qty": rng.choice(_QUANTITIES)}]
        if roll < 0.62:
            return [{"side": "BUY", "type": "LIMIT", "qty": "0.4", "limit_price": event.payload["price"], "tif": "IOC"}]
        if roll < 0.66 and kernel.position_qty:
            side = "SELL" if kernel.position_qty > 0 else "BUY"
            return [{"side": side, "type": "MARKET", "qty": str(abs(kernel.position_qty)), "reduce_only": True}]
        if roll < 0.70:
            group = str(event.sequence)
            return [{"side": "SELL", "type": "STOP", "qty": "0.6", "stop_price": "1", "oco_group": group},
                    {"side": "SELL", "type": "LIMIT", "qty": "0.6", "limit_price": "999999", "oco_group": group}]
        return []
    return kernel, strategy, seen


@pytest.mark.parametrize("seed", range(3))
def test_kernel_running_total_follows_every_order_change(monkeypatch, seed):
    import app.simulation.trade_kernel as module

    monkeypatch.setattr(module, "PENDING_TRACK_MIN_ORDERS", 4)
    monkeypatch.setattr(module, "PENDING_TRACK_STOP_ORDERS", 0)
    tape = _trades(1200, per_bar=1, seed=seed)
    kernel, strategy, seen = _pile_up_kernel(seed)
    result = kernel.run(tape, strategy, finalize=True)
    assert any(tracked for _, tracked in seen)
    monkeypatch.setattr(module, "PENDING_TRACK_MIN_ORDERS", 10**9)
    reference, reference_strategy, reference_seen = _pile_up_kernel(seed)
    assert reference.run(tape, reference_strategy, finalize=True) == result
    assert [value for value, _ in reference_seen] == [value for value, _ in seen]
    assert not any(tracked for _, tracked in reference_seen)


def _bursts_kernel():
    """Three market orders per print for 100 prints, then 100 quiet prints, repeated.

    Quiet prints do not read the projected position, as a strategy without output.
    """
    kernel = TradeSimulationKernel(**_PILE_UP)
    kernel._enable_owned_market_queue()
    rng = random.Random(11)
    seen = []

    def strategy(_visible, event):
        if (event.sequence // 100) % 2:
            seen.append((None, kernel._pending_market is not None))
            return []
        projected = kernel.projected_position_qty
        live = [o for o in kernel._working_orders() if o.status in {"OPEN", "PARTIAL"}]
        assert str(projected) == str(kernel.position_qty + _scan(live))
        seen.append((str(projected), kernel._pending_market is not None))
        return [{"side": rng.choice(("BUY", "SELL")), "type": "MARKET", "qty": qty}
                for qty in rng.sample(("2", "3", "4", "5", "6"), 3)]
    return kernel, strategy, seen


@pytest.mark.parametrize("stop", [5, 0])
def test_running_total_stops_when_the_backlog_clears_and_starts_again(monkeypatch, stop):
    import app.simulation.trade_kernel as module

    # With no stop size the total is dropped only for changes nothing read.
    monkeypatch.setattr(module, "PENDING_TRACK_MIN_ORDERS", 20)
    monkeypatch.setattr(module, "PENDING_TRACK_STOP_ORDERS", stop)
    tape = _trades(1200, per_bar=1, seed=11, scale=10_000)
    kernel, strategy, seen = _bursts_kernel()
    result = kernel.run(tape, strategy, finalize=True)
    flags = [tracked for _, tracked in seen]
    # Each burst builds the total. Fills drop it in the quiet stretch that follows,
    # where nothing reads it.
    quiet_drops = sum(a and not b and value is None for (_, a), (value, b) in zip(seen, seen[1:]))
    assert quiet_drops >= 3
    assert sum(b and not a for a, b in zip(flags, flags[1:])) >= 3
    assert not flags[-1]
    monkeypatch.setattr(module, "PENDING_TRACK_MIN_ORDERS", 10**9)
    reference, reference_strategy, reference_seen = _bursts_kernel()
    assert reference.run(tape, reference_strategy, finalize=True) == result
    assert [value for value, _ in reference_seen] == [value for value, _ in seen]
    assert not any(tracked for _, tracked in reference_seen)


def test_running_total_stops_at_an_index_rebuild_and_restore(monkeypatch):
    import app.simulation.trade_kernel as module

    monkeypatch.setattr(module, "PENDING_TRACK_MIN_ORDERS", 1)
    monkeypatch.setattr(module, "PENDING_TRACK_STOP_ORDERS", 0)
    kernel, strategy, _ = _pile_up_kernel(7)
    kernel.run(_trades(200, per_bar=1, seed=7), strategy)
    assert kernel._pending_market is not None
    kernel.orders = list(kernel.orders)  # a replaced list rebuilds the index
    kernel._working_orders()
    assert kernel._pending_market is None and not kernel._pending_trackable
    restored = TradeSimulationKernel(**_PILE_UP)
    restored.restore(kernel.snapshot())
    assert not restored._pending_trackable
    assert restored.projected_position_qty == kernel.projected_position_qty
    unowned, _, _ = _pile_up_kernel(7, owned=False)
    assert not unowned._pending_trackable


def test_trade_run_with_piled_up_orders_matches_the_scan(tmp_path, monkeypatch):
    import app.simulation.trade_kernel as module

    events = _trades(2500, per_bar=1, scale=1)
    body = _body("trade", events, participation_rate="0.02", parameters={"fast": 2, "slow": 3}, warmup_bars=3,
                 **SIZING)

    def tracked(patch):
        patch.setattr(module, "PENDING_TRACK_MIN_ORDERS", 2)
        patch.setattr(module, "PENDING_TRACK_STOP_ORDERS", 0)

    def scanned(patch):
        patch.setattr(module, "PENDING_TRACK_MIN_ORDERS", 10**9)

    _same(_paired_runs(tmp_path, monkeypatch, body, events, [tracked, scanned]))


# B7: the chart cache ceiling before the run --------------------------------------------


def _dual_outcome(root, monkeypatch, events, *, precheck=True, interval="1m"):
    """A dual-clock run against a chart ceiling of five bars."""
    import app.backtest.service as module
    from scripts.benchmark_trade_strategy import settings as bench_settings
    from tests.test_trade_research_options import Orders, request

    monkeypatch.setattr(module, "CHART_CACHE_MAX_BARS", 5)
    if not precheck:
        monkeypatch.setattr(module, "_fixed_grid_bar_count", lambda *args: 0)
    service = BacktestService.start(bench_settings(root, 100), now_ms=1)
    observed = []
    try:
        run = service.create_run({**request(True), "signal_interval": interval,
                                  "end_time_ms": events[-1].event_time_ms + 1},
                                 idempotency_key="ceiling", now_ms=2)
        provider = Orders()
        step = provider.step

        def counted(frame):
            observed.append(frame.sequence)
            return step(frame)

        provider.step = counted
        try:
            completed = service.execute_dual_clock_run(run["run_id"], events=events, provider=provider, now_ms=3)
        except BacktestError as exc:
            record = service.get_run(run["run_id"])
            audit = service.repository.connection.execute(
                "SELECT details_json FROM backtest_audit WHERE run_id=? AND action='fail'", (run["run_id"],)
            ).fetchone()
            details = json.loads(audit[0])
            return {"error": (exc.code, str(exc)), "state": (record["state"], record["failure_code"]),
                    "audit": (details["code"], details["message"]), "observed": observed}
        report = dict(completed["report"])
        report.pop("runId")  # each database draws its own run id
        return {"result": completed["result"], "report": report, "observed": observed}
    finally:
        service.shutdown()


def _per_minute(bars, per_bar=3):
    """Trades in every minute; the last minute stays open, so ``bars`` bars close."""
    from scripts.benchmark_trade_strategy import events

    return events(bars * per_bar + 1, per_bar)


CEILING = ("BUDGET_EXCEEDED", "BUDGET_EXCEEDED: derived chart cache exceeds bounded bar ceiling")


@pytest.mark.parametrize("bars", [5, 6])
def test_fixed_grid_precheck_keeps_each_outcome(tmp_path, monkeypatch, bars):
    early = _dual_outcome(tmp_path / "early", monkeypatch, _per_minute(bars))
    # Without the pre-check a six-bar run reaches the chart cache check at the end,
    # as every run did before #921; the callback guard waits for a seventh bar.
    late = _dual_outcome(tmp_path / "late", monkeypatch, _per_minute(bars), precheck=False)
    if bars == 5:
        assert "error" not in early and early["result"] == late["result"] and early["report"] == late["report"]
        return
    assert early["error"] == late["error"] == CEILING
    assert early["state"] == late["state"] == ("FAILED", "BUDGET_EXCEEDED")
    assert early["audit"] == late["audit"] == CEILING
    assert early["observed"] == [] and len(late["observed"]) == 6


def test_callback_guard_stops_one_bar_past_the_ceiling(tmp_path, monkeypatch):
    failed = _dual_outcome(tmp_path, monkeypatch, _per_minute(12), precheck=False)
    assert failed["error"] == failed["audit"] == CEILING
    assert failed["state"] == ("FAILED", "BUDGET_EXCEEDED")
    assert len(failed["observed"]) == 6  # bars 1..6 reached the strategy; bar 7 stopped the run


def test_fixed_grid_count_ignores_calendar_and_auxiliary_edges():
    from app.backtest.service import _fixed_grid_bar_count
    from scripts.benchmark_trade_strategy import events

    tape = events(31, 3)
    assert _fixed_grid_bar_count(tape, "1m") == 10
    assert _fixed_grid_bar_count(tape, "1M") == 0
    assert _fixed_grid_bar_count(tape, "nonsense") == 0
    assert _fixed_grid_bar_count((), "1m") == 0
    rules = MarketEvent(0, -10 * 60_000, "INSTRUMENT_RULES", {})
    assert _fixed_grid_bar_count((rules, *tape), "1m") == 10


# B3: signal positions without chart reuse ------------------------------------------------


def test_sparse_worker_tape_records_signal_positions_without_chart_reuse(tmp_path, monkeypatch):
    import app.backtest.service as module
    from app.simulation import cost_sensitivity as costs
    from scripts.benchmark_trade_strategy import events, settings as bench_settings
    from tests.test_trade_research_options import Orders, request

    tape = events(801, 8)  # below the chart reuse density
    replayed, scans = [], []
    replay, derive = costs._replay_signal_ranges, module.derive_complete_trade_bars

    def capture(replays, events_, offsets, intents):
        replayed.append(list(offsets))
        return replay(replays, events_, offsets, intents)

    def scanned(*args, **kwargs):
        scans.append(True)
        return derive(*args, **kwargs)

    monkeypatch.setattr(costs, "_replay_signal_ranges", capture)
    monkeypatch.setattr(module, "derive_complete_trade_bars", scanned)
    monkeypatch.delenv("BACKTEST_REUSE_DUAL_CHART_BARS_ENABLED", raising=False)
    service = BacktestService.start(bench_settings(tmp_path, 100), now_ms=1)
    service._colocated_worker = True
    try:
        outcomes = []
        for enabled in ("0", "1"):
            monkeypatch.setenv("BACKTEST_PRUNED_DUAL_SENSITIVITY_ENABLED", enabled)
            run = service.create_run(request(True), idempotency_key=enabled, now_ms=2)
            completed = service.execute_dual_clock_run(run["run_id"], events=tape, provider=Orders(), now_ms=3)
            report = dict(completed["report"])
            report.pop("runId")
            outcomes.append((completed["result"], report, service.repository.get_chart_cache(run["run_id"])["bars_hash"]))
        assert replayed == [[(pos, tape[pos].event_time_ms - 1) for pos in range(8, 801, 8)]]
        assert len(scans) == 2  # the chart was derived again both times
        assert outcomes[0] == outcomes[1]
    finally:
        service.shutdown()


# B8: native canonical encoding of report parts and checkpoint rows -------------------------


def test_report_and_checkpoint_rows_encode_to_the_same_bytes(tmp_path, monkeypatch):
    from app.backtest import report_storage

    if result_hashes._tree is None or result_hashes.orjson is None:
        pytest.skip("optional native encoder not installed")
    events = _trades(3000, per_bar=6)
    body = _body("dual", events, **SIZING)

    def native(patch):
        pass

    def standard(patch):
        patch.setattr(result_hashes, "_tree", None)

    outcomes = _paired_runs(tmp_path, monkeypatch, body, events, [native, standard])
    completed = _same(outcomes)
    report = completed["report"]
    for name in report_storage.SECTIONS:
        rows = report_storage.at(report, name) or []
        for start in range(0, len(rows), 256):
            part = rows[start:start + 256]
            assert canonical_encoded(part) == (canonical_json(part), canonical_json(part).encode())
    for _, payload_json, _, chunks in outcomes[0][2]:
        payload = json.loads(payload_json)
        for value in payload.values():
            assert canonical_encoded(value)[0] == canonical_json(value)
        for raw in chunks.values():
            assert canonical_encoded(json.loads(raw))[0] == raw


@pytest.mark.parametrize("value", [
    [{"price": Decimal("1.50"), "qty": Decimal("-0.00"), "ok": True, "n": None}],
    [{"text": "a\\b\n\"\t\x00", "big": 2**63, "neg": -2**63}],
    [{"x": 0.5}], [{"x": "中"}], [{"x": "\x7f"}], [{"x": 2**64}], [{1: "int key"}],
    [{"x": "\ud800"}], [("tuple", 1)], {"nested": [[[]]]},
])
def test_canonical_encoding_falls_back_wherever_the_native_bytes_could_differ(value):
    text, raw = canonical_encoded(value)
    assert text == canonical_json(value) and raw == text.encode("utf-8")


def test_plain_rows_take_the_native_encoder_when_installed():
    if result_hashes._tree is None or result_hashes.orjson is None:
        pytest.skip("optional native encoder not installed")
    rows = [{"qty": Decimal("0.0100"), "side": "BUY", "sequence": 7, "maker": False, "reason": None}]
    assert result_hashes.canonical_bytes(rows) == canonical_json(rows).encode()


# Source event hashes shared by the cost scenarios ------------------------------------------


@pytest.mark.parametrize("kind", ["bar", "trade", "dual"])
def test_cost_scenarios_reuse_source_event_hashes(monkeypatch, kind):
    from app.simulation import cost_sensitivity
    from app.simulation.dual_clock_kernel import DualClockSimulationKernel
    from app.simulation.kernel import SimulationKernel
    from tests.test_trade_strategy_performance import mixed_orders

    options = dict(execution_model_revision="EXECUTION_REALISM_V2", participation_rate=Decimal("0.05"),
                   taker_fee_bps=Decimal("4"), maker_fee_bps=Decimal("2"), slippage_bps=Decimal("3"))
    if kind == "bar":
        tape = _bars(400)

        def build():
            return SimulationKernel(bar_path_scenario="OHLC_WORST_CASE_STOP_FIRST_V1", **options)
    elif kind == "trade":
        tape = _trades(600, per_bar=1)

        def build():
            return TradeSimulationKernel(latency_events=1, checkpoint_event_interval=0, **options)
    else:
        tape = _trades(900, per_bar=3)

        def build():
            return DualClockSimulationKernel("1m", latency_events=1, **options)

    hashed = []
    original = result_hashes.financial_hash

    def counted(value):
        if isinstance(value, dict) and "payload" in value and "role" in value:
            hashed.append(value["sequence"])
        return original(value)

    monkeypatch.setattr(result_hashes, "financial_hash", counted)
    kernel = build()
    primary = kernel.run(tape, mixed_orders, finalize=True)
    primary_hashes = len(hashed)
    assert primary_hashes == len(primary.fills) > 0
    hashed.clear()
    shared = cost_sensitivity.build_cost_sensitivity_matrix(kernel, tape, primary)
    shared_hashes = len(hashed)
    hashed.clear()
    monkeypatch.setattr(cost_sensitivity, "_primary_source_digests", lambda *a: None)
    alone = cost_sensitivity.build_cost_sensitivity_matrix(kernel, tape, primary)
    assert shared == alone
    assert shared_hashes < len(hashed)


def test_primary_hashes_are_taken_only_from_matching_fills():
    from app.simulation.cost_sensitivity import _primary_source_digests
    from app.simulation.kernel import SimulationResult

    tape = _trades(3, per_bar=1)
    kernel = TradeSimulationKernel()
    kernel._fill_source_events = list(tape[:2])
    fills = [{"source_event_hash": "sha256:a", "source_sequence": 1, "source_event_time_ms": tape[0].event_time_ms},
             {"source_event_hash": "sha256:b", "source_sequence": 9, "source_event_time_ms": tape[1].event_time_ms}]
    result = SimulationResult("d", "f", "l", "r", 0, fills)
    assert _primary_source_digests(kernel, result) == {id(tape[0]): (tape[0], "sha256:a")}
    assert _primary_source_digests(kernel, SimulationResult("d", "f", "l", "r", 0, fills[:1])) == {}
