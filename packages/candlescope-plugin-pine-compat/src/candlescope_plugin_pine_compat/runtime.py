"""CandleScope bridge for the pinned Pine Compat Runtime 0.3 candidate."""

from __future__ import annotations

import importlib
import itertools
import math
import re
import uuid
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache, partial
from importlib import metadata as importlib_metadata
from operator import attrgetter, is_not
from typing import Any

from candlescope_plugin_sdk import (
    FEATURE_BATCH_BARS_PATCH_V1,
    FEATURE_BATCH_EXECUTION_V1,
    FEATURE_RENDER_HISTOGRAM_SERIES_V1,
    FEATURE_RENDER_LINE_SERIES_V1,
    FEATURE_RENDER_NATIVE_SCENE_V1,
    FEATURE_RENDER_OUTPUT_PATCH_V1,
    FEATURE_RENDER_STRUCTURED_OUTPUT_V1,
    FEATURE_SOURCE_ANALYSIS_V1,
    FEATURE_STREAM_RELEASE_V1,
    AnalyzeRequest,
    AnalyzeResult,
    BaseRuntimePlugin,
    Diagnostic,
    ExecuteBatchRequest,
    ExecuteBatchResult,
    LanguageDescriptor,
    LinePoint,
    LineSeries,
    ListSplice,
    ProtocolError,
    RecordPatch,
    RenderCollections,
    RenderOutput,
    RenderPatch,
    RuntimeDescriptor,
)

from .host_inputs import chart_metadata, execution_times, indicator_request_bars, host_inputs, diagnostic_code, SOURCE_FIELDS, normalize_indicator_options
from . import bar_grids
from .libraries import LIBRARY_PARAMETER, library_digests, library_sources
from .currency_inputs import currency_rates
from .object_scene import object_scenes
from .sessions import PineSessions, RetainedInputPrefix

RUNTIME_ID = "candlescope.pine-compat"
PLUGIN_NAME = "Pine Compatibility Runtime"
PLUGIN_PACKAGE = "candlescope-plugin-pine-compat"
PLUGIN_VERSION = "0.4.0"
ENGINE_PACKAGE = "pine-compat-runtime"
ENGINE_MODULE = "pine_compat"
EXPECTED_ENGINE_VERSION = "0.3.3+cs.1"
INCREMENTAL_ENGINE_VERSION = "0.3.2+external.1"
UNKNOWN_SOURCE_VERSION = "0.0.0+unknown"

PINE_ANALYSIS_SCHEMA_VERSION = 6
PINE_RUNTIME_SCHEMA_VERSION = 9
PINE_RENDER_METADATA_VERSION = 1
MAX_BARS = 100_000
MAX_OUTPUT_SERIES = 1_024
MAX_OUTPUT_POINTS = 5_000_000

_PALETTE = (
    "#2962ff",
    "#f59e0b",
    "#10b981",
    "#ef4444",
    "#8b5cf6",
    "#06b6d4",
    "#ec4899",
    "#84cc16",
)
_HOST_BLOCKED_PREFIXES = (
    "strategy",
    "request.",
    "syminfo.",
    "timeframe.",
    "session.",
    "ticker.",
    "chart.",
    "library",
)
_HOST_BLOCKED_EXACT: set[str] = set()
_HOST_CHART_SYMBOL_FEATURES = frozenset(
    {"syminfo.prefix", "syminfo.ticker", "syminfo.tickerid"}
)
_HOST_CHART_GRID_FEATURES = frozenset(
    {"syminfo.mintick", "syminfo.minmove", "syminfo.pricescale", "syminfo.mincontract", "syminfo.pointvalue", "syminfo.currency"}
)
_HOST_CHART_TIMEFRAME_FEATURES = frozenset(
    {
        "timeframe.isdaily",
        "timeframe.isdwm",
        "timeframe.isintraday",
        "timeframe.isminutes",
        "timeframe.ismonthly",
        "timeframe.isseconds",
        "timeframe.isweekly",
        "timeframe.multiplier",
        "timeframe.period",
    }
)
_PINE_SECONDS_MULTIPLIERS = frozenset({1, 5, 10, 15, 30, 45})
_PINE_CONTEXT_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CANDLESCOPE_INTERVAL_RE = re.compile(r"^(\d+)([smhdwM])$")
_UNMAPPABLE_OUTPUT_KEYS = ("strategy",)

_PANE_DISPLAYS = {"display.all", "display.pane"}
_HIDDEN_DISPLAYS = {"display.none"}
_UNSUPPORTED_DISPLAYS = {
    "display.data_window",
    "display.price_scale",
    "display.status_line",
}


@dataclass(slots=True)
class BridgeError(ValueError):
    code: str
    message: str
    hint: str | None = None
    data: dict[str, Any] | None = None
    span: dict[str, int] | None = None

    def __str__(self) -> str:
        return self.message

    def diagnostic(self) -> Diagnostic:
        return Diagnostic(
            code=self.code,
            severity="error",
            message=self.message,
            hint=self.hint,
            span=self.span,
            data=dict(self.data or {}),
        )


@lru_cache(maxsize=1)
def _engine_version() -> str:
    # Distribution metadata cannot change under a running sidecar; the lookup
    # scans site-packages and took ~5 ms, twice per request.
    try:
        value = importlib_metadata.version(ENGINE_PACKAGE)
    except importlib_metadata.PackageNotFoundError:
        return UNKNOWN_SOURCE_VERSION
    return str(value or UNKNOWN_SOURCE_VERSION)


def _load_engine() -> Any:
    return importlib.import_module(ENGINE_MODULE)


def _engine_contract() -> tuple[Any, str]:
    engine = _load_engine()
    version = _engine_version()
    if version not in {EXPECTED_ENGINE_VERSION, INCREMENTAL_ENGINE_VERSION, UNKNOWN_SOURCE_VERSION}:
        raise RuntimeError(
            f"{PLUGIN_PACKAGE} requires {ENGINE_PACKAGE} "
            f"{EXPECTED_ENGINE_VERSION}, found {version}"
        )
    expected = {
        "ANALYSIS_SCHEMA_VERSION": PINE_ANALYSIS_SCHEMA_VERSION,
        "RUNTIME_SCHEMA_VERSION": PINE_RUNTIME_SCHEMA_VERSION,
        "RENDER_METADATA_VERSION": PINE_RENDER_METADATA_VERSION,
        "REALTIME_SESSION_SCHEMA_VERSION": 1,
        "RUNTIME_CHANGES_SCHEMA_VERSION": 4,
    }
    drift = [
        f"{name}={getattr(engine, name, None)!r} (expected {value})"
        for name, value in expected.items()
        if getattr(engine, name, None) != value
    ]
    if drift:
        raise RuntimeError("pine-compat-runtime schema mismatch: " + ", ".join(drift))
    if any(not callable(getattr(engine, name, None)) for name in (
        "analyze_script", "run_script", "create_realtime_session",
    )):
        raise RuntimeError("pine-compat-runtime is missing its public execution API")
    return engine, version


def _descriptor() -> RuntimeDescriptor:
    _engine, version = _engine_contract()
    starter = (
        '//@version=6\nindicator("My Indicator", overlay=true)\n\n'
        'length = input.int(20, "Length", minval=1)\n'
        'ma = ta.sma(close, length)\nplot(ma, "MA", color=color.orange)\n'
    )
    chart_context = {
        "symbolFeatures": sorted(_HOST_CHART_SYMBOL_FEATURES),
        "timeframeFeatures": sorted(_HOST_CHART_TIMEFRAME_FEATURES),
    }
    return RuntimeDescriptor(
        id=RUNTIME_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        package=PLUGIN_PACKAGE,
        languages=(
            LanguageDescriptor(
                id="pine",
                name="Pine Script",
                extensions=(".pine",),
                aliases=("pine", "pinescript"),
            ),
        ),
        features=(
            FEATURE_SOURCE_ANALYSIS_V1,
            FEATURE_BATCH_EXECUTION_V1,
            FEATURE_RENDER_LINE_SERIES_V1,
            FEATURE_RENDER_HISTOGRAM_SERIES_V1,
            FEATURE_RENDER_STRUCTURED_OUTPUT_V1,
            FEATURE_RENDER_NATIVE_SCENE_V1,
            FEATURE_RENDER_OUTPUT_PATCH_V1,
            FEATURE_BATCH_BARS_PATCH_V1,
            FEATURE_STREAM_RELEASE_V1,
        ),
        required_host_features=(
            FEATURE_BATCH_EXECUTION_V1,
            FEATURE_RENDER_LINE_SERIES_V1,
            FEATURE_RENDER_HISTOGRAM_SERIES_V1,
            FEATURE_RENDER_STRUCTURED_OUTPUT_V1,
            FEATURE_RENDER_NATIVE_SCENE_V1,
        ),
        meta={
            "engine": ENGINE_PACKAGE,
            "engineVersion": version,
            "expectedEngineVersion": EXPECTED_ENGINE_VERSION,
            "engineVersionVerified": version == EXPECTED_ENGINE_VERSION,
            "analysisSchemaVersion": PINE_ANALYSIS_SCHEMA_VERSION,
            "runtimeSchemaVersion": PINE_RUNTIME_SCHEMA_VERSION,
            "renderMetadataVersion": PINE_RENDER_METADATA_VERSION,
            "executorBoundary": "sidecar-inline",
            "sourceSnapshot": False,
            "closedBarsOnly": False,
            "formingBar": True,
            "incremental": True,
            "sessionTransport": "executeBatch-negotiated-patches",
            "outputUpdateSchema": "render.update-range/1",
            "nativeResultMaterialization": "full",
            "sessionCapacity": 8,
            "historyPlanning": "host-range-warmup",
            "hostCapabilities": {"chartContext": chart_context},
            "renderCoverage": [
                "plot.line",
                "plot.histogram",
                "plot.columns",
                "plotshape.supported-subset",
                "hline",
                "fill",
                "bgcolor",
                "barcolor",
                "alert",
                "native-line-label-box-curved-polyline-linefill-table-scene",
                "plotchar-plotarrow-plotbar-plotcandle-gradient-fill",
            ],
            "unsupportedRenderKinds": list(_UNMAPPABLE_OUTPUT_KEYS),
            "drawingProjection": "chart-native-objects/1",
            "ui": {
                "languages": {
                    "pine": {
                        "monacoLanguage": "pine",
                        "starterSource": starter,
                    }
                }
            },
        },
    )


