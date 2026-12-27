import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { t } from "../../../i18n/index.js";
import WatchlistSidebar from "../WatchlistSidebar.js";
import { createWatchlistPriceStore, type WatchlistPriceTick } from "../watchlistPriceStore.js";

function renderWith(tick: WatchlistPriceTick): string {
  const controller = createWatchlistPriceStore({ request: (callback) => { callback(); return 0; }, cancel: () => undefined });
  controller.enqueue([tick]);
  return renderToStaticMarkup(
    <WatchlistSidebar
      currentSymbol="BTCUSDT"
      currentMarketType="futures"
      currentExchange="binance"
      onSelectSymbol={() => undefined}
      watchlists={[{ id: "main", name: "Main", color: "#3b82f6", symbols: ["futures:BTCUSDT"] }]}
      priceStore={controller.store}
      subscriptionTiers={{ "futures:BTCUSDT": "price" }}
    />,
  );
}

test("a watchlist price whose feed is offline stays visible but is marked stale", () => {
  const stale = renderWith({ symbol: "futures:BTCUSDT", price: 61668.79, daily_change_pct: 0.65, stale: true });
  assert.match(stale, /data-price-stale="true"/);
  assert.match(stale, /wl-col-price[^"]*wl-stale/);
  assert.match(stale, /wl-col-changepct wl-stale"[^>]*>\+0\.65%/);
  assert.doesNotMatch(stale, /wl-val-up|wl-val-down|wl-flash-/);
  assert.match(stale, /wl-tier-offline/);
  assert.ok(stale.includes(t("watchlist.priceStale")));
  assert.ok(stale.includes("61668.79") || stale.includes("61,668.79"));

  const live = renderWith({ symbol: "futures:BTCUSDT", price: 61668.79, daily_change_pct: 0.65 });
  assert.doesNotMatch(live, /data-price-stale/);
  assert.doesNotMatch(live, /wl-stale|wl-tier-offline/);
  assert.ok(!live.includes(t("watchlist.priceStale")));
});

test("each watchlist change uses its own direction and missing changes have no tint", () => {
  const quote = { symbol: "futures:BTCUSDT", price: 49130.91 };
  const down = renderWith({ ...quote, daily_change_pct: -1.56 });
  assert.match(down, /wl-col-changepct wl-val-down"[^>]*>-1\.56%/);
  assert.match(down, /wl-col-change wl-col-empty"[^>]*>—/);
  assert.doesNotMatch(down, /\+-/);
  const up = renderWith({ ...quote, open: 49080, change_pct: 0.1 });
  assert.match(up, /wl-col-change wl-val-up"[^>]*>\+50\.91/);
  assert.match(up, /wl-col-changepct wl-val-up"[^>]*>\+0\.10%/);
  assert.match(renderWith(quote), /wl-col-changepct wl-col-empty"[^>]*>—/);
  const missingPrice = renderWith({ symbol: quote.symbol, daily_change_pct: -1.5 });
  assert.equal(missingPrice.match(/wl-col-empty/g)?.length, 3);
  assert.doesNotMatch(missingPrice, /wl-val-up|wl-val-down/);
});

test("zero and changes rounding to zero are neutral without a sign", () => {
  for (const delta of [0, -0.001, 0.001]) {
    const html = renderWith({ symbol: "futures:BTCUSDT", price: 1234, daily_change: delta, daily_change_pct: delta });
    assert.match(html, /wl-col-change wl-val-flat"[^>]*>0\.00</);
    assert.match(html, /wl-col-changepct wl-val-flat"[^>]*>0\.00%</);
  }
});
