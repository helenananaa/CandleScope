from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from app.data_engine.ingestion.models import StreamType
from app.exchanges.protocol import RestRequestSpec, WsConnectionSpec
from app.exchanges.ws_protocol import WsSubscriptionMode, WsSubscriptionSpec

from .adapter import BARS_PATH, MAX_PAGE_SIZE, alpaca_auth_headers, data_base_urls
from .built_bars import build_bars
from .identity import MARKET_TYPE, identity_is_supported
from .timeline import BUILT_FROM, TIMEFRAMES, bar_open_ms, base_interval, parse_timestamp_ms, provider_window


def _rfc3339(value_ms: int) -> str:
    stamp = datetime.fromtimestamp(int(value_ms) / 1000, timezone.utc)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class AlpacaExchangeProtocol:
    def rest_request(self, req: Any, config: Any | None = None) -> RestRequestSpec | None:
        descriptor = req.descriptor
        if descriptor.stream_type != StreamType.KLINE:
            return None
        market_type = str(descriptor.market_type or "").strip().lower()
        if market_type != MARKET_TYPE:
            raise ValueError(f"unsupported Alpaca market type: {market_type!r}")
        identity = getattr(descriptor, "series_identity", None)
        if identity is None or not identity_is_supported(identity, market_type=market_type):
            # Without the catalog's stock identity the bars would be stored
            # under the exchange's default (crypto) series.
            raise ValueError("Alpaca history needs the stock series identity from the catalog")
        interval = str(descriptor.interval or "")
        timeframe = TIMEFRAMES.get(BUILT_FROM.get(interval, interval))
        if timeframe is None:
            raise ValueError(f"unsupported Alpaca interval: {interval!r}")
        limit = min(MAX_PAGE_SIZE, max(1, int(req.limit or 1)))
        if interval in BUILT_FROM:
            # A full page of base bars, so that a page cut short still holds
            # whole built bars besides its oldest one (built_bars).
            limit = MAX_PAGE_SIZE
        window = provider_window(
            interval, req.start_ms, req.end_ms, now_ms=int(time.time() * 1000),
        )
        if window is None:
            raise ValueError("no readable Alpaca bar can be in the requested range yet")
        start_ms, end_ms = window
        return RestRequestSpec(
            base_urls=data_base_urls(config),
            path=BARS_PATH,
            params={
                "symbols": descriptor.symbol,
                "timeframe": timeframe,
                "start": _rfc3339(start_ms),
                "end": _rfc3339(end_ms),
                "limit": limit,
                # The full-market feed, unadjusted: the identity is raw prices.
                "feed": "sip",
                "adjustment": "raw",
                # The newest rows first, so the reverse-time cursor applies.
                "sort": "desc",
            },
            headers=alpaca_auth_headers(config),
            method="GET",
            weight=1,
        )

    def extract_http_rows(self, payload: Any, descriptor: Any) -> list[Any]:
        """Regular-session rows of the requested symbol, or the bars built from them.

        Extended-hours rows are dropped here, not by the normalizer, so a page
        holding only them is an empty page rather than an unusable one.
        """
        if not isinstance(payload, dict) or "bars" not in payload:
            # A status object (for example from a proxy) is not an empty page.
            raise ValueError("Alpaca response must be an object with bars")
        bars = payload["bars"]
        if bars is None:
            return []
        if not isinstance(bars, dict):
            raise ValueError("Alpaca bars must be an object keyed by symbol")
        rows = bars.get(descriptor.symbol)
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise ValueError("Alpaca bars of one symbol must be an array")
        interval = str(descriptor.interval or "")
        base = base_interval(interval)
        kept = []
        oldest_ms = None
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Alpaca bar must be an object")
            open_ms = bar_open_ms(base, row.get("t"))
            if open_ms is not None:
                kept.append((open_ms, row))
            if base != interval:
                reached = open_ms if open_ms is not None else parse_timestamp_ms(row.get("t"))
                oldest_ms = reached if oldest_ms is None else min(oldest_ms, reached)
        # Alpaca sends a page token when it cut the page short, which it may
        # do before the limit.
        cut_short = payload.get("next_page_token") is not None
        if base == interval:
            bars = [row for _, row in kept]
        else:
            bars = build_bars(interval, kept, cut_ms=oldest_ms if cut_short else None)
        if not bars and cut_short:
            # Older bars remain. An empty page would read as the end of the
            # history; this row makes it an unusable page (the normalizer
            # rejects it), which fails the fetch instead.
            return [{"error": "Alpaca cut the page short before a whole regular-session bar"}]
        return bars

    def ws_connection(self, descriptor: Any, config: Any | None = None) -> WsConnectionSpec:
        del descriptor, config
        return WsConnectionSpec(base_urls=[], subscription=WsSubscriptionSpec(mode=WsSubscriptionMode.PATH))

    def rest_base_urls(self, market_type: str = MARKET_TYPE, config: Any | None = None) -> list[str]:
        del market_type
        return data_base_urls(config)

    def ws_base_urls(self, descriptor: Any, config: Any | None = None) -> list[str]:
        del descriptor, config
        return []

    def rest_path(self, stream_type: Any, market_type: str = MARKET_TYPE) -> str | None:
        del market_type
        return BARS_PATH if stream_type == StreamType.KLINE else None

    def build_http_params(self, req: Any) -> dict[str, Any]:
        spec = self.rest_request(req)
        return dict(spec.params) if spec is not None else {}

    def build_ws_subscription(self, descriptor: Any) -> WsSubscriptionSpec:
        del descriptor
        return WsSubscriptionSpec(mode=WsSubscriptionMode.PATH)

    def build_combined_subscribe(self, descriptors: list[Any]) -> dict[str, Any]:
        del descriptors
        return {}

    def payload_matches_descriptor(self, payload: Any, descriptor: Any) -> bool:
        del payload, descriptor
        return False

    @staticmethod
    def sanitize_http_urls(urls: list[str]) -> list[str]:
        return list(dict.fromkeys(url.rstrip("/") for url in urls if url))

    @staticmethod
    def sanitize_ws_urls(urls: list[str]) -> list[str]:
        del urls
        return []


__all__ = ["AlpacaExchangeProtocol"]
