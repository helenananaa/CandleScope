import assert from "node:assert/strict";
import test from "node:test";
import { epochSeconds } from "../../../test/testHelpers.js";
import { ForegroundPreloadGate } from "../../market-data/foregroundPreloadGate.js";
import { SharedMarketCache } from "../../market-data/manager/sharedMarketCache.js";
import { syntheticRequest } from "../../market-data/synthetic/syntheticSeries.js";
import { registerSharedMarketCache } from "../../cache-gc/sharedMarketCacheOwner.js";
import { parseIndicatorPayloadEnvelope } from "../indicatorContracts.js";
import { IndicatorDataManager } from "../indicatorDataManager.js";
import { normalizeParsedIndicatorPayload } from "../indicatorPayloadRuntime.js";
import { buildIndicatorCacheContext, resetIndicatorResultCache } from "../indicatorResultCacheStore.js";
import { IndicatorResultManager } from "../indicatorResultManager.js";
import type { IndicatorComputeRequest, IndicatorPayloadEnvelope } from "../indicatorTypes.js";

const instrument = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "1m" };
const bars = [60, 120, 180].map(time => ({
  time: epochSeconds(time), open: 10, high: 20, low: 5, close: 12, volume: 1, is_closed: true,
}));
const definition = { id: "hist", engineName: "MACD", params: {} };

function sample() {
  const data = bars.map(({ time }, i) => ({ time, value: i - 1 }));
  const colorData = data.map(({ time, value }) => ({ time, color: value > 0 ? "green" : "red" }));
  return parseIndicatorPayloadEnvelope({
    ok: true, meta: { nested: { offset: 3 } },
    lines: [{ name: "Hist", data, colorData }],
    series: [{ id: "hist", localId: "hist", data, style: { title: "Hist", colorData } }],
  });
}

function publish(source: IndicatorPayloadEnvelope) {
  return new IndicatorResultManager().publishCompute(null, source, "live-builtin");
}

test("only the matching data in one publication shares a deeply frozen, detached copy", () => {
  const source = sample();
  const original = structuredClone(source);
  const first = publish(source);
  const second = publish(source);
  const a = first.lines[0]!, b = first.series[0]!;
  assert.deepEqual(first, original);
  assert.deepEqual(second, original);
  assert.equal(a.data, b.data);
  assert.equal(a.colorData, b.style.colorData);
  assert.notEqual(a.data, source.lines[0]!.data);
  assert.notEqual(a.data[0], source.series[0]!.data[0]);
  assert.notEqual(a.data, second.lines[0]!.data);
  assert.notEqual(a.data[0], second.lines[0]!.data[0]);
  assert.notEqual(b.style.colorData![0], second.lines[0]!.colorData![0]);
  assert.notEqual(first.meta!.nested, second.meta!.nested);
  for (const obj of [first, first.lines, a, b.style, a.data, a.data[0], a.colorData, a.colorData![0], first.meta!.nested]) {
    assert.ok(Object.isFrozen(obj));
  }
  assert.throws(() => { a.data[0]!.value = 8; }, TypeError);
  assert.throws(() => { b.style.colorData!.pop(); }, TypeError);
  source.lines[0]!.data[0]!.value = 42;
  source.series[0]!.style.colorData![1]!.color = "blue";
  (source.meta!.nested as { offset: number }).offset = 0;
  assert.deepEqual(first, original);
  assert.deepEqual(second, original);
});

test("compare every timestamp, value, sign of zero and histogram color, including interior corrections", () => {
  const changes: Array<(p: IndicatorPayloadEnvelope) => void> = [
    p => { p.series[0]!.data[1]!.time++; },
    p => { p.series[0]!.data[1]!.value = 1e-12; },
    p => { p.series[0]!.data[1]!.value = -0; },
    p => { p.series[0]!.data.pop(); },
    p => { p.series[0]!.style.title = "Other"; },
  ];
  for (const change of changes) {
    const input = sample();
    change(input);
    const output = publish(input);
    assert.deepEqual(output, input);
    assert.notEqual(output.lines[0]!.data, output.series[0]!.data);
  }
  const input = sample();
  input.series[0]!.style.colorData![1]!.color = "blue";
  const output = publish(input);
  assert.deepEqual(output, input);
  assert.equal(output.lines[0]!.data, output.series[0]!.data);
  assert.notEqual(output.lines[0]!.colorData, output.series[0]!.style.colorData);
  assert.equal(normalizeParsedIndicatorPayload(output, "chart-a").lines[0]!.colorData![1]!.color, "blue");
});

test("extended, sparse and unsuccessful outputs retain the structured clone contract", () => {
  const changes: Array<(p: IndicatorPayloadEnvelope) => void> = [
    p => { p.ok = false; },
    p => { p.ok = null; },
    p => { p.series[0]!.data[1]!.color = "pink"; },
    p => { p.lines[0]!.colorData![1]!.value = 0; },
    p => { p.lines[0]!.data[0]!.value = NaN; },
    p => { p.lines[0]!.data.length++; },
    p => { Object.assign(p.lines[0]!.data[1]!, { note: { extra: [1, 2] } }); },
  ];
  for (const change of changes) {
    const input = sample();
    change(input);
    const output = publish(input);
    assert.deepEqual(output, structuredClone(input));
    assert.notEqual(output.lines[0]!.data, output.series[0]!.data);
    assert.notEqual(output.lines[0]!.data, input.lines[0]!.data);
    assert.ok(Object.isFrozen(output.series[0]!.data[0]));
  }
  const normal = new IndicatorResultManager().publishCompute(null, sample());
  assert.notEqual(normal.lines[0]!.data, normal.series[0]!.data);
});

