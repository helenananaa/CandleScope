from __future__ import annotations

from typing import Any

from app.exchanges.contract_rules import fixed_quantity_rules
from app.exchanges.models import SymbolInfo
from app.exchanges.plugin import DefaultSymbolNormalizer

from .identity import MARKET_TYPE, PROVIDER_ID, identity_for_venue, venue_for_exchange


class AlpacaSymbolNormalizer(DefaultSymbolNormalizer):
    """Alpaca symbols are plain tickers such as ``AAPL`` or ``BRK.B``."""

    def normalize(self, symbol: str, market_type: str = MARKET_TYPE) -> str:
        del market_type
        return str(symbol or "").strip().upper()


def parse_assets_payload(payload: Any) -> list[SymbolInfo]:
    if not isinstance(payload, list):
        raise ValueError("Alpaca assets response must be an array")
    results: list[SymbolInfo] = []
    seen: set[str] = set()
    for row in payload:
        if not isinstance(row, dict):
            continue
        if row.get("class") != "us_equity" or row.get("status") != "active":
            continue
        venue = venue_for_exchange(row.get("exchange"))
        symbol = str(row.get("symbol") or "").strip().upper()
        if venue is None or not symbol or symbol in seen:
            continue
        seen.add(symbol)
        results.append(SymbolInfo(
            symbol=symbol,
            base_asset=symbol,
            quote_asset="USD",
            status="TRADING",
            exchange=PROVIDER_ID,
            market_type=MARKET_TYPE,
            product_type=MARKET_TYPE,
            display_name=str(row.get("name") or symbol).strip(),
            currency="USD",
            provider_instrument_id=str(row.get("id") or symbol),
            venue_mic=venue.upper(),
            entitlement="sip-history",
            redistribution="unknown",
            # Whole shares in a cash account, as for Twelve Data (D5c).
            account_model="cash",
            **fixed_quantity_rules("1", "1"),
            raw={
                "exchange": str(row.get("exchange") or ""),
                "tradable": row.get("tradable") is True,
                "fractionable": row.get("fractionable") is True,
            },
            **identity_for_venue(venue).to_dict(),
        ))
    return results


__all__ = ["AlpacaSymbolNormalizer", "parse_assets_payload"]
