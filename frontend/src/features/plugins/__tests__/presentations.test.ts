import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import test from "node:test";
import { SeriesWindowStore } from "../../market-data/window/seriesWindowStore.js";
import { calendarReader, sourceKey, type CalendarRequest, type ReleaseEvent } from "../calendarEvents.js";
import { calendarMarkers } from "../calendarMarkers.js";
import { createHeatPool, watchHeatmap, type HeatCell, type HeatSnapshot } from "../heatmapData.js";
import { eventSources, presentationsFor, type EventLayer, type EventSource, type HeatPanel } from "../presentationCatalog.js";
import { heatKey, presentationPreferences } from "../presentationPreferences.js";
import { panelNumber } from "../presentationNumbers.js";
import { PluginPlatformApiError } from "../pluginPlatformApi.js";

const market = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" };
const binding = { ...market, asset: "btc" };
const instance = "a".repeat(32);
const key = (n: number) => "sha256:" + n.toString(16).padStart(64, "0");
const ledger = { authority: "public", asset: "btc", startMs: 0, throughMs: 1e12, tier: "public" as const,
  license: "redistributable" as const, basis: "publication" as const, count: 3, firstEvidence: "a", lastEvidence: "c" };
const source: EventSource = { id: "events", pluginId: "demo.calendar", instanceId: instance, approvalId: "b".repeat(32),
  configuration: { title: "Test", bindings: [binding] }, archive: { approved: true, sha256: "c".repeat(64), assets: [ledger] } };
const layer: EventLayer = { command: "Draw", title: "Events", id: "marks", viewKey: key(1), pluginId: source.pluginId,
  view: "markers", source, color: "#00ffff", text: "value", shape: "circle", position: "aboveBar" };
const clock = { runId: "r", trackId: "t", sessionId: "s", sourceSequence: 90, cursorMs: 150000, dataEpoch: "v", firstOpenMs: 100000 };
const request: CalendarRequest = { source, clock, market };
const event: ReleaseEvent = { eventId: "one", eventTimeMs: 111000, displayTimeMs: 111000, availableAtMs: 120000,
  status: "published", title: "One", unit: "%", evidenceId: "log1", value: 0, expected: 4, revision: 1 };
const heat: HeatPanel = { command: "Show", title: "Rates", id: "tile", viewKey: key(7), pluginId: "demo.rate",
  view: "heatmap", field: "price", scale: 2, unit: "%", assets: ["a", "b", "c", "d", "e"], maxAgeMs: 60000,
  source: { kind: "series-provider/1", id: "source", pluginId: "demo.rate", instanceId: "i", modes: ["live"],
    credentialRevision: "0", configuration: { title: "Rates", timing: "published", cacheTtlSeconds: 5,
      fields: [{ id: "price", unit: "%" }], bindings: [binding] } } };
const cell = (asset: string): HeatCell => ({ asset, eventTimeMs: 1, value: 0, state: "value", observedAtMs: 1, asOfMs: 1 });

test("nonzero readings keep their sign and magnitude in localized heatmaps and calendars", () => {
  const tile = panelNumber("en-US", "heatmap");
  assert.equal(tile(0), "0");
  assert.equal(tile(-0), "0");
  assert.equal(tile(2.84), "+2.84");
  assert.equal(tile(-0.0000032), "-3.2E-6");
  assert.equal(tile(1e-12), "+1E-12");
  assert.equal(panelNumber("de-DE", "heatmap")(0.00321), "+0,00321");
  assert.equal(panelNumber("en-US", "events")(2.1e-10), "2.1E-10");
});

