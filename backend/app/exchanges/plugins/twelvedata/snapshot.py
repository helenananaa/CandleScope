from __future__ import annotations

import itertools
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.transport import resolve_configured_proxy
from app.exchanges.catalog_http import CatalogHttpError, fetch_catalog_json

from .adapter import TwelveDataConfigurationError, twelve_data_auth_headers


def _rest_proxy(config: IngestionConfig, url: str) -> str | None:
    """The proxy a live-session REST read of ``url`` uses: in pool mode each request picks its route.

    System mode resolves the app's own environment and the OS settings, which
    Settings leaves out of ``http_proxy``, unless they exempt the host
    (``NO_PROXY``, the OS bypass list).
    """
    mode = str(getattr(config, "proxy_mode", "system") or "system").strip().lower()
    if mode == "pool":
        return None
    if mode == "system":
        parsed = urlsplit(url)
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            # A malformed endpoint fails when it is tried, not before the others.
            port = None
        if port is not None and urllib.request.proxy_bypass(f"{parsed.hostname}:{port}"):
            return None
    return resolve_configured_proxy(config)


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
    for proxy, urls in itertools.groupby(base_urls, key=lambda url: _rest_proxy(config, url)):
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
