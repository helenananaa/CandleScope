import assert from "node:assert/strict";
import test from "node:test";
import { studyPresets } from "../studyCatalog.js";
import { projectStudy } from "../studyProjection.js";
import type { StudyBar } from "../studyCalculation.js";
import { alignMarketSamples, marketWindow } from "../useStudyMarket.js";
import { readMarket } from "../liveStudyMarket.js";
import { footprintBuckets, volumeProfile, visibleVolumeRows, visibleSessionGroups } from "../studyVolume.js";
import { templateEntries, templateLayout, parseLibrary } from "../indicatorLibrary.js";
import { isIndicatorAppearanceParam, indicatorCalculationParams } from "../indicatorAppearance.js";
import { mergeLinkedIndicators } from "../../chart-workspace/chartWorkspaceLinkModel.js";
import { reconcilePersistedIndicatorDefinitions } from "../activeIndicatorStore.js";

const rows = Array.from({ length: 12 }, (_, i) => ({
  time: 3600 * i,
  open: 10,
  close: 11,
  low: 10,
  high: 12,
  volume: 6,
  closed: true,
})) satisfies StudyBar[];
const preset = (code: string) => studyPresets(true).find((p) => p.engineName === code)!;

test("metric requests use bounded history, preserving settled funding while excluding preview and future rows", async (t) => {
  const identity = { exchange: "binance", marketType: "futures", symbol: "BTCUSDT" };
  const apiCalls: URL[] = [];
  const timestamp = 1700000000000;
  t.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input, "http://localhost");
    apiCalls.push(url);
    const channel = url.searchParams.get("channel");
    if (url.pathname.endsWith("/long-short-ratio")) {
      return Response.json({ data: [{ time: timestamp, value: 1.04 }] });
    }
    const key = {
      exchange: identity.exchange,
      market_type: identity.marketType,
      symbol: identity.symbol,
      channel,
      params: {},
    };
    const data = [-1, 0, 1].map((offset) => ({
      key,
      topic: "binance:futures:BTCUSDT@" + String(channel),
      channel,
      source: "http",
      sequence: null,
      event_time_ms: timestamp + offset,
      received_at_ms: timestamp + offset,
      data:
        channel === "open_interest"
          ? { open_interest: 15 + offset }
          : {
              funding_rate: 0.0002,
              funding_time_ms: timestamp + offset,
              is_final: offset >= 0,
              sample_kind: offset >= 0 ? "settlement" : "preview",
            },
    }));
    return Response.json({
      type: "market.history",
      key,
      count: data.length,
      data,
      coverage: { earliest_ms: timestamp - 1, latest_ms: timestamp + 1, complete: true },
    });
  });
  const read = (code: string) =>
    readMarket(code, identity, "1h", timestamp - 3600000, timestamp, new AbortController().signal);
  assert.deepEqual(await read("FUNDING_HEAT"), [{ time: timestamp, value: 0.0002 }]);
  assert.deepEqual(await read("OI_DELTA"), [
    { time: timestamp - 1, value: 14 },
    { time: timestamp, value: 15 },
  ]);
  assert.deepEqual(await read("LSR"), [{ time: timestamp, value: 1.04 }]);
  for (const url of apiCalls.slice(0, 2)) {
    assert.equal(url.searchParams.get("start_ms"), String(timestamp - 3600000));
    assert.equal(url.searchParams.get("end_ms"), String(timestamp));
  }
  assert.equal(apiCalls[1]!.searchParams.get("period"), "1h");
  assert.equal(apiCalls[2]!.searchParams.get("symbol"), "BTCUSDT");
  const range = marketWindow({ time: { from: 65000, to: 81000 } }, 1000, 200000, 60, 300)!;
  assert.equal(range.startMs, 59700000);
  assert.equal(range.endMs, 90059999);
});