test("package-local targets and menus keep separate owners and discard malformed declarations", () => {
  const bundle = (owner: string, n: number) => [
    { ...source, kind: "event-source/1" },
    { id: "marks", kind: "chart-layer/1", configuration: {
      title: "Draw", position: "aboveBar", color: "#fff000", shape: "square", text: "title", source: "events",
    } },
    { id: "toggle", kind: "menu-item/1", configuration: { title: "Show", target: "marks", slot: "chart.extensions" } },
  ].map((item, i) => ({ ...item, pluginId: owner, entryId: "json", instanceId: owner, viewKey: key(n + i) }));
  const a = bundle("one", 1), b = bundle("two", 8);
  assert.deepEqual(eventSources(presentationsFor([...a, ...b], [])).map(x => x.pluginId), ["one", "two"]);
  for (const invalid of [
    [...a, ...a], a.slice(1), [a[0], a[1], { ...a[2], entryId: "wrong" }],
    [a[0], { ...a[1], instanceId: "expired" }, a[2]],
    [a[0], { ...a[1], configuration: { ...a[1]?.configuration, color: "URL()" } }, a[2]],
  ]) assert.deepEqual(presentationsFor([...invalid, ...b], []).map(x => x.pluginId), ["two"]);
});

test("calendar jobs coalesce forward ticks and preserve a committed prefix without sharing a new track", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const calls: number[] = [];
  const owner = calendarReader(async input => {
    calls.push(input.clock!.cursorMs);
    await setImmediate();
    return { asOfMs: input.clock!.cursorMs, events: [event] };
  });
  owner.update([request, request]);
  for (let i = 1; i < 80; i++) owner.update([{ ...request, clock: { ...clock, cursorMs: 150000 + i } }]);
  await setImmediate();
  assert.equal([...owner.snapshot().values()][0]?.page?.asOfMs, 150000);
  t.mock.timers.tick(101);
  await setImmediate();
  assert.deepEqual(calls, [150000, 150079]);
  owner.update([{ ...request, clock: { ...clock, trackId: "other" } }]);
  assert.equal(owner.snapshot().size, 0);
  owner.dispose();
  await setImmediate();
  assert.equal(owner.snapshot().size, 0);
});

test("clock-only updates preserve the drawing and row identities until a revision changes", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const owner = calendarReader(async input => {
    const ms = input.clock!.cursorMs;
    return { asOfMs: ms, events: [ms < 150002 ? { ...event } : { ...event, revision: 2, value: 5 }] };
  });
  const page = () => owner.snapshot().get(sourceKey(source))?.page;
  owner.update([request]);
  await setImmediate();
  const initial = page()?.events;
  assert.equal(initial?.[0]?.value, 0);
  for (const cursorMs of [150001, 150002]) {
    owner.update([{ ...request, clock: { ...clock, cursorMs } }]);
    t.mock.timers.tick(101);
    await setImmediate();
    assert.equal(page()?.asOfMs, cursorMs);
    assert.equal(page()?.events === initial, cursorMs === 150001);
  }
  assert.equal(page()?.events[0]?.value, 5);
  owner.dispose();
});

test("advancing past a coverage gap is automatic, permanent failures and exhausted retries need user action", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  for (const [error, attempts] of [["NO_COVERAGE", 1], ["EVIDENCE_REQUIRED", 1], ["TIMEOUT", 3]] as const) {
    let calls = 0;
    const owner = calendarReader(async input => {
      if (++calls <= attempts) throw new PluginPlatformApiError("Unavailable", 409, error);
      return { asOfMs: input.clock!.cursorMs, events: [event] };
    });
    owner.update([request]);
    await setImmediate();
    for (let i = 1; i <= 5; i++) {
      owner.update([{ ...request, clock: { ...clock, cursorMs: 150000 + i } }]);
      t.mock.timers.tick(1000);
      await setImmediate();
    }
    const key = sourceKey(source);
    if (error !== "NO_COVERAGE") {
      assert.equal(calls, attempts);
      assert.equal(owner.snapshot().get(key)?.error, error);
      owner.retry(key);
      await setImmediate();
      assert.equal(calls, attempts + 1);
    }
    assert.equal(owner.snapshot().get(key)?.page?.asOfMs, 150005);
    owner.dispose();
    const stopped = calls;
    owner.retry(key);
    t.mock.timers.tick(5000);
    assert.equal(calls, stopped);
  }
});