def pine_chart_symbol(context: Any) -> str | None:
    exchange = str(context.exchange or "").strip().upper()
    symbol = str(context.symbol or "").strip().upper()
    market_type = str(context.market_type or "").strip().lower()
    if (
        not exchange
        or not symbol
        or exchange == "UNKNOWN"
        or symbol == "UNKNOWN"
        or not _PINE_CONTEXT_TOKEN_RE.fullmatch(exchange)
        or not _PINE_CONTEXT_TOKEN_RE.fullmatch(symbol)
    ):
        return None
    if market_type == "spot":
        ticker = symbol
    elif market_type in {"futures", "swap", "usdm"}:
        if exchange == "BINANCE":
            ticker = symbol if symbol.endswith(".P") else f"{symbol}.P"
        elif symbol.endswith(("-SWAP", "-PERP", ".P")):
            ticker = symbol
        else:
            return None
    else:
        return None
    return f"{exchange}:{ticker}"


def pine_chart_timeframe(context: Any) -> str | None:
    value = str(context.interval or "").strip()
    if "~" in value:
        if not re.fullmatch(r"[1-9]\d*[mhd]~a1~\d+|[1-9]\d*[dwM]~c1~(?:UTC|Asia/Shanghai|America/New_York)", value):
            return None
        value = value.split("~", 1)[0]
    match = _CANDLESCOPE_INTERVAL_RE.fullmatch(value)
    if not match:
        return None
    multiplier = int(match.group(1))
    unit = match.group(2)
    if multiplier <= 0:
        return None
    if unit == "s":
        return f"{multiplier}S" if multiplier in _PINE_SECONDS_MULTIPLIERS else None
    if unit == "m":
        return str(multiplier) if multiplier <= 1440 else None
    if unit == "h":
        minutes = multiplier * 60
        return str(minutes) if minutes <= 1440 else None
    limit, suffix = {"d": (365, "D"), "w": (52, "W"), "M": (12, "M")}[unit]
    if multiplier > limit:
        return None
    return suffix if multiplier == 1 else f"{multiplier}{suffix}"


def _host_bindings(context: Any) -> dict[str, str | None]:
    return {
        "chartSymbol": pine_chart_symbol(context),
        "chartTimeframe": pine_chart_timeframe(context),
    }


def _span(value: Any) -> dict[str, int] | None:
    if not isinstance(value, Mapping):
        return None
    result = {
        key: item
        for key, item in value.items()
        if key in {"line", "column", "endLine", "endColumn"}
        and isinstance(item, int)
        and not isinstance(item, bool)
    }
    return result or None


def _native_diagnostic(value: Any) -> Diagnostic:
    item = value if isinstance(value, Mapping) else {}
    severity = str(item.get("severity") or "error").lower()
    if severity not in {"error", "warning", "info"}:
        severity = "error"
    return Diagnostic(
        code=str(item.get("code") or "PINE_ANALYSIS_ERROR"),
        severity=severity,
        message=str(item.get("message") or "Pine analysis failed."),
        hint=(str(item["hint"]) if item.get("hint") else None),
        span=_span(item.get("span")),
    )


def _feature_is_host_blocked(
    feature: str,
    *,
    chart_symbol: str | None,
    chart_timeframe: str | None,
    chart_metadata=None,
    bar_calendars=None,
) -> bool:
    normalized = feature.strip().lower()
    if normalized in _HOST_CHART_GRID_FEATURES:
        return False
    if normalized.startswith("chart.point."):
        return False
    if normalized in {"request.security", "request.security_lower_tf", "request.currency_rate"}:
        return False
    if normalized in _HOST_CHART_SYMBOL_FEATURES and chart_symbol is not None:
        return False
    if normalized in _HOST_CHART_TIMEFRAME_FEATURES and chart_timeframe is not None:
        return False
    return normalized in _HOST_BLOCKED_EXACT or any(
        normalized == prefix.rstrip(".") or normalized.startswith(prefix)
        for prefix in _HOST_BLOCKED_PREFIXES
    )


@lru_cache(maxsize=64)
def _native_analysis(engine, source: str, libraries=()) -> dict[str, Any]:
    kwargs = {"library_sources": dict(libraries)} if libraries else {}
    raw = engine.analyze_script(source, **kwargs)
    if not isinstance(raw, Mapping):
        raise BridgeError("PINE_ANALYSIS_OUTPUT_INVALID", "Pine analysis must return an object.")
    analysis = dict(raw)
    if analysis.get("executable") and callable(getattr(engine, "compile_script", None)):
        program = engine.compile_script(source, **kwargs)
        analysis["hostRequirements"] = program.host_requirements()
        analysis["calculationBarsCount"] = getattr(program, "calculation_bars_count", None)
        analysis["executionWindowAvailable"] = hasattr(program, "calculation_bars_count")
    return analysis


def _grid_calendars(supplied: Mapping[str, Any], bindings: Mapping[str, Any], boundary: Mapping[str, Any],
                    explicit: Any = None) -> dict[str, Any]:
    """Hand the chart's frozen windows to the runtime as its symbol's bar calendar.

    The registered symbol keeps its other requested timeframes on the closes
    the runtime gave them before. A request of the chart's own timeframe under
    another spelling (``D`` on a ``1D`` chart) must open on the chart's windows.
    """
    symbol, timeframe = bindings["chartSymbol"], bindings["chartTimeframe"]
    grids = {f"{symbol}:{timeframe}": dict(boundary)}
    for key, rows in supplied.items():
        if key.startswith("$"):
            continue
        requested_symbol, requested_timeframe = bar_grids.split_key(key)
        if requested_symbol != symbol or bar_grids.same_timeframe(requested_timeframe, timeframe) or not rows:
            continue
        try:
            grids[key] = bar_grids.nominal_windows(requested_timeframe, [int(row["time"]) for row in rows])
        except ValueError as exc:
            code, _, message = str(exc).partition(": ")
            raise BridgeError(code, message) from exc
    try:
        calendars = bar_grids.calendars(grids, explicit or None)
    except ValueError as exc:
        code, _, message = str(exc).partition(": ")
        raise BridgeError(code, message) from exc
    return {**supplied, "$barCalendars": calendars}


def _analyze_native(source: str, context: Any, options=None) -> tuple[dict[str, Any], tuple[Diagnostic, ...]]:
    engine, _version = _engine_contract()
    if "~" in str(context.interval) and not bar_grids.supported(engine):
        raise BridgeError("PINE_HOST_CAPABILITY_UNSUPPORTED", "This candle grid requires a runtime with host bar calendars.")
    options = normalize_indicator_options(options or {})
    supplied = host_inputs(options.get("pineHost"))
    try:
        libraries = library_sources(options)
    except (TypeError, ValueError) as exc:
        if str(exc).startswith("PINE_HOST_"):
            code, _, message = str(exc).partition(": ")
            raise BridgeError(code, message) from exc
        raise
    analysis = dict(_native_analysis(engine, source, libraries))
    if analysis.get("schemaVersion") != PINE_ANALYSIS_SCHEMA_VERSION:
        raise BridgeError(
            "PINE_SCHEMA_MISMATCH",
            "pine-compat-runtime analysis schema is incompatible with this plugin.",
            hint=(
                f"Expected {PINE_ANALYSIS_SCHEMA_VERSION}; "
                f"received {analysis.get('schemaVersion')!r}."
            ),
        )
    diagnostics = [_native_diagnostic(item) for item in analysis.get("diagnostics") or []]
    compatibility = analysis.get("compatibility")
    compatibility = compatibility if isinstance(compatibility, Mapping) else {}
    unsupported = [
        item
        for item in compatibility.get("unsupported") or []
        if isinstance(item, Mapping)
    ]
    if unsupported:
        features = sorted({str(item.get("feature") or "unknown") for item in unsupported})
        first = unsupported[0]
        diagnostics.append(
            Diagnostic(
                code="PINE_UNSUPPORTED_FEATURE",
                severity="error",
                message=f"pine-compat-runtime does not support: {', '.join(features)}",
                hint=str(first.get("reason") or "Rewrite the script or use a supported feature."),
                span=_span(first.get("span")),
                data={"unsupportedFeatures": features},
            )
        )
    bindings = _host_bindings(context)
    supported = [
        item for item in compatibility.get("supported") or [] if isinstance(item, Mapping)
    ]
    blocked = [
        item
        for item in supported
        if _feature_is_host_blocked(
            str(item.get("feature") or ""),
            chart_symbol=bindings["chartSymbol"],
            chart_timeframe=bindings["chartTimeframe"],
            chart_metadata=supplied.get("chartMetadata"),
            bar_calendars=supplied.get("barCalendars"),
        )
    ]
    if blocked:
        features = sorted({str(item.get("feature") or "unknown") for item in blocked})
        diagnostics.append(
            Diagnostic(
                code="PINE_HOST_CAPABILITY_UNSUPPORTED",
                severity="error",
                message=f"CandleScope Pine protocol v1 does not host: {', '.join(features)}",
                hint=(
                    "The adapter supports indicator batches and realtime sessions; "
                    "Supply requested data and versioned library sources through the host; unsupported execution contexts remain disabled."
                ),
                span=_span(blocked[0].get("span")),
                data={"blockedFeatures": features},
            )
        )
    if not bool(analysis.get("executable")) and not any(
        item.severity == "error" for item in diagnostics
    ):
        diagnostics.append(
            Diagnostic(
                code="PINE_NOT_EXECUTABLE",
                severity="error",
                message="Pine analysis did not produce an executable indicator.",
            )
        )
    return analysis, tuple(diagnostics)


