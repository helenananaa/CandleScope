import assert from "node:assert/strict";
import test from "node:test";

import { canResolveIntervalForSeriesIdentity } from "../../chart-session/intervalPolicy.js";
import { klineSeriesIdentityQuery } from "../../market-data/klineSeriesIdentity.js";
import { enrichSymbols } from "../../symbol-search/symbolCatalogRuntime.js";
import { symbolSelectionFor, symbolSeriesIdentity } from "../../symbol-search/useSymbolSearchRuntime.js";
import {
  WATCHLIST_SERIES_IDENTITIES_KEY,
  WATCHLISTS_KEY,
  loadWatchlistSeriesIdentities,
  loadWatchlists,
  rememberWatchlistSeriesIdentity,
  rememberWatchlistSeriesIdentities,
  saveWatchlistSeriesIdentities,
  watchlistSymbolSelection,
} from "../watchlistStore.js";
import { mustBeDefined } from "../../../test/testHelpers.js";

function withStorage(values: Map<string, string>, run: () => void): void {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, value); },
    },
  });
  try {
    run();
  } finally {
    if (previous) Object.defineProperty(globalThis, "localStorage", previous);
    else Reflect.deleteProperty(globalThis, "localStorage");
  }
}

// The catalog row a search for Gate's BTC-settled perpetual returns: its 5m
// candles exist only as contract counts (backend GATE_INVERSE_CONTRACTS).
const [gateInverse] = enrichSymbols([{
  symbol: "BTC_USD", baseAsset: "BTC", quoteAsset: "USD", exchange: "gate", marketType: "swap.inverse",
  volumeSemantics: "contract_count",
}]);
const GATE_KEY = "gate:swap.inverse:BTC_USD";

test("a Gate inverse 5m symbol reopens from the watchlist in the series search opened", () => {
  const row = mustBeDefined(gateInverse, "catalog row");
  assert.equal(row._key, GATE_KEY);
  const storage = new Map([[WATCHLISTS_KEY, JSON.stringify([{ id: "main", name: "Main", color: "#3b82f6", symbols: [GATE_KEY] }])]]);

  withStorage(storage, () => {
    // Search → watchlist: "add to watchlist" saves the row's series with the symbol.
    saveWatchlistSeriesIdentities(rememberWatchlistSeriesIdentity({}, row._key, symbolSeriesIdentity(row)));
  });
  withStorage(storage, () => {
    // A restart reads both back; the row opens what selecting it in search opened.
    const [list] = loadWatchlists();
    const key = mustBeDefined(mustBeDefined(list, "list").symbols[0], "watched symbol");
    const reopened = watchlistSymbolSelection(key, loadWatchlistSeriesIdentities());

    assert.deepEqual(reopened, symbolSelectionFor(row));
    assert.equal(reopened.volumeSemantics, "contract_count");
    assert.equal(klineSeriesIdentityQuery(reopened.exchange, reopened).volume_semantics, "contract_count",
      "the chart asks for the contract-count series, which Gate serves at 5m");
    assert.equal(canResolveIntervalForSeriesIdentity("gate", "5m", ["5m"], reopened), true);
  });
});

test("a stock row saves and reopens its whole series identity, every field as the catalog names it", () => {
  // The host refuses a stock request whose identity is not the symbol's own, field for field.
  const [stock] = enrichSymbols([{
    symbol: "AAPL", exchange: "alpaca", marketType: "stock", providerId: "alpaca", venue: "XNAS", assetClass: "stock",
    seriesVariant: "native", priceAdjustment: "raw", sessionVariant: "regular", volumeSemantics: "shares",
  }]);
  const row = mustBeDefined(stock, "catalog row");
  const storage = new Map([[WATCHLISTS_KEY, JSON.stringify([{ id: "main", name: "Main", color: "#3b82f6", symbols: [row._key] }])]]);

  withStorage(storage, () => {
    saveWatchlistSeriesIdentities(rememberWatchlistSeriesIdentity({}, row._key, symbolSeriesIdentity(row)));
  });
  withStorage(storage, () => {
    const reopened = watchlistSymbolSelection(row._key, loadWatchlistSeriesIdentities());
    assert.deepEqual(reopened, symbolSelectionFor(row));
    assert.deepEqual(klineSeriesIdentityQuery("alpaca", reopened), {
      provider_id: "alpaca", venue: "xnas", asset_class: "stock", series_variant: "native",
      price_adjustment: "raw", session_variant: "regular", volume_semantics: "shares",
    });
  });
});

