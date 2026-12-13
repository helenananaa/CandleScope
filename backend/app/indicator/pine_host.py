"""Host-owned Pine market bindings and compiled dependency discovery."""
from dataclasses import replace
from copy import deepcopy
from fractions import Fraction
import time

from candlescope_plugin_sdk import AnalyzeRequest, ExecuteBatchResult, Diagnostic
from app.core.executors import run_indicator
from app.data_engine.interval_policy import parse_interval_spec
from app.exchanges.symbol_catalog import get_cached_symbol_metadata
from app.backtest.pine_ticker import venue_storage_symbol
from .pine_host_inputs import requested_contexts, requested_market


def pine_interval(value):
    import re
    if re.fullmatch(r"[1-9][0-9]*", value):
        return value + "m"
    match = re.fullmatch(r"([1-9][0-9]*)?([SDWM])", value)
    if not match:
        raise ValueError(f"PINE_REQUEST_INTERVAL_INVALID: {value}")
    return (match[1] or "1") + {"S": "s", "D": "d", "W": "w", "M": "M"}[match[2]]


def pine_timeframe(interval):
    spec = parse_interval_spec(interval)
    if spec is None:
        raise ValueError("PINE_REQUEST_INTERVAL_INVALID: unsupported chart interval")
    if spec.canonical.endswith("M"):
        return f"{spec.count}M"
    if spec.canonical.endswith("w"):
        return f"{spec.count}W"
    if spec.canonical.endswith("d"):
        return f"{spec.count}D"
    return str(spec.nominal_ms // 60_000) if spec.nominal_ms % 60_000 == 0 else f"{spec.nominal_ms // 1000}S"


def symbol_metadata(exchange, market_type, symbol):
    market_type = {"usdm": "futures", "swap": "futures"}.get(market_type, market_type)
    row = get_cached_symbol_metadata(exchange, market_type, venue_storage_symbol(exchange, market_type, symbol))
    if market_type == "coinm" or (row and row.get("inverseContract")):
        raise ValueError("PINE_INVERSE_CONTRACT_UNSUPPORTED: inverse contract accounting is unavailable")
    if not row or not row.get("priceTickSize"):
        return None
    tick = Fraction(str(row["priceTickSize"]))
    if tick <= 0 or max(tick.numerator, tick.denominator) > 4294967295:
        raise ValueError("PINE_PRICE_GRID_INVALID: instrument price grid is outside the runtime contract")
    metadata = {"minMove": tick.numerator, "priceScale": tick.denominator}
    for source, dest in (("quantityStep", "quantityStep"), ("minQuantity", "minContract")):
        if row.get(source):
            metadata[dest] = str(row[source])
    multiplier = row.get("contractMultiplier")
    if multiplier:
        metadata["pointValue"] = float(multiplier)
    currency = row.get("currency") or row.get("quoteAsset")
    if currency:
        metadata["currency"] = currency
    return metadata


def compiled_contexts(requirements, chart_symbol, chart_timeframe, explicit=()):
    from itertools import product
    found = []
    inventory = requirements.get("requests", [])
    symbols = {chart_symbol} | {item["symbol"]["value"] for item in inventory if item["symbol"]["kind"] == "literal" and item["symbol"].get("value")}
    timeframes = {chart_timeframe} | {item["timeframe"]["value"] for item in inventory if item["timeframe"]["kind"] == "literal" and item["timeframe"].get("value")}
    for item in inventory:
        pair = []
        for name, current in (("symbol", chart_symbol), ("timeframe", chart_timeframe)):
            value = item[name]
            if value["kind"] == "literal":
                pair.append([value["value"]] if value.get("value") else sorted(symbols if name == "symbol" else timeframes))
            elif value["kind"] in {"rootChartSymbol", "rootChartTimeframe"}:
                pair.append([current])
            elif value["kind"] in {"currentContextSymbol", "currentContextTimeframe"}:
                # HIR inventory deliberately omits the evaluation nesting. Bind
                # every statically possible current context, not just the root.
                pair.append(sorted(symbols if name == "symbol" else timeframes))
            elif explicit:
                pair = []
                break
            else:
                raise ValueError("PINE_DYNAMIC_CONTEXT_REQUIRED: supply explicit requested contexts for runtime symbol/timeframe expressions")
        if len(pair) == 2:
            for candidate in product(*pair):
                if candidate != (chart_symbol, chart_timeframe) and candidate not in found:
                    found.append(candidate)
        if len(found) > 32:
            raise ValueError("PINE_CONTEXT_LIMIT: conservative context inventory exceeds 32 providers; use fixed request bindings")
    return found


class PineHostInputs:
    def __init__(self, data_manager):
        self.data_manager = data_manager
        self.leases = {}

    async def release(self, owner):
        manager = self.data_manager()
        for stream in self.leases.pop(owner, {}).values():
            if manager is not None:
                await manager.release_stream(**stream)

    async def stop(self):
        for owner in list(self.leases):
            await self.release(owner)

    async def reconcile(self, owner, wanted):
        manager = self.data_manager()
        leased = self.leases.get(owner, {})
        for key in list(leased):
            if key not in wanted:
                if manager is not None:
                    await manager.release_stream(**leased[key])
                del leased[key]
        if not leased:
            self.leases.pop(owner, None)

    async def subscribe(self, owner, manager, symbol, interval, exchange, market_type):
        import hashlib
        key = (symbol, interval, exchange, market_type)
        leased = self.leases.setdefault(owner, {})
        if key in leased:
            return
        stream = {"symbol": symbol, "interval": interval, "exchange": exchange, "market_type": market_type,
                  "focus_scope": "websocket", "subscription_tier": "indicator",
                  "consumer_id": "pine-request:" + hashlib.sha256(str((owner, key)).encode()).hexdigest()}
        await manager.ensure_stream(**stream)
        leased[key] = stream

    async def prepare(self, request, host, runtime_id):
        if request.language != "pine":
            return request, None
        try:
            sdk = request.to_sdk_request()
            supplied = deepcopy(request.options.get("pineHost") or request.params.get("__pineHost") or {})
            if not isinstance(supplied, dict):
                raise ValueError("PINE_HOST_INPUT_INVALID: host inputs must be an object")
            alert_inputs = deepcopy(supplied)
            params = {key: value for key, value in request.params.items() if key not in {"__pineHost", "__pineSessionEpoch", "__pineAlerts"}}
            common_options = {**request.options, "pineAlerts": request.params.get("__pineAlerts") is True,
                # A chart calculation owns its epoch. Legacy standalone params
                # supply a default only; they cannot revoke an admitted reset.
                "pineSessionEpoch": request.options.get("pineSessionEpoch", request.params.get("__pineSessionEpoch", "0")),
                "pineAlertInputs": alert_inputs}
            # The established local-data path owns its metadata, clocks and causal request feed.
            # Explicit extended environments use the compiler-guided provider coordinator once.
            if not supplied:
                return replace(request, params=params, options=common_options), None
            metadata = symbol_metadata(request.exchange, request.market_type, request.symbol)
            # The SDK already supplies the exact decimal catalog grid. Sending
            # its rational spelling as a second override can conflict (0.10 vs 0.1).
            if metadata and not sdk.options.get("pineChartMetadata") and not supplied.get("chartMetadata"):
                supplied["chartMetadata"] = metadata
            options = {**sdk.options, **common_options, "pineHost": supplied,
                       "pineAlerts": request.params.get("__pineAlerts") is True,
                       "pineAlertInputs": alert_inputs}
            analysis = await host.analyze(runtime_id, AnalyzeRequest(request.source, sdk.context, options))
            if not analysis.ok or not analysis.executable:
                return request, ExecuteBatchResult(ok=False, diagnostics=analysis.diagnostics)
            requirements = analysis.meta.get("hostRequirements") or {}
            bindings = analysis.meta.get("hostBindings") or {}
            symbol = bindings.get("chartSymbol")
            timeframe = bindings.get("chartTimeframe")
            contexts = list(supplied.get("contexts") or [])
            pairs = compiled_contexts(requirements, symbol, timeframe, contexts)
            owner = request.options.get("pineLeaseId") if request.transport.startswith("websocket.") else None
            known = {(item["symbol"], item["timeframe"]) for item in contexts}
            providers = {}
            declared = {}
            if "pineRequestContexts" in sdk.options:
                declared = {(s, tf): market for s, tf, market in requested_contexts(sdk, [])}
            for requested_symbol, requested_timeframe in pairs:
                if (requested_symbol, requested_timeframe) in known:
                    continue
                exchange, market, ticker = requested_market(
                    sdk.context, requested_symbol, declared.get((requested_symbol, requested_timeframe)),
                )
                providers[requested_symbol, requested_timeframe] = (
                    ticker, pine_interval(requested_timeframe), exchange, market,
                )
            if owner:
                await self.reconcile(owner, set(providers.values()))
            from app.data_preparation.native_plan import requested_lookbacks
            lookbacks = requested_lookbacks("\n".join([request.source, *supplied.get("libraries", {}).values()]),
                symbol=symbol, interval=request.interval, explicit=True)
            bars = sdk.bars
            spec = parse_interval_spec(request.interval)
            if bars and spec:
                chart = request.options.get("chartInput")
                times = [value * 1000 for value in chart["sourceTimes"]] if chart else [
                    bar.time * 1000 if bar.time < 100_000_000_000 else bar.time for bar in bars]
                revealed = request.options.get("pineRevealedBoundaryMs")
                now = revealed if revealed is not None else int(time.time() * 1000)
                if (requirements.get("execution") or {}).get("clock") == "explicitTimestampWhenEvaluated" and "executionTimes" not in supplied:
                    supplied["executionTimes"] = [min(spec.next_ms(t) - 1, now) if revealed is not None else spec.next_ms(t) - 1 if bar.is_closed else now for t, bar in zip(times, bars)]
                manager = self.data_manager()
                chart_close = spec.next_ms(times[-1]) - 1
                end = chart_close if bars[-1].is_closed and revealed is None else min(now, chart_close)
                for (requested_symbol, requested_timeframe), provider in providers.items():
                    raw_symbol, interval, exchange, market = provider
                    if manager is None:
                        raise ValueError("PINE_REQUEST_DATA_MISSING: market data service is unavailable")
                    requested_spec = parse_interval_spec(interval)
                    if requested_spec is None:
                        raise ValueError("PINE_REQUEST_INTERVAL_INVALID: unsupported requested interval")
                    warmup = (supplied.get("requestWarmupBars") or {}).get(f"{requested_symbol}:{requested_timeframe}",
                        lookbacks.get((requested_symbol, requested_timeframe)))
                    if type(warmup) is not int or not 0 <= warmup <= 5000:
                        raise ValueError(f"PINE_REQUEST_WARMUP_REQUIRED: declare requestWarmupBars for {requested_symbol}:{requested_timeframe}")
                    if owner:
                        await self.subscribe(owner, manager, *provider)
                    start = requested_spec.floor_ms(times[0])
                    for _ in range(max(1, warmup)):
                        start = requested_spec.previous_ms(start)
                    result = await run_indicator(manager.query, raw_symbol, interval,
                        start_ms=start, end_ms=end, limit=100_000, exchange=exchange,
                        market_type=market, auto_backfill=revealed is None, backfill_reason="pine_request")
                    if result.missing_ranges or result.history_state == "pending":
                        raise ValueError(f"PINE_REQUEST_DATA_PENDING: requested history has gaps for {requested_symbol} {requested_timeframe}")
                    rows = []
                    provider_forming = False
                    for bar in result.bars:
                        stamp = int(bar.time)
                        millis = stamp * 1000 if stamp < 100_000_000_000 else stamp
                        forming = not bool(getattr(bar, "is_closed", True))
                        if millis > end:
                            continue
                        if forming and (bars[-1].is_closed or revealed is not None):
                            continue
                        # Replay clips every context together below, including
                        # explicit host rows. Live data may preview a forming bar.
                        if revealed is None and not forming and requested_spec.next_ms(millis) - 1 > end:
                            continue
                        rows.append({"time": millis // 1000, **{k: float(getattr(bar, k)) for k in ("open", "high", "low", "close", "volume")}})
                        provider_forming = forming
                    if not rows:
                        raise ValueError(f"PINE_REQUEST_DATA_MISSING: waiting for {requested_symbol} {requested_timeframe}")
                    contexts.append({"symbol": requested_symbol, "timeframe": requested_timeframe, "bars": rows, "forming": provider_forming})
                    remote_metadata = symbol_metadata(exchange, market, raw_symbol)
                    if remote_metadata:
                        supplied.setdefault("symbolMetadata", {})[requested_symbol] = remote_metadata
                if revealed is not None:
                    for context in contexts:
                        requested_spec = parse_interval_spec(pine_interval(context["timeframe"]))
                        confirmed = context["bars"][:-1] if context.get("forming") else context["bars"]
                        context["bars"] = [
                            row for row in confirmed
                            if requested_spec.next_ms(row["time"] * 1000) - 1 <= end
                        ]
                        context["forming"] = False
                supplied["contexts"] = contexts
            if "executionTimes" in supplied:
                options["pineExecutionTimeMs"] = supplied["executionTimes"]
            return replace(request, params=params, options={**options, "pineHost": supplied, "pineHostPrepared": True}), None
        except ValueError as exc:
            code, _, message = str(exc).partition(":")
            return request, ExecuteBatchResult(ok=False, diagnostics=(Diagnostic(
                code=code if code.startswith("PINE_") else "PINE_HOST_INPUT_INVALID",
                severity="error", message=message.strip() or str(exc)),))