test("late replies cannot cross a rewind, revocation, epoch or market switch", async () => {
  for (const change of [
    { clock: { ...clock, cursorMs: 119999 } }, { source: { ...source, approvalId: "other" } },
    { clock: { ...clock, dataEpoch: "changed" } }, { clock: { ...clock, sourceSequence: 89 } },
    { source: { ...source, instanceId: "new" } }, { market: { ...market, symbol: "ETHUSDT" } },
  ]) {
    const signals: AbortSignal[] = [];
    const reader = calendarReader(async (input, signal) => {
      signals.push(signal);
      await setImmediate();
      return { asOfMs: 2, events: input === request ? [event] : [] };
    });
    reader.update([request]);
    reader.update([{ ...request, ...change }]);
    assert.ok(signals[0]?.aborted);
    await setImmediate();
    assert.deepEqual([...reader.snapshot().values()][0]?.page?.events, []);
    reader.dispose();
  }
});

test("draw on containing opens including a shifted axis, omit gaps, handle clicks and release the subscription", () => {
  const series = new SeriesWindowStore({ intervalSeconds: 60 });
  const bar = (time: number) => ({ time, open: 2, high: 4, low: 1, close: 1 });
  series.replace([bar(100), bar(220)]);
  const selected: string[] = [];
  const source = calendarMarkers(series, "1m", (_, id) => selected.push(id));
  let changes = 0;
  const stop = source.subscribe(() => { changes++; });
  source.update([{ layer, events: [event,
    { ...event, eventId: "gap", displayTimeMs: 160000 },
    { ...event, eventId: "old", displayTimeMs: 99999 },
    { ...event, eventId: "new", displayTimeMs: 220000 },
    { ...event, eventId: "retired", status: "withdrawn" },
  ] }]);
  const snapshot = source.getSnapshot();
  assert.deepEqual(snapshot.markers.map(m => [m.time, m.text]), [[100, "0"], [220, "0"]]);
  assert.equal(source.getSnapshot(), snapshot);
  const id = snapshot.markers[0]!.id;
  assert.equal(source.activate?.(id), true);
  assert.deepEqual(selected, ["one"]);
  series.replace([bar(160), bar(220)]);
  assert.deepEqual(source.getSnapshot().markers.map(m => m.time), [160, 220]);
  assert.equal(source.activate?.(id), false);
  source.update([]);
  assert.equal(source.getSnapshot().markers.length, 0);
  stop();
  const last = changes;
  series.replace([bar(100)]);
  assert.equal(changes, last);
});

test("heatmap pool leaves room for other panels and drops both queued and inflight results on close", async () => {
  const seen: string[] = [], published: string[] = [];
  let active = 0, peak = 0;
  const pool = createHeatPool(async (panel, asset) => {
    seen.push(panel.id);
    peak = Math.max(peak, ++active);
    await setImmediate();
    active--;
    return cell(asset);
  });
  const controllers = [new AbortController(), new AbortController(), new AbortController()];
  const runs = controllers.map((c, i) => pool({ ...heat, id: String(i) }, c.signal, () => published.push(String(i))));
  await Promise.resolve();
  assert.deepEqual(seen, ["0", "0", "1"]);
  controllers[0]?.abort();
  controllers[2]?.abort();
  await Promise.all(runs);
  assert.equal(peak, 3);
  assert.equal(active, 0);
  assert.deepEqual(published, ["1", "1", "1", "1", "1"]);
  assert.ok(!seen.includes("2"));
});

test("a saturated heatmap queue returns BUSY and cancellation releases all 48 queued slots", async () => {
  let pending = 0;
  const pool = createHeatPool(async (panel, asset, signal) => {
    if (panel.id !== "reopened") {
      pending++;
      await new Promise<void>(resolve => signal.addEventListener("abort", () => resolve(), { once: true }));
      pending--;
    }
    return cell(asset);
  });
  const owners = Array.from({ length: 26 }, () => new AbortController());
  const replies: string[] = [];
  const batches = owners.map((c, i) => pool({ ...heat, id: String(i) }, c.signal, result =>
    replies.push([i, result.asset, "error" in result ? result.error : "value"].join("/"))));
  await setImmediate();
  // The first 25 panels have two workers each. Only the 51st worker can
  // still enter the pool with three running and 48 waiting.
  assert.equal(pending, 3);
  assert.deepEqual(replies, ["25/b/BUSY", "25/c/BUSY", "25/d/BUSY", "25/e/BUSY"]);
  for (const owner of owners) owner.abort();
  await Promise.all(batches);
  assert.equal(pending, 0);
  assert.equal(replies.length, 4);
  const fresh: string[] = [];
  await pool({ ...heat, id: "reopened" }, new AbortController().signal, result => {
    assert.ok("value" in result);
    fresh.push(result.asset);
  });
  assert.deepEqual(fresh.sort(), heat.assets);
});

