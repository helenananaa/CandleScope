import assert from "node:assert/strict";
import test from "node:test";
import { fetchSeries, parseExtensions, parseSeries, type FieldInput, type IndicatorEntry, type SeriesEntry } from "../../plugins/extensionCatalog.js";
import { alignObservations, extensionPreset, projectExtension, resolveExtension } from "../extensionIndicators.js";
import { watchStudies } from "../useExtensionStudies.js";

const market = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" };
const common = { pluginId: "sample.data", instanceId: "a".repeat(32), credentialRevision: "" };
const input: FieldInput = { type: "series", source: "daily", field: "count", maxAgeMs: 10000 };
const source: SeriesEntry = {
  ...common, id: "daily", kind: "series-provider/1", modes: ["live"],
  configuration: { title: "Data", fields: [{ id: "count", unit: "posts" }],
    bindings: [{ ...market, asset: "bitcoin" }], timing: "published", cacheTtlSeconds: 30 },
};
const plot: IndicatorEntry = {
  ...common, id: "mentions", kind: "indicator/1", modes: ["live"],
  configuration: { title: "Mentions", color: "#336699", plot: "histogram", input },
};

test("paged series validate declarations, ranges and completed window receipts", async () => {
  const paging = { pageSize: 5, maxPages: 3, lookbackMs: 100, incremental: true };
  const paged = { ...source, configuration: { ...source.configuration, paging } };
  assert.deepEqual(parseExtensions({ contributions: [paged] }), [paged]);
  for (const change of [{ maxPages: 17 }, { pageSize: 0 }, { lookbackMs: 0 }, { incremental: "true" }])
    assert.throws(() => parseExtensions({ contributions: [
      { ...paged, configuration: { ...paged.configuration, paging: { ...paging, ...change } } },
    ] }));
  const signal = new AbortController().signal;
  for (const [startMs, endMs] of [[0, 101], [2, 1], [NaN, 1], [-1, 0], [0, Date.now() + 10000]] as const)
    await assert.rejects(fetchSeries(paged, market, signal, { startMs, endMs }), { code: "INVALID_RANGE" });
  await assert.rejects(fetchSeries(source, market, signal, { startMs: 0, endMs: 1 }), { code: "INVALID_RANGE" });
  const receipt = { asset: "bitcoin", observedAtMs: 103, paging: { pages: 2, endMs: 101, incremental: false },
    observations: [{ eventTimeMs: 1, availableAtMs: 102, values: { count: 0 }, revision: 0 }] };
  assert.deepEqual(parseSeries(paged, market, receipt), receipt);
  for (const change of [{ pages: 4 }, { endMs: 102 }, { endMs: 0 }, { endMs: 104 }, { incremental: 1 }])
    assert.throws(() => parseSeries(paged, market, { ...receipt, paging: { ...receipt.paging, ...change } }));
});

test("stable references bind only within one active package and instance", () => {
  const catalog = parseExtensions({ contributions: [source, plot] });
  const preset = extensionPreset(plot);
  assert.equal(resolveExtension(preset, catalog)?.source, source);
  assert.equal(resolveExtension(preset, [plot, { ...source, instanceId: "other" }]), null);
  assert.equal(resolveExtension(preset, [plot, { ...source, pluginId: "other" }]), null);
  assert.equal(resolveExtension({ ...preset, language: "pyne", script: "original" }, catalog), null);
  assert.equal(resolveExtension({ ...preset, kind: "script" }, catalog), null);
  assert.throws(() => parseExtensions({ contributions: [plot, plot] }));
  assert.throws(() => parseExtensions({ contributions: [{ ...plot, modes: ["backtest"] }] }));
  assert.throws(() => parseExtensions({ contributions: [{ ...plot, kind: "indicator/2" }] }));
  const titled = (title: string) => ({ ...plot, configuration: { ...plot.configuration, title } });
  assert.equal(parseExtensions({ contributions: [source, titled("📈".repeat(80))] }).length, 2);
  assert.throws(() => parseExtensions({ contributions: [titled("📈".repeat(81))] }));
});

