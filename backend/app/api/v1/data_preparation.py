"""Preparation tasks are durable; disconnecting an HTTP observer never cancels one."""
from datetime import datetime, timezone
from typing import Literal
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.data_preparation.models import (
    STRATEGY_BAR_INPUT_LIMIT, PreparationError, PreparationRequest, Requirement, check_strategy_bar_count,
)
from app.replay.request_contracts import TrainingRunSetupPayload
from app.backtest.request_contracts import ChartContextResolveRequest, ResearchExecutionOverrides
from app.backtest.workbench_identity import preparation_identity
from app.backtest.pine_ticker import pine_ticker_symbol
from app.backtest.native_contracts import HostMatchingSettings, ExternalRunRequest, PineChartMetadata, RequestedNativeData, WorkbenchBarSettings, PineHostEnvironment
from app.api.v1.backtests import _operator_python_payload

router = APIRouter(prefix="/data-preparations", tags=["data-preparation"])


class _ReplayMarketSeries(BaseModel):
    """A replay market's kline series: absent, or an explicit default, is the exchange's own."""

    identity: dict[str, str] | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_identity(cls, values):
        if isinstance(values, dict) and values.get("identity") is not None:
            from app.data_engine.series_identity import requested_series_identity
            identity = requested_series_identity(str(values.get("exchange") or "").strip().lower(), values["identity"])
            values = {**values, "identity": identity.to_dict() if identity is not None else None}
        return values

    @model_serializer(mode="wrap")
    def _omit_default_identity(self, handler):
        # Stored submissions of an exchange's own series keep their exact form.
        data = handler(self)
        if isinstance(data, dict) and data.get("identity") is None:
            data.pop("identity", None)
        return data


class ReplayPreparationPayload(_ReplayMarketSeries):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=8, max_length=128)
    setup: TrainingRunSetupPayload
    exchange: str
    market_type: str
    symbol: str
    display_interval: str = "1m"
    progressive: bool = False
    random_by_market: bool = False


class PythonBarExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outputMode: Literal["SIGNAL", "TARGET_POSITION", "ORDER_INTENT"]
    executionModel: Literal["LEGACY", "V2", "PRACTICE"]
    warmupBars: int = Field(ge=0, le=200_000, strict=True)


class StrategyLaunchPayload(BaseModel):
    signal_chart: dict | None = None
    model_config = ConfigDict(extra="forbid")
    strategy_revision_id: str = Field(min_length=1, max_length=128)
    parameters: dict = Field(default_factory=dict)
    pine_contexts: list[RequestedNativeData] = Field(default_factory=list, max_length=16)
    output_mode: Literal["SIGNAL", "TARGET_POSITION", "ORDER_INTENT"] | None = None
    execution_overrides: ResearchExecutionOverrides | None = None
    python_runtime_mode: Literal["SANDBOXED_LOCAL", "TRUSTED_LOCAL"] | None = None
    python_trusted_confirmed: bool = False
    python_bar_execution: PythonBarExecution | None = None
    chart_cell_scope: str | None = Field(default=None, min_length=1, max_length=320)
    strategy_draft_id: str | None = Field(default=None, pattern=r"^draft-[A-Za-z0-9_-]{8,152}$")


class StrategyPreparationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=8, max_length=128)
    context: ChartContextResolveRequest
    strategy: StrategyLaunchPayload | None = None


class NativeDependencyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exchange: str = Field(min_length=1, max_length=40)
    market_type: str = Field(min_length=1, max_length=40)
    symbol: str = Field(min_length=1, max_length=80)
    interval: str = Field(min_length=1, max_length=64)
    binding_symbol: str | None = Field(default=None, min_length=1, max_length=120)
    warmup_bars: int | None = Field(default=None, strict=True, ge=0, le=5000)


class AutomaticHostExecution(WorkbenchBarSettings):
    model_config = ConfigDict(extra="forbid")
    execution_fidelity: Literal["BAR_APPROX", "TRADE_TAPE"] = "BAR_APPROX"
    host_settings: HostMatchingSettings = Field(default_factory=HostMatchingSettings)
    fill_recalculation: bool = False

    @model_validator(mode="after")
    def check_callbacks(self):
        self.validate_physical_account_profile(self.execution_fidelity)
        if ((self.account_model == "LINEAR_PERP_ONE_WAY_V2" or self.execution_model_revision is not None)
                and self.execution_fidelity == "BAR_APPROX" and not self.fill_recalculation):
            raise ValueError("V2 account/capacity requires historical BAR fill callbacks")
        return self


class FrozenExternalPreparationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=8, max_length=128)
    run: ExternalRunRequest