test("an unavailable older account ratio page keeps the already published observations", async (t) => {
  const data = Array.from({ length: 500 }, (_, i) => ({ time: (i + 10) * 300000, value: 1.3 }));
  let reads = 0;
  t.mock.method(globalThis, "fetch", async () => {
    reads++;
    return reads === 1 ? Response.json({ data }) : Response.json({ detail: "temporary error" }, { status: 502 });
  });
  const published: number[] = [];
  await assert.rejects(
    readMarket(
      "LSR",
      { exchange: "binance", marketType: "futures", symbol: "BTCUSDT" },
      "5m",
      0,
      510 * 300000,
      new AbortController().signal,
      (page) => published.push(page.length),
    ),
  );
  assert.equal(reads, 2);
  assert.deepEqual(published, [500]);
});

test("linked copies and templates preserve per-instance parameters, style and visible pane order, excluding scripts", () => {
  const one = { ...preset("KDJ"), visible: true, params: { period: 9, plotColor0: "#123456" } };
  const two = { ...one, id: "study-kdj-two", params: { period: 18, plotColor0: "#ff0000" } };
  const entries = templateEntries([
    one,
    two,
    { id: "custom", engineName: "SCRIPT", kind: "script", script: "private" },
  ]);
  const layout = templateLayout(
    { order: ["main", "separate-study-kdj-two", "external", "separate-study-kdj"], heights: [400, 130, 40, 90] },
    entries,
  );
  assert.deepEqual(layout, {
    order: ["main", "separate-study-kdj-two", "separate-study-kdj"],
    heights: [400, 130, 90],
  });
  const store = { favorites: [one.id], recent: [one.id], templates: [{ name: "A", entries, layout }] };
  assert.deepEqual(parseLibrary(JSON.stringify(store)), store);
  assert.equal(entries.length, 2);
  assert.ok(!JSON.stringify(entries).includes("private"));
  assert.equal(entries[0]!.params.period, 9);
  assert.equal(entries[1]!.params.plotColor0, "#ff0000");
  const target = mergeLinkedIndicators([one, two], [{ ...two, visible: false, params: { period: 24 } }, one], {
    definitions: true,
    visual: true,
    parameters: true,
    paneLayout: true,
  });
  assert.equal(target[0]!.params!.period, 24);
  assert.equal(target[0]!.visible, false);
  assert.equal(target[1]!.params!.period, 9);
  assert.notEqual(target[0]!.bindingId, target[1]!.bindingId);
  const result = reconcilePersistedIndicatorDefinitions([one, two], target, undefined, () =>
    assert.fail("sent a chart study to the hosted calculator"),
  );
  assert.deepEqual(result, target);
});

test("malformed storage cannot introduce duplicate IDs, nonnumeric heights or executable content", () => {
  const entries = templateEntries([preset("WMA")]);
  const invalid = { name: "A", entries: [entries[0], entries[0]], layout: null };
  assert.equal(parseLibrary(JSON.stringify({ templates: [invalid] })).templates.length, 0);
  assert.equal(
    parseLibrary(
      JSON.stringify({ templates: [{ name: "B", entries, layout: { order: ["main"], heights: [-9] } }] }),
    ).templates.length,
    0,
  );
  assert.deepEqual(parseLibrary("{"), { favorites: [], recent: [], templates: [] });
});

test("volume distribution conserves positive volume and includes complete edge sessions", () => {
  const profile = volumeProfile(
    [rows[0]!, { ...rows[1]!, low: 11, high: 11, volume: 2 }, { ...rows[1]!, volume: NaN }],
    2,
  )!;
  assert.deepEqual([...profile.levels], [3, 5]);
  assert.equal(profile.poc, 1);
  assert.equal(volumeProfile([{ time: 0, volume: 10 }], 3), null);
  const all = Array.from({ length: 20000 }, (_, i) => ({ time: i * 3600 }));
  let calls = 0;
  const visible = visibleVolumeRows(
    all,
    (row) => {
      calls++;
      return Number(row.time) / 3600 - 25;
    },
    3,
    1,
  );
  assert.ok(calls < 40);
  assert.deepEqual(visible, all.slice(25, 29));
  assert.deepEqual(visibleSessionGroups(all, visible, "day"), [all.slice(24, 48)]);
});

