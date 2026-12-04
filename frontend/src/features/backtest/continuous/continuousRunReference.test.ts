import assert from "node:assert/strict";
import test from "node:test";
import {
  discardRefusedContinuousReference, activateContinuousReference, backendContinuousReferences, CONTINUOUS_REFERENCE_IMPORT_MARKER, continuousArchiveScope, continuousReferenceKey,
  listContinuousReferences, parseContinuousReference, readContinuousReference, saveContinuousReference, type ContinuousRunReference,
} from "./continuousRunReference.js";
import { createContinuousApi } from "./continuousApi.js";
import type { ContinuousCreate } from "./continuousTypes.js";
import { loadChartStrategyPanelPreferences, saveChartStrategyPanelPreferences } from "../chart-tester/chartStrategyPanelPreferences.js";
function storage(): Storage {
  const values = new Map<string, string>();
  return { get length() { return values.size; }, key(index) { return [...values.keys()][index] ?? null; },
    clear() { values.clear(); }, getItem(key) { return values.get(key) ?? null; }, removeItem(key) { values.delete(key); }, setItem(key, value) { values.set(key, value); } };
}
const reference: ContinuousRunReference = { schema: 1, requestKey: "chart/stable", runId: null, inputRevision: "123", createdAtMs: 1,
  settings: { from: "2026-11-01T00:00", balance: "1000", percent: "10", fee: "4", slippage: "1", output: "SIGNAL" } };
test("uncertain creation key and settings survive a new reader; account references remain scope-specific", () => {
  const saved = storage(); saveContinuousReference(saved, "cell/A/history", reference);
  assert.deepEqual(readContinuousReference(saved, "cell/A/history"), reference);
  saveContinuousReference(saved, "cell/A/history", { ...reference, runId: "account" });
  assert.equal(readContinuousReference(saved, "cell/A/history")!.requestKey, "chart/stable");
  assert.equal(readContinuousReference(saved, "cell/A/live"), null); assert.equal(readContinuousReference(saved, "cell/B/history"), null);
});
test("malformed or over-capacity references preserve existing local records", () => {
  const saved = storage(); saved.setItem(continuousReferenceKey("bad"), "{invalid");
  assert.throws(() => readContinuousReference(saved, "bad")); assert.equal(saved.getItem(continuousReferenceKey("bad")), "{invalid");
  for (let index = 0; index < 63; index += 1) saveContinuousReference(saved, String(index), reference);
  assert.throws(() => saveContinuousReference(saved, "overflow", reference), /CAPACITY/);
  saveContinuousReference(saved, "0", { ...reference, runId: "restored" });
  assert.equal(saved.length, 64); assert.equal(readContinuousReference(saved, "0")!.runId, "restored");
});
test("saved run mode survives preference reload and old preferences keep historical default", () => {
  const saved = storage(); saveChartStrategyPanelPreferences("cell", { height: 300, activeTab: "script", runMode: "LIVE_ONLY" }, saved);
  assert.equal(loadChartStrategyPanelPreferences("cell", saved).runMode, "LIVE_ONLY");
  assert.equal(loadChartStrategyPanelPreferences("old", saved).runMode, undefined);
});
test("switching runs retains earlier accounts and uncertain requests within the same series scope", () => {
  const saved = storage(); activateContinuousReference(saved, "cell", reference);
  const next = { ...reference, createdAtMs: 2, requestKey: "chart/new", runId: "next-account" };
  activateContinuousReference(saved, "cell", next);
  assert.deepEqual(listContinuousReferences(saved, "cell").map((value) => value.requestKey), ["chart/new", "chart/stable"]);
  assert.deepEqual(listContinuousReferences(saved, "other-cell"), []);
  saveContinuousReference(saved, continuousArchiveScope("cell", next.requestKey), next);
  assert.equal(listContinuousReferences(saved, "cell").length, 2, "current and archive references are deduplicated");
});

// -- ADR-BACKTEST-015 P3c: references in the backend ---------------------------

