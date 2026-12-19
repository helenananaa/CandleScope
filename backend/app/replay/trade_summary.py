"""Bounded immutable trade blocks: candles and ordered price extrema, no account state."""

from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, localcontext
from functools import lru_cache
import asyncio
import time

from app.data_engine.interval_policy import compute_bucket_end_ms, compute_bucket_start_ms
from .bars.trade_builder import _FormingBaseBar
from .broker.risk import mark_position
from .broker.models import PositionBook, decimal_to_string
from .sources.trade_reader import ReplayTrade, _ResidentTrades
from .sources.trade_source import trade_read_worker
from .timing import timed_to_thread

_CACHE = OrderedDict()
CACHE_BLOCKS = 8


def position_legs(position):
    return (position.long, position.short) if isinstance(position, PositionBook) else (position,)


@lru_cache(maxsize=4096)
def _trade_number(text):
    # Market amounts are canonical positive strings. Only cache exact
    # conversions, never rounded arithmetic or account-specific values.
    number = Decimal(text)
    if number.adjusted() > 12 or number.as_tuple().exponent < -12:
        return None
    return number


def _eligible_trade(value):
    # A valid ordinary literal in the supported range has at most 26
    # characters. Don't retain large exponent expansions in the cache.
    return len(value) <= 26 and _trade_number(value) is not None


def _eligible_basis(broker, trades):
    """Conservative exact-decimal domain; unusual precision uses the old reducer.

    Inputs occupy at most 25 decimal places across the decimal point. Products,
    subtraction and a bounded (8192 trade) sum therefore fit precision 60.
    """
    values = [
        broker._account.cash_balance,
        broker._equity_peak,
        broker._max_drawdown,
    ]
    for leg in position_legs(broker._position):
        values.extend((leg.quantity, leg.entry_price or "0"))
    forming = broker._bar_builder._forming
    if forming is not None:
        values.extend(
            (
                forming.volume,
                forming.quote_volume,
                forming.taker_buy_base,
                forming.taker_buy_quote,
            )
        )
    if len(trades) > 8192:
        return False
    for value in values:
        number = Decimal(value)
        if (not number.is_finite() or number.adjusted() > 12
                or number.as_tuple().exponent < -12):
            return False
    return True


def eligible(broker, trades):
    return _eligible_basis(broker, trades) and all(
        _eligible_trade(t.price) and _eligible_trade(t.quantity)
        and _eligible_trade(t.quote_quantity) for t in trades
    )


@dataclass(frozen=True)
class TradeSummary:
    blocks: tuple
    low: Decimal
    high: Decimal
    fall: Decimal
    rise: Decimal


def prepare(trades, builder, *, checked=False):
    key = (builder._base_interval, tuple(trades))
    found = _CACHE.get(key)
    if found is not None:
        _CACHE.move_to_end(key)
        return found
    found = _build_summary(trades, builder._base_interval, builder._base_interval_ms, checked)
    _CACHE[key] = found
    while len(_CACHE) > CACHE_BLOCKS:
        _CACHE.popitem(last=False)
    return found


