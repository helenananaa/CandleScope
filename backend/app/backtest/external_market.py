"""Frozen execution data and separate bar-decision / print-matching clocks."""
from decimal import Decimal
import math
from app.market_dataset.snapshot import MarketEvent
from app.market_dataset.trades import assert_trade_stream
from app.simulation.book_kernel import assert_book_chain
from app.data_engine.interval_policy import parse_interval_spec
from .errors import BacktestError
from .pine_ticker import pine_ticker_symbol


def freeze_execution(native, payload, bars, *, allow_bar_callbacks=False, closes=None):
    mode = payload.get("execution_fidelity", "BAR_APPROX")
    data = payload.get("execution_data")
    if mode == "BAR_APPROX":
        if payload.get("fill_recalculation") and not allow_bar_callbacks:
            raise BacktestError("EXTERNAL_UNSUPPORTED", "fill callbacks require a frozen trade tape")
        if data:
            raise BacktestError("FIDELITY_MISLABEL", "BAR mode cannot accept print data")
        return []
    if data is None:
        if mode in {"BOOK_ASSISTED", "BOOK_DEPTH", "BOOK_SAMPLED"}:
            raise BacktestError("DATA_ROLE_MISSING", "upload a frozen trade and book dataset")
        from .runtime import _read_trade_events
        runtime = native.runtime
        dataset = runtime._freeze_trade_dataset(exchange=payload.get("exchange", "binance"), market_type=payload.get("market_type", "usdm"),
            symbol=pine_ticker_symbol(payload["context"]["symbol"]), start_time_ms=payload["start_time_ms"], end_time_ms=payload["end_time_ms"])
        events = _read_trade_events(runtime._require_trade_archive(), dataset, max_events=runtime.settings.max_trade_events)
    else:
        if data["symbol"] != pine_ticker_symbol(payload["context"]["symbol"]):
            raise BacktestError("DATA_SNAPSHOT_MISMATCH", "execution symbol differs from chart")
        check_execution_market(data, payload)
        events = tuple(MarketEvent(sequence=i+1, event_time_ms=item["time_ms"], role=item["role"], payload=item["payload"]) for i,item in enumerate(data["events"]))
    validate_execution(events, bars, payload["interval"], mode, closes=closes)
    return [{"sequence": e.sequence, "event_time_ms": e.event_time_ms, "role": e.role, "payload": dict(e.payload)} for e in events]


# Binance USD-M perpetuals are "futures" on the chart and "usdm" in research chart-book files.
_MARKET_ALIASES = {"futures": "usdm"}


def check_execution_market(data, payload):
    """A file that names its exchange and market (a research chart-book file) must be for the run's
    market. Imported data runs as "local": its venue is unknown, so only the symbol is checked."""
    exchange, market = data.get("exchange"), data.get("market_type")
    run_exchange = str(payload.get("exchange") or "binance").lower()
    if run_exchange == "local" or (exchange is None and market is None):
        return
    run_market = str(payload.get("market_type") or "usdm").lower()
    if exchange is not None and exchange.lower() != run_exchange or market is not None and \
            _MARKET_ALIASES.get(market.lower(), market.lower()) != _MARKET_ALIASES.get(run_market, run_market):
        raise BacktestError("DATA_SNAPSHOT_MISMATCH",
                            f"the execution data is for {exchange or run_exchange} {market or run_market}, not this chart's market")