@router.post("/external-strategy", status_code=202)
async def prepare_frozen_external_strategy(request: Request, payload: FrozenExternalPreparationPayload):
    """Acquire execution prints while preserving the selected signal snapshots."""
    from app.data_preparation.models import canonical
    from app.data_preparation.native_plan import validate_frozen_external
    submission = payload.model_dump(mode="json")
    instance = service(request)
    prior = await invoke_async(lambda: instance.storage(instance.repository.by_idempotency, payload.idempotency_key))
    if prior is not None:
        if (canonical(preparation_identity(prior["request"]["intent"].get("submission"), field="run"))
                != canonical(preparation_identity(submission, field="run"))):
            raise HTTPException(409, detail={"code": "IDEMPOTENCY_CONFLICT", "message": "Key belongs to another frozen strategy preparation"})
        return prior
    runtime = getattr(request.app.state, "backtest_runtime", None)
    if runtime is None or not runtime.settings.bar_effective or not runtime.settings.trade_tape_effective:
        raise HTTPException(409, detail={"code": "TRADE_ENGINE_DISABLED", "message": "Precise strategy execution is disabled"})
    run = payload.run.model_dump(mode="json")
    await call_storage(request, validate_frozen_external, runtime, run)
    requirement = Requirement(exchange=run["exchange"], market_type=run["market_type"],
        symbol=pine_ticker_symbol(run["context"]["symbol"]), role="TRADES",
        start_ms=run["start_time_ms"], end_ms=run["end_time_ms"] + 1)
    return await invoke_async(lambda: instance.submit(PreparationRequest(
        idempotency_key=payload.idempotency_key, consumer="STRATEGY", requirements=[requirement],
        intent={"submission": submission, "native_strategy": {"frozen_payload": run}})))


class NativePreparationPayload(BaseModel):
    signal_chart: dict | None = None
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=8, max_length=128)
    context: ChartContextResolveRequest
    language: Literal["pine"]
    source: str = Field(min_length=1, max_length=100_000)
    parameters: dict = Field(default_factory=dict)
    contexts: list[NativeDependencyPayload] = Field(default_factory=list, max_length=16)
    libraries: dict[str, str] = Field(default_factory=dict)
    execution: AutomaticHostExecution | None = None
    host_inputs: PineHostEnvironment = Field(default_factory=PineHostEnvironment)
    chart_metadata: PineChartMetadata | None = None
    currency_rates: dict | None = None

    @model_validator(mode="after")
    def check_bar_profile(self):
        execution = self.execution
        if execution is not None:
            execution.validate_physical_account_profile(execution.execution_fidelity, self.language)
            if (execution.execution_fidelity == "BAR_APPROX" and execution.fill_recalculation and self.language != "pine"):
                raise ValueError("historical BAR callbacks require Pine")
            if execution.account_model == "LINEAR_PERP_ONE_WAY_V2":
                if self.context.market_type == "spot":
                    raise ValueError("V2 account requires a perpetual market")
                if execution.account_data.symbol != self.context.symbol:
                    raise ValueError("account-data symbol differs from chart")
        return self


def _link_follow(request: Request, job: dict, follow_of: str) -> None:
    """A reused preparation's run is now also a FOLLOW rebuild of ``follow_of`` (ADR-BACKTEST-015 O2)."""
    run_id = ((job.get("result") or {}).get("native_run") or {}).get("run_id")
    runtime = getattr(request.app.state, "backtest_runtime", None)
    if run_id is None or runtime is None:
        return  # not launched yet: the job links the base named when it was created
    from app.backtest.errors import BacktestError
    try:
        runtime.native.link_follow(run_id, follow_of)
    except BacktestError as exc:
        raise HTTPException(409, detail={"code": exc.code, "message": exc.message}) from exc


