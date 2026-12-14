import assert from "node:assert/strict";
import test from "node:test";
import { act } from "react";
import { mountMarketRuntime } from "../../../test/marketRuntimeProbe.js";
import { structuralMock } from "../../../test/testHelpers.js";
import { buildSeriesWindowKey } from "../../market-data/window/seriesWindowKey.js";
import { advancedMarketDataStore } from "../advancedMarketDataStore.js";
import { marketMetricSelectionStore } from "../marketMetricSelectionStore.js";
import { useAdvancedMarketDataRuntime } from "../useAdvancedMarketDataRuntime.js";

test("observed OI walks older local pages without assuming source coverage", async t => {
  const session = { exchange: "fixture", marketType: "futures", symbol: "TEST", interval: "5m" };
  const seriesKey = buildSeriesWindowKey(session);
  const requests: URLSearchParams[] = [];
  t.mock.method(globalThis, "fetch", async (input: unknown) => {
    const params = new URL(String(input), "http://localhost").searchParams;
    requests.push(params);
    const end = Number(params.get("end_ms"));
    const more = requests.length < 10;
    const key = { exchange: session.exchange, market_type: session.marketType, symbol: session.symbol,
      channel: "open_interest", params: {} };
    return Response.json({ type: "market.history", key, count: 1, has_more: more, next_end_ms: more ? end - 1 : null,
      coverage: { earliest_ms: end, latest_ms: end, complete: false, basis: "observations_only", ranges: [] },
      data: [{ key, topic: "test", channel: "open_interest", event_time_ms: end, received_at_ms: end,
        source: "http", sequence: null, data: { open_interest: requests.length } }] });
  });
  const options = structuralMock<Parameters<typeof useAdvancedMarketDataRuntime>[0]>({
    session: { view: { ...session, exchangeConfig: { raw: { channels: [{ channel: "open_interest",
      market_types: ["futures"], history: true, realtime: false, history_policy: { empty_page_semantics: "inconclusive" } }] } } } },
    seriesStore: { seriesKey, snapshot: () => [] },
    dataMeta: { seriesKey, firstTime: 1700000000, lastTime: 1700000600 },
  });
  marketMetricSelectionStore.add("market:open-interest");
  await mountMarketRuntime(t, () => useAdvancedMarketDataRuntime(options));
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 150)); });
  assert.deepEqual(requests.map(p => Number(p.get("end_ms"))), Array.from({ length: 10 }, (_, i) => 1700000600000 - i));
  assert.ok(requests.slice(1).every(p => p.get("mode") === "local_only"));
  const history = advancedMarketDataStore.getMetricsSnapshotForPeriods("fixture:futures:TEST", null, "5m");
  assert.equal(history.openInterestHistory.length, 10);
});