test("as-of alignment respects bar open seconds, revision timestamps, zero, expiry and explicit nulls", () => {
  const row = (event: number, release: number, count: number | null, revision = 1) =>
    ({ eventTimeMs: event * 1000, availableAtMs: release * 1000, revision, values: { count } });
  const observations = [
    row(10, 11, 0), row(10, 12, 4, 2), row(12, 13.001, 9), row(10, 15, 100, 3), row(16, 16, null),
    row(20, 21, 3),
  ];
  const bars = [10, 11, 12, 13, 14, 15, 16, 17, 21, 29, 30].map(time => ({ time }));
  const actual = alignObservations(bars, observations, input);
  assert.deepEqual(actual, [[11, 0], [12, 4], [13, 4], [14, 9], [15, 9], [21, 3], [29, 3]]
    .map(([time, value]) => ({ time, value })));
  assert.deepEqual(alignObservations(bars.slice(0, 4), observations, input), actual.slice(0, 3));
  const line = { ...plot, configuration: { ...plot.configuration, plot: "line" as const } };
  const points = projectExtension(extensionPreset(line), line, actual, null, bars).lines![0]!.data;
  assert.equal(points.find(p => p.time === 15)?.color, "transparent");
  assert.equal(points.find(p => p.time === 21)?.color, undefined);
  assert.equal(projectExtension(extensionPreset(plot), plot, actual, null, bars).lines![0]!.data, actual);
});

test("a response cannot substitute an asset or publish an observation beyond its reading time", () => {
  const row = { eventTimeMs: 0, availableAtMs: 1, values: { count: 0 }, revision: 0 };
  const receipt = { asset: "bitcoin", observedAtMs: 1, observations: [row] };
  assert.deepEqual(parseSeries(source, market, receipt), receipt);
  assert.throws(() => parseSeries(source, { ...market, symbol: "ETHUSDT" }, receipt));
  assert.throws(() => parseSeries(source, market, { ...receipt, asset: "ethereum" }));
  assert.throws(() => parseSeries(source, market, { ...receipt, observedAtMs: 0 }));
  assert.throws(() => parseSeries(source, market, { ...receipt, observations: [{ ...row, values: {} }] }));
});

test("two plots share a read, ticks do not spend vendor credits, disposal fences late results", async () => {
  const slots = [plot, { ...plot, id: "other" }].map(entry => {
    const item = extensionPreset(entry);
    return { item, binding: resolveExtension(item, [source, entry]) };
  });
  let finish!: () => void;
  let calls = 0;
  let updates = 0;
  let signal!: AbortSignal;
  const watcher = watchStudies(market, async (_source, _market, s) => {
    calls++;
    signal = s;
    await new Promise<void>(done => { finish = done; });
    return { observations: [], asset: "bitcoin", observedAtMs: 1 };
  });
  watcher.subscribe(() => { updates++; });
  for (let i = 0; i < 5; i++) watcher.update(slots, []);
  assert.equal(calls, 1);
  watcher.dispose();
  assert.ok(signal.aborted);
  finish();
  await new Promise<void>(resolve => setImmediate(resolve));
  assert.equal(updates, 0);
});

test("slow calculation finishes while incoming ticks replace only the queued tail", async () => {
  const math: IndicatorEntry = { ...plot, configuration: {
    ...plot.configuration, input: { type: "close", window: 2 },
  } };
  const item = extensionPreset(math);
  const calls: number[][] = [];
  let finish!: () => void;
  let updates = 0;
  const slots = [{ item, binding: resolveExtension(item, [math]) }];
  const watcher = watchStudies(market, undefined, async (_entry, close) => {
      calls.push(close);
      if (calls.length === 1) await new Promise<void>(done => { finish = done; });
      return close;
    });
  watcher.subscribe(() => { updates++; });
  for (let close = 1; close < 10; close++) {
    watcher.update(slots, [0, 1, close].map((value, time) =>
      ({ time, open: 0, high: 10, low: 0, close: value, volume: 1, closed: false })));
  }
  assert.deepEqual(calls, [[1, 1]]);
  finish();
  await new Promise<void>(resolve => setImmediate(resolve));
  assert.deepEqual(calls, [[1, 1], [1, 9]]);
  assert.equal(updates, 2);
  watcher.dispose();
});