test("cache reuses only owned point arrays, isolates shallow-frozen inputs and replaces corrected points", t => {
  resetIndicatorResultCache();
  t.after(resetIndicatorResultCache);
  const cache = new SharedMarketCache();
  const token = cache.beginRead(instrument);
  cache.admitResponse(token, { data: bars, endpoint: "history" });
  token.release();
  t.after(registerSharedMarketCache(cache));
  const manager = new IndicatorResultManager();
  const context = buildIndicatorCacheContext(instrument);
  const source = sample();
  const normalized = normalizeParsedIndicatorPayload(publish(source), definition.id);
  const initial = manager.snapshot(definition, context, normalized);
  assert.ok(initial);
  const first = initial.normalized.lines[0]!;
  assert.notEqual(first, normalized.lines[0]);
  assert.equal(first.data, normalized.lines[0]!.data);
  assert.equal(first.colorData, normalized.lines[0]!.colorData);
  normalized.lines[0]!.name = "changed";
  assert.equal(first.name, "Hist");
  const changed = manager.point(definition, context, { Hist: 80 }, 180);
  assert.ok(changed);
  assert.notEqual(changed.normalized.lines[0]!.data, first.data);
  assert.equal(changed.normalized.lines[0]!.data.at(-1)!.value, 80);
  assert.equal(first.data.at(-1)!.value, 1);
  const external = normalizeParsedIndicatorPayload(source, definition.id);
  Object.freeze(external.lines[0]!.data);
  const detached = manager.snapshot(definition, context, external);
  assert.ok(detached);
  external.lines[0]!.data[1]!.value = 90;
  assert.equal(detached.normalized.lines[0]!.data[1]!.value, 0);
  assert.notEqual(detached.normalized.lines[0]!.data, external.lines[0]!.data);
});

test("shared live requests keep separate results for subscribers, periods and revisions", async t => {
  const gate = new ForegroundPreloadGate(0);
  const cache = new SharedMarketCache();
  const manager = new IndicatorDataManager({ cache, gate, coalesceMs: 0 });
  t.after(() => { manager.dispose(); gate.dispose(); });
  let requests = 0;
  t.mock.method(globalThis, "fetch", async (_url: string, options: RequestInit) => {
    const body = JSON.parse(String(options.body)) as { requests: { clientId: string; jobKey: string }[] };
    requests++;
    return Response.json({ ok: true, results: body.requests.map(({ clientId, jobKey }) =>
      ({ clientId, jobKey, payload: sample() })) });
  });
  const run = async (id: string, request: IndicatorComputeRequest) => {
    const response = await manager.compute({ jobs: [{ clientId: id, jobKey: id, request }] });
    assert.equal(response.results[0]!.clientId, id);
    return response.results[0]!.payload;
  };
  for (const interval of ["1m", "5m"]) {
    const series = { ...instrument, interval };
    const token = cache.beginRead(series);
    cache.admitResponse(token, { data: bars, endpoint: "history" });
    token.release();
  }
  const request = { ...instrument, mode: "builtin", name: "MACD", ohlcv: bars };
  const [a, b, c] = await Promise.all([run("a", request), run("b", request), run("c", { ...request, interval: "5m" })]);
  assert.equal(requests, 2);
  for (const output of [a, b, c]) {
    assert.equal(output.lines[0]!.data, output.series[0]!.data);
    assert.deepEqual(output, sample());
  }
  assert.notEqual(a.lines[0]!.data, b.lines[0]!.data);
  assert.notEqual(a.lines[0]!.data, c.lines[0]!.data);
  const old = run("late", request);
  cache.admitRealtime(instrument, { ...bars[0]!, close: 14 }, "bar.amended");
  await assert.rejects(old, { name: "AbortError" });
  const replayContext = { sessionId: "test", trackId: "track", dataEpoch: "v1", revealedBoundaryMs: 180000 };
  const chartInput = { seriesId: "renko", generation: "g", revision: 1,
    request: syntheticRequest({ ...instrument, interval: "5m" }, "renko", {}, 60, 180) };
  for (const variant of [{ mode: "script", language: "python", script: "x" }, { replayContext }, { chartInput }]) {
    const other = await run("other", { ...request, interval: "5m", ...variant });
    assert.deepEqual(other, sample());
    assert.notEqual(other.lines[0]!.data, other.series[0]!.data);
    assert.notEqual(other.lines[0]!.data, c.lines[0]!.data);
  }
  assert.equal(manager.results.diagnostics().completed, 0);
});

test("custom executors never opt into the default live builtin representation", async t => {
  const cache = new SharedMarketCache();
  const token = cache.beginRead(instrument);
  cache.admitResponse(token, { data: bars, endpoint: "history" });
  token.release();
  const gate = new ForegroundPreloadGate(0);
  t.after(() => gate.dispose());
  for (const key of ["compute", "backendCompute"]) {
    const manager = new IndicatorDataManager({ cache, gate, coalesceMs: 0,
      [key]: async ({ jobs }: { jobs: { clientId: string; jobKey: string }[] }) =>
        ({ ok: true, results: jobs.map(({ clientId, jobKey }) => ({ clientId, jobKey, payload: sample() })) }),
    });
    t.after(() => manager.dispose());
    const request = { ...instrument, mode: "builtin", name: "MACD", ohlcv: bars };
    const { results } = await manager.compute({ jobs: [{ request, clientId: key, jobKey: key }] });
    const output = results[0]!.payload;
    assert.deepEqual(output, sample());
    assert.notEqual(output.lines[0]!.data, output.series[0]!.data);
  }
});
