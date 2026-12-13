"""Host-owned exchange metadata and observation clock for Pine indicators."""

from __future__ import annotations

import re
import time

from app.data_engine.history.calendar import AlwaysOpenCalendar, bounded_query_pages
from app.data_engine.interval_policy import parse_interval_spec
from app.exchanges.symbol_catalog import get_cached_symbol_metadata
from app.backtest.pine_contract_metadata import catalog_chart_metadata, catalog_contract_profile
from app.backtest.pine_ticker import qualify_pine_ticker, venue_pine_ticker, venue_storage_symbol


def indicator_host_options(request, options):
    options = dict(options)
    options.setdefault("pineExecutionTimeMs", int(time.time() * 1000))
    metadata = get_cached_symbol_metadata(
        request.exchange, request.market_type, request.symbol
    )
    chart = catalog_chart_metadata(metadata, options.get("pineChartMetadata"))
    if chart is not None:
        options["pineChartMetadata"] = chart
    profile = catalog_contract_profile(metadata)
    if profile:
        options["pineContractProfile"] = profile
    return options


def requested_data(request, requirements, data_manager):
    """Read already-local standard candles, without fetching or substituting markets."""
    requests = requirements.get("requests", [])
    if not requests or not request.bars:
        return {}
    if len(requests) > 16:
        return {"pineRequestError": "At most 16 requested contexts are supported."}
    if data_manager is None:
        return {
            "pineRequestError": "Requested market data is unavailable until the data service is ready."
        }
    bars = request.bars
    last = bars[-1]
    chart_input = request.options.get("chartInput")
    clock = chart_input["sourceTimes"][-1] if chart_input else last.time
    origin = chart_input["sourceTimes"][0] if chart_input else request.options.get("pineRequestOrigin", bars[0].time)
    asof = parse_interval_spec(request.context.interval).next_ms(clock * 1000)
    revealed = request.options.get("pineRevealedBoundaryMs")
    if revealed is not None:
        # Replay cursors include the millisecond at the candle's close. Provider
        # intervals use an exclusive end; preserve that distinction at the edge.
        asof = min(asof, revealed + 1)
    if not last.is_closed:
        if revealed is None:
            asof = min(asof, request.options.get("pineExecutionTimeMs", int(time.time() * 1000)))
    try:
        contexts = requested_contexts(request, requests)
    except ValueError as exc:
        return {"pineRequestError": str(exc)}
    from app.data_preparation.models import PreparationError
    from app.data_preparation.native_plan import requested_lookbacks

    libraries = request.options.get("pineLibrarySources", {})
    try:
        lookbacks = requested_lookbacks("\n".join([request.source, *libraries.values()]),
            symbol=chart_pine_symbol(request.context), interval=request.context.interval)
    except PreparationError:
        # A dynamic context or a lookback past the planner's cap: no finite bound covers every call.
        lookbacks = {}
    supplied, symbol_metadata, symbol_profiles = {}, {}, {}
    total = 0
    for symbol, timeframe, market_type in contexts:
        venue, separator, ticker = symbol.partition(":")
        if not separator:
            ticker, venue = symbol or request.context.symbol, request.context.exchange
        if not venue or not ticker:
            return {"pineRequestError": "A requested symbol must name an exact exchange and instrument."}
        if symbol == chart_pine_symbol(request.context):
            # The Pine chart alias is a proven mapping of this chart's storage
            # instrument (e.g. BINANCE:BTCUSDT.P -> BTCUSDT in usdm), not a guess
            # that an arbitrary requested perpetual is a spot market.
            ticker = request.context.symbol
        else:
            ticker = venue_storage_symbol(venue.lower(), market_type.lower(), ticker)
        key = f"{symbol}:{timeframe}"
        if key in supplied:
            continue
        explicit_metadata = next((item.get("metadata") for item in request.options.get("pineRequestContexts", [])
            if (item["symbol"], item["timeframe"]) == (symbol, timeframe)), None)
        metadata = get_cached_symbol_metadata(venue.lower(), market_type, ticker)
        frozen = catalog_chart_metadata(metadata, explicit_metadata)
        profile = catalog_contract_profile(metadata)
        if profile:
            if symbol in symbol_profiles and symbol_profiles[symbol] != profile:
                return {"pineRequestError": "One requested symbol cannot have conflicting contract profiles."}
            symbol_profiles[symbol] = profile
        if frozen:
            if symbol in symbol_metadata and symbol_metadata[symbol] != frozen:
                return {"pineRequestError": "One requested symbol cannot have conflicting metadata."}
            symbol_metadata[symbol] = frozen
        candles = []
        try:
            interval = parse_interval_spec(
                pine_interval(timeframe or request.context.interval)
            )
            market = {"exchange": venue.lower(), "market_type": market_type}
            calendar = data_manager.series_calendar(ticker, interval.canonical, **market) or AlwaysOpenCalendar()
            start_ms = interval.floor_ms(origin * 1000)
            lookback = lookbacks.get((symbol, timeframe))
            # Beyond the expression history: the last confirmed bar at the chart origin, plus one
            # because a UTC floor can land inside a session-aligned candle still forming there.
            # Unknown lookbacks keep one full query page, the most a context had before.
            warmup = data_manager.query_row_limit if lookback is None else lookback + 2
            prior = data_manager.query(ticker, interval.canonical, end_ms=start_ms - 1,
                                       limit=warmup, auto_backfill=False, **market)
            if prior.bars:
                start_ms = prior.bars[0].time * 1000
            pages = bounded_query_pages(
                calendar, interval.canonical, start_ms, asof - 1, data_manager.query_row_limit)
            if total + calendar.count_expected(start_ms, asof - 1, interval.canonical) > 100_000:
                # Too long for a fixed start: read the newest rows the budget leaves, as before.
                # That start moves with each new bar, so the Pine session restarts on every bar.
                pages = [(None, asof - 1, min(data_manager.query_row_limit, max(1, 100_000 - total)))]
            for first, last_ms, page_count in pages:
                result = data_manager.query(ticker, interval.canonical, start_ms=first, end_ms=last_ms,
                                            limit=page_count, auto_backfill=False, **market)
                if result.missing_ranges or (not result.bars and result.history_state == "pending"):
                    return {"pineRequestError": f"Prepare complete local data for {symbol} / {timeframe} first."}
                if total + len(candles) + len(result.bars) > 100_000:
                    return {"pineRequestError": "Requested contexts exceed the combined 100000-bar budget."}
                candles.extend(result.bars)
        except (ValueError, KeyError) as exc:
            return {"pineRequestError": str(exc)}
        if not candles:
            return {"pineRequestError": f"Prepare complete local data for {symbol} / {timeframe} first."}
        rows = []
        for bar in candles:
            timestamp = int(bar.time) * 1000
            if bar.is_closed and interval.next_ms(timestamp) <= asof:
                rows.append({"time": timestamp, **{
                    key: float(getattr(bar, key)) for key in ("open", "high", "low", "close", "volume")
                }})
        supplied[key] = rows
        total += len(rows)
    return {"pineRequestBars": supplied,
        "pineRequestObservation": {"contract": "candlescope.pine-indicator-observations/1", "observedAtMs": asof - 1},
        **({"pineRequestSymbolMetadata": symbol_metadata} if symbol_metadata else {}),
        **({"pineRequestSymbolProfiles": symbol_profiles} if symbol_profiles else {})}