test("adding or editing sibling charts keeps publications and releases the last consumer", async () => {
  const second = { ...plot, id: "other" };
  const math: IndicatorEntry = { ...plot, id: "average", configuration: {
    ...plot.configuration, input: { type: "close", window: 2 },
  } };
  const slot = (entry: IndicatorEntry) => {
    const item = extensionPreset(entry);
    return { item, binding: resolveExtension(item, [entry, source]) };
  };
  const rows = [{ time: 1, open: 1, high: 2, low: 1, close: 2, volume: 1, closed: false }];
  const reads: AbortSignal[] = [];
  const calls: AbortSignal[] = [];
  const watcher = watchStudies(market, async (_entry, _market, signal) => {
    reads.push(signal);
    return { asset: "bitcoin", observations: [], observedAtMs: Date.now() };
  }, async (_entry, close, _params, signal) => {
    calls.push(signal);
    return close;
  });
  try {
    watcher.update([slot(plot)], rows);
    await new Promise<void>(resolve => setImmediate(resolve));
    const receipt = [...watcher.snapshot().values()][0]!;
    assert.ok(receipt.series);
    watcher.update([slot(plot), slot(second), slot(math)], rows);
    assert.deepEqual([...watcher.snapshot().values()], [receipt]);
    const changed = slot(math);
    changed.item.params = { period: 3 };
    watcher.update([slot(second), changed], rows);
    assert.equal(reads.length, 1);
    assert.equal(reads[0]!.aborted, false);
    assert.equal(calls.length, 2);
    assert.equal(calls[0]!.aborted, true);
    assert.deepEqual([...watcher.snapshot().values()], [receipt]);
    watcher.update([changed], rows);
    assert.equal(reads[0]!.aborted, true);
    assert.equal(watcher.snapshot().size, 0);
    assert.equal(calls.length, 2);
    await new Promise<void>(resolve => setImmediate(resolve));
    assert.deepEqual([...watcher.snapshot().values()][0]!.calculation?.values, [2]);
  } finally {
    watcher.dispose();
  }
  assert.equal(calls[1]!.aborted, true);
  assert.equal(watcher.snapshot().size, 0);
});

test("temporary failures retry only the latest input and share the renewed source", async () => {
  const { PluginPlatformApiError } = await import("../../plugins/pluginPlatformApi.js");
  const math: IndicatorEntry = { ...plot, id: "math", configuration: {
    ...plot.configuration, input: { type: "close", window: 2 },
  } };
  const slots = [math, plot, { ...plot, id: "other" }].map(entry => ({
    item: extensionPreset(entry), binding: resolveExtension(extensionPreset(entry), [entry, source]),
  }));
  let reads = 0, calls = 0;
  const watcher = watchStudies(market, async () => {
    if (++reads === 1) throw new PluginPlatformApiError("timeout", 409, "TIMEOUT");
    return { observedAtMs: Date.now(), observations: [], asset: "bitcoin" };
  }, async (_, close) => {
    if (++calls === 1) throw new PluginPlatformApiError("busy", 409, "BUSY");
    return close;
  });
  const tick = (close: number) => watcher.update(slots,
    [{ time: 1, open: 1, high: 200, low: 0, close, volume: 1, closed: false }]);
  try {
    tick(1);
    await new Promise(r => setImmediate(r));
    for (let i = 2; i <= 100; i++) tick(i);
    assert.equal(calls, 1);
    await new Promise(r => setTimeout(r, 620));
    assert.equal(calls, 2);
    assert.equal(reads, 2);
    assert.deepEqual([...watcher.snapshot().values()].find(v => v.calculation)?.calculation?.values, [100]);
  } finally { watcher.dispose(); }
});

test("a denied shared read waits for explicit retry and double clicks coalesce", async () => {
  const { PluginPlatformApiError } = await import("../../plugins/pluginPlatformApi.js");
  let calls = 0;
  const watcher = watchStudies(market, async () => {
    if (++calls === 1) throw new PluginPlatformApiError("denied", 409, "AUTH_REFUSED");
    return { observedAtMs: Date.now(), observations: [], asset: "bitcoin" };
  });
  try {
    watcher.update([{ item: extensionPreset(plot), binding: resolveExtension(extensionPreset(plot), [plot, source]) }], []);
    await new Promise(r => setTimeout(r, 600));
    assert.equal(calls, 1);
    const key = [...watcher.snapshot().keys()][0]!;
    watcher.retry(key);
    watcher.retry(key);
    await new Promise(r => setImmediate(r));
    assert.equal(calls, 2);
    assert.ok(watcher.snapshot().get(key)?.series);
  } finally { watcher.dispose(); }
});