def _reused_prefix(bars: tuple[Any, ...], previous: tuple[Any, ...] | None) -> tuple[int, int]:
    """Return (start, count): ``bars`` begins with ``previous[start:start + count]``.

    Only the very Bar objects of the previous window count: Bars are
    immutable, so a corrected bar is always normalized again.
    """
    if not previous or not bars:
        return 0, 0
    start = bisect_left(previous, bars[0].time, key=attrgetter("time"))
    if start >= len(previous) or previous[start] is not bars[0]:
        return 0, 0
    count = min(len(bars), len(previous) - start)
    changed = next(itertools.compress(itertools.count(), map(is_not, bars, previous[start:start + count])), count)
    # A formerly final forming bar is validated again where it is no longer last.
    if changed == len(previous) - start and changed < len(bars) and not bars[changed - 1].is_closed:
        changed -= 1
    return start, changed


def _normalize_bars(
    request: ExecuteBatchRequest,
    previous: tuple[tuple[Any, ...], list[dict[str, float | int]], list[int]] | None = None,
    *, prefix_capture: list[RetainedInputPrefix] | None = None,
) -> tuple[list[dict[str, float | int]], list[int]]:
    """Validate and convert bars; ``previous`` is an earlier (bars, result) to reuse."""
    chart = request.options.get("chartInput")
    if chart is not None:
        from dataclasses import replace
        if (not isinstance(chart, Mapping) or chart.get("contract") != "candlescope.chart-indicator-input/1"
                or not isinstance(chart.get("sourceTimes"), list) or not isinstance(chart.get("closed"), list)
                or len(chart["sourceTimes"]) != len(request.bars) or len(chart["closed"]) != len(request.bars)
                or any(type(value) is not int or value < 0 or value >= 10_000_000_000 for value in chart["sourceTimes"])
                or any(type(value) is not bool for value in chart["closed"])
                or any(a > b for a, b in zip(chart["sourceTimes"], chart["sourceTimes"][1:]))
                or any(bar.is_closed != flag for bar, flag in zip(request.bars, chart["closed"]))):
            raise BridgeError("PINE_INVALID_INPUT", "Invalid ordered chart clock/finality contract")
        options = {key: value for key, value in request.options.items() if key != "chartInput"}
        rows, host_times = _normalize_bars(replace(request, options=options,
            bars=tuple(replace(bar, is_closed=True) for bar in request.bars)))
        for row, clock in zip(rows, chart["sourceTimes"]):
            row["time"] = clock * 1000
        return rows, host_times
    if len(request.bars) > MAX_BARS:
        raise BridgeError(
            "PINE_INPUT_LIMIT_EXCEEDED",
            f"Too many Pine bars: {len(request.bars)} > {MAX_BARS}",
        )
    start, keep = _reused_prefix(request.bars, previous[0] if previous is not None else None)
    if prefix_capture is not None and previous is not None and keep:
        prefix_capture.append(RetainedInputPrefix(previous[1], start, keep))
    # Reused rows passed every check below at the same window position.
    runtime_bars: list[dict[str, float | int]] = previous[1][start:start + keep] if keep else []
    host_times: list[int] = previous[2][start:start + keep] if keep else []
    previous_runtime_time: int | None = runtime_bars[-1]["time"] if runtime_bars else None
    for index, bar in enumerate(request.bars[keep:], keep):
        if not bar.is_closed and index != len(request.bars) - 1:
            raise BridgeError(
                "PINE_CLOSED_BARS_REQUIRED",
                f"Only the final Pine bar may be forming (index {index}).",
                hint="Supply confirmed history followed by at most one forming bar.",
            )
        timestamp = bar.time
        if timestamp <= 0:
            raise BridgeError("PINE_INVALID_INPUT", f"OHLCV bar {index} has non-positive time")
        if timestamp < 100_000_000_000:
            host_time = timestamp
            runtime_time = timestamp * 1000
        else:
            if timestamp >= 10_000_000_000_000 or timestamp % 1000 != 0:
                raise BridgeError(
                    "PINE_INVALID_INPUT",
                    f"OHLCV bar {index} must use whole seconds or milliseconds",
                )
            runtime_time = timestamp
            host_time = timestamp // 1000
        if previous_runtime_time is not None and runtime_time <= previous_runtime_time:
            relation = "duplicate" if runtime_time == previous_runtime_time else "unsorted"
            raise BridgeError(
                "PINE_INVALID_INPUT",
                f"OHLCV bar times must be strictly increasing ({relation} at index {index})",
            )
        if bar.high < max(bar.open, bar.low, bar.close):
            raise BridgeError("PINE_INVALID_INPUT", f"OHLCV bar {index} has an invalid high")
        if bar.low > min(bar.open, bar.high, bar.close):
            raise BridgeError("PINE_INVALID_INPUT", f"OHLCV bar {index} has an invalid low")
        if bar.volume < 0:
            raise BridgeError("PINE_INVALID_INPUT", f"OHLCV bar {index} has negative volume")
        previous_runtime_time = runtime_time
        host_times.append(host_time)
        runtime_bars.append(
            {
                "time": runtime_time,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
            }
        )
    return runtime_bars, host_times