function backend(options: { importFails?: boolean } = {}) {
  const values = new Map<string, unknown>();
  const calls: string[] = [];
  return {
    values, calls,
    async loadStrategyReference(_kind: "continuous-run", key: string) { calls.push(`get:${key}`); return values.get(key) ?? null; },
    async listStrategyReferences(_kind: "continuous-run", prefix = "") {
      return [...values].filter(([key]) => key.startsWith(prefix)).map(([key, value]) => ({ key, value }));
    },
    async saveStrategyReference(_kind: "continuous-run", key: string, value: unknown) { calls.push(`put:${key}`); values.set(key, value); },
    async removePendingContinuousReference(scope: string, key: string) {
      for (const entry of [scope, continuousArchiveScope(scope, key)]) {
        const value = values.get(entry) as ContinuousRunReference | undefined;
        if (value?.requestKey === key && value.runId === null) values.delete(entry);
      }
    },
    async importStrategyReferences(_kind: "continuous-run", entries: Array<{ key: string; value: unknown }>) {
      calls.push(`import:${entries.length}`);
      if (options.importFails) throw new Error("backend unreachable");
      for (const entry of entries) if (!values.has(entry.key)) values.set(entry.key, entry.value);
      return {};
    },
  };
}

test("browser references are imported once into the backend and the originals are kept", async () => {
  const legacy = storage();
  activateContinuousReference(legacy, "cell/A", { ...reference, runId: "cs_a" });
  saveContinuousReference(legacy, continuousArchiveScope("cell/A", "chart/old"), { ...reference, requestKey: "chart/old", createdAtMs: 0 });
  legacy.setItem(continuousReferenceKey("cell/broken"), "{\"schema\":2}");
  legacy.setItem("unrelated", "x");
  const before = new Map([...Array(legacy.length).keys()].map((index) => [legacy.key(index)!, legacy.getItem(legacy.key(index)!)]));
  const server = backend();
  const store = backendContinuousReferences(server, legacy);
  assert.equal((await store.read("cell/A"))?.runId, "cs_a");
  assert.deepEqual((await store.list("cell/A")).map((value) => value.requestKey), ["chart/stable", "chart/old"]);
  assert.deepEqual(server.calls.filter((call) => call.startsWith("import")), ["import:3"], "the invalid entry is skipped");
  assert.ok(legacy.getItem(CONTINUOUS_REFERENCE_IMPORT_MARKER));
  for (const [key, value] of before) assert.equal(legacy.getItem(key), value, "originals stay");
  assert.ok(!CONTINUOUS_REFERENCE_IMPORT_MARKER.startsWith("candlescope.continuous-run.v1:"), "the marker is never read as a reference");
  // Another chart, or the next launch, does not import again; the backend alone decides from now on.
  legacy.setItem(continuousReferenceKey("cell/A"), JSON.stringify({ ...reference, runId: "browser-only" }));
  const again = backendContinuousReferences(server, legacy);
  assert.equal((await again.read("cell/A"))?.runId, "cs_a");
  assert.equal(server.calls.filter((call) => call.startsWith("import")).length, 1);
});

test("until the import succeeds, browser references stay readable; selecting archives first", async () => {
  const legacy = storage();
  activateContinuousReference(legacy, "cell/B", { ...reference, runId: "cs_b" });
  const server = backend({ importFails: true });
  const store = backendContinuousReferences(server, legacy);
  assert.equal((await store.read("cell/B"))?.runId, "cs_b");
  assert.equal(legacy.getItem(CONTINUOUS_REFERENCE_IMPORT_MARKER), null, "a failed import is retried");
  const next = { ...reference, requestKey: "chart/next", runId: "cs_next", createdAtMs: 9 };
  await store.activate("cell/B", next);
  assert.deepEqual(server.calls.filter((call) => call.startsWith("put")), [`put:${continuousArchiveScope("cell/B", "chart/next")}`, "put:cell/B"]);
  assert.deepEqual((await store.list("cell/B")).map((value) => value.requestKey), ["chart/next", "chart/stable"]);
  assert.equal((await store.read("cell/B"))?.runId, "cs_next");
});