def _build_summary(trades, interval, width, checked, *, worker=False):
    number = _trade_number if checked else Decimal
    blocks = []
    with localcontext() as ctx:
        ctx.prec = 60
        low = high = None
        fall = rise = Decimal(0)
        prior = None
        end = None
        values = None
        for trade in trades:
            if not isinstance(trade, ReplayTrade):
                raise ValueError("trade summary requires validated trades")
            if prior is not None and (
                trade.agg_trade_id != prior.agg_trade_id + 1
                or trade.trade_time_ms < prior.trade_time_ms
                or (trade.exchange, trade.market_type, trade.symbol)
                != (prior.exchange, prior.market_type, prior.symbol)
            ):
                raise ValueError("trade summary source is not contiguous")
            if worker and prior is not None and (trade.agg_trade_id - trades[0].agg_trade_id) % 1024 == 0:
                time.sleep(0.0001)
            # Screen a single-use candidate during the fold. Never retain a
            # large literal or use a partial fold for unusual precision.
            if checked and (len(trade.price) > 26 or len(trade.quantity) > 26 or len(trade.quote_quantity) > 26):
                return None
            price, quantity, quote = number(trade.price), number(trade.quantity), number(trade.quote_quantity)
            if checked and (price is None or quantity is None or quote is None):
                return None
            if prior is None:
                high = low = price
            else:
                if price > high:
                    high = price
                if price < low:
                    low = price
                decline, gain = high - price, price - low
                if decline > fall:
                    fall = decline
                if gain > rise:
                    rise = gain
            if end is None or trade.trade_time_ms >= end:
                at = compute_bucket_start_ms(trade.trade_time_ms, width, interval=interval)
                end = compute_bucket_end_ms(at, width, interval=interval)
                if values is not None:
                    blocks.append(tuple(values))
                values = [
                    at,
                    trade,
                    trade,
                    1,
                    price,
                    price,
                    quantity,
                    quote,
                    trade.raw_trade_count,
                    Decimal(0),
                    Decimal(0),
                ]
            else:
                values[2] = trade
                values[3] += 1
                if price > values[4]:
                    values[4] = price
                if price < values[5]:
                    values[5] = price
                values[6] += quantity
                values[7] += quote
                values[8] += trade.raw_trade_count
            if not trade.is_buyer_maker:
                values[9] += quantity
                values[10] += quote
            prior = trade
        blocks.append(tuple(values))
    return TradeSummary(tuple(blocks), low, high, fall, rise)


def apply_candles(builder, summary):
    with localcontext() as ctx:
        ctx.prec = 60
        for (
            at,
            first,
            last,
            count,
            high,
            low,
            volume,
            quote,
            raw_count,
            taker,
            taker_quote,
        ) in summary.blocks:
            builder._validate_trade(first)
            if last.trade_time_ms > builder._replay_end_time_ms:
                raise ValueError("summary escaped replay end")
            forming = builder._forming
            next_sequence = builder._replay_events_applied + 1
            if forming is not None and at != forming.open_time_ms:
                if at < forming.open_time_ms:
                    raise ValueError("summary moved backwards")
                builder._append_finalized(
                    forming.to_replay_bar(),
                    [],
                    source_sequence=next_sequence,
                    project=False,
                )
                forming = None
            if forming is None:
                builder._append_empty_until(
                    at, [], source_sequence=next_sequence, project=False
                )
                opening = first.price
            else:
                opening = forming.open
                high, low = (
                    max(high, Decimal(forming.high)),
                    min(low, Decimal(forming.low)),
                )
                volume += Decimal(forming.volume)
                quote += Decimal(forming.quote_volume)
                raw_count += forming.trades
                taker += Decimal(forming.taker_buy_base)
                taker_quote += Decimal(forming.taker_buy_quote)

            def number(v):
                return decimal_to_string(v, field_name="trade summary")

            builder._forming = _FormingBaseBar(
                at,
                builder._base_end(at) - 1,
                opening,
                number(high),
                number(low),
                last.price,
                number(volume),
                number(quote),
                raw_count,
                number(taker),
                number(taker_quote),
            )
            builder._replay_events_applied += count
            builder._last_trade_time_ms = last.trade_time_ms
            builder._last_agg_trade_id = last.agg_trade_id
        builder._last_projected_open_ms = compute_bucket_start_ms(
            at, builder._display_interval_ms, interval=builder._display_interval
        )


def apply(broker, trades):
    if broker._ended or (
        broker.open_orders and not broker.can_apply_source_events_final_state(trades)
    ):
        raise ValueError("trade summary requires an active, interaction-free broker")
    if len(trades) < 4 or not eligible(broker, trades):
        broker.apply_source_events_final_state(trades)
        return False
    summary = prepare(trades, broker._bar_builder, checked=True)
    return _apply_summary(broker, trades, summary)