test("heatmap refresh never overlaps and stops on quota or repeated transport failure", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  for (const [code, rounds] of [["RATE_LIMITED", 1], ["TIMEOUT", 3]] as const) {
    let calls = 0;
    const seen: HeatSnapshot[] = [];
    const watcher = watchHeatmap(heat, v => seen.push(v), createHeatPool(async () => {
      calls++;
      throw new PluginPlatformApiError("Unavailable", 409, code);
    }));
    watcher.follow(true);
    await watcher.refresh();
    for (let i = 0; i < 5; i++) {
      await setImmediate();
      t.mock.timers.tick(5100);
    }
    assert.equal(calls, code === "RATE_LIMITED" ? 2 : rounds * heat.assets.length);
    assert.equal(seen.at(-1)?.cells.size, heat.assets.length);
    assert.equal(seen.at(-1)?.following, false);
    const length = seen.length;
    watcher.dispose();
    t.mock.timers.tick(60000);
    assert.equal(seen.length, length);
  }
});

test("provider-wide failure cancels siblings, keeps earlier data and leaves unrelated panels running", async () => {
  const started: string[] = [], outcomes: string[] = [], other: string[] = [];
  const pool = createHeatPool(async (panel, asset, signal) => {
    if (panel.id === "other") return cell(asset);
    started.push(asset);
    if (asset === "a") return cell(asset);
    if (asset === "b") {
      await setImmediate();
      throw new PluginPlatformApiError("No access", 409, "AUTH_REFUSED");
    }
    await new Promise<void>(resolve => signal.addEventListener("abort", () => resolve(), { once: true }));
    return cell(asset);
  });
  const control = new AbortController();
  await Promise.all([
    pool(heat, control.signal, c => outcomes.push(c.asset + ("error" in c ? c.error : "ok"))),
    pool({ ...heat, id: "other" }, control.signal, c => other.push(c.asset)),
  ]);
  assert.deepEqual(started, ["a", "b", "c"]);
  assert.deepEqual(outcomes, ["aok", "bAUTH_REFUSED", "cAUTH_REFUSED", "dAUTH_REFUSED", "eAUTH_REFUSED"]);
  assert.deepEqual(other.sort(), heat.assets);
  assert.equal(control.signal.aborted, false);
});

test("restoring a pinned display never restores a credential, a clock, or permission to auto-refresh", () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  let json = "not-json";
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: () => json, setItem: (_: string, v: string) => { json = v; },
  } });
  try {
    const store = presentationPreferences("chart");
    assert.equal(store.snapshot().keys.size, 0);
    store.set(heat, true, [heat]);
    assert.ok(store.snapshot().armed.has(heatKey(heat)));
    store.reconcile([heat, layer]);
    assert.ok(store.snapshot().armed.has(heatKey(heat)));
    for (const views of [[], [{ ...heat, source: { ...heat.source, credentialRevision: "new" } }]]) {
      store.reconcile(views);
      store.reconcile([heat]);
      assert.equal(store.snapshot().armed.size, 0);
      assert.ok(store.snapshot().keys.has(heat.viewKey));
      store.set(heat, false, [heat]);
      store.set(heat, true, [heat]);
      assert.ok(store.snapshot().armed.has(heatKey(heat)));
    }
    assert.deepEqual(JSON.parse(json), [{ scope: "chart", keys: [heat.viewKey] }]);
    const restored = presentationPreferences("chart");
    assert.equal(restored.snapshot().armed.size, 0);
    assert.ok(restored.snapshot().keys.has(heat.viewKey));
    assert.ok(!restored.snapshot().keys.has(key(77)));
    assert.equal(presentationPreferences("other").snapshot().keys.size, 0);
  } finally {
    if (descriptor) Object.defineProperty(globalThis, "localStorage", descriptor);
    else Reflect.deleteProperty(globalThis, "localStorage");
  }
});