def _normalize_overrides(params: Mapping[str, Any], analysis: Mapping[str, Any]) -> dict[int, Any]:
    inputs = {
        int(item["callSiteId"]): item
        for item in analysis.get("inputs") or []
        if isinstance(item, Mapping) and isinstance(item.get("callSiteId"), int)
    }
    overrides: dict[int, Any] = {}
    for raw_key, value in params.items():
        try:
            key = int(raw_key)
        except (TypeError, ValueError) as exc:
            raise BridgeError(
                "PINE_INVALID_PARAMS",
                f"Pine parameter key {raw_key!r} is not an input callSiteId integer",
            ) from exc
        if key < 0 or raw_key.strip() != str(key):
            raise BridgeError(
                "PINE_INVALID_PARAMS",
                f"Pine parameter key {raw_key!r} is not a canonical input callSiteId",
            )
        if key not in inputs:
            raise BridgeError(
                "PINE_INVALID_PARAMS",
                f"Pine parameter {key} does not match an input in this script",
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise BridgeError("PINE_INVALID_PARAMS", f"Pine parameter {key} must be finite")
        if not isinstance(value, (str, int, float, bool)):
            raise BridgeError(
                "PINE_INVALID_PARAMS",
                f"Pine parameter {key} must be a string, number, or boolean",
            )
        spec = inputs[key]
        name = str(spec.get("name") or "input")
        if name in {"input.int", "input.time"} and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            raise BridgeError("PINE_INVALID_PARAMS", f"Pine parameter {key} must be an integer")
        if name in {"input.float", "input.price"} and (
            isinstance(value, bool) or not isinstance(value, (int, float))
        ):
            raise BridgeError("PINE_INVALID_PARAMS", f"Pine parameter {key} must be numeric")
        if name == "input.bool" and not isinstance(value, bool):
            raise BridgeError("PINE_INVALID_PARAMS", f"Pine parameter {key} must be boolean")
        if name == "input.color" and (
            isinstance(value, bool) or not isinstance(value, (int, str))
        ):
            raise BridgeError(
                "PINE_INVALID_PARAMS",
                f"Pine parameter {key} must be a color integer or string",
            )
        if name == "input.color" and isinstance(value, int) and not 0 <= value <= 0xFFFFFFFF:
            raise BridgeError(
                "PINE_INVALID_PARAMS",
                f"Pine parameter {key} color integer must fit in u32",
            )
        if name == "input.source" and (not isinstance(value, str) or value not in SOURCE_FIELDS):
            raise BridgeError(
                "PINE_INVALID_PARAMS",
                f"Pine parameter {key} must select a supported OHLCV source",
            )
        if name in {
            "input.string",
            "input.symbol",
            "input.timeframe",
            "input.session",
            "input.text_area",
        } and not isinstance(value, str):
            raise BridgeError("PINE_INVALID_PARAMS", f"Pine parameter {key} must be a string")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            minimum = spec.get("min")
            maximum = spec.get("max")
            if isinstance(minimum, (int, float)) and value < minimum:
                raise BridgeError(
                    "PINE_INVALID_PARAMS", f"Pine parameter {key} is below its minimum"
                )
            if isinstance(maximum, (int, float)) and value > maximum:
                raise BridgeError(
                    "PINE_INVALID_PARAMS", f"Pine parameter {key} is above its maximum"
                )
        options = spec.get("options")
        if isinstance(options, list) and options and value not in options:
            raise BridgeError(
                "PINE_INVALID_PARAMS", f"Pine parameter {key} is not one of its options"
            )
        overrides[key] = value
    return overrides


_DECLARATION_TOKEN_RE = re.compile(
    r"(?P<comment>//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z))"
    r"""|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|[A-Za-z_]\w*|\S"""
)


def _infer_pane(source: str, render_hints: Mapping[str, Any] | None) -> str:
    target = str((render_hints or {}).get("paneTarget") or "").strip().lower()
    if target in {"main", "overlay"}:
        return "main"
    if target in {"separate", "pane", "indicator"}:
        return "separate"
    tokens = (
        match[0].lower() for match in _DECLARATION_TOKEN_RE.finditer(source)
        if match.lastgroup != "comment"
    )
    previous = ""
    for token in tokens:
        if token == "(" and previous in {"indicator", "strategy"}:
            break
        previous = token
    else:
        return "separate"

    depth = 0
    argument: list[str] = []
    overlay = False
    for token in tokens:
        if depth == 0 and token in {",", ")"}:
            overlay = overlay or argument[:3] == ["overlay", "=", "true"]
            if token == ")":
                return "main" if overlay else "separate"
            argument.clear()
        else:
            if depth == 0:
                argument.append(token)
            if token in {"(", "["}:
                depth += 1
            elif token in {")", "]"}:
                depth -= 1
    return "separate"


def _css_color(value: Any, fallback: str) -> str:
    if isinstance(value, str) and value:
        return value
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return fallback
    has_alpha_flag = bool(value & (1 << 32))
    payload = value & 0xFFFFFFFF
    if not has_alpha_flag and payload <= 0xFFFFFF:
        return f"#{payload:06x}"
    red = (payload >> 24) & 0xFF
    green = (payload >> 16) & 0xFF
    blue = (payload >> 8) & 0xFF
    alpha = (payload & 0xFF) / 255
    return f"rgba({red},{green},{blue},{alpha:.3f})"


def _value_at(values: Any, index: int) -> Any:
    return values[index] if isinstance(values, list) and index < len(values) else None


def _visible_source_index(index: int, total: int, show_last: int | None) -> bool:
    return show_last is None or index >= max(total - show_last, 0)


def _target_time(host_times: list[int], index: int, offset: int) -> int | None:
    target = index + offset
    return host_times[target] if 0 <= target < len(host_times) else None


def _render_settings(item: Mapping[str, Any], *, base_pane: str, fallback_title: str) -> dict[str, Any]:
    offset = item.get("offset", 0)
    show_last = item.get("showLast")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", f"{fallback_title} has invalid offset")
    if show_last is not None and (
        isinstance(show_last, bool) or not isinstance(show_last, int) or show_last < 0
    ):
        raise BridgeError(
            "PINE_RUNTIME_OUTPUT_INVALID", f"{fallback_title} has invalid show_last"
        )
    display = str(item.get("display") or "display.all").lower()
    if display in _UNSUPPORTED_DISPLAYS or display not in _PANE_DISPLAYS | _HIDDEN_DISPLAYS:
        raise BridgeError(
            "PINE_HOST_DISPLAY_UNSUPPORTED",
            f"CandleScope cannot faithfully host Pine display mode {display!r}",
        )
    force_overlay = item.get("forceOverlay", False)
    if not isinstance(force_overlay, bool):
        raise BridgeError(
            "PINE_RUNTIME_OUTPUT_INVALID", f"{fallback_title} has invalid force_overlay"
        )
    title = item.get("title")
    if title in {None, ""}:
        title = fallback_title
    if not isinstance(title, str):
        raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", f"{fallback_title} has invalid title")
    return {
        "offset": offset,
        "showLast": show_last,
        "paneVisible": display in _PANE_DISPLAYS,
        "pane": "main" if force_overlay else base_pane,
        "title": title,
    }


def _is_active(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return math.isfinite(float(value)) and float(value) != 0.0
    return bool(value)


def _marker_position(value: Any) -> str | None:
    normalized = str(value or "abovebar").lower().removeprefix("location.")
    if normalized in {"belowbar", "bottom"}:
        return "below"
    if normalized in {"abovebar", "top"}:
        return "above"
    return None


def _marker_size(value: Any) -> str | None:
    return {
        "tiny": "tiny",
        "small": "small",
        "normal": "normal",
        "large": "large",
        "huge": "huge",
        "auto": "auto",
    }.get(str(value or "size.auto").lower().removeprefix("size."))


def _pine_line_style(value: Any) -> int:
    normalized = str(value or "hline.style_solid").lower()
    styles = {
        "hline.style_solid": 0,
        "hline.style_dotted": 1,
        "hline.style_dashed": 2,
    }
    if normalized not in styles:
        raise BridgeError(
            "PINE_HOST_RENDER_STYLE_UNSUPPORTED", f"Unsupported hline style: {normalized}"
        )
    return styles[normalized]


def _input_type(name: str) -> str:
    return {
        "input.int": "int",
        "input.float": "float",
        "input.bool": "bool",
        "input.string": "string",
        "input.color": "color",
        "input.source": "source",
        "input.timeframe": "timeframe",
        "input.symbol": "symbol",
        "input.session": "session",
        "input.time": "time",
        "input.price": "float",
        "input.text_area": "string",
    }.get(name, "string")


def _param_schema(analysis: Mapping[str, Any], overrides: Mapping[int, Any]) -> tuple[dict[str, Any], ...]:
    schema: list[dict[str, Any]] = []
    for raw in analysis.get("inputs") or []:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("callSiteId"), int):
            continue
        call_site_id = int(raw["callSiteId"])
        name = str(raw.get("name") or "input")
        title = str(raw.get("title") or f"Input {call_site_id}")
        item: dict[str, Any] = {
            "id": str(call_site_id),
            "key": str(call_site_id),
            "callSiteId": call_site_id,
            "type": _input_type(name),
            "title": title,
            "label": title,
            "pineInput": name,
        }
        for key in ("default", "min", "max", "step", "options"):
            if raw.get(key) is not None:
                item[key] = raw[key]
        if name == "input.source":
            item["options"] = sorted(SOURCE_FIELDS)
        if call_site_id in overrides:
            item["current"] = overrides[call_site_id]
        elif raw.get("default") is not None:
            item["current"] = raw["default"]
        schema.append(item)
    return tuple(schema)


def _series_fields(record: Mapping[str, Any], *, histogram: bool) -> dict[str, Any]:
    """Every series field except its points and per-point color data."""
    color = record.get("color_up") if histogram else record.get("color")
    return {
        "id": str(record["id"]),
        "type": "histogram" if histogram else "line",
        "title": str(record.get("title") or record["id"]),
        "pane": str(record.get("pane") or "separate"),
        "scale": "right",
        "style": {
            "color": color or _PALETTE[0],
            "lineWidth": record.get("linewidth", 1),
            "lineStyle": record.get("linestyle", 0),
        },
    }


def _line_point(point: Mapping[str, Any]) -> LinePoint:
    return LinePoint(time=point["time"], value=point.get("value"), color=point.get("color"))


def _line_series(record: Mapping[str, Any], *, histogram: bool) -> LineSeries:
    fields = _series_fields(record, histogram=histogram)
    style = fields["style"]
    if record.get("colorData"):
        style["colorData"] = record["colorData"]
    return LineSeries(
        id=fields["id"],
        title=fields["title"],
        points=tuple(
            _line_point(point) for point in record.get("data") or [] if isinstance(point, Mapping)
        ),
        pane=fields["pane"],
        scale=fields["scale"],
        style=style,
        series_type=fields["type"],
    )


# Collections in output order, and the per-bar lists an output patch splices.
_COLLECTIONS = ("lines", "histograms", "markers", "hlines", "fills", "bgcolors", "barcolors", "signals")
_PER_BAR_KEYS = {
    "lines": ("data", "colorData"),
    "histograms": ("data", "colorData"),
    "markers": ("data",),
    "fills": ("colorData",),
    "bgcolors": ("regions",),
    "barcolors": ("data",),
}
# Core change-set families: per-bar series, and those also rendered as scene rows.
_SCENE_FAMILIES = frozenset({"plotChar", "plotArrow", "plotBar", "plotCandle"})
_SERIES_FAMILIES = frozenset({"plot", "plotShape", "bgColor", "barColor"}) | _SCENE_FAMILIES
_REVISION_PREFIX = uuid.uuid4().hex[:16]
_REVISIONS = itertools.count(1)


@dataclass(slots=True)
class _Normalized:
    """Normalized records before they become SDK models or an output patch."""

    collections: dict[str, list[dict[str, Any]]]
    scenes: list[dict[str, Any]]
    meta: dict[str, Any]
    # (collection, record id, per-bar key) -> items kept from the previous output.
    keeps: dict[tuple[str, str, str], int]


@dataclass(slots=True)
class _OutputState:
    """The output a patch-accepting host holds for one session."""

    revision: str
    normalized: _Normalized
    core_revision: int
    length: int
    # Inputs a patch may not change (source, pane, history start) and the
    # first and last host time the output covered.
    context: tuple[Any, ...]
    anchor: tuple[int, int] | None


def _item_time(item: Mapping[str, Any]) -> int:
    return item["time"]


def _normalize_output(
    raw_value: Any,
    *,
    source: str,
    host_times: list[int],
    host_bars: list[dict[str, Any]],
    analysis: Mapping[str, Any],
    overrides: Mapping[int, Any],
    render_hints: Mapping[str, Any] | None,
    host_bindings: Mapping[str, str | None],
    start: int = 0,
    previous: _Normalized | None = None,
    scenes: list[dict[str, Any]] | None = None,
) -> tuple[_Normalized, tuple[dict[str, Any], ...], dict[str, Any]]:
    """Normalize native output, resuming per-bar lists from ``previous``.

    With ``previous``, items for source indices below ``start`` are reused and
    only later indices are normalized; ``scenes`` reuses unchanged scenes.
    """
    if not isinstance(raw_value, Mapping):
        raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", "Pine runtime output must be an object")
    raw = dict(raw_value)
    if raw.get("schemaVersion") != PINE_RUNTIME_SCHEMA_VERSION:
        raise BridgeError(
            "PINE_SCHEMA_MISMATCH",
            "pine-compat-runtime execution schema is incompatible with this plugin.",
            hint=(
                f"Expected {PINE_RUNTIME_SCHEMA_VERSION}; "
                f"received {raw.get('schemaVersion')!r}."
            ),
        )
    unsupported = [key for key in _UNMAPPABLE_OUTPUT_KEYS if raw.get(key)]
    if unsupported:
        raise BridgeError(
            "PINE_HOST_OUTPUT_UNSUPPORTED",
            "CandleScope Pine protocol v1 cannot render output collections: "
            + ", ".join(unsupported),
            hint=(
                "Use plot, the supported plotshape subset, hline, fill, bgcolor, "
                "barcolor, or alert."
            ),
            data={"unsupportedOutputCollections": unsupported},
        )
    runtime_diagnostics = [
        item for item in raw.get("diagnostics") or [] if isinstance(item, Mapping)
    ]
    if runtime_diagnostics:
        first = runtime_diagnostics[0]
        raise BridgeError(
            str(first.get("code") or "PINE_RUNTIME_DIAGNOSTIC"),
            str(first.get("message") or "Pine runtime reported a diagnostic"),
            span=_span(first.get("span")),
        )

    pane = _infer_pane(source, render_hints)
    lines: list[dict[str, Any]] = []
    histograms: list[dict[str, Any]] = []
    markers: list[dict[str, Any]] = []
    bgcolors: list[dict[str, Any]] = []
    barcolors: list[dict[str, Any]] = []
    hlines: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []
    signals: list[dict[str, Any]] = []
    keeps: dict[tuple[str, str, str], int] = {}
    earlier = {} if previous is None else {
        (name, record["id"]): record
        for name, records in previous.collections.items()
        for record in records
    }

    def resume(collection: str, record_id: str, key: str, offset: int = 0) -> list[dict[str, Any]]:
        """The previous record's items for source indices below ``start``."""
        record = earlier.get((collection, record_id))
        items = record.get(key) if record is not None else None
        # Target times grow with the source index, so a time cut is an index cut.
        cut = start + offset
        if not items or cut <= 0:
            keep = 0
        elif cut >= len(host_times):
            keep = len(items)
        else:
            keep = bisect_left(items, host_times[cut], key=_item_time)
        keeps[(collection, record_id, key)] = keep
        return items[:keep] if keep else []

    for plot_index, plot_value in enumerate(raw.get("plots") or []):
        if not isinstance(plot_value, Mapping):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", "Pine plot must be an object")
        plot = dict(plot_value)
        plot_id = plot.get("id", plot_index)
        settings = _render_settings(plot, base_pane=pane, fallback_title=f"Plot {plot_id}")
        style = str(plot.get("style") or "plot.style_line").lower()
        histogram = style in {"plot.style_histogram", "plot.style_columns"}
        if style != "plot.style_line" and not histogram:
            raise BridgeError(
                "PINE_HOST_RENDER_STYLE_UNSUPPORTED",
                f"CandleScope cannot faithfully render {style}",
                hint="Protocol v1 supports line, histogram, and columns plots.",
                data={"plotId": plot_id, "plotStyle": style},
            )
        line_width = plot.get("lineWidth", 1)
        if isinstance(line_width, bool) or not isinstance(line_width, int) or line_width <= 0:
            raise BridgeError(
                "PINE_RUNTIME_OUTPUT_INVALID", f"Plot {plot_id} has invalid linewidth"
            )
        hist_base = plot.get("histBase", 0)
        if (
            isinstance(hist_base, bool)
            or not isinstance(hist_base, (int, float))
            or not math.isfinite(float(hist_base))
        ):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", f"Plot {plot_id} has invalid histbase")
        values = plot.get("values") or []
        colors = plot.get("colors") or []
        if not isinstance(values, list) or not isinstance(colors, list):
            raise BridgeError(
                "PINE_RUNTIME_OUTPUT_INVALID", f"Plot {plot_id} values/colors must be arrays"
            )
        record_id = f"pine-plot-{plot_id}"
        collection = "histograms" if histogram else "lines"
        data = resume(collection, record_id, "data", settings["offset"])
        color_data = resume(collection, record_id, "colorData", settings["offset"])
        # The first per-bar color becomes the default for the rest of the plot.
        has_default_color = bool(color_data)
        default_color = color_data[0]["color"] if color_data else _PALETTE[plot_index % len(_PALETTE)]
        for index in range(start, len(values)):
            value = values[index]
            if index >= len(host_times) or not _visible_source_index(
                index, len(host_times), settings["showLast"]
            ):
                continue
            target_time = _target_time(host_times, index, settings["offset"])
            if target_time is None or not (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            ):
                continue
            point: dict[str, Any] = {"time": target_time, "value": value}
            color_value = _value_at(colors, index)
            if color_value is not None:
                point_color = _css_color(color_value, default_color)
                point["color"] = point_color
                color_data.append({"time": target_time, "color": point_color})
                if not has_default_color:
                    default_color = point_color
                    has_default_color = True
            data.append(point)
        record: dict[str, Any] = {
            "id": record_id,
            "title": settings["title"],
            "pane": settings["pane"],
            "data": data,
            "linewidth": line_width,
            "linestyle": 0,
            "base": float(hist_base),
            "trackPrice": bool(plot.get("trackPrice", False)),
            "visible": settings["paneVisible"],
        }
        if color_data:
            record["colorData"] = color_data
            record["per_bar_color"] = True
        if histogram:
            record["color_up"] = default_color
            record["color_down"] = default_color
            histograms.append(record)
        else:
            record["color"] = default_color
            lines.append(record)

    def add_marker_series(item: Mapping[str, Any], index: int) -> None:
        marker_id = item.get("id", index)
        settings = _render_settings(
            item, base_pane=pane, fallback_title=f"plotshape {marker_id}"
        )
        if not settings["paneVisible"]:
            return
        values = item.get("values") or []
        if not isinstance(values, list):
            raise BridgeError(
                "PINE_RUNTIME_OUTPUT_INVALID", f"plotshape {marker_id} values must be an array"
            )
        record_id = f"pine-plotshape-{marker_id}"
        points = resume("markers", record_id, "data", settings["offset"])
        default_color = _PALETTE[(len(lines) + len(histograms) + index) % len(_PALETTE)]
        for value_index in range(start, len(values)):
            value = values[value_index]
            if value_index >= len(host_times) or not _visible_source_index(
                value_index, len(host_times), settings["showLast"]
            ):
                continue
            target_time = _target_time(host_times, value_index, settings["offset"])
            if target_time is None:
                continue
            location_value = _value_at(item.get("locations"), value_index)
            absolute = str(location_value or "").lower().endswith("absolute")
            active = (
                value is not None
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
                if absolute
                else _is_active(value)
            )
            if not active:
                continue
            shape = str(
                _value_at(item.get("styles"), value_index) or "shape.xcross"
            ).lower().removeprefix("shape.")
            shape_map = {
                "circle": "circle",
                "square": "square",
                "triangleup": "arrowUp",
                "triangledown": "arrowDown",
                "arrowup": "arrowUp",
                "arrowdown": "arrowDown",
            }
            if shape not in shape_map:
                raise BridgeError(
                    "PINE_HOST_RENDER_STYLE_UNSUPPORTED",
                    f"CandleScope cannot faithfully render plotshape style {shape!r}",
                    data={"markerId": marker_id, "markerStyle": shape},
                )
            position = "atPrice" if absolute else _marker_position(location_value)
            if position is None:
                raise BridgeError(
                    "PINE_HOST_RENDER_STYLE_UNSUPPORTED",
                    f"CandleScope cannot faithfully render plotshape location {location_value!r}",
                    data={"markerId": marker_id},
                )
            point_color = _css_color(
                _value_at(item.get("colors"), value_index), default_color
            )
            text = str(_value_at(item.get("texts"), value_index) or "")
            text_color = _value_at(item.get("textColors"), value_index)
            if text and text_color is not None and _css_color(text_color, point_color) != point_color:
                raise BridgeError(
                    "PINE_HOST_RENDER_STYLE_UNSUPPORTED",
                    "CandleScope markers cannot use a text color different from the shape color",
                    data={"markerId": marker_id},
                )
            size = _marker_size(_value_at(item.get("sizes"), value_index))
            if size is None:
                raise BridgeError(
                    "PINE_HOST_RENDER_STYLE_UNSUPPORTED",
                    f"CandleScope cannot render plotshape size at index {value_index}",
                )
            point = {
                "time": target_time,
                "shape": shape_map[shape],
                "color": point_color,
                "text": text,
                "position": position,
                "size": size,
                "pane": settings["pane"],
            }
            if absolute and isinstance(value, (int, float)) and not isinstance(value, bool):
                point["value"] = value
            points.append(point)
        if points:
            first = points[0]
            markers.append(
                {
                    "id": record_id,
                    "title": settings["title"],
                    "shape": first["shape"],
                    "color": first["color"],
                    "text": first["text"],
                    "position": first["position"],
                    "size": first["size"],
                    "pane": settings["pane"],
                    "data": points,
                }
            )

    for index, item in enumerate(raw.get("plotShapes") or []):
        if not isinstance(item, Mapping):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", "Pine plotshape must be an object")
        add_marker_series(item, index)

    for index, item in enumerate(raw.get("bgColors") or []):
        if not isinstance(item, Mapping):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", "Pine bgcolor must be an object")
        item_id = item.get("id", index)
        settings = _render_settings(item, base_pane=pane, fallback_title=f"Background {item_id}")
        if not settings["paneVisible"]:
            continue
        record_id = f"pine-bgcolor-{item_id}"
        regions = resume("bgcolors", record_id, "regions", settings["offset"])
        values = item.get("values") or []
        for value_index in range(start, len(values)):
            value = values[value_index]
            if value_index >= len(host_times) or value is None or not _visible_source_index(
                value_index, len(host_times), settings["showLast"]
            ):
                continue
            target = _target_time(host_times, value_index, settings["offset"])
            if target is not None:
                regions.append(
                    {"time": target, "color": _css_color(value, "rgba(59,130,246,0.1)")}
                )
        if regions:
            bgcolors.append(
                {
                    "id": record_id,
                    "title": settings["title"],
                    "color": regions[0]["color"],
                    "pane": settings["pane"],
                    "regions": regions,
                }
            )

    for index, item in enumerate(raw.get("barColors") or []):
        if not isinstance(item, Mapping):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", "Pine barcolor must be an object")
        item_id = item.get("id", index)
        settings = _render_settings(item, base_pane="main", fallback_title=f"Bars {item_id}")
        if not settings["paneVisible"]:
            continue
        record_id = f"pine-barcolor-{item_id}"
        data = resume("barcolors", record_id, "data", settings["offset"])
        values = item.get("values") or []
        for value_index in range(start, len(values)):
            value = values[value_index]
            if value_index >= len(host_times) or value is None or not _visible_source_index(
                value_index, len(host_times), settings["showLast"]
            ):
                continue
            target = _target_time(host_times, value_index, settings["offset"])
            if target is not None:
                data.append({"time": target, "color": _css_color(value, "#787b86")})
        if data:
            barcolors.append(
                {"id": record_id, "title": settings["title"], "data": data}
            )

    raw_hlines: dict[Any, dict[str, Any]] = {}
    for index, item in enumerate(raw.get("hlines") or []):
        if not isinstance(item, Mapping):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", "Pine hline must be an object")
        item_id = item.get("id", index)
        price = item.get("price")
        if (
            isinstance(price, bool)
            or not isinstance(price, (int, float))
            or not math.isfinite(float(price))
        ):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", f"HLine {item_id} has invalid price")
        settings = _render_settings(item, base_pane=pane, fallback_title=f"HLine {item_id}")
        raw_hlines[item_id] = {**item, "_settings": settings}
        if settings["paneVisible"]:
            hlines.append(
                {
                    "id": f"pine-hline-{item_id}",
                    "price": price,
                    "title": settings["title"],
                    "color": _css_color(item.get("color"), "#787b86"),
                    "linestyle": _pine_line_style(item.get("lineStyle")),
                    "linewidth": int(item.get("lineWidth", 1)),
                    "pane": settings["pane"],
                }
            )

    hidden_hlines: set[Any] = set()
    for index, item in enumerate(raw.get("fills") or []):
        if not isinstance(item, Mapping):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", "Pine fill must be an object")
        if item.get("gradient"):
            continue
        item_id = item.get("id", index)
        settings = _render_settings(item, base_pane=pane, fallback_title=f"Fill {item_id}")
        if not settings["paneVisible"]:
            continue
        first_id = item.get("firstId")
        second_id = item.get("secondId")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (first_id, second_id)):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", f"Fill {item_id} has invalid endpoints")
        endpoint_ids: list[str] = []
        for endpoint, is_hline in (
            (first_id, bool(item.get("firstIsHLine", first_id in raw_hlines))),
            (second_id, bool(item.get("secondIsHLine", second_id in raw_hlines))),
        ):
            if is_hline:
                source_hline = raw_hlines.get(endpoint)
                if source_hline is None:
                    raise BridgeError(
                        "PINE_RUNTIME_OUTPUT_INVALID", f"Fill {item_id} references missing hline"
                    )
                local_id = f"pine-hline-fill-{endpoint}"
                endpoint_ids.append(local_id)
                if endpoint not in hidden_hlines:
                    lines.append(
                        {
                            "id": local_id,
                            "title": f"Fill endpoint {endpoint}",
                            "color": "rgba(0,0,0,0)",
                            "linewidth": 1,
                            "linestyle": 0,
                            "pane": settings["pane"],
                            "visible": False,
                            "data": resume("lines", local_id, "data") + [
                                {"time": timestamp, "value": source_hline["price"]}
                                for timestamp in host_times[start:]
                            ],
                        }
                    )
                    hidden_hlines.add(endpoint)
            else:
                local_id = f"pine-plot-{endpoint}"
                if not any(record.get("id") == local_id for record in (*lines, *histograms)):
                    raise BridgeError(
                        "PINE_RUNTIME_OUTPUT_INVALID", f"Fill {item_id} references missing plot"
                    )
                endpoint_ids.append(local_id)
        fill_gaps = item.get("fillGaps", True)
        if not isinstance(fill_gaps, bool):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", f"Fill {item_id} has invalid fillgaps")
        color_values = item.get("colors") or []
        if not isinstance(color_values, list):
            raise BridgeError("PINE_RUNTIME_OUTPUT_INVALID", f"Fill {item_id} colors must be an array")
        record_id = f"pine-fill-{item_id}"
        color_data = resume("fills", record_id, "colorData")
        prior = earlier.get(("fills", record_id))
        prior_colors = prior.get("colorData", []) if prior is not None else []
        replaced_times = {
            point["time"] for point in prior_colors[len(color_data):]
            if point["color"] != "transparent"
        }
        # The first fill color becomes the fallback for the rest of the fill.
        default_color = "rgba(59,130,246,0.12)"
        fallback_color = next((point["color"] for point in color_data if point["color"] != "transparent"), None)
        for value_index in range(start, len(color_values)):
            value = color_values[value_index]
            if value_index >= len(host_times) or not _visible_source_index(
                value_index, len(host_times), settings["showLast"]
            ):
                continue
            timestamp = host_times[value_index]
            if value is None:
                # Only a patch can clear a fill color sent for this bar.
                if timestamp in replaced_times:
                    color_data.append({"time": timestamp, "color": "transparent"})
                continue
            color = _css_color(value, fallback_color or default_color)
            if fallback_color is None:
                fallback_color = color
            color_data.append({"time": timestamp, "color": color})
        if color_values and fallback_color is None:
            continue
        fill = {
            "id": record_id,
            "plot1_id": endpoint_ids[0],
            "plot2_id": endpoint_ids[1],
            "title": settings["title"],
            "color": fallback_color or default_color,
            "fillGaps": fill_gaps,
            "pane": settings["pane"],
        }
        if color_data:
            fill["colorData"] = color_data
        fills.append(fill)

    for index, alert in enumerate(raw.get("alerts") or []):
        if not isinstance(alert, Mapping):
            continue
        bar_index = alert.get("barIndex")
        event_time = (
            host_times[bar_index]
            if isinstance(bar_index, int) and 0 <= bar_index < len(host_times)
            else int(alert.get("time") or 0) // 1000
        )
        message = str(alert.get("message") or "Pine alert")
        signals.append(
            {
                "id": f"pine-alert-{alert.get('id', index)}-{index}",
                "name": str(alert.get("source") or "alert"),
                "side": "alert",
                "message": message,
                "pane": pane,
                "data": [
                    {
                        "time": event_time,
                        "side": "alert",
                        "name": "alert",
                        "message": message,
                    }
                ],
            }
        )

    if scenes is None:
        scenes = object_scenes(raw, host_times, pane, lambda item: _render_settings(item, base_pane=pane, fallback_title="Native plot"))

    series_count = sum(
        len(value)
        for value in (lines, histograms, markers, bgcolors, barcolors, hlines, fills, signals)
    )
    point_count = (
        sum(len(item.get("data") or []) for item in (*lines, *histograms, *markers, *barcolors, *signals))
        + sum(len(item.get("regions") or []) for item in bgcolors)
        + len(hlines)
        + len(fills)
        + sum(len(value) for scene in scenes for item in scene["objects"] for value in item["row"].values() if isinstance(value, list))
    )
    if series_count > MAX_OUTPUT_SERIES or point_count > MAX_OUTPUT_POINTS:
        raise BridgeError(
            "PINE_OUTPUT_LIMIT_EXCEEDED",
            (
                f"Pine output exceeds limits: series={series_count}/{MAX_OUTPUT_SERIES}, "
                f"points={point_count}/{MAX_OUTPUT_POINTS}"
            ),
        )
    supported_features = [
        str(item.get("feature"))
        for item in (analysis.get("compatibility") or {}).get("supported", [])
        if isinstance(item, Mapping) and item.get("feature")
    ]
    meta = {
        "engine": ENGINE_PACKAGE,
        "runtimeSchemaVersion": PINE_RUNTIME_SCHEMA_VERSION,
        "analysisSchemaVersion": PINE_ANALYSIS_SCHEMA_VERSION,
        "renderMetadataVersion": raw.get("renderMetadataVersion"),
        "renderMetadata": (
            "pine-native"
            if raw.get("renderMetadataVersion") == PINE_RENDER_METADATA_VERSION
            else "host-defaults"
        ),
        "languageVersion": analysis.get("languageVersion"),
        "closedBarsOnly": True,
        "formingBar": False,
        "incremental": False,
        "pane": pane,
        "supportedFeatures": supported_features,
        "outputSeries": series_count,
        "outputPoints": point_count,
        "hostBindings": dict(host_bindings),
    }
    if scenes:
        meta["drawingProjection"] = "chart-native-objects/1"
        meta["drawingApproximations"] = ["Host fonts, curve interpolation, arrow sizing and gradient interpolation can differ from TradingView"]
    normalized = _Normalized(
        collections={
            "lines": lines,
            "histograms": histograms,
            "markers": markers,
            "hlines": hlines,
            "fills": fills,
            "bgcolors": bgcolors,
            "barcolors": barcolors,
            "signals": signals,
        },
        scenes=scenes,
        meta=meta,
        keeps=keeps,
    )
    return normalized, _param_schema(analysis, overrides), dict(meta)


