"""Bounded idle spans on the isolated aggregate-trade execution clock."""

from dataclasses import dataclass
from decimal import Decimal, getcontext
from typing import Callable

from app.core.config import getenv
from app.market_dataset.snapshot import MarketEvent
from .contract_accounting import ContractAccount
from .execution_realism import EXECUTION_REALISM_V2
from .trade_bar_builder import TradeBarBuilder
from .trade_kernel import TradeSimulationKernel

try:
    import _candlescope_tape as _native
except ImportError:
    _native = None

_span = (getattr(_native, "idle_trade_span", None)
         if getattr(_native, "TAPE_ABI", None) == 1 else None)


@dataclass(frozen=True, slots=True)
class PeriodicCheckpoint:
    """The worker certifies there are no callback effects between these counts."""

    callback: Callable[[MarketEvent], None]
    interval: int

    def __call__(self, event):
        self.callback(event)


def eligible_events(clock, events, checkpoint):
    execution = clock.execution
    if (_span is None or type(checkpoint) is not PeriodicCheckpoint
            or clock.execution_fidelity != "AGG_TRADE_EXECUTION"
            or type(events) is not tuple or len(events) < 512
            or type(execution) is not TradeSimulationKernel
            or type(execution.account) is not ContractAccount
            or type(clock.builder) is not TradeBarBuilder
            or not execution._resting_filter_enabled or not execution._active_index_enabled
            or clock.execution_model_revision != EXECUTION_REALISM_V2
            or clock.equity_curve_mode == "UTC_DAILY_CLOSE_V1"
            or clock.equity_curve_event_interval < 10
            or execution.market_observer is not None or execution.funding_rate != 0
            or getenv("BACKTEST_NATIVE_ENCODING_ENABLED", "1").strip() != "1"
            or getenv("BACKTEST_DUAL_IDLE_SPANS_ENABLED", "1").strip() != "1"):
        return events
    return _primary_events(clock, events, checkpoint.interval)


def _primary_events(clock, events, interval):
    # Let the ordinary loop execute each boundary, including every bar open,
    # account sample, checkpoint and resting order. Its callbacks finish
    # before deciding whether a prefix of the next prints can be combined.
    execution, builder = clock.execution, clock.builder
    i = 0
    while i < len(events):
        yield events[i]
        i += 1
        count = clock.execution_event_count
        end = builder._fixed_end_ms
        if (end is None or not count or builder._confirmed or execution._working_orders()
                or execution.market_observer is not None or execution.funding_rate != 0):
            continue
        sample = clock.equity_curve_event_interval
        limit = min(8192, len(events) - i, sample - count % sample - 1)
        if interval > 0:
            limit = min(limit, interval - count % interval - 1)
        if limit < 8:
            continue
        ctx = getcontext()
        # Each increment is positive and below 10^9. Even with 8,192 of
        # them, every intermediate volume fits 16 whole + 12 fractional
        # digits. Preserve the most precise exponent, even for trailing zeros.
        volume = builder._volume
        if (ctx.prec < 28 or ctx.Emin > -12 or ctx.Emax < 15 or ctx.clamp
                or not volume.is_finite() or volume <= 0 or volume.adjusted() > 14
                or volume.as_tuple().exponent < -12):
            continue
        result = _span(events, MarketEvent, i, limit, builder._open_ms, end, clock._last_source_sequence)
        if result is None:
            continue
        n, low, high, price_text, qty_text, units, places = result
        builder._low = min(builder._low, Decimal(low))
        builder._high = max(builder._high, Decimal(high))
        builder._close = Decimal(price_text)
        builder._volume = volume + Decimal(f"{units}e-{places}")
        builder._price_text, builder._qty_text = price_text, qty_text
        builder._last_qty = Decimal(qty_text)
        i += n
        execution._last_event = events[i - 1]
        execution.account.mark = builder.last_price
        if clock.capture_result_replay:
            execution.order_reveal_sequence = execution._last_event.sequence
        clock.execution_event_count += n
        clock._last_source_sequence += n
