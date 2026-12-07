import assert from "node:assert/strict";
import test from "node:test";

import { resolveKlineSeriesIdentity } from "../../market-data/klineSeriesIdentity.js";
import { buildSubscriptionTierRequestBody } from "../../../services/subscriptionApiPolicy.js";
import { parseSubscription } from "../../../services/apiPayloadParsers.js";
import {
  buildFullSubscriptionIntervalSignature,
  getFollowedSeriesResourceSummary,
  getSubscriptionTierRequestOptions,
  shouldResyncFullSubscriptionIntervals,
  subscriptionFullSeries,
  subscriptionSeriesKey,
  watchlistSeriesKey,
} from "../watchlistSubscriptionPolicy.js";

const GATE_INVERSE = "gate:swap.inverse:BTC_USD";
const CONTRACTS = resolveKlineSeriesIdentity("gate", { volumeSemantics: "contract_count" });
const CONTRACTS_WIRE = {
  provider_id: "gate", venue: "gate", asset_class: "crypto", series_variant: "native",
  price_adjustment: "raw", session_variant: "continuous", volume_semantics: "contract_count",
};

test("Full on a row saved with another series asks the backend for that series", () => {
  const options = getSubscriptionTierRequestOptions({
    symbol: GATE_INVERSE, tier: "full", nativeIntervals: ["5m"], customIntervalRecords: [{ value: "10m" }],
    seriesIdentity: CONTRACTS,
  });

  assert.deepEqual(buildSubscriptionTierRequestBody("full", options), {
    tier: "full", consumer_id: `watchlist:global:${GATE_INVERSE}`, intervals: ["5m", "10m"], identity: CONTRACTS_WIRE,
  });
  // Other tiers follow no candle series.
  const price = getSubscriptionTierRequestOptions({ symbol: GATE_INVERSE, tier: "price", seriesIdentity: CONTRACTS });
  assert.deepEqual(buildSubscriptionTierRequestBody("price", price), {
    tier: "price", consumer_id: `watchlist:global:${GATE_INVERSE}`,
  });
});

test("a row of the exchange's own series sends the request it always sent", () => {
  for (const seriesIdentity of [undefined, null, resolveKlineSeriesIdentity("gate")]) {
    const options = getSubscriptionTierRequestOptions({
      symbol: GATE_INVERSE, tier: "full", nativeIntervals: ["5m"], seriesIdentity,
    });
    assert.deepEqual(buildSubscriptionTierRequestBody("full", options), {
      tier: "full", consumer_id: `watchlist:global:${GATE_INVERSE}`, intervals: ["5m"],
    });
  }
  assert.equal(buildFullSubscriptionIntervalSignature(["5m", "1m"]), "1m|5m");
  assert.equal(watchlistSeriesKey("spot:BTCUSDT", resolveKlineSeriesIdentity("binance")), "");
});

test("a subscription on the exchange's own series is sent again with the row's saved series", () => {
  const seriesKey = watchlistSeriesKey(GATE_INVERSE, CONTRACTS);
  const own = parseSubscription({ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"] });
  const moved = parseSubscription({ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"],
    identity: CONTRACTS_WIRE, series_intervals: ["5m"] });

  assert.equal(shouldResyncFullSubscriptionIntervals({
    tier: "full", desiredIntervals: ["5m"], desiredSeriesKey: seriesKey,
    observedSignature: buildFullSubscriptionIntervalSignature(own.intervals, subscriptionSeriesKey(own)),
  }), true);
  assert.equal(shouldResyncFullSubscriptionIntervals({
    tier: "full", desiredIntervals: ["5m"], desiredSeriesKey: seriesKey,
    observedSignature: buildFullSubscriptionIntervalSignature(moved.intervals, subscriptionSeriesKey(moved)),
  }), false);
  assert.deepEqual(subscriptionFullSeries(moved), { seriesKey, identity: CONTRACTS, intervals: ["5m"] });
  assert.equal(subscriptionFullSeries(own), null);
});

test("a backend series this client cannot read is never taken for a saved one", () => {
  const unreadable = parseSubscription({ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"], identity_unreadable: true });
  const unknownField = parseSubscription({ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"],
    identity: { ...CONTRACTS_WIRE, listing: "x" }, series_intervals: ["5m"] });

  for (const subscription of [unreadable, unknownField]) {
    assert.equal(subscriptionSeriesKey(subscription), "unreadable");
    // Neither the exchange's own series nor any saved one.
    assert.deepEqual(subscriptionFullSeries(subscription),
      { seriesKey: "unreadable", identity: {}, intervals: [], unreadable: true });
  }
  assert.throws(() => parseSubscription({ symbol: GATE_INVERSE, tier: "full", identity: "contract_count" }),
    /identity/);
});

test("a followed series is counted at the intervals the backend follows it at", () => {
  const summary = getFollowedSeriesResourceSummary(["5m"], ["5m"]);
  assert.deepEqual([summary.nativeCount, summary.customCount, summary.totalIntervals], [1, 0, 1]);
  const derived = getFollowedSeriesResourceSummary(["1m", "1h"], ["1h", "2h"]);
  assert.deepEqual([derived.nativeCount, derived.customCount, derived.totalIntervals], [1, 1, 2]);
});
