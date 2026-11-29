"""Credential-free reference provider for contract v2: US stock bars.

A ``symbol-provider/2`` market declares its series identity (asset class,
venues, currency, account model, session and volume semantics), and each
symbol row names its venue. The Host stores these bars as stock series, apart
from any crypto series (ADR-DATA-002 D6a).

Bars are synthetic, on the Host's registered NYSE calendar. Minute bars cover
the regular session, 09:30 to 16:00 New York time on weekdays; daily bars
open at 00:00 UTC on each weekday, the trading-date convention of that
calendar. Exchange holidays are not skipped.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from importlib.resources import files
from typing import Any

from ..json_codec import loads_strict
from ..models import PluginManifest
from ..provider import (
    PROVIDER_HISTORY_PAGE_V1,
    PROVIDER_SYMBOLS_PAGE_V2,
    ProviderHistoryRequest,
    ProviderSymbolsRequest,
)
from ..server import serve_platform_plugin
from .mock_exchange_provider import (
    _QUALITY,
    MockExchangeProviderPlugin,
    _bar,
    _interval_ms,
)


_DAY_MS = 86_400_000
_EXCHANGE = "mock-stocks"
_ROWS = (
    {
        "symbol": "AAPL",
        "baseAsset": "AAPL",
        "quoteAsset": "USD",
        "status": "active",
        "exchange": _EXCHANGE,
        "marketType": "stock",
        "productType": "stock",
        "priceTickSize": "0.01",
        "quantityStep": "1",
        "minQuantity": "1",
        "venue": "xnas",
        "displayName": "Apple Inc.",
    },
    {
        "symbol": "IBM",
        "baseAsset": "IBM",
        "quoteAsset": "USD",
        "status": "active",
        "exchange": _EXCHANGE,
        "marketType": "stock",
        "productType": "stock",
        "priceTickSize": "0.01",
        "quantityStep": "1",
        "minQuantity": "1",
        "venue": "xnys",
        "displayName": "International Business Machines",
    },
)


def mock_stock_provider_manifest() -> PluginManifest:
    resource = files(__package__).joinpath("mock-stock-provider.manifest.json")
    return PluginManifest.from_wire(loads_strict(resource.read_bytes()))


def _new_york_utc_offset_hours(day: date) -> int:
    """Hours New York is behind UTC; daylight time runs from March's second Sunday
    to November's first."""
    march = date(day.year, 3, 8)
    november = date(day.year, 11, 1)
    daylight_from = march + timedelta(days=(6 - march.weekday()) % 7)
    daylight_until = november + timedelta(days=(6 - november.weekday()) % 7)
    return 4 if daylight_from <= day < daylight_until else 5


def _trades_at(open_ms: int, interval_ms: int) -> bool:
    day = datetime.fromtimestamp(open_ms // 1000, tz=timezone.utc).date()
    if day.weekday() >= 5:
        return False
    if interval_ms >= _DAY_MS:
        return True
    offset_ms = _new_york_utc_offset_hours(day) * 3_600_000
    minute_of_day = open_ms % _DAY_MS
    return (
        (9 * 60 + 30) * 60_000 + offset_ms
        <= minute_of_day
        <= 16 * 3_600_000 + offset_ms - interval_ms
    )


class MockStockProviderPlugin(MockExchangeProviderPlugin):
    """The Phase 10 mock provider, serving a v2 stock market instead."""

    def __init__(self) -> None:
        super().__init__()
        self._manifest = mock_stock_provider_manifest()

    def health_check(self) -> dict[str, Any]:
        return {"status": "ready", "provider": _EXCHANGE}

    @staticmethod
    def _symbols(request: ProviderSymbolsRequest) -> dict[str, Any]:
        rows = [dict(item) for item in _ROWS] if request.market_type == "stock" else []
        if request.quote_asset is not None:
            rows = [item for item in rows if item["quoteAsset"] == request.quote_asset]
        if request.search is not None:
            needle = request.search.upper()
            rows = [
                item
                for item in rows
                if needle in item["symbol"] or needle in item["displayName"].upper()
            ]
        if request.cursor is not None:
            rows = [item for item in rows if item["symbol"] > request.cursor]
        page = rows[: request.limit]
        exhausted = len(page) == len(rows)
        return {
            "schemaVersion": PROVIDER_SYMBOLS_PAGE_V2,
            "exchange": _EXCHANGE,
            "marketType": request.market_type,
            "symbols": page,
            "nextCursor": None if exhausted or not page else page[-1]["symbol"],
            "exhausted": exhausted,
            "sourceQuality": dict(_QUALITY),
        }

    @staticmethod
    def _history(request: ProviderHistoryRequest) -> dict[str, Any]:
        assert request.descriptor.interval is not None
        interval_ms = _interval_ms(request.descriptor.interval)
        end_ms = request.end_ms if request.end_ms is not None else int(time.time() * 1000)
        start_ms = request.start_ms
        cursor = end_ms // interval_ms * interval_ms
        opens: list[int] = []
        while len(opens) < request.limit and cursor >= 0:
            if start_ms is not None and cursor < start_ms:
                break
            if _trades_at(cursor, interval_ms):
                opens.append(cursor)
            cursor -= interval_ms
        opens.sort()
        # A full page stops at the limit; reaching the range start ends history.
        exhausted = start_ms is not None and cursor < start_ms
        rows = [_bar(item, interval_ms, finality="final") for item in opens]
        return {
            "schemaVersion": PROVIDER_HISTORY_PAGE_V1,
            "descriptor": request.descriptor.to_wire(),
            "rows": rows,
            "nextBeforeMs": None if exhausted or not rows else rows[0]["openTimeMs"] - 1,
            "exhausted": exhausted,
            "sourceQuality": dict(_QUALITY),
        }


def main() -> int:
    return serve_platform_plugin(MockStockProviderPlugin())


if __name__ == "__main__":
    raise SystemExit(main())
