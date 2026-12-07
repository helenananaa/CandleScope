from __future__ import annotations

import itertools
from typing import Any

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.transport import resolve_rest_proxy
from app.exchanges.catalog_http import CatalogHttpError, fetch_catalog_json

from .adapter import TwelveDataConfigurationError, twelve_data_auth_headers


async def fetch_twelve_data_quote(
    config: IngestionConfig,
    *,
    symbol: str,
    market_type: str,
) -> dict[str, Any]:
    base_urls = list(config.twelve_data_http_base_urls or ["https://api.twelvedata.com"])
    # Endpoints in order, grouped by the proxy each one takes; the next group
    # is tried when every endpoint of one fails.
    last_error: CatalogHttpError | None = None
    for proxy, urls in itertools.groupby(base_urls, key=lambda url: resolve_rest_proxy(config, url)):
        try:
            payload = await fetch_catalog_json(
                exchange="twelvedata",
                market_type=market_type,
                base_urls=list(urls),
                path="/quote",
                params={
                    "symbol": str(symbol).strip().upper(),
                    "dp": 11,
                    "prepost": "false",
                },
                headers=twelve_data_auth_headers(config),
                timeout_seconds=float(config.http_timeout),
                proxy=proxy,
                config=config,
            )
            break
        except CatalogHttpError as exc:
            last_error = exc
    else:
        assert last_error is not None
        raise last_error
    if not isinstance(payload, dict):
        raise ValueError("Twelve Data quote response must be an object")
    if payload.get("status") == "error":
        raise TwelveDataConfigurationError(
            str(payload.get("message") or "Twelve Data quote request failed")
        )
    if payload.get("close") in (None, "") and payload.get("price") in (None, ""):
        raise ValueError("Twelve Data quote response omitted the latest price")
    return payload


__all__ = ["fetch_twelve_data_quote"]