def _render_output(normalized: _Normalized) -> RenderOutput:
    collections = normalized.collections
    series = tuple(_line_series(item, histogram=False) for item in collections["lines"]) + tuple(
        _line_series(item, histogram=True) for item in collections["histograms"]
    )
    return RenderOutput(
        series=series,
        collections=RenderCollections(
            **{name: tuple(collections[name]) for name in _COLLECTIONS},
            objects={"pineScenes": normalized.scenes} if normalized.scenes else None,
        ),
        meta=normalized.meta,
    )


def _patch_start(
    state: _OutputState,
    changes: tuple[list[Any] | None, int],
    raw: Mapping[str, Any],
    host_times: list[int],
    context: tuple[Any, ...],
) -> tuple[int, bool] | None:
    """First source index to renormalize and whether scenes changed, or None.

    The core's change sets must chain from the revision the host's output was
    built at; anything this bridge does not model forces a full output.
    """
    change_sets, revision = changes
    if change_sets is None or context != state.context or len(host_times) < state.length:
        return None
    if state.anchor is not None and state.anchor != (host_times[0], host_times[state.length - 1]):
        return None
    start, scenes_changed = len(host_times), len(host_times) != state.length
    current = state.core_revision
    for change in change_sets:
        if (
            not isinstance(change, Mapping)
            or change.get("schemaVersion") != 4
            or change.get("baseRevision") != current
            or change.get("retainedFrom") != 0
            or change.get("hlines")
            or change.get("diagnostics")
        ):
            return None
        current = change.get("revision")
        for item in change.get("series") or []:
            if (
                item.get("family") not in _SERIES_FAMILIES
                or item.get("op") not in {"append", "replaceLast"}
                or isinstance(item.get("start"), bool)
                or not isinstance(item.get("start"), int)
            ):
                return None
            start = min(start, item["start"])
            scenes_changed = scenes_changed or item["family"] in _SCENE_FAMILIES
        for item in change.get("fills") or []:
            if (
                item.get("action") not in {"setColors", "setGradient"}
                or isinstance(item.get("start"), bool)
                or not isinstance(item.get("start"), int)
            ):
                return None
            start = min(start, item["start"])
            # Gradient fills render only inside the scenes.
            scenes_changed = scenes_changed or item["action"] == "setGradient"
        # Alerts need nothing here: signals are rebuilt from the full alert list.
        scenes_changed = scenes_changed or bool(change.get("drawings"))
    if current != revision or start > state.length:
        return None
    offsets = [0]
    for family in ("plots", "plotShapes", "bgColors", "barColors", "fills"):
        for item in raw.get(family) or []:
            if not isinstance(item, Mapping) or item.get("showLast") is not None:
                return None
            offset = item.get("offset", 0)
            if isinstance(offset, bool) or not isinstance(offset, int):
                return None
            offsets.append(offset)
            # Gradient fills render plot values inside the scenes.
            scenes_changed = scenes_changed or bool(family == "fills" and item.get("gradient"))
    if len(host_times) > state.length:
        # A positive offset brings unchanged values into range as bars append.
        start = min(start, state.length - max(offsets))
    return max(0, start), scenes_changed


