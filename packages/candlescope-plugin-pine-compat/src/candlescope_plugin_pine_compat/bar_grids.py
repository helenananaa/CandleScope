"""Frozen candle windows as host bar calendars (``$barCalendars`` schema 1).

CandleScope freezes the candle windows of some series: zoned or anchored grids
(``1d~c1~America/New_York``) and stock bars a session cuts short (ADR-DATA-002
§7.6). Its wires carry them as ``bar_boundaries``: windows ``[open, end)`` in
UTC milliseconds keyed by the Pine ``SYMBOL:TIMEFRAME`` of each series. The
runtime takes them as calendar intervals, one calendar per symbol.

Each calendar keeps ``Etc/UTC`` and labels a window with the UTC date of its
open, so only bar boundaries change: ``syminfo.timezone``, calendar components,
``time_tradingday`` and implicit VWAP day anchors keep their continuous-UTC
values. A registered symbol has no continuous-UTC fallback: every timeframe of
it that a run queries must be supplied, or the runtime fails with
``missing bar calendar timeframe`` instead of guessing.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone

CONTRACT = "host-bar-calendars/1"
TIMEZONE = "Etc/UTC"
DAY_MS = 86_400_000
_WEEK_MS = 7 * DAY_MS
_EPOCH_MONDAY_MS = 4 * DAY_MS  # 1970-01-05
_BLOCK = 1000
# Calendars treat both spellings as one timeframe; request streams do not.
_ALIASES = {"D": "1D", "1D": "D", "W": "1W", "1W": "W", "M": "1M", "1M": "M"}
_TIMEFRAME = re.compile(r"([1-9]\d*)?([SDWM]?)")


def supported(engine) -> bool:
    """Host bar calendars (schema 1) ship with pine-compat-runtime 0.3.3."""
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", str(getattr(engine, "__version__", "")))
    return match is not None and tuple(map(int, match.groups())) >= (0, 3, 3)


def split_key(key: str) -> tuple[str, str]:
    symbol, separator, timeframe = str(key).rpartition(":")
    if not separator or not symbol or not timeframe:
        raise ValueError(f"PINE_HOST_INPUT_INVALID: candle windows need a SYMBOL:TIMEFRAME key, not {key!r}")
    return symbol, timeframe


def _intervals(windows) -> list[dict]:
    rows = []
    for window in windows:
        if (not isinstance(window, (list, tuple)) or len(window) != 2
                or any(type(value) is not int for value in window)):
            raise ValueError("PINE_HOST_INPUT_INVALID: a candle window is [open_ms, end_ms]")
        opened, end = window
        rows.append({"open": opened, "close": end, "tradingDay": opened // DAY_MS * DAY_MS})
    return rows


def calendars(grids: Mapping[str, Mapping], explicit: Mapping | None = None) -> dict:
    """``$barCalendars`` for frozen windows keyed by Pine series.

    An explicit calendar (the user's Pine Host input) keeps every symbol it
    names, so a symbol never has two calendars; frozen windows describe the rest.
    """
    explicit_symbols = []
    if explicit:
        if explicit.get("schemaVersion") != 1 or not isinstance(explicit.get("symbols"), list):
            raise ValueError("PINE_HOST_INPUT_INVALID: barCalendars must use schema 1 beside frozen candle windows")
        explicit_symbols = list(explicit["symbols"])
    named = {item.get("symbol") for item in explicit_symbols if isinstance(item, Mapping)}
    symbols: dict[str, list] = {}
    for key, grid in grids.items():
        symbol, timeframe = split_key(key)
        if not isinstance(grid, Mapping):
            raise ValueError("PINE_HOST_INPUT_INVALID: frozen candle windows must be an object")
        symbols.setdefault(symbol, []).append({"timeframe": timeframe, "intervals": _intervals(grid["windows"])})
    generated = [{"symbol": symbol, "timezone": TIMEZONE, "timeframes": timeframes}
                 for symbol, timeframes in sorted(symbols.items()) if symbol not in named]
    return {**(explicit or {}), "schemaVersion": 1, "symbols": [*explicit_symbols, *generated]}


def alias_streams(supplied: dict, grids: Mapping[str, Mapping], chart_key: str | None = None, chart_bars=None) -> None:
    """Supply each windowed D/W/M stream under both spellings.

    A request for ``D`` reads the ``D`` stream, never ``1D``; the native wire
    keys streams by the canonical ``1D``. ``host-bar-boundaries/1`` bound both
    spellings to one windowed series, and the chart's own one to the chart.
    """
    for key in grids:
        symbol, timeframe = split_key(key)
        alias = _ALIASES.get(timeframe)
        if alias is None:
            continue
        if key in supplied:
            supplied.setdefault(f"{symbol}:{alias}", supplied[key])
        elif key == chart_key and chart_bars is not None:
            supplied.setdefault(f"{symbol}:{alias}", chart_bars)


def same_timeframe(left: str, right: str) -> bool:
    return _ALIASES.get(left, left) == right or left == right


def _parse(timeframe: str) -> tuple[int, str]:
    match = _TIMEFRAME.fullmatch(timeframe)
    if match is None or not timeframe:
        raise ValueError(f"PINE_REQUEST_INTERVAL_INVALID: unsupported requested timeframe {timeframe!r}")
    return int(match[1] or 1), match[2]


def _month_start(month: int) -> int:
    return int(datetime(month // 12, month % 12 + 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def nominal_close(open_ms: int, timeframe: str) -> int:
    """The close the runtime gives a bar of an unregistered series (continuous UTC)."""
    count, unit = _parse(timeframe)
    if unit == "W":
        width = count * _WEEK_MS
        return (open_ms - _EPOCH_MONDAY_MS) // width * width + _EPOCH_MONDAY_MS + width
    if unit == "M":
        opened = datetime.fromtimestamp(open_ms / 1000, timezone.utc)
        if count <= 12:
            per_year = (12 + count - 1) // count
            bucket = opened.year * per_year + (opened.month - 1) // count
            first = bucket % per_year * count
            return _month_start(bucket // per_year * 12 + min(first + count, 12))
        bucket = (opened.year * 12 + opened.month - 1) // count
        return _month_start((bucket + 1) * count)
    return open_ms + count * {"S": 1_000, "D": DAY_MS, "": 60_000}[unit]


def nominal_windows(timeframe: str, opens: list[int]) -> dict:
    """Windows that keep a same-symbol requested series on its continuous-UTC closes.

    Registering a chart's windows registers its symbol, so its other requested
    timeframes need intervals too. Each bar closes where the runtime closed it
    before (its nominal close, or the next bar's open when that comes first).
    Projected windows follow in blocks so a growing stream keeps one calendar.
    """
    windows = []
    for index, opened in enumerate(opens):
        close = nominal_close(opened, timeframe)
        if index + 1 < len(opens):
            close = min(close, opens[index + 1])
        if close <= opened:
            raise ValueError("PINE_REQUEST_DATA_INVALID: requested bars must have increasing open times")
        windows.append([opened, close])
    projected = ((len(windows) + _BLOCK // 2 - 1) // _BLOCK + 1) * _BLOCK
    current = windows[-1][1] if windows else None
    while current is not None and len(windows) < projected:
        close = nominal_close(current, timeframe)
        windows.append([current, close])
        current = close
    return {"windows": windows}
