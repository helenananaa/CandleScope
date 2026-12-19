"""Presentation hints from published local metadata. Never load live markets."""

from functools import lru_cache

from app.exchanges import symbol_catalog
from app.exchanges.models import UNDERLYING_CLASSES
from app.exchanges.roles import HEDGE_PUBLIC_HISTORY, venue_role_contract


def with_venue_roles(catalog):
    """New-run preference for the markets in this catalog, once per venue/market."""
    supported = {}
    entries = []
    for entry in catalog["entries"]:
        identity = entry["identity"]
        key = identity["exchange"], identity["market_type"]
        if key not in supported:
            supported[key] = venue_role_contract(*key, HEDGE_PUBLIC_HISTORY) is not None
        entries.append({**entry, "hedge_public_history": supported[key]})
    return {**catalog, "entries": entries}


@lru_cache(maxsize=32)
def _venue_contracts(exchange: str, market_type: str, generation: int) -> frozenset[str]:
    # The catalog replaces published rows atomically. Hold only matching
    # identifiers and invalidate on catalog generation changes.
    return frozenset(
        row["symbol"].upper()
        for row in symbol_catalog.cached_market_rows(exchange, market_type)
        if row.get("underlyingClass") and row["underlyingClass"] in UNDERLYING_CLASSES
        and (row.get("assetClass") or "crypto") == "crypto"
        and row.get("active", True) is True
    )


def has_contract_price(exchange: str, market_type: str, symbol: str) -> bool:
    if market_type == "spot":
        return False
    return symbol.upper() in _venue_contracts(exchange, market_type, symbol_catalog.cache_generation())
