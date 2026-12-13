"""Exact intrabar span reduction on the isolated close/next-print clock."""

from dataclasses import replace
from decimal import Decimal, localcontext
import random

import pytest

from app.market_dataset.snapshot import MarketDatasetError, MarketEvent, sha256_hex
from app.simulation import DualClockSimulationKernel, dual_clock_idle as idle
from app.simulation.execution_realism import EXECUTION_REALISM_V2


def _clock(**options):
    defaults = dict(
        execution_model_revision=EXECUTION_REALISM_V2, participation_rate=Decimal("0.25"),
        equity_curve_event_interval=53, capture_result_replay=True,
        slippage_bps=Decimal("0.5"), maker_fee_bps=Decimal("2.50"), taker_fee_bps=Decimal("0.125"),
    )
    return DualClockSimulationKernel("1m", **{**defaults, **options})


def _events(count, width=83):
    rng = random.Random(1927)
    result = []
    for i in range(count):
        price = rng.choice(["90.0", "101.2000", "90.00000000", "101.2", "99", "91.000000000001"])
        qty = rng.choice(["0.015", "1.0", "0.000000000001", "0.1", "0.25000000"])
        result.append(MarketEvent(i + 1, i // width * 60000 + i % width // 3, "TRADES", {
            "source_event_kind": "AGG_TRADE", "source_sequence": 3289928354 + i,
            "tie_break": f"agg:{i}", "price": price, "qty": qty,
        }))
    return tuple(result)


def _strategy(_, bar):
    if bar.sequence % 4 == 1:
        return [{"type": "MARKET", "side": "BUY", "qty": "1.0"}]
    if bar.sequence % 4 == 3:
        return [{"type": "LIMIT", "side": "SELL", "qty": "0.025", "limit_price": "100.0"}]
    return []


def _run(events, fast, *, state=None, interval=179, strategy=_strategy, **options):
    clock = _clock(**options)
    if state is not None:
        clock.restore(state)
    calls, cuts = [], []

    def save(event):
        calls.append(event.sequence)
        if interval and clock.execution_event_count % interval == 0:
            cuts.append(clock.snapshot())

    fn = idle.PeriodicCheckpoint(save, interval) if fast else save
    result = clock.run(events, strategy, checkpoint_callback=fn, finalize=True)
    return result, clock.snapshot(), calls, cuts


@pytest.mark.parametrize("width,period", [(83, 179), (129, 64), (4000, 0)])
def test_aggregate_matches_scalar_marks_decisions_samples_and_checkpoints(width, period):
    events = _events(2307, width)
    expected, state, all_calls, cuts = _run(events, False, interval=period)
    actual, final, calls, fast_cuts = _run(events, True, interval=period)
    assert expected == actual
    assert sha256_hex([state, cuts]) == sha256_hex([final, fast_cuts])
    assert len(all_calls) == len(events)
    if idle._span is not None:
        assert len(calls) < len(events) // 2
    if period:
        assert all(i in calls for i in range(period, len(events) + 1, period))
        offset = cuts[3]["execution_event_count"]
        left = _run(events[offset:], False, state=cuts[3], interval=period)
        right = _run(events[offset:], True, state=cuts[3], interval=period)
        assert left[0] == right[0] == expected
        assert sha256_hex(left[1]) == sha256_hex(right[1]) == sha256_hex(state)


def test_max_span_and_decimal_precision_proof():
    if idle._span is None:
        pytest.skip("optional tape accelerator unavailable")
    events = _events(8501, 8501)
    items = tuple(replace(event, payload={**event.payload, "qty": (
        "999999999.999999999999" if event.sequence % 2 else "0.000000000001"
    )}) for event in events)
    opts = dict(interval=0, strategy=lambda *_: [], equity_curve_event_interval=10000)
    expected, state, _, _ = _run(items, False, **opts)
    actual, final, calls, _ = _run(items, True, **opts)
    assert expected == actual and sha256_hex(state) == sha256_hex(final)
    assert calls == [1, 8194]
    with localcontext() as ctx:
        ctx.prec = 11
        expected = _run(items, False, **opts)
        assert _run(items, True, **opts) == expected


@pytest.mark.parametrize("field,value", [
    ("source_sequence", 3289928354 + 247 + 1), ("qty", "0"), ("price", "NaN"),
])
def test_malformed_print_reaches_the_same_error_in_sequence(field, value):
    events = list(_events(623))
    events[247] = replace(events[247], payload={**events[247].payload, field: value})
    if field == "source_sequence":
        for i in range(248, len(events)):
            events[i] = replace(events[i], payload={**events[i].payload, field: 3289928354 + i + 1})

    def fail(fast):
        clock = _clock()
        callback = lambda _: None
        if fast:
            callback = idle.PeriodicCheckpoint(callback, 0)
        with pytest.raises(MarketDatasetError) as failure:
            clock.run(tuple(events), lambda *_: [], checkpoint_callback=callback)
        assert clock.execution_event_count == 247
        return failure.value.code, sha256_hex(clock.snapshot())

    assert fail(False) == fail(True)


def test_fallback_for_exponents_rounding_and_disabled_module(monkeypatch):
    events = list(_events(600, 600))
    for i, qty in enumerate(["1e-18", "0.1234567890123", "12000000000.000", "1E+9"], 25):
        events[i] = replace(events[i], payload={**events[i].payload, "qty": qty})
    expected, state, calls, _ = _run(tuple(events), False)
    actual, final, _, _ = _run(tuple(events), True)
    assert actual == expected and sha256_hex(final) == sha256_hex(state)
    monkeypatch.setattr(idle, "_span", None)
    assert _run(tuple(events), True)[2] == calls


def test_external_observations_and_daily_equity_disable_spans(monkeypatch):
    def unexpected(*args):
        pytest.fail("observable prints must run in the reference loop")

    monkeypatch.setattr(idle, "_span", unexpected)
    events = _events(701)
    assert len(_run(events, False)[2]) == len(events)
    assert len(_run(events, True, equity_curve_mode="UTC_DAILY_CLOSE_V1")[2]) == len(events)
    clock = _clock()
    calls = []
    clock.execution.market_observer = lambda e: calls.append(e.sequence)
    clock.run(events, _strategy, checkpoint_callback=idle.PeriodicCheckpoint(lambda _: None, 0))
    assert calls == list(range(1, len(events) + 1))
    clock = _clock()
    seen = []
    clock.run(events, _strategy, checkpoint_callback=idle.PeriodicCheckpoint(lambda _: None, 0),
              tick_callback=lambda event, forming: seen.append(event.sequence) or [])
    assert seen == calls
    monkeypatch.setenv("BACKTEST_DUAL_IDLE_SPANS_ENABLED", "0")
    assert len(_run(events, True)[2]) == len(events)
