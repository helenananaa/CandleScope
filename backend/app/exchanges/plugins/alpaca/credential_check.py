"""Check an Alpaca key pair by reading one latest bar from the free IEX feed."""
from __future__ import annotations

from typing import Any

from app.data_engine.ingestion.config import IngestionConfig
from app.exchanges.catalog_http import CatalogHttpError, fetch_catalog_json
from app.exchanges.rate_limits import RateLimitDeferred

from .adapter import LATEST_BARS_PATH, AlpacaExchangeAdapter, auth_headers, data_base_urls

# The Basic plan (ADR-DATA-002 §7.6). Alpaca's response does not name the plan.
BASIC_REQUESTS_PER_MINUTE = 200
BASIC_WEBSOCKET_SYMBOLS = 30
_PROBE_SYMBOL = "SPY"


class AlpacaCheckError(RuntimeError):
    def __init__(self, code: str, *, retry_after_seconds: int | None = None):
        self.code = code
        self.retry_after_seconds = retry_after_seconds
        super().__init__(code)


def check_summary(payload: Any) -> dict:
    bars = payload.get("bars") if isinstance(payload, dict) else None
    if not isinstance(bars, dict) or not isinstance(bars.get(_PROBE_SYMBOL), dict):
        raise AlpacaCheckError("DATA_SOURCE_RESPONSE_INVALID")
    return {
        "plan": None,
        "minuteCredits": {"used": None, "limit": BASIC_REQUESTS_PER_MINUTE},
        "dailyCredits": None,
        "websocketSymbols": BASIC_WEBSOCKET_SYMBOLS,
    }


async def check_alpaca_key(key_id: str, secret_key: str, config: Any | None = None) -> dict:
    """Raises AlpacaCheckError with a DATA_SOURCE_* code."""
    cfg = config or IngestionConfig()
    adapter = AlpacaExchangeAdapter()
    try:
        payload = await fetch_catalog_json(
            exchange=adapter.id,
            market_type="stock",
            base_urls=data_base_urls(cfg),
            path=LATEST_BARS_PATH,
            params={"symbols": _PROBE_SYMBOL, "feed": "iex"},
            headers=auth_headers(key_id, secret_key),
            timeout_seconds=float(getattr(cfg, "http_timeout", 8)),
            proxy=getattr(cfg, "http_proxy", None),
            config=cfg,
        )
    except RateLimitDeferred as exc:
        raise AlpacaCheckError("DATA_SOURCE_RATE_LIMITED",
                               retry_after_seconds=max(1, int(exc.retry_after_seconds))) from None
    except CatalogHttpError as exc:
        if exc.status_code in {401, 403}:
            raise AlpacaCheckError("DATA_SOURCE_KEY_REJECTED") from None
        if exc.status_code == 429:
            raise AlpacaCheckError("DATA_SOURCE_RATE_LIMITED") from None
        raise AlpacaCheckError("DATA_SOURCE_UNREACHABLE") from None
    except Exception:
        raise AlpacaCheckError("DATA_SOURCE_UNREACHABLE") from None
    return check_summary(payload)


__all__ = ["AlpacaCheckError", "check_alpaca_key", "check_summary"]