test("the footprint only bins observed aggressor quantities in the correct half-open candle", () => {
  const tape = [
    { price: 10.1, tradeTimeMs: 3599999, quantity: 2, aggressorSide: "sell" as const },
    { price: 12, tradeTimeMs: 3600000, quantity: 3, aggressorSide: "buy" as const },
    { price: 10, tradeTimeMs: 7200000, quantity: 90, aggressorSide: "buy" as const },
    { price: 15, tradeTimeMs: 3600001, quantity: 90, aggressorSide: "buy" as const },
  ];
  const distribution = footprintBuckets([rows[0]!, rows[1]!, rows[4]!], tape, 3600, 2);
  assert.equal(distribution.size, 2);
  assert.deepEqual([...distribution.get(0)!.sell], [2, 0]);
  assert.deepEqual([...distribution.get(1)!.buy], [0, 3]);
  assert.equal(footprintBuckets(rows, [], 3600, 2).size, 0);
});

test("OI delta never spans a missing sample, LSR takes the last sample, funding heat is bounded and causal", () => {
  const observations = [
    { time: 3600000, value: 15 },
    { time: 0, value: 10 },
    { time: 3600000, value: 16 },
    { time: 4 * 3600000, value: 25 },
    { time: 12 * 3600000, value: 80 },
  ];
  const oi = alignMarketSamples(rows, observations, "OI_DELTA", 3600);
  assert.ok(Number.isNaN(oi[0]));
  assert.equal(oi[1], 6);
  assert.ok(oi.slice(2).every(Number.isNaN));
  const ratio = alignMarketSamples(rows, observations, "LSR", 3600);
  assert.equal(ratio[0], 10);
  assert.equal(ratio[1], 16);
  assert.ok(Number.isNaN(ratio[11]));
  const settled = alignMarketSamples(rows, [{ time: 3600000, value: -0.0005 }], "FUNDING_HEAT", 3600);
  const heat = preset("FUNDING_HEAT");
  const { indicator, bgcolors } = projectStudy(heat, { id: "funding", plots: [settled] }, rows, true);
  assert.deepEqual(indicator.lines[0]!.data, [{ time: 3600, value: -0.05, color: "#dc2626" }]);
  assert.equal(bgcolors[0]!.regions!.length, 8);
  assert.equal(bgcolors[0]!.regions![0]!.time, 3600);
  assert.ok(isIndicatorAppearanceParam(heat, "plotColor1"));
  assert.deepEqual(indicatorCalculationParams(heat), { saturation: 0.02 });
});

test("trend lines suppress bridges between runs and VWAP sessions", () => {
  const trend = preset("SUPERTREND");
  const { indicator } = projectStudy(
    trend,
    { id: trend.id, plots: [Float64Array.from([1, 2, NaN, NaN, 5]), Float64Array.from([NaN, NaN, 4, 3, NaN])] },
    rows,
    true,
  );
  assert.equal(indicator.lines[0]!.data[1]!.color, "transparent");
  assert.equal(indicator.lines[0]!.data[0]!.color, undefined);
  const vwap = preset("VWAP");
  const session = projectStudy(
    vwap,
    { id: vwap.id, plots: [Float64Array.from([1, 2, 3])] },
    [
      { ...rows[0]!, time: 82800 },
      { ...rows[1]!, time: 86400 },
      { ...rows[2]!, time: 90000 },
    ],
    true,
  );
  assert.equal(session.indicator.lines[0]!.data[0]!.color, "transparent");
  const isolated = projectStudy(
    vwap,
    { id: vwap.id, plots: [Float64Array.from([1, 2])] },
    [
      { ...rows[0]!, time: 0 },
      { ...rows[1]!, time: 86400 },
    ],
    true,
  );
  assert.equal(isolated.indicator.lines[0]!.type, "dots");
  const ratio = preset("LSR");
  const sparse = projectStudy(ratio, { id: ratio.id, plots: [Float64Array.from([1, NaN, NaN, 2])] }, rows, true);
  assert.equal(sparse.indicator.lines[0]!.type, "dots");
  assert.deepEqual(
    sparse.indicator.lines[0]!.data.map((p) => p.time),
    [0, 10800],
  );
});