def _record_patches(name: str, before: list[dict[str, Any]], after: list[dict[str, Any]],
                    keeps: Mapping[tuple[str, str, str], int]) -> tuple[RecordPatch, ...] | None:
    """Record patches for one collection, or None when it is unchanged."""
    positions = {record["id"]: index for index, record in enumerate(before)}
    if len(positions) != len(before) or len({record["id"] for record in after}) != len(after):
        raise ValueError("PINE_OUTPUT_PATCH_UNAVAILABLE: duplicate record ids")
    per_bar = _PER_BAR_KEYS.get(name, ())
    changed = len(before) != len(after)
    records = []
    for index, record in enumerate(after):
        position = positions.get(record["id"])
        prior = before[position] if position is not None else None
        if prior is None or prior.keys() != record.keys():
            records.append(RecordPatch(values=record))
            changed = True
            continue
        values = {key: value for key, value in record.items() if key not in per_bar and prior[key] != value}
        splices = []
        for key in per_bar:
            if key in record:
                keep = keeps[(name, record["id"], key)]
                if keep < len(prior[key]) or keep < len(record[key]):
                    splices.append(ListSplice((key,), keep, record[key][keep:]))
        changed = changed or position != index or bool(values) or bool(splices)
        records.append(RecordPatch(base=position, values=values, splices=tuple(splices)))
    return tuple(records) if changed else None