@router.post("/native-strategy", status_code=202)
async def prepare_native_strategy(request: Request, payload: NativePreparationPayload,
                                  follow_of: str | None = Header(default=None, alias="Strategy-Follow-Of",
                                                                 pattern=r"^native_[0-9a-f]{32}$")):
    import time
    from app.data_engine.interval_policy import parse_interval_spec
    from app.data_preparation.models import canonical
    from app.data_preparation.native_plan import requested_contexts, requested_lookbacks, chart_interval, context_grids, plan_inputs
    from app.backtest.native import timeframe
    from app.backtest.chart_context import ChartContextRequest
    submission = payload.model_dump(mode="json")
    if payload.signal_chart is None:
        submission.pop("signal_chart")
    if payload.chart_metadata is None:
        submission.pop("chart_metadata")
    if payload.currency_rates is None:
        submission.pop("currency_rates")
    if payload.execution is None:
        # Preserve the existing idempotency shape for native jobs.
        submission.pop("execution")
    prior = await invoke_async(lambda: service(request).storage(service(request).repository.by_idempotency, payload.idempotency_key))
    if prior is not None:
        if (canonical(preparation_identity(prior["request"]["intent"].get("submission"), field="execution"))
                != canonical(preparation_identity(submission, field="execution"))):
            raise HTTPException(409, detail={"code": "IDEMPOTENCY_CONFLICT", "message": "Key belongs to a different native preparation"})
        if follow_of is not None:
            await invoke_async(lambda: service(request).storage(_link_follow, request, prior, follow_of))
        return prior
    runtime = getattr(request.app.state, "backtest_runtime", None)
    if runtime is None or not runtime.settings.bar_effective or not runtime.settings.chart_context_effective:
        raise HTTPException(503, detail={"code": "NATIVE_PREPARATION_UNAVAILABLE", "message": "Native BAR preparation is unavailable"})
    if (payload.execution is not None and payload.execution.execution_fidelity == "TRADE_TAPE"
            and not runtime.settings.trade_tape_effective):
        raise HTTPException(409, detail={"code": "TRADE_ENGINE_DISABLED", "message": "Precise strategy execution is disabled"})
    if payload.context.fidelity_preference != "FAST":
        raise HTTPException(409, detail={"code": "NATIVE_INPUT_UNSUPPORTED", "message": "Native execution requires its own BAR input profile"})
    context = payload.context.model_dump()
    if context["range_mode"] == "ALL_AVAILABLE":
        resolved = await call_storage(request, runtime.chart_context.resolve, context)
        bounds = ((resolved["coverage"]["requested_start_ms"], resolved["coverage"]["requested_end_ms"])
                  if resolved["status"] == "READY" else await call_storage(request, runtime.chart_context._host_range,
                      ChartContextRequest.from_mapping(context), getattr(request.app.state, "data_manager", None), "1m"))
        if bounds is None:
            raise HTTPException(409, detail={"code": "RANGE_REQUIRED", "message": "Select the historical range to prepare"})
        context.update(start_time_ms=bounds[0], end_time_ms=bounds[1], range_mode="CUSTOM")
    spec = parse_interval_spec(context["interval"])
    if spec is None or spec.nominal_ms < 60_000:
        raise HTTPException(422, detail={"code": "INVALID_INTERVAL", "message": "Select a minute or coarser interval"})
    context["start_time_ms"] = spec.floor_ms(context["start_time_ms"])
    context["end_time_ms"] = min(spec.next_ms(spec.floor_ms(context["end_time_ms"])), spec.floor_ms(int(time.time() * 1000))) - 1
    dependencies = [item.model_dump(exclude_none=True) for item in payload.contexts]
    for dependency in dependencies:
        dependency_spec = parse_interval_spec(dependency["interval"])
        if dependency_spec is None or dependency_spec.nominal_ms < 60_000:
            raise HTTPException(422, detail={"code": "DEPENDENCY_INTERVAL_UNSUPPORTED", "message": "Select minute or coarser dependency intervals"})
        dependency["interval"] = dependency_spec.canonical
    source = "\n".join([payload.source, *payload.libraries.values()])
    if payload.language == "pine":
        from app.indicator.pine_host import compiled_contexts, pine_timeframe
        from app.backtest.errors import BacktestError
        from app.backtest.pine_parameters import validate_pine_parameters
        try:
            analysis = await call_storage(request, runtime.native.analyze_source, payload.source, payload.libraries)
            validate_pine_parameters(analysis.get("inputs"), payload.parameters)
            discovered = compiled_contexts(analysis["requirements"],
                f"{context['exchange'].upper()}:{context['symbol']}",
                pine_timeframe(context["interval"]), dependencies)
        except BacktestError as exc:
            # This preflight runs before a report exists. Preserve the compiler's
            # line and column in the same error channel used by the script editor.
            diagnostics = exc.details.get("diagnostics")
            messages = [item["message"] for item in diagnostics
                        if isinstance(item, dict) and isinstance(item.get("message"), str) and item["message"].strip()
                        ] if isinstance(diagnostics, list) else []
            message = "\n".join(messages[:8])[:4096] or exc.message
            raise HTTPException(409, detail={"code": exc.code, "message": message}) from exc
        except ValueError as exc:
            raise HTTPException(409, detail={"code": "PINE_DEPENDENCY_INVALID", "message": str(exc)}) from exc
    else:
        discovered = invoke(lambda: requested_contexts(source,
            symbol=f"{context['exchange'].upper()}:{context['symbol']}", interval=context["interval"], explicit=bool(dependencies)))
    lookbacks = invoke(lambda: requested_lookbacks(source,
        symbol=f"{context['exchange'].upper()}:{context['symbol']}", interval=context["interval"], explicit=bool(dependencies)))
    grids = invoke(lambda: context_grids(context, dependencies))

    def requested_interval(symbol, requested_timeframe):
        default = chart_interval(requested_timeframe)
        return grids.get((symbol, timeframe(default)), default)

    required = {}
    for (binding_symbol, requested_timeframe), count in lookbacks.items():
        pair = (binding_symbol, invoke(lambda: requested_interval(binding_symbol, requested_timeframe)))
        previous = required.get(pair, 0)
        required[pair] = None if previous is None or count is None else max(previous, count + 1)
    known = {(item.get("binding_symbol", f"{item['exchange'].upper()}:{item['symbol']}"), item["interval"]) for item in dependencies}
    for binding_symbol, requested_timeframe in discovered:
        interval = invoke(lambda: requested_interval(binding_symbol, requested_timeframe))
        if (binding_symbol, interval) in known:
            continue
        exchange, symbol = (binding_symbol.split(":", 1) if ":" in binding_symbol else (context["exchange"], binding_symbol))
        dependencies.append({"exchange": exchange.lower(), "market_type": context["market_type"],
            "symbol": symbol, "interval": interval, "binding_symbol": binding_symbol})
        known.add((binding_symbol, interval))
    for dependency in dependencies:
        pair = (dependency.get("binding_symbol", f"{dependency['exchange'].upper()}:{dependency['symbol']}"), dependency["interval"])
        count = required.get(pair)
        declared = dependency.get("warmup_bars")
        if count is None and declared is None:
            raise HTTPException(409, detail={"code": "DEPENDENCY_WARMUP_REQUIRED",
                "message": f"Declare prior history bars for {pair[0]} {pair[1]}; this expression's history cannot be inferred"})
        dependency["warmup_bars"] = max(1, declared or 0, count or 0)
    if len(dependencies) > 16:
        raise HTTPException(409, detail={"code": "DEPENDENCY_LIMIT", "message": "Native execution supports at most 16 requested contexts"})
    ordinary_bars = payload.execution is None or payload.execution.execution_fidelity == "BAR_APPROX"
    requirements, bindings = invoke(lambda: plan_inputs(context, dependencies, prefer_native=ordinary_bars))
    invoke(lambda: check_strategy_bar_count(sum(item.bar_count() for item in requirements)))
    if payload.execution is not None and payload.execution.execution_fidelity == "TRADE_TAPE":
        # Only the primary market drives matching. Requested signal contexts
        # remain independently frozen bars, never surrogate execution prices.
        primary = bindings[0]
        requirements.append(Requirement(exchange=primary["exchange"], market_type=primary["market_type"],
            symbol=context["symbol"], role="TRADES", start_ms=primary["start_time_ms"],
            end_ms=primary["end_time_ms"] + 1))
    prepared = PreparationRequest(idempotency_key=payload.idempotency_key, consumer="STRATEGY",
        requirements=requirements, intent={"submission": submission, "native_strategy": {
            **({"signal_chart": payload.signal_chart} if payload.signal_chart is not None else {}),
            "language": payload.language, "source": payload.source, "parameters": payload.parameters,
            "libraries": payload.libraries, "host_inputs": payload.host_inputs.model_dump(exclude_none=True), "bindings": bindings, "dependency_requirements": dependencies,
            **({"chart_metadata": payload.chart_metadata.model_dump(exclude_none=True)} if payload.chart_metadata is not None else {}),
            **({"currency_rates": payload.currency_rates} if payload.currency_rates is not None else {}),
            **({"follow_of": follow_of} if follow_of is not None else {}),
            **({"execution": payload.execution.model_dump(mode="json")} if payload.execution is not None else {})}})
    return await invoke_async(lambda: service(request).submit(prepared))