def requested_market(context, symbol, declared=None):
    """Resolve a venue-defined perpetual alias before inheriting the chart market."""
    venue, sep, ticker = symbol.partition(":")
    if not sep:
        venue, ticker = context.exchange, symbol
    if not venue or not ticker:
        raise ValueError("PINE_REQUEST_SYMBOL_INVALID: expected exchange and instrument")
    venue = venue.lower()
    market = declared or context.market_type
    storage = venue_storage_symbol(venue, market.lower(), ticker)
    # Only the venue can authorize removal of a ticker suffix. In particular
    # a literal .P in another venue's instrument id must survive unchanged.
    if storage == ticker:
        contract = venue_storage_symbol(venue, "futures", ticker)
        if contract != ticker and venue_pine_ticker(venue, "futures", contract) == ticker:
            if declared is not None:
                raise ValueError("PINE_REQUEST_MARKET_CONFLICT: ticker contradicts marketType")
            market, storage = "futures", contract
    return venue, market, storage


def requested_contexts(request, requirements):
    """Resolve finite provider keys, never evaluate source or guess a dynamic key.

    Explicit contexts also specify the market type on a different exchange.
    An unqualified context retains the chart's market type, never a spot fallback.
    """
    explicit = request.options.get("pineRequestContexts", [])
    if not isinstance(explicit, list) or len(explicit) > 16:
        raise ValueError("Declare at most 16 Pine requested contexts.")
    contexts = {}
    for item in explicit:
        if not isinstance(item, dict) or set(item) - {"symbol", "timeframe", "marketType", "metadata"}:
            raise ValueError("Each Pine context needs symbol, timeframe and optional marketType.")
        symbol, timeframe = item.get("symbol"), item.get("timeframe")
        market = item.get("marketType", request.context.market_type)
        if (
            not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9._:/!-]{1,120}", symbol)
            or not isinstance(timeframe, str) or not re.fullmatch(r"(?:[1-9][0-9]*[SDWM]?|[SDWM])", timeframe)
            or not isinstance(market, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", market)
        ):
            raise ValueError("Invalid Pine context symbol, timeframe or marketType.")
        if item.get("metadata") is not None:
            from app.backtest.native_contracts import PineChartMetadata
            PineChartMetadata.model_validate(item["metadata"])
        _, market, _ = requested_market(request.context, symbol, item.get("marketType"))
        key = symbol, timeframe
        if key in contexts and contexts[key] != market:
            raise ValueError("A Pine provider key cannot name two market types.")
        contexts[key] = market
    chart_symbol = chart_pine_symbol(request.context)
    chart_timeframe = host_pine_timeframe(request.context.interval)
    unresolved = False
    for item in requirements:
        if item.get("function") not in {"security", "request.security", "request.security_lower_tf"}:
            raise ValueError("This requested data provider is not supported by the chart host.")
        resolved = []
        for field, inherited, kinds in (
            ("symbol", chart_symbol, {"currentContextSymbol", "rootChartSymbol"}),
            ("timeframe", chart_timeframe, {"currentContextTimeframe", "rootChartTimeframe"}),
        ):
            argument = item.get(field, {})
            if argument.get("kind") == "literal":
                resolved.append(str(argument.get("value", "")) or inherited)
            elif argument.get("kind") in kinds:
                resolved.append(inherited)
            else:
                unresolved = True
                resolved.append(None)
        if None not in resolved and tuple(resolved) not in contexts:
            _, market, _ = requested_market(request.context, resolved[0])
            contexts[tuple(resolved)] = market
    if unresolved and not explicit:
        raise ValueError("Dynamic Pine requests need explicit symbol/timeframe contexts in the indicator's data settings.")
    if len(contexts) > 16:
        raise ValueError("At most 16 requested contexts are supported.")
    return [(symbol, timeframe, market) for (symbol, timeframe), market in contexts.items()]


def host_pine_timeframe(value):
    spec = parse_interval_spec(value)
    # Pine binds the duration; chart clocks and barBasis still use the
    # complete qualified interval (including the anchor or time zone).
    duration = spec.canonical.split("~", 1)[0] if spec is not None else ""
    match = re.fullmatch(r"(\d+)([smhdwM])", duration)
    if match is None:
        raise ValueError("Unsupported chart timeframe for Pine requests.")
    amount, unit = match.groups()
    return str(int(amount) * 60) if unit == "h" else amount if unit == "m" else amount + unit.upper()


def chart_pine_symbol(context):
    venue, _, symbol = qualify_pine_ticker(context.exchange, context.symbol).partition(":")
    ticker = venue_pine_ticker(venue.lower(), context.market_type.lower(), symbol)
    return f"{venue}:{ticker}"


def pine_interval(value):
    if value.isdigit():
        return f"{int(value)}m"
    if value[-1:] in {"S", "D", "W", "M"}:
        return (value[:-1] or "1") + {"S": "s", "D": "d", "W": "w", "M": "M"}[value[-1]]
    return value
