"""Credential-free reference provider for contract v2: synthetic FX bars.

A ``symbol-provider/2`` market declares its series identity (asset class,
venues, currency, account model, session and volume semantics), and each
symbol row names its venue. The Host stores these bars as FX series, apart
from any crypto series (ADR-DATA-002 D6a).

The market trades around the clock on weekdays, the schedule of the Host's
registered ``twelvedata.weekday.24x5.utc`` calendar, so every bar this mock
returns is one that calendar expects. Daily bars open at 00:00 UTC.
"""

from __future__ import annotations

import time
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
_EXCHANGE = "mock-fx"
_ROWS = (
    {
        "symbol": "EURUSD",
        "baseAsset": "EUR",
        "quoteAsset": "USD",
        "status": "active",
        "exchange": _EXCHANGE,
        "marketType": "forex",
        "productType": "forex",
        "priceTickSize": "0.00001",
        "quantityStep": "1",
        "minQuantity": "1",
        "venue": "mock-ecn",
        "displayName": "Euro / US Dollar",
    },
    {
        "symbol": "USDJPY",
        "baseAsset": "USD",
        "quoteAsset": "JPY",
        "status": "active",
        "exchange": _EXCHANGE,
        "marketType": "forex",
        "productType": "forex",
        "priceTickSize": "0.001",
        "quantityStep": "1",
        "minQuantity": "1",
        "venue": "mock-otc",
        "currency": "JPY",
        "displayName": "US Dollar / Japanese Yen",
    },
)


def mock_fx_provider_manifest() -> PluginManifest:
    resource = files(__package__).joinpath("mock-fx-provider.manifest.json")
    return PluginManifest.from_wire(loads_strict(resource.read_bytes()))


def _is_weekday(open_ms: int) -> bool:
    # 1970-01-01 was a Thursday (weekday 3 with Monday as 0).
    return (open_ms // _DAY_MS + 3) % 7 < 5


class MockFxProviderPlugin(MockExchangeProviderPlugin):
    """The Phase 10 mock provider, serving a v2 FX market instead."""

    def __init__(self) -> None:
        super().__init__()
        self._manifest = mock_fx_provider_manifest()

    def health_check(self) -> dict[str, Any]:
        return {"status": "ready", "provider": _EXCHANGE}

    @staticmethod
    def _symbols(request: ProviderSymbolsRequest) -> dict[str, Any]:
        rows = [dict(item) for item in _ROWS] if request.market_type == "forex" else []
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
            if _is_weekday(cursor):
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
    return serve_platform_plugin(MockFxProviderPlugin())


if __name__ == "__main__":
    raise SystemExit(main())
