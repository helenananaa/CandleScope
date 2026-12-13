"""Training preferences and chart labels must not initiate live catalog work."""

from types import SimpleNamespace

import pytest

from app.replay import market_metadata
from tests.test_replay_api import FakeReplayService, _app, _request


@pytest.mark.anyio
async def test_catalog_opt_in_includes_only_supported_venue_roles(monkeypatch):
    entries = [{"identity": {"exchange": name, "market_type": market, "symbol": symbol}}
               for name, market, symbol in (
                   ("first", "futures", "A"), ("new-venue", "futures", "B"),
                   ("new-venue", "futures", "C"), ("new-venue", "spot", "D"))]
    service = FakeReplayService()
    calls = []

    async def source(**kwargs):
        return {"entries": entries, "blind_mode": kwargs["blind_mode"]}

    def role(exchange, market_type, role):
        calls.append((exchange, market_type))
        assert role == "hedge.public_history"
        return "venue-contract/v1" if (exchange, market_type) == ("new-venue", "futures") else None

    service.catalog = source
    monkeypatch.setattr(market_metadata, "venue_role_contract", role)
    app = _app(service)
    for query in ("", "?include_venue_roles=true&blind_mode=true"):
        response = await _request(app, "GET", "/api/v1/replay/catalog" + query)
        assert response.json()["entries"] == entries
        assert not calls
    response = await _request(app, "GET", "/api/v1/replay/catalog?include_venue_roles=true")
    assert [row["hedge_public_history"] for row in response.json()["entries"]] == [False, True, True, False]
    assert calls == [("first", "futures"), ("new-venue", "futures"), ("new-venue", "spot")]
    assert all("hedge_public_history" not in row for row in entries)


def test_local_contract_labels_share_published_market_generation_only(monkeypatch):
    calls = []
    generation = 41

    def rows(venue, market):
        calls.append((venue, market, generation))
        if generation == 42:
            return ()
        return (
            {"symbol": "XAUUSDT", "underlyingClass": "commodity"},
            {"symbol": "XYZUSDT", "underlyingClass": "stock", "assetClass": "crypto"},
            {"symbol": "ABC", "underlyingClass": "stock", "assetClass": "stock"},
            {"symbol": "DEADUSDT", "underlyingClass": "stock", "active": False},
            {"symbol": "FUTURE", "underlyingClass": "unrecognized"},
        )

    monkeypatch.setattr(market_metadata, "symbol_catalog", SimpleNamespace(
        cache_generation=lambda: generation, cached_market_rows=rows,
    ))
    market_metadata._venue_contracts.cache_clear()
    try:
        for _ in range(3):
            assert market_metadata.has_contract_price("venue", "perp", "xauusdt")
            assert market_metadata.has_contract_price("venue", "perp", "XYZUSDT")
            for symbol in ("BTCUSDT", "ABC", "DEADUSDT", "FUTURE"):
                assert not market_metadata.has_contract_price("venue", "perp", symbol)
            assert not market_metadata.has_contract_price("venue", "spot", "XAUUSDT")
        assert calls == [("venue", "perp", 41)]
        generation += 1
        assert not market_metadata.has_contract_price("venue", "perp", "XAUUSDT")
        assert calls[-1] == ("venue", "perp", 42)
    finally:
        market_metadata._venue_contracts.cache_clear()
