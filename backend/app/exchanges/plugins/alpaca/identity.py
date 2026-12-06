from __future__ import annotations

from app.data_engine.series_identity import KlineSeriesIdentity


PROVIDER_ID = "alpaca"
MARKET_TYPE = "stock"
# Alpaca's asset ``exchange`` is the primary listing. OTC assets are left out:
# the SIP feeds carry no OTC trades (OTC data is a separate entitlement).
LISTING_VENUES = {
    "NYSE": "xnys",
    "NASDAQ": "xnas",
    "ARCA": "arcx",
    "NYSEARCA": "arcx",
    "AMEX": "xase",
    "BATS": "bats",
}
VENUES = frozenset(LISTING_VENUES.values())


def venue_for_exchange(exchange: object) -> str | None:
    return LISTING_VENUES.get(str(exchange or "").strip().upper())


def identity_for_venue(venue: str) -> KlineSeriesIdentity:
    if venue not in VENUES:
        raise ValueError(f"unsupported Alpaca venue: {venue!r}")
    return KlineSeriesIdentity(
        provider_id=PROVIDER_ID,
        venue=venue,
        asset_class=MARKET_TYPE,
        series_variant="ohlcv",
        price_adjustment="raw",
        session_variant="regular",
        volume_semantics="shares",
    )


def identity_is_supported(identity: KlineSeriesIdentity, *, market_type: str) -> bool:
    return (
        str(market_type).strip().lower() == MARKET_TYPE
        and identity.venue in VENUES
        and identity == identity_for_venue(identity.venue)
    )


__all__ = [
    "LISTING_VENUES",
    "MARKET_TYPE",
    "PROVIDER_ID",
    "VENUES",
    "identity_for_venue",
    "identity_is_supported",
    "venue_for_exchange",
]
