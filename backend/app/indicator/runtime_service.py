"""Generic legacy/shadow/sidecar execution for Indicator script runtimes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from itertools import compress, count
from operator import attrgetter, itemgetter, ne
from typing import Any, Protocol

from candlescope_plugin_sdk import (
    FEATURE_BATCH_EXECUTION_V1,
    FEATURE_RENDER_LINE_SERIES_V1,
    AnalyzeRequest,
    Bar,
    AnalyzeResult,
    ExecuteBatchRequest,
    ExecuteBatchResult,
    MarketContext,
    RuntimeDescriptor,
)

from app.core.executors import run_indicator
from app.plugin_runtime.errors import PluginHostError, PluginRequestError

from .calculation_owner import CalculationOwnerError
from .runtime_routes import (
    ROUTE_MODE_LEGACY,
    ROUTE_MODE_SHADOW,
    ROUTE_MODE_SIDECAR,
    IndicatorRuntimeRoute,
    IndicatorRuntimeRoutes,
    IndicatorRuntimeRoutesError,
    load_indicator_runtime_routes_from_environment,
)

MAX_RECENT_ROUTE_RESULTS = 64
# Live bar streams whose converted SDK bars are reused for unchanged rows.
MAX_STREAM_BARS = 8
DEFAULT_MAX_PENDING_SHADOW_TASKS = 64
INDICATOR_RUNTIME_CATALOG_SCHEMA_VERSION = 1
UNREGISTERED_SIDECAR_CODES = frozenset({"PLUGIN_NOT_FOUND"})


logger = logging.getLogger(__name__)


class RuntimeHost(Protocol):
    async def descriptor(self, runtime_id: str) -> RuntimeDescriptor: ...

    async def analyze(self, runtime_id: str, request: AnalyzeRequest) -> AnalyzeResult: ...

    async def execute_batch(
        self,
        runtime_id: str,
        request: ExecuteBatchRequest,
    ) -> ExecuteBatchResult: ...

    async def release_stream(self, runtime_id: str, stream: str) -> None: ...


@dataclass(frozen=True, slots=True)
class IndicatorRuntimeRequest:
    """Host-owned script execution request shared by every public transport."""

    language: str
    source: str
    exchange: str
    market_type: str
    symbol: str
    interval: str
    bars: tuple[Any, ...]
    params: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    transport: str = "indicator"
    # The bars' series beyond the route (a ``KlineSeriesIdentity``); ``None``
    # for the exchange's own. Host-side only: Pine alerts name it in their
    # target. It is not sent to the script runtime.
    series_identity: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, str):
            raise TypeError("source must be a string")
        for name in (
            "language",
            "exchange",
            "market_type",
            "symbol",
            "interval",
            "transport",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        object.__setattr__(self, "bars", tuple(self.bars))
        object.__setattr__(self, "params", dict(self.params))
        object.__setattr__(self, "options", dict(self.options))

    def to_sdk_request(self) -> ExecuteBatchRequest:
        options = dict(self.options)
        # A live subscription's session is also its output and bars stream, so
        # a runtime that negotiated render.output-patch/1 may send patches and
        # one that negotiated batch-execution.bars-patch/1 may receive them.
        output_stream = options.get("pineSessionId") if self.language == "pine" else None
        if not isinstance(output_stream, str) or not output_stream:
            output_stream = None
        if self.language == "pine":
            if "__pineLibraries" in self.params:
                options["pineLibrarySources"] = self.params["__pineLibraries"]
            if "__pineContexts" in self.params:
                options["pineRequestContexts"] = self.params["__pineContexts"]
            if "__pineCurrencyRates" in self.params:
                options["pineCurrencyRates"] = self.params["__pineCurrencyRates"]
            from app.indicator.pine_host_inputs import indicator_host_options
            options = indicator_host_options(self, options)
        from app.data_engine.bar_basis import frozen_boundary_windows
        from app.data_engine.interval_policy import parse_interval_spec
        bars = _sdk_bars(output_stream, self.bars)
        spec = parse_interval_spec(self.interval)
        if spec and (spec.phase_ms or spec.timezone) and bars and not options.get("chartInput"):
            times = [bar.time * 1000 if bar.time < 100_000_000_000 else bar.time for bar in bars]
            if any(spec.floor_ms(at) != at for at in times):
                raise ValueError("indicator_bar_basis_mismatch")
            options["barBasis"] = frozen_boundary_windows(self.interval, times[0], times[-1])
        return ExecuteBatchRequest(
            source=self.source,
            context=MarketContext(
                exchange=self.exchange,
                market_type=self.market_type,
                symbol=self.symbol,
                interval=self.interval,
            ),
            bars=bars,
            params=dict(self.params),
            options=options,
            output_stream=output_stream,
            bars_stream=output_stream,
        )


@dataclass(frozen=True, slots=True)
class IndicatorRuntimeFailure:
    """Sanitized transport failure plus an internal symbolic cause."""

    runtime_id: str
    cause_code: str
    public_code: str = "INDICATOR_RUNTIME_UNAVAILABLE"

    @classmethod
    def from_exception(
        cls,
        runtime_id: str,
        exc: BaseException,
    ) -> "IndicatorRuntimeFailure":
        cause_code = (
            exc.code if isinstance(exc, PluginHostError) else type(exc).__name__
        )
        return cls(runtime_id=runtime_id, cause_code=str(cause_code))


class IndicatorRuntimeUnavailableError(Exception):
    """A sidecar-only transport cannot execute and must not cache a result."""

    def __init__(self, failure: IndicatorRuntimeFailure) -> None:
        self.failure = failure
        super().__init__(f"Script runtime {failure.runtime_id!r} is unavailable.")


async def removed_in_process_runtime() -> dict[str, Any]:
    """Fail closed if a stale legacy/shadow route reaches a deleted adapter."""
    raise IndicatorRuntimeRoutesError(
        "the in-process script runtime adapter has been removed; install and route "
        "an isolated sidecar plugin instead"
    )


LegacyExecutor = Callable[[], Awaitable[dict[str, Any]]]
SidecarAdapter = Callable[[ExecuteBatchResult], dict[str, Any]]
FailureAdapter = Callable[[IndicatorRuntimeFailure], dict[str, Any]]
CatalogProjector = Callable[[Mapping[str, Any]], dict[str, Any]]


def _value(item: Any, *names: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        for name in names:
            if name in item:
                return item[name]
        return default
    for name in names:
        if hasattr(item, name):
            return getattr(item, name)
    return default


def _to_sdk_bar(item: Any) -> Bar:
    return Bar(
        time=int(_value(item, "time")),
        open=float(_value(item, "open")),
        high=float(_value(item, "high")),
        low=float(_value(item, "low")),
        close=float(_value(item, "close")),
        volume=float(_value(item, "volume")),
        is_closed=bool(_value(item, "is_closed", "isClosed", default=True)),
    )


_BAR_FIELDS = ("time", "open", "high", "low", "close", "volume", "is_closed")
# stream -> (raw values of each row, the Bars converted from them)
_stream_bars: OrderedDict[str, tuple[list[tuple[Any, ...]], tuple[Bar, ...]]] = OrderedDict()
_stream_bars_lock = threading.Lock()


def _row_values(items: tuple[Any, ...]) -> Callable[[Any], tuple[Any, ...]] | None:
    """Return a C getter of the raw values ``_to_sdk_bar`` reads from a row.

    Only uniform rows qualify: plain dicts, or objects that are not mappings
    and carry the fields as attributes.
    """
    kinds = set(map(type, items))
    if len(kinds) != 1:
        return None
    kind = kinds.pop()
    if kind is dict:
        return itemgetter(*_BAR_FIELDS)
    if not issubclass(kind, Mapping):
        return attrgetter(*_BAR_FIELDS)
    return None


def _sdk_bars(stream: str | None, items: tuple[Any, ...]) -> tuple[Bar, ...]:
    """Convert host rows, reusing a live stream's Bars for an unchanged prefix.

    A Bar is reused only where the row's raw values equal those its Bar was
    converted from, so the result always equals converting every row. The
    reused Bars are the same objects, which lets the supervisor send only the
    bars after them.
    """
    values = _row_values(items) if stream is not None and items else None
    if values is None:
        return tuple(_to_sdk_bar(item) for item in items)
    with _stream_bars_lock:
        held = _stream_bars.get(stream)
    keep, kept, reused = 0, [], ()
    try:
        if held is not None:
            old_values, old_bars = held
            try:
                start = bisect_left(old_values, values(items[0])[0], key=itemgetter(0))
            except TypeError:
                start = len(old_values)
            limit = min(len(items), len(old_values) - start)
            # The first row whose values differ, compared in C. Equal rows keep
            # the stored values, so a tick only allocates the tail's.
            keep = next(compress(count(), map(ne, map(values, items[:limit]), old_values[start:start + limit])), limit)
            kept, reused = old_values[start:start + keep], old_bars[start:start + keep]
        kept.extend(map(values, items[keep:]))
    except (AttributeError, KeyError):
        # A row lacks a field the getter reads: convert every row as before.
        return tuple(_to_sdk_bar(item) for item in items)
    bars = reused + tuple(_to_sdk_bar(item) for item in items[keep:])
    with _stream_bars_lock:
        _stream_bars[stream] = (kept, bars)
        _stream_bars.move_to_end(stream)
        while len(_stream_bars) > MAX_STREAM_BARS:
            _stream_bars.popitem(last=False)
    return bars


def _default_failure_payload(
    failure: IndicatorRuntimeFailure,
) -> dict[str, Any]:
    # Imported lazily to keep the routing core independent from public payload
    # construction while still providing a safe default for callers.
    from .serialization import build_error_payload

    return build_error_payload(
        failure.public_code,
        f"Script runtime {failure.runtime_id!r} is unavailable.",
        hint="请检查插件是否已激活并通过健康检查；sidecar 模式不会静默回退到 legacy。",
    )


def _canonical_payload(payload: Mapping[str, Any]) -> tuple[str, str]:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return encoded.decode("utf-8"), f"sha256:{hashlib.sha256(encoded).hexdigest()}"


class IndicatorRuntimeService:
    """Select one script runtime without coupling transports to plugin code.

    ``legacy`` executes only the in-process implementation. ``shadow`` starts
    legacy and sidecar work together, returns the legacy payload byte-for-byte,
    and records a bounded comparison. ``sidecar`` returns only the plugin
    payload and never falls back implicitly.
    """

    def __init__(
        self,
        routes: IndicatorRuntimeRoutes,
        *,
        host: RuntimeHost | None = None,
        legacy_languages: frozenset[str] = frozenset(),
        max_pending_shadow_tasks: int = DEFAULT_MAX_PENDING_SHADOW_TASKS,
    ) -> None:
        if max_pending_shadow_tasks < 1:
            raise ValueError("max_pending_shadow_tasks must be positive")
        self.routes = routes
        self.host = host
        self.prepare_inputs = None
        self.observe_result = None
        self.release_inputs = None
        self.stop_inputs = None
        from .calculation_registry import CalculationRegistry
        self.calculations = CalculationRegistry()
        self._pine_snapshot_writers: set[str] = set()
        self.legacy_languages = legacy_languages
        self.max_pending_shadow_tasks = int(max_pending_shadow_tasks)
        self._start_lock = asyncio.Lock()
        self._started = False
        self._runtime_descriptors: dict[str, RuntimeDescriptor] = {}
        self._route_failures: dict[str, IndicatorRuntimeFailure] = {}
        self._catalog_projector: CatalogProjector | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._pending_shadow = 0
        self._lock = threading.Lock()
        self._counts = {
            "legacy": 0,
            "shadow": 0,
            "sidecar": 0,
            "shadowMatched": 0,
            "shadowMismatched": 0,
            "shadowSkipped": 0,
            "sidecarErrors": 0,
        }
        self._recent: list[dict[str, Any]] = []
        self.pine_data_manager = None
        self._pine_requirements = OrderedDict()

    @classmethod
    def legacy_only(cls) -> "IndicatorRuntimeService":
        service = cls(IndicatorRuntimeRoutes.legacy_default())
        service._started = True
        return service

    async def start(self) -> None:
        await self._load_descriptors()

    async def refresh_runtime(self, runtime_id: str) -> None:
        await self._load_descriptors(runtime_id)

    async def _load_descriptors(self, runtime_id: str | None = None) -> None:
        if self._started and runtime_id is None:
            return
        async with self._start_lock:
            if self._started and runtime_id is None:
                return
            descriptors = dict(self._runtime_descriptors)
            failures = dict(self._route_failures)
            descriptors.pop(runtime_id, None)
            for route in self.routes.routes:
                if runtime_id is not None and route.runtime_id != runtime_id:
                    continue
                failures.pop(route.language, None)
                if (
                    route.mode in {ROUTE_MODE_LEGACY, ROUTE_MODE_SHADOW}
                    and route.language not in self.legacy_languages
                ):
                    raise IndicatorRuntimeRoutesError(
                        f"language {route.language!r} has no legacy adapter and "
                        f"must use sidecar mode"
                    )
                if route.mode == ROUTE_MODE_LEGACY:
                    continue
                route_runtime_id = route.runtime_id or ""
                if self.host is None or route.runtime_id is None:
                    failures[route.language] = IndicatorRuntimeFailure(
                        route_runtime_id,
                        "PLUGIN_HOST_UNAVAILABLE",
                    )
                    continue
                try:
                    descriptor = descriptors.get(route.runtime_id)
                    if descriptor is None:
                        try:
                            descriptor = await self.host.descriptor(route.runtime_id)
                        except PluginRequestError as exc:
                            if exc.code not in UNREGISTERED_SIDECAR_CODES:
                                raise
                            logger.warning(
                                "Indicator sidecar %s is not registered; "
                                "script language %s stays unavailable",
                                route.runtime_id,
                                route.language,
                            )
                            continue
                    language_ids = {item.id for item in descriptor.languages}
                    if route.language not in language_ids:
                        failures[route.language] = IndicatorRuntimeFailure(
                            route.runtime_id,
                            "INDICATOR_RUNTIME_LANGUAGE_UNDECLARED",
                        )
                        continue
                    missing_features = sorted(
                        {
                            FEATURE_BATCH_EXECUTION_V1,
                            FEATURE_RENDER_LINE_SERIES_V1,
                        }
                        - set(descriptor.features)
                    )
                    if missing_features:
                        failures[route.language] = IndicatorRuntimeFailure(
                            route.runtime_id,
                            "INDICATOR_RUNTIME_FEATURES_MISSING",
                        )
                        continue
                    descriptors[route.runtime_id] = descriptor
                except PluginHostError as exc:
                    failures[route.language] = IndicatorRuntimeFailure.from_exception(
                        route.runtime_id,
                        exc,
                    )
                except Exception as exc:
                    failures[route.language] = IndicatorRuntimeFailure.from_exception(
                        route.runtime_id,
                        exc,
                    )
            self._runtime_descriptors = descriptors
            self._route_failures = failures
            self._started = True

    async def stop(self) -> None:
        # Shared chart owners must physically drain before input dependencies
        # or the registered sidecar host are released by application shutdown.
        await self.calculations.stop()
        tasks = tuple(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        if self.stop_inputs is not None:
            await self.stop_inputs()

    def claim_pine_snapshot_writer(self, session_id: str) -> Callable[[], None]:
        """Preserve the reconnect identity while allowing one live writer."""
        if session_id in self._pine_snapshot_writers:
            raise CalculationOwnerError("INDICATOR_SNAPSHOT_WRITER_BUSY")
        self._pine_snapshot_writers.add(session_id)
        return lambda: self._pine_snapshot_writers.remove(session_id)

    async def release_stream(self, runtime_id: str, stream: str) -> None:
        """Release one drained owner, including its bounded conversion base."""
        if self.host is None:
            raise RuntimeError('Runtime plugin host is unavailable during stream release')
        await self.host.release_stream(runtime_id, stream)
        with _stream_bars_lock:
            _stream_bars.pop(stream, None)

    async def drain_shadow(self) -> None:
        """Wait for current shadow comparisons; intended for gates and tests."""
        tasks = tuple(self._background_tasks)
        if tasks:
            await asyncio.gather(*tasks)

    def bind_catalog_projector(self, projector: CatalogProjector) -> None:
        """Bind the Phase 13 unified-catalog projection exactly once."""

        if not callable(projector):
            raise TypeError("catalog projector must be callable")
        if self._catalog_projector is not None and self._catalog_projector != projector:
            raise IndicatorRuntimeRoutesError(
                "script runtime catalog projector is already bound"
            )
        self._catalog_projector = projector

    def compatibility_source_catalog(self) -> dict[str, Any]:
        """Return the validated native v1 projection for the compatibility bridge.

        The runtime descriptor is already the plugin's public handshake contract.
        This projection adds only host-owned routing state; it never includes
        registry paths, commands, process identifiers, stderr, or failure details.
        """
        if not self._started:
            raise IndicatorRuntimeRoutesError(
                "script runtime catalog was requested before startup validation"
            )
        runtimes: dict[str, dict[str, Any]] = {}
        languages: list[dict[str, Any]] = []

        for route in self.routes.routes:
            if route.mode == ROUTE_MODE_LEGACY:
                languages.append(
                    {
                        "id": route.language,
                        "name": route.language,
                        "extensions": [],
                        "aliases": [],
                        "runtimeId": None,
                        "routeMode": route.mode,
                        "available": route.language in self.legacy_languages,
                        "features": [],
                    }
                )
                continue

            descriptor = (
                self._runtime_descriptors.get(route.runtime_id)
                if route.runtime_id is not None
                else None
            )
            language = next(
                (
                    item
                    for item in (descriptor.languages if descriptor is not None else ())
                    if item.id == route.language
                ),
                None,
            )
            if (
                self._route_failures.get(route.language) is not None
                or self.host is None
                or route.runtime_id is None
                or descriptor is None
                or language is None
            ):
                languages.append(
                    {
                        "id": route.language,
                        "name": route.language,
                        "extensions": [],
                        "aliases": [],
                        "runtimeId": route.runtime_id,
                        "routeMode": route.mode,
                        "available": False,
                        "features": [],
                    }
                )
                continue
            runtimes.setdefault(descriptor.id, descriptor.to_wire())
            languages.append(
                {
                    **language.to_wire(),
                    "runtimeId": descriptor.id,
                    "routeMode": route.mode,
                    "available": True,
                    "features": list(descriptor.features),
                }
            )

        return {
            "schemaVersion": INDICATOR_RUNTIME_CATALOG_SCHEMA_VERSION,
            "defaultLanguage": "pine",
            "languages": languages,
            "runtimes": list(runtimes.values()),
        }

    async def public_catalog(self) -> dict[str, Any]:
        """Project routed script languages through the unified Phase 13 catalog."""

        await self.start()
        source = self.compatibility_source_catalog()
        if self._catalog_projector is None:
            return source
        return self._catalog_projector(source)

    def route_for(self, language: str) -> IndicatorRuntimeRoute:
        return self.routes.for_language(language)

    def closed_bars_only(self, language: str) -> bool:
        route = self.route_for(language)
        descriptor = self._runtime_descriptors.get(route.runtime_id)
        return descriptor is not None and descriptor.meta.get("closedBarsOnly") is True

    def uses_legacy(self, language: str) -> bool:
        return self.route_for(language).mode in {
            ROUTE_MODE_LEGACY,
            ROUTE_MODE_SHADOW,
        }

    async def execute(
        self,
        request: IndicatorRuntimeRequest,
        *,
        legacy: LegacyExecutor,
        adapt_sidecar: SidecarAdapter,
        adapt_failure: FailureAdapter = _default_failure_payload,
        notify_result: bool = True,
    ) -> dict[str, Any]:
        await self.start()
        route = self.route_for(request.language)
        self._increment(route.mode)

        if route.mode == ROUTE_MODE_LEGACY:
            return await legacy()

        assert route.runtime_id is not None
        if route.mode == ROUTE_MODE_SIDECAR:
            return await self._sidecar_or_failure(
                route,
                request,
                adapt_sidecar=adapt_sidecar,
                adapt_failure=adapt_failure,
                record_failure=True,
                notify_result=notify_result,
            )

        if not self._reserve_shadow():
            legacy_payload = await legacy()
            self._increment("shadowSkipped")
            self._append_recent(
                {
                    "at": int(time.time()),
                    "language": request.language,
                    "runtimeId": route.runtime_id,
                    "transport": request.transport,
                    "mode": route.mode,
                    "status": "skipped_capacity",
                }
            )
            return legacy_payload

        legacy_task = asyncio.create_task(
            legacy(),
            name=f"indicator-legacy:{request.language}:{request.transport}",
        )
        legacy_payload_ready: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        sidecar_task = asyncio.create_task(
            self._sidecar_or_failure(
                route,
                request,
                adapt_sidecar=adapt_sidecar,
                adapt_failure=adapt_failure,
                record_failure=False,
                notify_result=notify_result,
            ),
            name=(f"indicator-shadow:{route.runtime_id}:{request.transport}"),
        )
        self._background_tasks.add(sidecar_task)
        sidecar_task.add_done_callback(self._background_tasks.discard)
        finalizer = asyncio.create_task(
            self._finish_shadow(
                sidecar_task,
                legacy_payload_ready=legacy_payload_ready,
                route=route,
                request=request,
            ),
            name=(f"indicator-shadow-compare:{route.runtime_id}:{request.transport}"),
        )
        self._background_tasks.add(finalizer)
        finalizer.add_done_callback(
            lambda task: self._on_shadow_finalizer_done(task, sidecar_task)
        )
        try:
            legacy_payload = await legacy_task
        except BaseException:
            legacy_payload_ready.cancel()
            finalizer.cancel()
            sidecar_task.cancel()
            await asyncio.gather(
                finalizer,
                sidecar_task,
                return_exceptions=True,
            )
            raise
        # Callers may add transport-owned top-level fields after execute()
        # returns. Compare the adapter boundary, not those later decorations.
        legacy_payload_ready.set_result(dict(legacy_payload))
        return legacy_payload

    async def _finish_shadow(
        self,
        sidecar_task: asyncio.Task[dict[str, Any]],
        *,
        legacy_payload_ready: asyncio.Future[dict[str, Any]],
        route: IndicatorRuntimeRoute,
        request: IndicatorRuntimeRequest,
    ) -> None:
        assert route.runtime_id is not None
        legacy_payload = await asyncio.shield(legacy_payload_ready)
        try:
            sidecar_payload = await sidecar_task
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # Defensive: adapters are host extensions too.
            failure = IndicatorRuntimeFailure.from_exception(
                route.runtime_id,
                exc,
            )
            self._record_shadow_failure(route, request, failure)
            return

        if sidecar_payload.get("ok") is False and sidecar_payload.get("code") == (
            "INDICATOR_RUNTIME_UNAVAILABLE"
        ):
            cause = str(
                sidecar_payload.get("_runtimeCause") or "INDICATOR_RUNTIME_UNAVAILABLE"
            )
            self._record_shadow_failure(
                route,
                request,
                IndicatorRuntimeFailure(route.runtime_id, cause),
            )
            return

        self._record_shadow_comparison(
            route,
            request,
            legacy_payload,
            sidecar_payload,
        )

    def _on_shadow_finalizer_done(
        self,
        task: asyncio.Task[None],
        sidecar_task: asyncio.Task[dict[str, Any]],
    ) -> None:
        self._background_tasks.discard(task)
        if not sidecar_task.done():
            sidecar_task.cancel()
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.warning(
                    "Indicator shadow finalizer failed (%s)",
                    type(error).__name__,
                )
        self._release_shadow()

    async def _sidecar_or_failure(
        self,
        route: IndicatorRuntimeRoute,
        request: IndicatorRuntimeRequest,
        *,
        adapt_sidecar: SidecarAdapter,
        adapt_failure: FailureAdapter,
        record_failure: bool,
        notify_result: bool = True,
    ) -> dict[str, Any]:
        assert route.runtime_id is not None
        startup_failure = self._route_failures.get(route.language)
        if startup_failure is not None:
            if record_failure:
                self._increment("sidecarErrors")
                self._append_recent(
                    {
                        "at": int(time.time()),
                        "language": request.language,
                        "runtimeId": route.runtime_id,
                        "transport": request.transport,
                        "mode": route.mode,
                        "status": "sidecar_error",
                        "causeCode": startup_failure.cause_code,
                    }
                )
            if route.mode == ROUTE_MODE_SHADOW:
                return {
                    "ok": False,
                    "code": "INDICATOR_RUNTIME_UNAVAILABLE",
                    "_runtimeCause": startup_failure.cause_code,
                }
            payload = adapt_failure(startup_failure)
            if not isinstance(payload, dict):
                raise TypeError("failure adapter must return a dict payload")
            return payload
        try:
            if self.host is None:
                raise IndicatorRuntimeRoutesError("plugin host is unavailable")
            if self.prepare_inputs is not None:
                request, failure_result = await self.prepare_inputs(request, self.host, route.runtime_id)
                if failure_result is not None:
                    return await run_indicator(adapt_sidecar, failure_result)
            # Tiny requests keep the established shadow dispatch ordering;
            # historical windows use the bounded CPU pool before IPC begins.
            sdk_request = (request.to_sdk_request() if len(request.bars) <= 64
                           else await run_indicator(request.to_sdk_request))
            if request.language == "pine" and self.pine_data_manager is not None and not request.options.get("pineHostPrepared"):
                libraries = sdk_request.options.get("pineLibrarySources", {})
                library_key = json.dumps(libraries, sort_keys=True, ensure_ascii=False)
                key = (route.runtime_id, sdk_request.source, sdk_request.context, library_key)
                requirements = self._pine_requirements.get(key)
                if requirements is None:
                    analysis = await self.host.analyze(route.runtime_id, AnalyzeRequest(source=sdk_request.source, context=sdk_request.context, options={"pineLibrarySources": libraries}))
                    requirements = analysis.meta.get("hostRequirements") or {}
                    self._pine_requirements[key] = requirements
                    while len(self._pine_requirements) > 64:
                        self._pine_requirements.popitem(last=False)
                else:
                    self._pine_requirements.move_to_end(key)
                if requirements.get("requests"):
                    from app.core.executors import run_storage

                    from .pine_host_inputs import requested_data
                    data = await run_storage(requested_data, sdk_request, requirements, self.pine_data_manager())
                    sdk_request = replace(sdk_request, options={**sdk_request.options, **data})
            result = await self.host.execute_batch(route.runtime_id, sdk_request)
            if notify_result and self.observe_result is not None:
                try:
                    await self.observe_result(request, result)
                except Exception:
                    logger.exception("Indicator result notification failed")
                    result.meta["notificationStatus"] = "failed"
            payload = await run_indicator(adapt_sidecar, result)
            if not isinstance(payload, dict):
                raise TypeError("sidecar adapter must return a dict payload")
            return payload
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = IndicatorRuntimeFailure.from_exception(route.runtime_id, exc)
            if record_failure:
                self._increment("sidecarErrors")
                self._append_recent(
                    {
                        "at": int(time.time()),
                        "language": request.language,
                        "runtimeId": route.runtime_id,
                        "transport": request.transport,
                        "mode": route.mode,
                        "status": "sidecar_error",
                        "causeCode": failure.cause_code,
                    }
                )
            if route.mode == ROUTE_MODE_SHADOW:
                return {
                    "ok": False,
                    "code": "INDICATOR_RUNTIME_UNAVAILABLE",
                    "_runtimeCause": failure.cause_code,
                }
            payload = adapt_failure(failure)
            if not isinstance(payload, dict):
                raise TypeError("failure adapter must return a dict payload")
            return payload

    def _record_shadow_comparison(
        self,
        route: IndicatorRuntimeRoute,
        request: IndicatorRuntimeRequest,
        legacy_payload: dict[str, Any],
        sidecar_payload: dict[str, Any],
    ) -> None:
        try:
            legacy_canonical, legacy_hash = _canonical_payload(legacy_payload)
            sidecar_canonical, sidecar_hash = _canonical_payload(sidecar_payload)
            matched = legacy_canonical == sidecar_canonical
            fields = sorted(
                key
                for key in set(legacy_payload) | set(sidecar_payload)
                if legacy_payload.get(key) != sidecar_payload.get(key)
            )
            status = "matched" if matched else "mismatched"
        except (TypeError, ValueError) as exc:
            matched = False
            legacy_hash = None
            sidecar_hash = None
            fields = []
            status = "comparison_error"
            comparison_error = type(exc).__name__
        self._increment("shadowMatched" if matched else "shadowMismatched")
        self._append_recent(
            {
                "at": int(time.time()),
                "language": request.language,
                "runtimeId": route.runtime_id,
                "transport": request.transport,
                "mode": route.mode,
                "status": status,
                "legacySha256": legacy_hash,
                "sidecarSha256": sidecar_hash,
                "differingFields": fields,
                **(
                    {"comparisonError": comparison_error}
                    if status == "comparison_error"
                    else {}
                ),
            }
        )

    def _record_shadow_failure(
        self,
        route: IndicatorRuntimeRoute,
        request: IndicatorRuntimeRequest,
        failure: IndicatorRuntimeFailure,
    ) -> None:
        self._increment("sidecarErrors")
        self._append_recent(
            {
                "at": int(time.time()),
                "language": request.language,
                "runtimeId": route.runtime_id,
                "transport": request.transport,
                "mode": route.mode,
                "status": "sidecar_error",
                "causeCode": failure.cause_code,
            }
        )

    def _increment(self, key: str) -> None:
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1

    def _reserve_shadow(self) -> bool:
        with self._lock:
            if self._pending_shadow >= self.max_pending_shadow_tasks:
                return False
            self._pending_shadow += 1
            return True

    def _release_shadow(self) -> None:
        with self._lock:
            self._pending_shadow = max(0, self._pending_shadow - 1)

    def _append_recent(self, item: dict[str, Any]) -> None:
        with self._lock:
            self._recent.append(item)
            if len(self._recent) > MAX_RECENT_ROUTE_RESULTS:
                del self._recent[: len(self._recent) - MAX_RECENT_ROUTE_RESULTS]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counts = dict(self._counts)
            recent = [dict(item) for item in self._recent]
            pending_shadow = self._pending_shadow
        return {
            "schemaVersion": 1,
            "started": self._started,
            "source": (
                "configured-file"
                if self.routes.source is not None
                else "built-in-default"
            ),
            "routes": [route.to_wire() for route in self.routes.routes],
            "unavailable": [
                {
                    "language": language,
                    "runtimeId": failure.runtime_id,
                    "causeCode": failure.cause_code,
                }
                for language, failure in self._route_failures.items()
            ],
            "counts": counts,
            "pendingShadow": pending_shadow,
            "maxPendingShadow": self.max_pending_shadow_tasks,
            "calculations": self.calculations.snapshot(),
            "recent": recent,
        }


def build_indicator_runtime_service_from_environment(
    *,
    host: RuntimeHost | None,
    environ: Mapping[str, str] | None = None,
) -> IndicatorRuntimeService:
    return IndicatorRuntimeService(
        load_indicator_runtime_routes_from_environment(environ),
        host=host,
        legacy_languages=frozenset(),
    )


def build_unbound_indicator_runtime_service() -> IndicatorRuntimeService:
    """Return a fail-closed fallback for direct calls outside app startup."""
    return IndicatorRuntimeService(
        IndicatorRuntimeRoutes.first_party_sidecar_default(),
        host=None,
        legacy_languages=frozenset(),
    )


__all__ = [
    "IndicatorRuntimeFailure",
    "IndicatorRuntimeRequest",
    "IndicatorRuntimeService",
    "IndicatorRuntimeUnavailableError",
    "INDICATOR_RUNTIME_CATALOG_SCHEMA_VERSION",
    "build_unbound_indicator_runtime_service",
    "build_indicator_runtime_service_from_environment",
    "removed_in_process_runtime",
]