def _output_patch(base: str, previous: _Normalized, current: _Normalized) -> RenderPatch:
    earlier = {
        record["id"]: index
        for index, record in enumerate((*previous.collections["lines"], *previous.collections["histograms"]))
    }
    series = []
    for name, histogram in (("lines", False), ("histograms", True)):
        prior = {record["id"] for record in previous.collections[name]}
        for record in current.collections[name]:
            keep = current.keeps[(name, record["id"], "data")]
            splices = [ListSplice(("data",), keep, tuple(
                _line_point(point).to_wire() for point in record["data"][keep:]))]
            if record.get("colorData"):
                color_keep = current.keeps[(name, record["id"], "colorData")]
                splices.append(ListSplice(("style", "colorData"), color_keep, record["colorData"][color_keep:]))
            series.append(RecordPatch(
                base=earlier[record["id"]] if record["id"] in prior else None,
                values=_series_fields(record, histogram=histogram),
                splices=tuple(splices),
            ))
    collections: dict[str, Any] = {}
    for name in _COLLECTIONS:
        records = _record_patches(name, previous.collections[name], current.collections[name], current.keeps)
        if records is not None:
            collections[name] = records
    if current.scenes is not previous.scenes and current.scenes != previous.scenes:
        collections["objects"] = {"pineScenes": current.scenes} if current.scenes else None
    return RenderPatch(base=base, series=tuple(series), collections=collections, meta=current.meta)


def _output_update(previous: _Normalized | None, current: _Normalized) -> dict[str, Any]:
    """Time damage from the same accepted prefixes used by RenderPatch.

    Include removed points as well as new points: a forming value can become
    na, and a negative plot offset can change an older displayed timestamp.
    Structural changes require a complete replacement. Native object scenes
    remain whole replacements independently of this time range.
    """
    snapshot = {"schema": "render.update-range/1", "mode": "snapshot"}
    if previous is None:
        return snapshot
    lower = upper = None
    for name in _COLLECTIONS:
        before, after = previous.collections[name], current.collections[name]
        if len(before) != len(after):
            return snapshot
        per_bar = _PER_BAR_KEYS.get(name, ())
        for prior, record in zip(before, after):
            if prior.keys() != record.keys() or any(
                prior[key] != record[key] for key in record if key not in per_bar
            ):
                return snapshot
            for key in per_bar:
                if key not in record:
                    continue
                keep = current.keeps.get((name, record["id"], key))
                if keep is None or keep < 0 or keep > min(len(prior[key]), len(record[key])):
                    return snapshot
                for items in (prior[key], record[key]):
                    for point in items[keep:]:
                        timestamp = _item_time(point)
                        lower = timestamp if lower is None else min(lower, timestamp)
                        upper = timestamp if upper is None else max(upper, timestamp)
    # Per-bar records follow increasing host bar time, including fixed plot
    # offsets. Signals each contain one point and drawing scenes stay whole.
    return {"schema": "render.update-range/1", "mode": "range", "timeOrder": "ascending",
            "range": None if lower is None else {"start": lower, "end": upper}}