test("a watchlist entry saved before identities opens the exchange's own series, and storage is not rewritten", () => {
  const lists = JSON.stringify([{ id: "main", name: "Main", color: "#3b82f6", symbols: [GATE_KEY, "spot:BTCUSDT"] }]);
  const storage = new Map([[WATCHLISTS_KEY, lists]]);

  withStorage(storage, () => {
    const identities = loadWatchlistSeriesIdentities();
    assert.deepEqual(identities, {});
    const reopened = watchlistSymbolSelection(GATE_KEY, identities);
    assert.equal(reopened.volumeSemantics, "base_asset");
    assert.deepEqual(klineSeriesIdentityQuery(reopened.exchange, reopened), {}, "the request it always sent");
    assert.deepEqual(watchlistSymbolSelection("spot:BTCUSDT", identities), {
      ...symbolSelectionFor(mustBeDefined(enrichSymbols([{ symbol: "BTCUSDT", exchange: "binance", marketType: "spot" }])[0], "row")),
    });
  });
  assert.equal(storage.get(WATCHLISTS_KEY), lists);
  assert.equal(storage.has(WATCHLIST_SERIES_IDENTITIES_KEY), false);
});

test("the saved series follows the symbol key; a bare key keeps it and the exchange's own series clears it", () => {
  const row = mustBeDefined(gateInverse, "catalog row");
  const saved = rememberWatchlistSeriesIdentity({}, row._key, symbolSeriesIdentity(row));
  // App-control adds a bare symbol key: no identity, so the record stays.
  assert.equal(rememberWatchlistSeriesIdentity(saved, GATE_KEY, undefined), saved);
  assert.equal(watchlistSymbolSelection(GATE_KEY, saved).volumeSemantics, "contract_count");
  // The catalog now lists the symbol as the exchange's own series.
  const cleared = rememberWatchlistSeriesIdentity(saved, GATE_KEY, { volumeSemantics: "base_asset" });
  assert.deepEqual(cleared, {});
  // An import's empty identity is the exchange's own series too.
  assert.deepEqual(rememberWatchlistSeriesIdentity(saved, GATE_KEY, {}), {});
  // Only other series are recorded.
  assert.deepEqual(rememberWatchlistSeriesIdentity({}, "spot:BTCUSDT", {}), {});
});

test("an imported document's series are recorded in one pass, later entries winning", () => {
  const row = mustBeDefined(gateInverse, "catalog row");
  const contracts = symbolSeriesIdentity(row);
  const saved = rememberWatchlistSeriesIdentity({}, GATE_KEY, contracts);
  assert.equal(rememberWatchlistSeriesIdentities(saved, [["spot:BTCUSDT", {}], [GATE_KEY, undefined]]), saved, "nothing changed");
  assert.deepEqual(rememberWatchlistSeriesIdentities(saved, [[GATE_KEY, {}], [GATE_KEY, contracts]]), saved);
  assert.deepEqual(rememberWatchlistSeriesIdentities(saved, [[GATE_KEY, contracts], [GATE_KEY, {}]]), {});
});

test("a stored record fills missing fields with defaults; one that is not an identity is ignored", () => {
  const storage = new Map([[WATCHLIST_SERIES_IDENTITIES_KEY, JSON.stringify({
    [GATE_KEY]: { volumeSemantics: "contract_count" },
    "okx:spot:BTC-USDT": "contract_count",
    "okx:futures:BTC-USDT-SWAP": { volumeSemantics: 1 },
  })]]);
  withStorage(storage, () => {
    const identities = loadWatchlistSeriesIdentities();
    assert.deepEqual(Object.keys(identities), [GATE_KEY]);
    assert.deepEqual(watchlistSymbolSelection(GATE_KEY, identities),
      symbolSelectionFor(mustBeDefined(gateInverse, "catalog row")));
  });
  withStorage(new Map([[WATCHLIST_SERIES_IDENTITIES_KEY, "{damaged"]]), () => {
    assert.deepEqual(loadWatchlistSeriesIdentities(), {});
  });
});