def validate_execution(events, bars, interval, mode, *, closes=None):
    """``closes`` are the bars' frozen closes; without them each bar closes on the grid."""
    trades = tuple(e for e in events if e.role == "TRADES")
    assert_trade_stream(trades)
    step = parse_interval_spec(interval)
    ends = ([step.next_ms(bar["time"] * 1000) for bar in bars] if closes is None
            else [closed + 1 for closed in closes])
    begin, end = bars[0]["time"] * 1000, ends[-1]
    previous_time = begin
    previous_id = None
    book_seen = False
    depth = None
    if mode == "BOOK_DEPTH":
        from app.simulation.depth_kernel import DepthQueueKernel
        depth = DepthQueueKernel()
    elif mode == "BOOK_SAMPLED":
        from app.simulation.sampled_book_kernel import SampledBookKernel
        depth = SampledBookKernel()
    for event in events:
        if not begin <= event.event_time_ms < end or event.event_time_ms < previous_time:
            raise BacktestError("DATA_QUALITY_FAILED", "execution timestamps outside ordered frozen range")
        previous_time = event.event_time_ms
        names = ("price", "qty") if event.role == "TRADES" else () if depth else ("bid", "ask")
        for name in names:
            value = float(event.payload.get(name, "nan"))
            if not math.isfinite(value) or value <= 0:
                raise BacktestError("DATA_QUALITY_FAILED", "execution prices and quantities must be positive")
        if event.role == "ORDER_BOOK":
            if depth:
                depth._apply_book(event)
            elif mode != "BOOK_ASSISTED" or float(event.payload["bid"]) > float(event.payload["ask"]):
                raise BacktestError("FIDELITY_MISLABEL", "invalid book for execution mode")
            if not book_seen and event.payload.get("snapshot") is not True:
                raise BacktestError("DATA_QUALITY_FAILED", "book must begin with a snapshot")
            book_seen = True
        elif event.role == "TRADES":
            if mode in {"BOOK_ASSISTED", "BOOK_DEPTH", "BOOK_SAMPLED"} and not book_seen:
                raise BacktestError("DATA_QUALITY_FAILED", "trade precedes book snapshot")
            if depth and event.payload.get("aggressor_side") not in {"BUY", "SELL"}:
                raise BacktestError("DATA_QUALITY_FAILED", "depth mode requires trade aggressor_side")
            if mode == "BOOK_SAMPLED" and depth.sample_time_ms == event.event_time_ms:
                raise BacktestError("DATA_QUALITY_FAILED", "same-ms trades must precede the new book sample")
            source_id = int(event.payload.get("source_sequence") or event.sequence)
            if previous_id is not None and source_id != previous_id + 1:
                raise BacktestError("DATA_GAP_REJECTED", "trade IDs are not contiguous")
            previous_id = source_id
        else:
            raise BacktestError("FIDELITY_MISLABEL", "unsupported execution role")
    if mode == "BOOK_ASSISTED":
        assert_book_chain(tuple(events))
    # Chart history must be derived from this exact print tape, never unrelated OHLCV.
    cursor = 0
    for bar, boundary in zip(bars, ends, strict=True):
        selected = []
        while cursor < len(trades) and trades[cursor].event_time_ms < boundary:
            if trades[cursor].event_time_ms < bar["time"] * 1000:
                # After a session close and before the next open, e.g. a 16:05 print on XNYS.
                raise BacktestError("DATA_GAP_REJECTED", "a print falls between chart bars")
            selected.append(trades[cursor])
            cursor += 1
        if not selected:
            raise BacktestError("DATA_GAP_REJECTED", "no prints for a chart bar")
        prices = [Decimal(str(e.payload["price"])) for e in selected]
        computed = dict(open=prices[0], high=max(prices), low=min(prices), close=prices[-1], volume=sum((Decimal(str(e.payload["qty"])) for e in selected), Decimal(0)))
        if any(not math.isclose(float(computed[k]), bar[k], rel_tol=1e-10, abs_tol=1e-10) for k in computed):
            raise BacktestError("DATA_SNAPSHOT_MISMATCH", "chart OHLCV differs from execution tape")


def run_print_clock(kernel, wire, strategy, cancelled, *, state=None, target=None):
    from .pine_workbench import chart_close_ms
    from .pine_print_account import events as physical_events, apply_account, observe_market, record_decision, AUXILIARY
    events = physical_events(wire)
    kernel.source_kind = assert_trade_stream(tuple(e for e in events if e.role == "TRADES"))
    state={} if state is None else state
    target=len(wire["bars"]) if target is None else target
    bar_cursor,last_sequence=state.get("bar_cursor",0),state.get("last_sequence",0)
    event_cursor=state.get("event_cursor",0)
    end=chart_close_ms(wire, target-1)+1
    def decide():
        nonlocal bar_cursor
        bar = wire["bars"][bar_cursor]
        time_ms = chart_close_ms(wire, bar_cursor)
        decision_event = MarketEvent(last_sequence, time_ms, "TRADES", {"price": str(bar["close"]), "qty": "0"})
        kernel._last_event = decision_event
        observe_market(kernel, decision_event)
        intents = strategy((), decision_event)
        from app.simulation.chart_decisions import decision_plans
        for plan in decision_plans(intents):
            record_decision(kernel, {"sequence": last_sequence, "watermark_ms": time_ms, "intents": list(plan), "signal_bar": bar_cursor,
                **({"provider_decision": plan.decision} if getattr(plan, "decision", None) is not None else {})})
            kernel._enqueue_many(plan, current_sequence=last_sequence)
        if wire.get("closing_ticks"):
            from .pine_workbench import bar_event
            from app.simulation.closing_tick import match_closing_tick
            match_closing_tick(kernel, bar_event(wire, bar_cursor, last_sequence), last_sequence)
            kernel._record_equity_point({"sequence": last_sequence, "event_time_ms": time_ms,
                "equity": str(kernel.account.equity()), "position_qty": str(kernel.account.position_qty)})
        bar_cursor += 1
    for event in events[event_cursor:]:
        if event.event_time_ms>=end:
            break
        if cancelled.is_set():
            raise BacktestError("NATIVE_CANCELLED", "execution cancelled")
        while bar_cursor < len(wire["bars"]) and chart_close_ms(wire, bar_cursor) < event.event_time_ms:
            decide()
        kernel._last_event = event
        if event.role in AUXILIARY:
            apply_account(kernel, event, record_equity=kernel._market_event_count > 0)
        elif event.role == "ORDER_BOOK":
            kernel._apply_book(event)
            if kernel.market_observer is not None:
                kernel.market_observer(event)
        else:
            if wire.get("pine_v2_print_contract"):
                kernel._market_event_count += 1
            observe_market(kernel, event)
            kernel._match(event)
            kernel.equity_curve.append({"sequence": event.sequence, "event_time_ms": event.event_time_ms,
                "equity": str(kernel.account.equity()), "position_qty": str(kernel.account.position_qty)})
        last_sequence = event.sequence
        event_cursor+=1
    while bar_cursor < target:
        decide()
    if target==len(wire["bars"]):
        kernel.finalize_orders()
    return {**state,"bar_cursor":bar_cursor,"last_sequence":last_sequence,"event_cursor":event_cursor}
