"""Which stored series a manual-history target downloads into.

A chart reads a symbol's series identity from its symbol-catalog row. A
Workbench download must write the same series, or the chart never sees the
bars. The planner resolves each target here and refuses the ones that do not
resolve; nothing falls back to the exchange's own series.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from app.data_engine.series_identity import KlineSeriesIdentity, identity_from_catalog_row

SymbolLookup = Callable[[str, str, str], Mapping[str, Any] | None]
MarketRows = Callable[[str, str], Iterable[Mapping[str, Any]]]
ResolveSeriesIdentities = Callable[
    [str, str, Sequence[str]],
    Mapping[str, KlineSeriesIdentity | None],
]


def catalog_market_type(exchange: str, market_type: str) -> str:
    """The symbol-catalog market a planned market type reads.

    The venue's own market of that name wins; otherwise the legacy alias the
    interval resolver applies (OKX "swap" is its "futures" market).
    """

    from app.data_engine.interval_resolution import LEGACY_MARKET_ALIASES
    from app.exchanges.symbol_catalog import catalog_lists_market

    alias = LEGACY_MARKET_ALIASES.get(market_type)
    if alias is None or catalog_lists_market(exchange, market_type):
        return market_type
    return alias if catalog_lists_market(exchange, alias) else market_type


def _row_identity(exchange: str, row: Mapping[str, Any]) -> KlineSeriesIdentity | None:
    try:
        return identity_from_catalog_row(exchange, row)
    except (TypeError, ValueError):
        return None


def resolve_catalog_series_identities(
    exchange: str,
    market_type: str,
    symbols: Sequence[str],
    *,
    lookup: SymbolLookup | None = None,
    market_rows: MarketRows | None = None,
) -> dict[str, KlineSeriesIdentity | None]:
    """Resolve each symbol's series from the symbol catalog; ``None`` is unresolved.

    A symbol's own catalog row names its series. A symbol without a row
    resolves only in a market whose loaded catalog lists nothing but the
    exchange's own series, so there is no other series it could be. With no
    catalog loaded, a market that lists other series, or a malformed row, the
    symbol is unresolved.
    """

    if lookup is None or market_rows is None:
        from app.exchanges.symbol_catalog import cached_market_rows, get_cached_symbol_metadata

        lookup = lookup or get_cached_symbol_metadata
        market_rows = market_rows or cached_market_rows
    try:
        own_series = KlineSeriesIdentity.for_exchange(exchange)
    except ValueError:
        # Not an exchange id any series can have (request input); the
        # interval resolver refuses the exchange itself.
        return {symbol: None for symbol in symbols}
    market_type = catalog_market_type(exchange, market_type)
    market_is_own_series: bool | None = None
    resolved: dict[str, KlineSeriesIdentity | None] = {}
    for symbol in symbols:
        row = lookup(exchange, market_type, symbol)
        if row is not None:
            resolved[symbol] = _row_identity(exchange, row)
            continue
        if market_is_own_series is None:
            rows = list(market_rows(exchange, market_type))
            market_is_own_series = bool(rows) and all(
                _row_identity(exchange, item) == own_series for item in rows
            )
        resolved[symbol] = own_series if market_is_own_series else None
    return resolved


__all__ = [
    "ResolveSeriesIdentities",
    "catalog_market_type",
    "resolve_catalog_series_identities",
]