test("a forward run on the practice account model keeps its leverage; older references carry none (ADR-BACKTEST-015 P6e)", () => {
  const practice = { ...reference, settings: { ...reference.settings, leverage: "10" } };
  const saved = storage(); saveContinuousReference(saved, "cell/practice", practice);
  assert.equal(readContinuousReference(saved, "cell/practice")!.settings.leverage, "10");
  assert.equal(parseContinuousReference(JSON.parse(JSON.stringify(reference))).settings.leverage, undefined);
  assert.throws(() => parseContinuousReference({ ...practice, settings: { ...practice.settings, leverage: 10 } }), /INVALID/);
});

const wireError = (code: string, status: number) => new Response(
  JSON.stringify({ error: { code, message: "refused" } }), { status },
);
const forwardApi = createContinuousApi("http://local.test/continuous");
const createBody = { mode: "HISTORY_LIVE" } as ContinuousCreate;
const signal = new AbortController().signal;

test("a definite POST refusal releases the first reference so corrected settings can start a run", async (t) => {
  const server = backend();
  const refs = backendContinuousReferences(server, null);
  const scope = "cell";
  await refs.activate(scope, reference);
  t.mock.method(globalThis, "fetch", async () => wireError("BUNDLE_STATIC_DIAGNOSTIC", 400));
  const refused = await forwardApi.create(reference.requestKey, createBody, signal).catch((error: unknown) => error);
  assert.equal(await discardRefusedContinuousReference(refs, scope, reference, "create", refused), true);
  const reloaded = backendContinuousReferences(server, null);
  assert.equal(await reloaded.read(scope), null);
  assert.deepEqual(await reloaded.list(scope), []);

  const corrected = { ...reference, requestKey: "chart/corrected", settings: { ...reference.settings, from: "2026-11-29T00:00" } };
  await reloaded.activate(scope, corrected);
  t.mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
    assert.equal((init.headers as Record<string, string>)["Idempotency-Key"], corrected.requestKey);
    return new Response(JSON.stringify({ creation: { run_id: "cs_started" } }), { status: 202 });
  });
  const result = await forwardApi.create(corrected.requestKey, createBody, signal);
  await reloaded.activate(scope, { ...corrected, runId: result.creation.run_id });
  assert.equal((await refs.read(scope))?.runId, "cs_started");
  assert.equal((await refs.read(scope))?.settings.from, corrected.settings.from);
});

test("Recover not found drops its archived pending key without replacing a newer selection", async (t) => {
  const server = backend();
  const refs = backendContinuousReferences(server, null);
  await refs.activate("cell", reference);
  t.mock.method(globalThis, "fetch", async () => wireError("CONTINUOUS_CREATION_NOT_FOUND", 404));
  const missing = await forwardApi.request(reference.requestKey, signal).catch((error: unknown) => error);
  const newer = { ...reference, requestKey: "chart/new", runId: "cs_new" };
  await refs.activate("cell", newer);
  assert.equal(await discardRefusedContinuousReference(refs, "cell", reference, "recover", missing), true);
  assert.deepEqual(await refs.read("cell"), newer);
  assert.deepEqual(await refs.list("cell"), [newer]);
});

test("timeouts, server errors and ambiguous client errors retain the pending reference", async (t) => {
  const refs = backendContinuousReferences(backend(), null);
  await refs.activate("cell", reference);
  for (const fetch of [
    async () => { throw new DOMException("Timed out", "TimeoutError"); },
    async () => { throw new TypeError("Failed to fetch"); },
    async () => wireError("CONTINUOUS_INPUT_INVALID", 503),
    async () => wireError("CONTINUOUS_COMMIT_CONFLICT", 409),
    async () => wireError("BUDGET_EXCEEDED", 429),
  ]) {
    t.mock.method(globalThis, "fetch", fetch);
    const error = await forwardApi.create(reference.requestKey, createBody, signal).catch((failure: unknown) => failure);
    assert.equal(await discardRefusedContinuousReference(refs, "cell", reference, "create", error), false);
    assert.deepEqual(await refs.read("cell"), reference);
  }
  t.mock.method(globalThis, "fetch", async () => wireError("CONTINUOUS_CREATION_NOT_FOUND", 404));
  const missing = await forwardApi.request(reference.requestKey, signal).catch((error: unknown) => error);
  assert.equal(await discardRefusedContinuousReference(refs, "cell", reference, "recover", missing), true);
  assert.equal(await refs.read("cell"), null);
});
