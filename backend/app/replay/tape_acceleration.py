"""Optional native market folds. Command-local receipts never contain an account."""

from dataclasses import dataclass, replace
from decimal import Decimal, localcontext

from app.data_engine.interval_policy import compute_bucket_start_ms, parse_interval_spec
from .sources.trade_reader import ReplayTrade, _ResidentTrades, _TRADE_VALUES
from .sources.trade_source import trade_read_worker

try:
    import _candlescope_tape as _native_tape
except ImportError:
    _native_tape = None

if getattr(_native_tape, "TAPE_ABI", None) != 1:
    _native_tape = None


@dataclass(frozen=True, slots=True)
class PreparedFold:
    trades: tuple | _ResidentTrades
    start: int
    previous: str
    digest: str
    summary: object


def _fold_lane(groups, previous, start, interval, width):
    from .trade_summary import TradeSummary

    first = next((part[0] for part in groups if part), None)
    if first is None:
        return None
    spec = parse_interval_spec(interval)
    # A timezone-aware grid can change width during this very command.
    if spec is None or spec.timezone or spec.nominal_ms != width:
        return None
    origin = compute_bucket_start_ms(first.trade_time_ms, width, interval=interval)
    rows = tuple(trades.rows if type(trades) is _ResidentTrades else tuple(map(_TRADE_VALUES, trades))
                 for trades in groups)
    result = _native_tape.source_blocks(previous, start, origin, width, rows)
    if result is None:
        return None
    (price_scale, qty_scale, quote_scale), parts = result
    receipts = []
    with localcontext() as ctx:
        ctx.prec = 60

        def price(value):
            return Decimal(value).scaleb(-price_scale)

        for trades, (digest, low, high, fall, rise, bars) in zip(groups, parts, strict=True):
            blocks = tuple((
                at, trades[i], trades[j], j - i + 1, price(hi), price(lo),
                Decimal(qty).scaleb(-qty_scale), Decimal(quote).scaleb(-quote_scale), raw,
                Decimal(buy).scaleb(-qty_scale), Decimal(buy_quote).scaleb(-quote_scale),
            ) for at, i, j, hi, lo, qty, quote, raw, buy, buy_quote in bars)
            summary = TradeSummary(blocks, price(low), price(high), price(fall), price(rise))
            receipts.append(PreparedFold(trades, start, previous, digest, summary))
            previous = digest
            start += len(trades)
    return receipts


async def prepare_lane(actor, phases):
    """Submit once per market, before the first inter-actor barrier.

    Phases on one lane share a source chain. Independent lanes can hash and
    aggregate simultaneously. No speculative reducer, account or SQL access.
    """
    if _native_tape is None:
        return
    from .actor.source_planning import SourcePlanningMixin
    from .bars.trade_builder import TradeReplayBarBuilder
    from .broker.execution import ConservativeBarBroker
    from .sources.prepared_tape import PreparedTapeSlice
    from .source_chain import SOURCE_CHAIN_SCHEMA_VERSION

    sid = actor.session_id
    broker = actor._reducer
    if (type(broker) is not ConservativeBarBroker or type(broker._bar_builder) is not TradeReplayBarBuilder
            or broker._ended or broker.open_orders
            or actor._next_chain_hash is not SourcePlanningMixin._next_chain_hash
            or SOURCE_CHAIN_SCHEMA_VERSION != "replay-source-chain.v1"):
        return
    parts = tuple(phase.prepared_tape.get(sid) for phase in phases)
    if any(type(part) is not PreparedTapeSlice for part in parts):
        return
    groups = tuple(part.trades for part in parts)
    if not 512 <= sum(map(len, groups)) <= 8192:
        return
    if any(type(event) is not ReplayTrade for trades in groups
           if type(trades) is not _ResidentTrades for event in trades):
        return
    builder = broker._bar_builder
    folds = await trade_read_worker(
        "tape_native_lane", _fold_lane, groups, actor._event_chain_hash,
        actor._source.cursor().source_sequence, builder._base_interval, builder._base_interval_ms,
    )
    if folds is not None:
        for phase, part, fold in zip(phases, parts, folds, strict=True):
            phase.prepared_tape[sid] = replace(part, fold=fold)