@router.post("/strategy", status_code=202)
async def prepare_strategy(request: Request, payload: StrategyPreparationPayload):
    import time
    from app.backtest.chart_context import ChartContextRequest
    from app.data_engine.interval_policy import parse_interval_spec
    from app.data_preparation.models import canonical
    submission = payload.model_dump(mode="json")
    if payload.strategy is not None:
        # Keep the persisted submission identity for retries from older clients.
        for field in ("signal_chart", "python_runtime_mode", "python_trusted_confirmed", "python_bar_execution"):
            if field not in payload.strategy.model_fields_set:
                submission["strategy"].pop(field)
    prior = await invoke_async(lambda: service(request).storage(service(request).repository.by_idempotency, payload.idempotency_key))
    if prior is not None:
        if canonical(prior["request"]["intent"].get("submission")) != canonical(submission):
            raise HTTPException(409, detail={"code": "IDEMPOTENCY_CONFLICT", "message": "Key belongs to a different strategy preparation"})
        return prior
    runtime = getattr(request.app.state, "backtest_runtime", None)
    if runtime is None or not runtime.settings.chart_context_effective:
        raise HTTPException(503, detail={"code": "STRATEGY_PREPARATION_UNAVAILABLE", "message": "Strategy runtime is unavailable"})
    context = ChartContextRequest.from_mapping(payload.context.model_dump())
    if context.fidelity_preference == "PRECISE" and not runtime.settings.trade_tape_effective:
        raise HTTPException(409, detail={"code": "TRADE_ENGINE_DISABLED", "message": "Precise strategy execution is disabled"})
    interval = parse_interval_spec(context.interval)
    if interval is None:
        raise HTTPException(422, detail={"code": "INVALID_INTERVAL", "message": "Select a supported interval"})
    host = getattr(request.app.state, "data_manager", None)
    # All available data is the chart's own stored series, read as the chart-context resolver reads it.
    # A native 5m chart stores 5m rows: its 1m rows are absent or an unrelated live tail.
    route = runtime.chart_context._resolve_host_interval(context)
    series_interval = route.source_interval if route is not None else "1m"
    bounds = await call_storage(request, runtime.chart_context._host_range, context, host, series_interval) if host is not None else None
    if bounds is None and context.range_mode == "ALL_AVAILABLE":
        existing = await call_storage(request, runtime.chart_context.resolve, context.wire())
        if existing["status"] == "READY":
            bounds = (existing["coverage"]["requested_start_ms"], existing["coverage"]["requested_end_ms"])
    if bounds is None:
        if context.range_mode == "ALL_AVAILABLE":
            raise HTTPException(409, detail={"code": "RANGE_REQUIRED", "message": "No local history exists; select a time range to download"})
        bounds = (context.start_time_ms, context.end_time_ms)
    start = interval.floor_ms(bounds[0])
    end = interval.next_ms(interval.floor_ms(bounds[1]))
    if end > int(time.time() * 1000):
        end = interval.floor_ms(int(time.time() * 1000))
    if context.range_mode == "ALL_AVAILABLE":
        # Preparation acquires one-minute rows. A long stored series keeps its latest bars that fit
        # one strategy input; the resolved range reports exactly which bars the run uses.
        earliest = end - STRATEGY_BAR_INPUT_LIMIT * 60_000
        if start < earliest:
            start = interval.floor_ms(earliest)
            if start < earliest:
                start = interval.next_ms(start)
    if end <= start:
        raise HTTPException(422, detail={"code": "INVALID_RANGE", "message": "Select a range containing closed bars"})
    requested_start = start
    warmup_bars = 0
    if payload.strategy is not None:
        from app.data_preparation.dependency_plan import strategy_warmup, warmup_start
        warmup_bars = await invoke_async(lambda: service(request).storage(strategy_warmup, runtime, payload.strategy.strategy_revision_id, payload.strategy.parameters))
        profile = payload.strategy.python_bar_execution
        if profile is not None:
            if (context.fidelity_preference != "FAST" or context.interval != "1m" or context.range_mode != "CUSTOM"
                    or payload.strategy.output_mode is not None):
                raise HTTPException(422, detail={"code": "FIDELITY_UNSUPPORTED", "message": "A continuous profile requires a custom Python 1-minute BAR range"})
            if not warmup_bars <= profile.warmupBars <= runtime.settings.max_warmup_bars:
                raise HTTPException(422, detail={"code": "WARMUP_BUDGET", "message": "Saved warmup is incompatible with this strategy"})
            warmup_bars = profile.warmupBars
            # A continuing Run already starts with its warmup. Reuse those
            # first bars instead of acquiring a second warmup before the range.
            requested_start = start + warmup_bars * 60_000
            if requested_start >= end:
                raise HTTPException(422, detail={"code": "WARMUP_RANGE_INSUFFICIENT", "message": "The selected range contains no evaluation bars"})
        elif context.range_mode == "ALL_AVAILABLE":
            # The first available bars are the warmup; do not invent required
            # history before listing simply because the user chose ALL.
            for _ in range(warmup_bars):
                requested_start = interval.next_ms(requested_start)
            if requested_start >= end:
                raise HTTPException(409, detail={"code": "WARMUP_RANGE_INSUFFICIENT", "message": "Available history is shorter than the strategy warmup"})
        else:
            start = invoke(lambda: warmup_start(interval, start, warmup_bars))
    frozen_context = {**context.wire(), "range_mode": "CUSTOM", "start_time_ms": start, "end_time_ms": end - 1}
    base = Requirement(exchange=context.exchange, market_type=context.market_type,
                       symbol=context.symbol, start_ms=start, end_ms=end,
                       identity=context.identity.to_dict() if context.identity is not None else None)
    requirements = [base]
    if context.fidelity_preference == "PRECISE":
        requirements.append(base.model_copy(update={"role": "TRADES"}))
    intent = {"chart_context": frozen_context, "submission": submission}
    if payload.strategy is not None:
        from app.data_preparation.strategy_launcher import revision
        await invoke_async(lambda: service(request).storage(revision, runtime, payload.strategy.strategy_revision_id))
        intent["strategy"] = _operator_python_payload(request, payload.strategy.model_dump())
        intent["strategy"]["warmup_bars"] = warmup_bars
        # The frozen context is always CUSTOM; the run records the range the user chose.
        intent["strategy"]["chart_range_mode"] = context.range_mode
        intent["preparation"] = {"warmup_bars": warmup_bars, "requested_start_ms": requested_start,
                                 "prepared_start_ms": start}
    existing = await call_storage(request, runtime.chart_context.resolve, frozen_context)
    if existing["status"] == "READY":
        intent["ready_resolution"] = existing
    prepared = PreparationRequest(idempotency_key=payload.idempotency_key, consumer="STRATEGY",
        requirements=requirements,
        intent=intent)
    return await invoke_async(lambda: service(request).submit(prepared))


