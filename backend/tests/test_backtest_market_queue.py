"""Realism-v2 market queues with more pending requests than print capacity."""

from copy import deepcopy
from decimal import Decimal

import pytest

from app.market_dataset.snapshot import MarketEvent, sha256_hex
from app.simulation.execution_realism import EXECUTION_REALISM_V2
from app.simulation.trade_kernel import TradeSimulationKernel


def _kernel(**options):
    return TradeSimulationKernel(
        execution_model_revision=EXECUTION_REALISM_V2,
        participation_rate=Decimal("0.2"),
        checkpoint_event_interval=0,
        slippage_bps=Decimal("0.5"),
        taker_fee_bps=Decimal("1.25"),
        **options,
    )


def _print(i, qty):
    return MarketEvent(i, i // 3 * 100, "TRADES", {
        "source_sequence": i, "source_event_kind": "AGG_TRADE",
        "price": str(96 + i % 11), "qty": qty,
    })


def _order(side="BUY", **changes):
    return {"type": "MARKET", "side": side, "qty": "1", **changes}


@pytest.mark.parametrize("latency_ms,latency_events", [(0, 0), (183, 2)])
def test_partial_market_queue_matches_reference_and_resume(latency_ms, latency_events):
    events = tuple(_print(i, "37.25" if i % 71 == 0 else "0.00179000") for i in range(1, 1025))
    settings = dict(latency_ms=latency_ms, latency_events=latency_events)

    def strategy(_, event):
        if event.sequence % 3 == 0:
            return [_order("SELL" if event.sequence % 2 else "BUY")]
        return []

    def execute(fast):
        reports = []
        kernel = _kernel(execution_reporter=reports.append, **settings)
        if fast:
            kernel._enable_owned_market_queue()
        cuts = []

        def save(event):
            if event.sequence == 510:
                cuts.append((deepcopy(kernel.snapshot()), len(reports)))
                if fast:
                    assert 0 < kernel._market_head < len(kernel.orders)

        result = kernel.run(events, strategy, finalize=True, checkpoint_callback=save)
        return result, kernel.snapshot(), reports, cuts[0]

    reference = execute(False)
    fast = execute(True)
    assert fast == reference
    assert sha256_hex(fast[1:]) == sha256_hex(reference[1:])
    state, consumed = fast[3]
    resumed_reports = []
    resumed = _kernel(execution_reporter=resumed_reports.append, **settings)
    resumed.restore(state)
    resumed._enable_owned_market_queue()
    assert resumed._market_head is not None
    result = resumed.run(events[510:], strategy, finalize=True)
    assert result == reference[0]
    assert resumed_reports == reference[2][consumed:]
    assert sha256_hex(resumed.snapshot()) == sha256_hex(reference[1])


@pytest.mark.parametrize("other", [
    _order(tif="IOC"), _order(type="STOP", stop_price="90"),
    _order(type="STOP_LIMIT", limit_price="99", stop_price="90"),
    _order(type="LIMIT", limit_price="100"), _order(reduce_only=True),
    _order(oco_group="group"),
])
def test_queue_yields_to_order_interactions_before_capacity_is_spent(other):
    def run(fast):
        kernel = _kernel()
        if fast:
            kernel._enable_owned_market_queue()
        kernel._enqueue(_order(), current_sequence=0)
        kernel._enqueue(other, current_sequence=0)
        assert len(kernel.orders) == 2
        assert kernel._market_head is None
        kernel.run((_print(1, "0.1"), _print(2, "12")), lambda *_: [])
        return kernel.snapshot()

    assert sha256_hex(run(True)) == sha256_hex(run(False))


def test_out_of_order_eligibility_does_not_starve_later_market_order():
    kernel = _kernel()
    kernel._enable_owned_market_queue()
    kernel._enqueue(_order(), current_sequence=100)
    kernel._enqueue(_order("SELL"), current_sequence=0)
    assert kernel._market_head is None
    kernel.run((_print(1, "1"),), lambda *_: [])
    assert [fill.order_id for fill in kernel.fills] == ["ord-2"]


def test_tiny_print_does_not_walk_a_backlog_of_market_orders():
    class Counted(dict):
        visits = 0

        def values(self):
            return self

        def __iter__(self):
            for v in super().values():
                self.visits += 1
                yield v

    kernel = _kernel()
    kernel._enable_owned_market_queue()
    for _ in range(4096):
        kernel._enqueue(_order(), current_sequence=0)
    assert kernel._market_head == 0
    orders = Counted(kernel._active_orders)
    kernel._active_orders = orders
    kernel._last_event = event = _print(1, "0.1")
    kernel.account.mark = Decimal("97")
    kernel._match(event)
    assert orders.visits == 0
    assert len(kernel.fills) == 1
    assert kernel.fills[0].qty == Decimal("0.02")
    assert kernel.orders[0].status == "PARTIAL"


def test_policy_or_disabled_index_requires_general_matcher(monkeypatch):
    for options in [{"order_policy": lambda *_: False}, {"market_observer": lambda *_: None},
                    {"account_model": "SPOT_CASH_V1"}]:
        kernel = _kernel(**options)
        kernel._enable_owned_market_queue()
        assert kernel._market_head is None
    monkeypatch.setenv("BACKTEST_MARKET_FIFO_ENABLED", "0")
    kernel = _kernel()
    kernel._enable_owned_market_queue()
    assert kernel._market_head is None