class PineCompatRuntimePlugin(BaseRuntimePlugin):
    """Expose the independently built Pine engine through protocol v1."""

    def __init__(self, *, journal_path=None) -> None:
        self._sessions = PineSessions(journal_path=journal_path)
        # pineSessionId -> its last request's bars and their normalized rows.
        # A host that sends bar patches gets the same Bar objects back from the
        # SDK dispatcher, so an unchanged prefix is never normalized again.
        self._windows: OrderedDict[str, tuple[tuple[Any, ...], list[dict[str, float | int]], list[int]]] = OrderedDict()

    def shutdown(self) -> None:
        self._sessions.clear()
        self._windows.clear()
        self._sessions.journal.close()

    def release_stream(self, stream: str) -> None:
        # These ids belong to explicit live owners, not saved user scripts.
        # Journal deletion is transactional and idempotent; a failed release
        # keeps the host's registry slot for retry instead of evicting it.
        self._sessions.release(stream)
        self._windows.pop(stream, None)

    def describe(self) -> RuntimeDescriptor:
        return _descriptor()

    def analyze(self, request: AnalyzeRequest) -> AnalyzeResult:
        try:
            from dataclasses import replace
            request = replace(request, options=normalize_indicator_options(request.options))
            analysis, diagnostics = _analyze_native(request.source, request.context, request.options)
        except BridgeError as exc:
            return AnalyzeResult(ok=False, executable=False, diagnostics=(exc.diagnostic(),))
        except Exception as exc:
            return AnalyzeResult(
                ok=False,
                executable=False,
                diagnostics=(
                    Diagnostic(
                        code="PINE_BRIDGE_ANALYSIS_FAILED",
                        severity="error",
                        message="Pine source analysis failed unexpectedly.",
                        data={"exceptionType": type(exc).__name__},
                    ),
                ),
            )
        executable = bool(analysis.get("executable")) and not any(
            item.severity == "error" for item in diagnostics
        )
        bindings = _host_bindings(request.context)
        return AnalyzeResult(
            ok=executable,
            executable=executable,
            diagnostics=diagnostics,
            dependencies=tuple({"id": path, "version": path.rsplit("/", 1)[-1], "sha256": digest} for path, digest in library_digests(request.options).items()),
            inputs=tuple(
                dict(item)
                for item in analysis.get("inputs") or []
                if isinstance(item, Mapping)
            ),
            meta={
                "engine": ENGINE_PACKAGE,
                "nativeExecutable": bool(analysis.get("executable")),
                "analysisSchemaVersion": analysis.get("schemaVersion"),
                "languageVersion": analysis.get("languageVersion"),
                "languageVersionOrigin": analysis.get("languageVersionOrigin"),
                "dialect": analysis.get("dialect"),
                "scriptMode": analysis.get("scriptMode"),
                "closedBarsOnly": False,
                "formingBar": True,
                "incremental": True,
                "hostRequirements": analysis.get("hostRequirements"),
                "hostBindings": bindings,
                "compatibility": dict(analysis.get("compatibility") or {}),
            },
        )

    def execute_batch(self, request: ExecuteBatchRequest) -> ExecuteBatchResult:
        try:
            from dataclasses import replace
            request = replace(request, options=normalize_indicator_options(request.options))
            analysis, diagnostics = _analyze_native(request.source, request.context, request.options)
            error = next((item for item in diagnostics if item.severity == "error"), None)
            if error is not None:
                return ExecuteBatchResult(ok=False, diagnostics=diagnostics)
            window_key = request.options.get("pineSessionId")
            window_key = window_key if isinstance(window_key, str) and window_key else None
            prefix_capture: list[RetainedInputPrefix] = []
            runtime_bars, host_times = _normalize_bars(
                request, self._windows.pop(window_key, None) if window_key else None,
                prefix_capture=prefix_capture)
            if window_key:
                self._windows[window_key] = (request.bars, runtime_bars, host_times)
                while len(self._windows) > self._sessions.capacity:
                    self._windows.popitem(last=False)
            host_bars = runtime_bars
            host_environment = host_inputs(request.options.get("pineHost"))
            overrides = _normalize_overrides({key: value for key, value in request.params.items() if key not in {LIBRARY_PARAMETER, "__pineContexts", "__pineCurrencyRates"}}, analysis)
            bindings = _host_bindings(request.context)
            engine, _version = _engine_contract()
            options: dict[str, Any] = {"input_overrides": overrides}
            libraries = library_sources(request.options)
            if libraries:
                options["library_sources"] = dict(libraries)
            if request.options.get("pineRequestError"):
                raise BridgeError("PINE_REQUEST_DATA_REQUIRED", str(request.options["pineRequestError"]))
            supplied = request.options.get("pineRequestBars")
            if supplied:
                if not isinstance(supplied, Mapping) or any(not isinstance(key, str) or key.startswith("$") for key in supplied):
                    raise BridgeError("PINE_REQUEST_DATA_INVALID", "Requested data must map symbol/timeframe keys to bars.")
                options["request_bars"] = dict(supplied)
            grid = chart_metadata(request.options.get("pineChartMetadata"))
            features = {item.get("feature") for item in analysis.get("compatibility", {}).get("supported", [])}
            if features & _HOST_CHART_GRID_FEATURES and grid is None:
                raise BridgeError("PINE_HOST_METADATA_REQUIRED", "This script requires the chart's actual price grid.")
            if grid is not None:
                options["request_bars"] = {**options.get("request_bars", {}), "$chart": grid}
            requested = indicator_request_bars(analysis, request.options, bindings["chartSymbol"], dict(supplied or {}))
            if requested:
                options["request_bars"] = requested
            if "syminfo.currency" in features and (grid is None or "currency" not in grid):
                raise BridgeError("PINE_HOST_METADATA_REQUIRED", "This script requires the chart's actual quote currency.")
            rates = currency_rates(request.options.get("pineCurrencyRates"))
            if rates is not None:
                options["request_bars"] = {**options.get("request_bars", {}), "$currencyRates": rates}
            if host_environment.get("sessionWindows") is not None:
                options["session_windows"] = host_environment["sessionWindows"]
            if host_environment.get("barCalendars"):
                options["request_bars"] = {**options.get("request_bars", {}), "$barCalendars": host_environment["barCalendars"]}
            needs_clock = (analysis.get("hostRequirements") or {}).get("execution", {}).get("clock") == "explicitTimestampWhenEvaluated"
            clocks = execution_times(runtime_bars, request.options.get("pineExecutionTimeMs")) if needs_clock else None
            if needs_clock and clocks is None:
                raise BridgeError("PINE_EXECUTION_CLOCK_REQUIRED", "Supply captured observation timestamps for this script.")
            if bindings["chartSymbol"] is not None:
                options["chart_symbol"] = bindings["chartSymbol"]
            if bindings["chartTimeframe"] is not None:
                options["chart_timeframe"] = bindings["chartTimeframe"]
            if "~" in str(request.context.interval):
                boundary = request.options.get("barBasis")
                if not isinstance(boundary, Mapping) or not bindings["chartSymbol"] or not bindings["chartTimeframe"]:
                    raise BridgeError("PINE_HOST_CAPABILITY_UNSUPPORTED", "Frozen candle boundaries and chart identity are required.")
                options["request_bars"] = _grid_calendars(options.get("request_bars", {}), bindings, boundary,
                                                          host_environment.get("barCalendars"))
            session_id = request.options.get("pineSessionId")
            if session_id is not None and (
                not isinstance(session_id, str) or not session_id or len(session_id) > 128
            ):
                raise BridgeError("PINE_INVALID_INPUT", "pineSessionId must be 1-128 characters")
            chart_commit = request.options.get("pineChartCommit")
            expected_chart_commit = request.options.get("pineExpectedChartCommit")
            if chart_commit is not None or expected_chart_commit is not None:
                commits = (chart_commit,) if expected_chart_commit is None else (chart_commit, expected_chart_commit)
                if (not session_id or chart_commit == expected_chart_commit
                        or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value) for value in commits)):
                    raise BridgeError("PINE_HOST_INPUT_INVALID", "Invalid chart journal commit identity.")
            chart_input = request.options.get("chartInput")
            if chart_input is not None:
                if getattr(engine, "ORDERED_CHART_INPUT_CONTRACT", None) != "ordered-chart-input/1":
                    raise BridgeError("PINE_HOST_CAPABILITY_UNSUPPORTED", "Install an engine with ordered-chart-input/1 for chart-derived indicators.")
                if session_id:
                    raise BridgeError("PINE_INVALID_INPUT", "Ordered chart snapshots cannot reuse a candle session")
                options["chart_closed"] = chart_input["closed"]
            forming = bool(chart_input is None and request.bars and not request.bars[-1].is_closed)
            execution_meta = {"executionMode": "historical-batch", "incremental": False,
                              "formingBar": False, "sessionRetained": False}
            if session_id or forming:
                raw, execution_meta = self._sessions.execute(
                    engine, request.source, runtime_bars, options,
                    session_id=session_id, forming=forming, execution_times=clocks,
                    calculation_bars_count=analysis.get("calculationBarsCount"),
                    request_observation=request.options.get("pineRequestObservation"),
                    epoch=request.options.get("pineSessionEpoch", "0"),
                    providers=host_environment.get("contexts", []),
                    verify_history_clocks=isinstance(request.options.get("pineExecutionTimeMs"), list),
                    validated_prefix=prefix_capture[0] if prefix_capture else None,
                    chart_commit=chart_commit, expected_chart_commit=expected_chart_commit,
                )
            else:
                raw = engine.run_script(request.source, runtime_bars, **options,
                                        **({"execution_times": clocks} if clocks is not None else {}))
                host_bars = runtime_bars
            from .window_alignment import calculation_skip
            count = analysis.get("calculationBarsCount")
            prefix = execution_meta.pop("hostPrefix", None)
            changes = execution_meta.pop("outputChanges", None)
            if prefix is not None:
                host_bars, host_times = prefix[0] + host_bars, prefix[1] + host_times
            start_index = execution_meta.get("historyStartIndex")
            if start_index is None:
                start_index = calculation_skip(engine, request.source, runtime_bars, options, clocks, raw, count)
            if not analysis.get("executionWindowAvailable") and "calc_bars_count" in request.source:
                raise BridgeError("PINE_HOST_DRAWING_WINDOW_REQUIRED", "This script needs an engine with execution-window metadata.")
            if start_index:
                execution_meta["historyStartIndex"] = start_index
            host_times = host_times[start_index:]
            host_bars = host_bars[start_index:]
            render_hints = request.options.get("renderHints")
            if not isinstance(render_hints, Mapping):
                render_hints = None
            normalize = partial(
                _normalize_output,
                raw,
                source=request.source,
                host_times=host_times,
                host_bars=host_bars,
                analysis=analysis,
                overrides=overrides,
                render_hints=render_hints,
                host_bindings=bindings,
            )
            entry = self._sessions.entries.get(session_id) if session_id else None
            state = entry.output if entry is not None and request.output_stream is not None else None
            context = (request.source, _infer_pane(request.source, render_hints), start_index)
            output = patch = None
            if state is not None and changes is not None and request.output_base == state.revision:
                resume = _patch_start(state, changes, raw, host_times, context)
                if resume is not None:
                    try:
                        normalized, inputs, meta = normalize(
                            start=resume[0],
                            previous=state.normalized,
                            scenes=None if resume[1] else state.normalized.scenes,
                        )
                        patch = _output_patch(state.revision, state.normalized, normalized)
                    except Exception:
                        # Any doubt about the patch: the full output decides.
                        patch = None
            if patch is None:
                normalized, inputs, meta = normalize()
                output = _render_output(normalized)
            if session_id or forming:
                meta["outputUpdate"] = _output_update(
                    state.normalized if patch is not None and state is not None else None,
                    normalized,
                )
                if meta["outputUpdate"]["mode"] == "snapshot":
                    meta["outputUpdate"]["range"] = (
                        {"start": host_times[0], "end": host_times[-1]} if host_times else None
                    )
            meta.update(execution_meta)
            if chart_input is not None:
                meta["chartInput"] = {key: value for key, value in chart_input.items() if key not in {"sourceTimes", "closed"}}
                meta["formingBar"] = any(not value for value in chart_input["closed"])
            if libraries:
                meta["libraryDigests"] = library_digests(request.options)
            if clocks is not None:
                meta.setdefault("executionTimesMs", clocks)
            if grid is not None:
                meta["chartMetadata"] = grid
            meta["hostRequirements"] = analysis.get("hostRequirements")
            meta["pineAlerts"] = raw.get("alerts", [])
            meta["symbolMetadataSource"] = "host" if grid else "synthetic-defaults"
            meta["closedBarsOnly"] = False
            self._sessions.commit(session_id, chart_commit=chart_commit, expected_chart_commit=expected_chart_commit)
            if chart_commit:
                meta["chartCommit"] = chart_commit
            revision = None
            if entry is not None:
                entry.output = None
                if request.output_stream is not None and changes is not None:
                    revision = f"{_REVISION_PREFIX}-{next(_REVISIONS)}"
                    entry.output = _OutputState(
                        revision, normalized, changes[1], len(host_times), context,
                        (host_times[0], host_times[-1]) if host_times else None,
                    )
            return ExecuteBatchResult(
                ok=True,
                output=output,
                output_patch=patch,
                output_revision=revision,
                diagnostics=tuple(item for item in diagnostics if item.severity != "error"),
                inputs=inputs,
                meta=meta,
            )
        except BridgeError as exc:
            self._sessions.entries.pop(str(request.options.get("pineSessionId")), None)
            return ExecuteBatchResult(ok=False, diagnostics=(exc.diagnostic(),))
        except (ProtocolError, TypeError, ValueError) as exc:
            self._sessions.entries.pop(str(request.options.get("pineSessionId")), None)
            if str(exc).startswith(("PINE_HOST_", "PINE_CURRENCY_")):
                code, _, message = str(exc).partition(": ")
                return ExecuteBatchResult(ok=False, diagnostics=(Diagnostic(code=code, severity="error", message=message),))
            if isinstance(exc, ValueError) and str(exc).startswith("E_RESOURCE_BUDGET:"):
                return ExecuteBatchResult(ok=False, diagnostics=(Diagnostic(
                    code="E_RESOURCE_BUDGET",
                    severity="error",
                    message=str(exc),
                    hint="Reduce collection copies or matrix work per bar.",
                ),))
            return ExecuteBatchResult(
                ok=False,
                diagnostics=(
                    Diagnostic(
                        code=diagnostic_code(exc),
                        severity="error",
                        message=(
                            str(exc)
                        ),
                        hint=str(exc),
                    ),
                ),
            )
        except Exception as exc:
            self._sessions.entries.pop(str(request.options.get("pineSessionId")), None)
            return ExecuteBatchResult(
                ok=False,
                diagnostics=(
                    Diagnostic(
                        code="PINE_BRIDGE_EXECUTION_FAILED",
                        severity="error",
                        message="Pine execution failed unexpectedly.",
                        hint=(
                            f"The runtime raised {type(exc).__name__}; "
                            "inspect the plugin health logs."
                        ),
                    ),
                ),
            )


__all__ = [
    "EXPECTED_ENGINE_VERSION",
    "PLUGIN_VERSION",
    "RUNTIME_ID",
    "PineCompatRuntimePlugin",
    "pine_chart_symbol",
    "pine_chart_timeframe",
]