@router.post("/replay", status_code=202)
async def prepare_replay(request: Request, payload: ReplayPreparationPayload):
    from app.data_preparation.models import canonical
    instance = service(request)
    submission = payload.model_dump(mode="json")
    prior = await invoke_async(lambda: instance.storage(instance.repository.by_idempotency, payload.idempotency_key))
    if prior is not None and payload.random_by_market:
        if canonical(prior["request"]["intent"].get("submission")) != canonical(submission):
            raise HTTPException(409, detail={"code": "IDEMPOTENCY_CONFLICT", "message": "Key belongs to another replay preparation"})
        return prior
    setup = payload.setup.model_dump(mode="json")
    if payload.random_by_market:
        from app.data_preparation.market_random import resolve_market_random
        runtime = getattr(request.app.state, "data_engine_runtime", None)
        setup = await invoke_async(lambda: resolve_market_random(payload, getattr(runtime, "ingestion_factory", None)))
    if setup["start_mode"] == "MANUAL":
        first = last = setup["requested_start_ms"]
    else:
        first, last = setup["random_range_start_ms"], setup["random_range_end_ms"]
    if first is None or last is None or first > last:
        raise HTTPException(422, detail={"code": "INVALID_RANGE", "message": "Select a valid training range"})
    lookback = setup["visible_history_lookback"]
    history_ms = max(setup["indicator_warmup_bars"] * 60_000,
                     lookback.get("duration_ms") or 0)
    start = max(0, first - history_ms) // 60_000 * 60_000
    end = ((last + setup["forward_cache_ms"] + 59_999) // 60_000) * 60_000
    base = Requirement(exchange=payload.exchange, market_type=payload.market_type,
                       symbol=payload.symbol, start_ms=start, end_ms=end, identity=payload.identity)
    calendar_of = getattr(instance.adapter, "requirement_calendar", None)
    calendar = calendar_of(base) if callable(calendar_of) else None
    if calendar is not None:
        # ADR-DATA-002 D2: warmup and forward cache count the bars the market
        # trades, so the prepared range reaches across closures.
        start, end = _session_replay_range(calendar, first, last, warmup_bars=history_ms // 60_000,
                                           forward_bars=setup["forward_cache_ms"] // 60_000)
        base = base.model_copy(update={"start_ms": start, "end_ms": end})
    requirements = [base]
    if setup["source_kind"] == "AGG_TRADE":
        # Replay's existing catalog and warmup bind bars alongside the tape.
        requirements.append(base.model_copy(update={"role": "TRADES"}))
    prepared = PreparationRequest(
        idempotency_key=payload.idempotency_key, consumer="REPLAY",
        requirements=requirements,
        # Progressive feeds publish fixed minute ranges; a session-calendar
        # replay is prepared whole before it opens (ADR-DATA-002 D2).
        progressive=payload.progressive and calendar is None,
        intent={"replay_setup": setup, "display_interval": payload.display_interval,
                **({"submission": submission} if payload.random_by_market else {})},
    )
    try:
        return await invoke_async(lambda: instance.submit(prepared))
    except HTTPException as exc:
        # Concurrent retries can resolve different draws; the first persisted
        # job wins iff the original, unsampled request is identical.
        if payload.random_by_market and exc.detail.get("code") == "IDEMPOTENCY_CONFLICT":
            prior = await invoke_async(lambda: instance.storage(instance.repository.by_idempotency, payload.idempotency_key))
            if prior and canonical(prior["request"]["intent"].get("submission")) == canonical(submission):
                return prior
        raise


def _session_replay_range(calendar, first: int, last: int, *, warmup_bars: int, forward_bars: int) -> tuple[int, int]:
    """Minute range [start, end) holding the warmup and forward bars of a session-calendar replay."""
    from app.data_engine.history.expected_bars import offset_open, open_at_or_after
    try:
        first_open = open_at_or_after(calendar, first, "1m")
        last_open = max(first_open, open_at_or_after(calendar, last, "1m"))
        start = offset_open(calendar, first_open, -warmup_bars, "1m")
        end = offset_open(calendar, last_open, max(forward_bars - 1, 0), "1m") + 60_000
    except LookupError as exc:
        raise HTTPException(422, detail={"code": "INVALID_RANGE",
                                         "message": "The trading calendar does not cover this training range"}) from exc
    return start, end


class ReplayMarketPreparationPayload(_ReplayMarketSeries):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    exchange: str
    market_type: str
    symbol: str


@router.post("/replay-market", status_code=202)
async def prepare_replay_market(request: Request, payload: ReplayMarketPreparationPayload):
    """Publish inputs only; normal track planning/commands still own admission."""
    from app.data_preparation.models import fingerprint
    from app.replay.training.errors import TrainingRunError
    instance = service(request)
    replay = instance.adapter.replay_service
    try:
        scope = await replay.training.market_track_history(**payload.model_dump(exclude={"identity"}))
    except TrainingRunError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    identity = (payload.identity if payload.identity is not None
                else await call_storage(request, _recorded_replay_series, replay, scope))
    if identity is not None:
        scope = {**scope, "identity": identity}
    base = Requirement(**{key: scope[key] for key in (
        "exchange", "market_type", "symbol", "start_ms", "end_ms",
    )}, identity=identity)
    requirements = [base]
    if scope["source_kind"] == "AGG_TRADE":
        requirements.append(base.model_copy(update={"role": "TRADES"}))
    return await invoke_async(lambda: instance.submit(PreparationRequest(
        idempotency_key="replay-market-" + fingerprint(scope), consumer="REPLAY",
        requirements=requirements, intent={"replay_market": scope},
    )))


def _recorded_replay_series(replay, scope) -> dict[str, str] | None:
    """The series a replay market already holds, for a track added without one."""
    describe = getattr(getattr(replay, "_repository", None), "describe_catalog", None)
    if not callable(describe):
        return None
    from app.replay.history_archive import ReplayHistoryArchiveError
    try:
        recorded = describe(scope["symbol"], "1m", exchange=scope["exchange"], market_type=scope["market_type"])
    except ReplayHistoryArchiveError:
        return None
    return recorded["identity"].get("series_identity")


class TradeFlowHistoryPreparationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=8, max_length=128)
    # The venue must declare the verified trade archive (checked by the route).
    exchange: str = Field(default="binance", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    market_type: str = Field(default="futures", min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    symbol: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9]+$")
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_minute_window(self):
        self.exchange, self.market_type = self.exchange.lower(), self.market_type.lower()
        if self.start_ms % 60_000 or self.end_ms % 60_000:
            raise ValueError("TradeFlow history boundaries must be minute opens")
        if self.end_ms < self.start_ms or (self.end_ms - self.start_ms) // 60_000 >= 5001:
            raise ValueError("TradeFlow history must span between 1 and 5001 minutes")
        return self


@router.post("/trade-flow-history", status_code=202)
async def prepare_trade_flow_history(request: Request, payload: TradeFlowHistoryPreparationPayload):
    """Explicitly obtain missing official UTC days for read-only TradeFlow history."""
    return await invoke_async(lambda: _prepare_trade_flow_history(request, payload))


async def _prepare_trade_flow_history(request: Request, payload: TradeFlowHistoryPreparationPayload):
    from app.core.config import REPLAY_AGG_TRADE_ARCHIVE_DIR
    from app.core.executors import run_archive
    from app.data_engine.market_data.models import MarketChannel, MarketStreamKey
    from app.data_engine.market_data.trade_flow import BUCKET_INTERVAL_MS
    from app.data_preparation.models import fingerprint
    from app.data_preparation.trade_adapter import DAY_MS
    from app.exchanges.roles import (
        BINANCE_USDM_AGG_TRADES_ARCHIVE,
        TRADES_HISTORY_ARCHIVE,
        venue_role_contract,
    )

    instance = service(request)
    start, end = payload.start_ms, payload.end_ms
    scope = payload.model_dump(exclude={"idempotency_key"})
    scope["symbol"] = payload.symbol.upper()
    key = "trade-flow-history-" + fingerprint(payload.idempotency_key)
    projection_unverified = "trade_archive_projection_unverified"
    integrity_unverified = "trade_archive_integrity_unverified"

    def result(job, unavailable):
        status = "local"
        if job is not None:
            status = "preparation"
        elif any(item["reason"] == integrity_unverified for item in unavailable):
            status = "integrity_unverified"
        elif any(item["reason"] == projection_unverified for item in unavailable):
            status = "projection_unverified"
        elif unavailable:
            status = "unavailable"
        return {
            "mode": "fill_missing",
            "status": status,
            "requested_range": {"start_ms": start, "end_ms": end},
            "unavailable_ranges": sorted(unavailable, key=lambda item: item["start_ms"]),
            "job": job,
        }

    async def existing():
        job = await instance.storage(instance.repository.by_idempotency, key)
        if job is not None and job["request"]["intent"].get("trade_flow_history") != scope:
            raise PreparationError("IDEMPOTENCY_CONFLICT", "Key belongs to a different TradeFlow history request")
        return job

    old = await existing()
    if old is not None:
        return result(old, old["request"]["intent"]["unavailable_ranges"])
    if venue_role_contract(scope["exchange"], scope["market_type"],
                           TRADES_HISTORY_ARCHIVE) != BINANCE_USDM_AGG_TRADES_ARCHIVE:
        raise HTTPException(422, detail={
            "code": "TRADE_PROVIDER_UNSUPPORTED",
            "message": f"{scope['exchange']} {scope['market_type']} publishes no verified trade archive",
        })

    dm = getattr(request.app.state, "data_manager", None)
    if not getattr(dm, "trade_flow_ready", False):
        raise HTTPException(503, detail={"code": "TRADE_FLOW_UNAVAILABLE", "message": "TradeFlow is unavailable"})
    identity = {name: scope[name] for name in ("exchange", "market_type", "symbol")}
    stream_key = MarketStreamKey.build(
        identity["exchange"], identity["market_type"], identity["symbol"], MarketChannel.AGG_TRADE,
    )
    history = await dm.read_trade_flow_history(
        stream_key, start_ms=start, end_ms=end, limit=(end - start) // BUCKET_INTERVAL_MS + 1,
    )
    complete = history.verified_empty_opens.union(
        row["bucket_start_ms"] for row in history.rows if row["is_complete"] and row["is_final"]
    )
    today = instance.repository.now() // DAY_MS * DAY_MS
    past_days = {}
    unavailable = []

    def add_unavailable(ranges, reason, *, retry_at_ms=None):
        timing = {"retry_at_ms": retry_at_ms} if retry_at_ms is not None else {}
        unavailable.extend(
            {"start_ms": first, "end_ms": last, "reason": reason, **timing}
            for first, last in ranges
        )

    for day in range(start // DAY_MS * DAY_MS, end + 1, DAY_MS):
        first, last = max(day, start), min(day + DAY_MS - BUCKET_INTERVAL_MS, end)
        ranges = []
        for opened in range(first, last + 1, BUCKET_INTERVAL_MS):
            if opened in complete:
                continue
            if ranges and ranges[-1][1] + BUCKET_INTERVAL_MS == opened:
                ranges[-1] = (ranges[-1][0], opened)
            else:
                ranges.append((opened, opened))
        if not ranges:
            continue
        if day < today:
            past_days[day] = ranges
        else:
            add_unavailable(ranges, "trade_day_unpublished", retry_at_ms=day + DAY_MS)
    if not past_days:
        return result(None, unavailable)

    trades = instance.adapter.trades
    archive = trades.archive
    if not trades.can_import_official or archive.root.resolve() != REPLAY_AGG_TRADE_ARCHIVE_DIR.resolve():
        raise PreparationError("TRADE_ARCHIVE_UNAVAILABLE", "TradeFlow preparation requires the configured writable replay archive")
    missing_days = []
    for day, ranges in past_days.items():
        date = datetime.fromtimestamp(day // 1000, timezone.utc).date().isoformat()
        try:
            committed = await run_archive(archive.has_verified_day, **identity, day=date)
        except (OSError, RuntimeError, ValueError):
            add_unavailable(ranges, integrity_unverified)
            continue
        if committed:
            # The verified inventory and the bounded minute projection prove
            # different things. Never re-download a day solely to reproject it.
            add_unavailable(ranges, projection_unverified)
            continue
        retry_at = await instance.storage(instance.repository.trade_day_retry_at, **identity, day_ms=day)
        if retry_at is not None:
            add_unavailable(ranges, "trade_day_archive_unavailable", retry_at_ms=retry_at)
        else:
            missing_days.append(day)
    if not missing_days:
        return result(None, unavailable)

    spec = PreparationRequest(
        idempotency_key=key, consumer="PREFETCH",
        requirements=[
            Requirement(**identity, role="TRADES", start_ms=day, end_ms=day + DAY_MS)
            for day in missing_days
        ],
        intent={"trade_flow_history": scope, "unavailable_ranges": unavailable},
    )
    try:
        job = await instance.submit(spec)
    except PreparationError as exc:
        if exc.code != "IDEMPOTENCY_CONFLICT":
            raise
        # Another request with the same key may have planned against a newer
        # local archive snapshot. The original scope owns the stable job.
        job = await existing()
        if job is None:
            raise
    return result(job, job["request"]["intent"]["unavailable_ranges"])


def service(request: Request):
    instance = getattr(request.app.state, "data_preparation_service", None)
    if instance is None:
        raise HTTPException(503, detail={"code": "PREPARATION_UNAVAILABLE", "message": "Automatic history preparation is unavailable"})
    return instance


def invoke(operation):
    try:
        return operation()
    except PreparationError as exc:
        raise HTTPException(404 if exc.code == "JOB_NOT_FOUND" else 409,
                            detail={"code": exc.code, "message": str(exc), "retryable": exc.retryable}) from exc


async def invoke_async(operation):
    from app.core.bounded_executor import ExecutorBusyError
    try:
        return await operation()
    except ExecutorBusyError as exc:
        raise HTTPException(503, detail={"code": exc.code, "message": str(exc), "retryable": True},
                            headers={"Retry-After": "1"}) from exc
    except PreparationError as exc:
        raise HTTPException(404 if exc.code == "JOB_NOT_FOUND" else 409,
                            detail={"code": exc.code, "message": str(exc), "retryable": exc.retryable}) from exc


@router.get("")
async def list_jobs(request: Request):
    return {"items": await invoke_async(lambda: service(request).storage(service(request).repository.list))}


@router.get("/capabilities")
def capabilities(request: Request):
    instance = service(request)
    from app.replay.manual_history_import import import_unavailable_reason
    adapter = instance.adapter
    replay = getattr(adapter, "replay_service", None)
    bar_reason = import_unavailable_reason(replay)
    trade_ready = bool(getattr(getattr(adapter, "trades", None), "can_import_official", False))
    library_ready = getattr(adapter, "replay_library", None) is not None
    exact_account = getattr(getattr(getattr(replay, "training", None), "account_history", None), "enabled", False)
    return {"enabled": instance.enabled, "roles": ["BARS", *(["TRADES"] if trade_ready or library_ready else [])],
            "replay_sources": {"BAR": instance.enabled and (library_ready or bar_reason is None),
                               "AGG_TRADE": instance.enabled and (library_ready or (bar_reason is None and trade_ready))},
            "trade_providers": (adapter.replay_library.trade_providers() if library_ready else
                                [{"exchange": "binance", "market_type": "futures"}] if trade_ready else []),
            "base_intervals": ["1m"],
            "replay_account_modes": ["APPROX_PROXY", *(["HISTORICAL_EXACT"] if exact_account else [])],
            "progressive": instance.enabled and not library_ready and bar_reason is None,
            "max_requirements": 32, "max_active_jobs": 64,
            "default_job_budget_bytes": 512 * 1024**2}


@router.get("/cache")
async def cache_inventory(request: Request):
    return await invoke_async(lambda: service(request).storage(service(request).repository.cache_inventory))


class CacheSettingsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cache_budget_bytes: int = Field(ge=16 * 1024**2, le=1024**4, strict=True)
    prefetch_enabled: bool


@router.put("/cache/settings")
async def configure_cache(request: Request, payload: CacheSettingsPayload):
    instance = service(request)
    result = await invoke_async(lambda: instance.storage(instance.repository.configure, **payload.model_dump()))
    if not payload.prefetch_enabled:
        for job in await invoke_async(lambda: instance.storage(instance.repository.list, active=True)):
            if job["request"]["consumer"] == "PREFETCH" and job["stage"] != "STARTING":
                await invoke_async(lambda: instance.cancel(job["id"]))
    return result


@router.post("/cache/cleanup")
async def cleanup_cache(request: Request):
    instance = service(request)
    result = await invoke_async(lambda: instance.storage(instance.repository.evict_unreferenced, instance.adapter.remove_cached_object))
    await invoke_async(lambda: instance.storage(instance.repository.refresh_publications))
    return result


@router.post("", status_code=202)
async def create_job(request: Request, payload: PreparationRequest):
    if "strategy" in payload.intent or "native_strategy" in payload.intent:
        raise HTTPException(422, detail={"code": "STRATEGY_ENDPOINT_REQUIRED",
            "message": "Submit strategy execution through /data-preparations/strategy"})
    return await invoke_async(lambda: service(request).submit(payload))


@router.get("/{job_id}")
async def get_job(request: Request, job_id: str):
    return await invoke_async(lambda: service(request).storage(service(request).repository.get, job_id))


@router.post("/{job_id}/cancel")
async def cancel_job(request: Request, job_id: str):
    return await invoke_async(lambda: service(request).cancel(job_id))


@router.post("/{job_id}/retry")
async def retry_job(request: Request, job_id: str):
    return await invoke_async(lambda: service(request).retry(job_id))


@router.post("/{job_id}/release-cache")
async def release_cache(request: Request, job_id: str):
    instance = service(request)
    await invoke_async(lambda: instance.storage(instance.repository.release_finished, job_id))
    job = await invoke_async(lambda: instance.storage(instance.repository.get, job_id))
    # Failed tasks remain retryable, so their feed cannot lose its archive
    # references even when disposable acquisition chunks are released.
    if job["request"].get("progressive") and job["state"] in {"READY", "CANCELLED"}:
        replay = getattr(instance.adapter, "replay_service", None)
        if replay is not None:
            await invoke_async(lambda: instance.storage(replay.progressive_history.release, "preparation:preparation-" + job_id))
    return {"released": True, "job_id": job_id}


async def call_storage(request: Request, function, *args, **kwargs):
    return await invoke_async(lambda: service(request).storage(function, *args, **kwargs))