def _apply_summary(broker, trades, summary):
    with localcontext() as ctx:
        ctx.prec = 60
        legs = position_legs(broker._position)
        quantity = sum((Decimal(leg.quantity) for leg in legs), Decimal(0))
        cash = Decimal(broker._account.cash_balance)
        low, high = sorted(
            cash + sum(((p - Decimal(leg.entry_price or "0")) * Decimal(leg.quantity)
                        for leg in legs), Decimal(0))
            for p in (summary.low, summary.high)
        )
        drawdown = abs(quantity) * (summary.fall if quantity >= 0 else summary.rise)
        broker._max_drawdown = decimal_to_string(
            max(
                Decimal(broker._max_drawdown),
                drawdown,
                Decimal(broker._equity_peak) - low,
            ),
            field_name="max drawdown",
        )
        broker._equity_peak = decimal_to_string(
            max(Decimal(broker._equity_peak), high), field_name="equity peak"
        )
        apply_candles(broker._bar_builder, summary)
        broker._position = mark_position(broker._position, trades[-1].price)
        broker._account = broker._account_from(broker._ledger, broker._position)
        broker._assert_invariants()
    return True


def _prepare_large_block(trades, target, start, previous, chain, interval, width):
    # Only frozen trades and scalar metadata cross the thread boundary.
    for sequence, event in enumerate(trades, start + 1):
        if not isinstance(event, ReplayTrade) or event.trade_time_ms > target:
            raise ValueError("trade summary lost source basis")
        previous = chain(previous, event, sequence)
        # The chain and decimal fold both hold the GIL. Let pending event
        # loop callbacks run even when this worker has another full block.
        if (sequence - start) % 1024 == 0:
            time.sleep(0.0001)
    return previous, _build_summary(trades, interval, width, True, worker=True)


async def advance(actor, target, count, *, prepared=None):
    trades = [] if prepared is None else prepared.trades
    start_sequence = actor._source.cursor().source_sequence
    summary = None
    broker = actor._reducer
    # Each prepared phase consumes a disjoint slice. Hashing every trade
    # twice for the tiny cross-command cache cannot help this forward scan.
    fold = (prepared is not None and count >= 4 and not broker._ended
            and not broker.open_orders and _eligible_basis(broker, trades))
    receipt = getattr(prepared, "fold", None)
    ready = (fold and receipt is not None and receipt.trades is trades
             and receipt.start == start_sequence and receipt.previous == actor._event_chain_hash
             and trades[-1].trade_time_ms <= target)
    if not ready and type(trades) is _ResidentTrades:
        # Portable fallback reads multiple fields and can visit the same row
        # in several passes. Decode the selected slice only once.
        trades = (await trade_read_worker("tape_materialize", tuple, trades)
                  if count >= 1024 else tuple(trades))
    if ready:
        actor._event_chain_hash = receipt.digest
        summary = receipt.summary
        actor._metrics["native_tape_events"] = actor._metrics.get("native_tape_events", 0) + count
    elif fold and count >= 1024:
        builder = broker._bar_builder
        actor._event_chain_hash, summary = await timed_to_thread(
            "tape_trade_summary", _prepare_large_block, trades, target, start_sequence,
            actor._event_chain_hash, actor._next_chain_hash, builder._base_interval, builder._base_interval_ms,
        )
    else:
        for i in range(count):
            event = actor._source.next() if prepared is None else trades[i]
            if not isinstance(event, ReplayTrade) or event.trade_time_ms > target:
                raise ValueError("trade summary lost source basis")
            if prepared is None:
                trades.append(event)
            actor._event_chain_hash = actor._next_chain_hash(
                actor._event_chain_hash, event,
                (actor._source.cursor().source_sequence if prepared is None
                 else start_sequence + i + 1),
            )
            if i % 64 == 63:
                await asyncio.sleep(0)
        if fold:
            builder = broker._bar_builder
            summary = _build_summary(trades, builder._base_interval, builder._base_interval_ms, True)
    if prepared is not None:
        actor._source = prepared.end.fork()
    if trades:
        actor._invalidate_component_state()
        if actor._source.exhausted():
            raise ValueError("trade summary must retain an exact terminal tail")
        if summary is not None:
            summarized = _apply_summary(broker, trades, summary)
        elif fold:
            broker.apply_source_events_final_state(trades)
            summarized = False
        else:
            summarized = apply(broker, trades)
    else:
        summarized = False
    actor._clock.advance_to(target)
    actor._metrics["events_processed"] += count
    actor._metrics["tape_summary_events"] = actor._metrics.get(
        "tape_summary_events", 0
    ) + (count if summarized else 0)
    return count
