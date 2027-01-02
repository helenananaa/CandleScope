import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate } from "node:timers/promises";
import { marketSignals, parseExtensions } from "../../plugins/extensionCatalog.js";
import { watchReleasePages } from "../replayExtensionStudies.js";
import { PluginPlatformApiError } from "../../plugins/pluginPlatformApi.js";

const market = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" };
const clock = { runId: "r", sessionId: "s", trackId: "t", dataEpoch: "d", sourceSequence: 1, cursorMs: 10000 };
const pin = { snapshotId: "sha256:" + "a".repeat(64), approvalId: "b".repeat(32) };
const windowFor = (opens: number[], delta = 0) => ({
  clock: { ...clock, cursorMs: clock.cursorMs + delta }, opens,
});

test("an advancing release reader finishes authorized work and only appends the missing tail", async () => {
  const calls: number[][] = [];
  const owner = watchReleasePages(market, async (_, _pin, request) => {
    calls.push(request.opens);
    await setImmediate();
    return request.opens.map(t => t / 1000);
  });
  owner.update([pin, pin], windowFor([0, 1000]));
  owner.update([pin], windowFor([0, 1000, 2000], 1));
  owner.update([pin], windowFor([0, 1000, 2000, 3000], 2));
  await setImmediate();
  assert.deepEqual([...owner.snapshot().values()][0]?.values, [0, 1]);
  await setImmediate();
  assert.deepEqual(calls, [[0, 1000], [2000, 3000]]);
  assert.deepEqual([...owner.snapshot().values()][0]?.values, [0, 1, 2, 3]);
  owner.update([pin], windowFor([0, 1000, 2000, 3000], 999));
  assert.equal(calls.length, 2, "a moving cursor within a bar must not create extra requests");
  owner.dispose();
  assert.equal(owner.snapshot().size, 0);
});

test("a delayed future page cannot publish after rewind, switch, epoch change, revoke or close", async () => {
  for (const change of [{ cursorMs: 7000 }, { sourceSequence: 0 }, { runId: "new" }, { sessionId: "s2" },
    { trackId: "t2" }, { dataEpoch: "d2" }, { opens: [4000, 6000] }, { approvalId: "new" }, { close: true }]) {
    const requests: { signal: AbortSignal; finish(values: number[]): void }[] = [];
    const owner = watchReleasePages(market, async (_, _pin, _request, signal) =>
      new Promise<number[]>(finish => requests.push({ signal, finish })));
    owner.update([pin], windowFor([4000, 5000]));
    if (change.close) owner.dispose();
    else owner.update([{ ...pin, approvalId: change.approvalId ?? pin.approvalId }],
      { clock: { ...clock, ...change }, opens: change.opens ?? [4000, 5000] });
    assert.equal(requests[0]!.signal.aborted, true);
    requests[1]?.finish([60, 60]);
    requests[0]!.finish([54, 54]);
    await setImmediate();
    assert.deepEqual([...owner.snapshot().values()].map(r => r.values), change.close ? [] : [[60, 60]]);
    owner.dispose();
  }
});

test("long revealed histories page at 4096 and preserve gaps and zero", async () => {
  const sizes: number[] = [];
  const owner = watchReleasePages(market, async (_, _pin, request) => {
    sizes.push(request.opens.length);
    return request.opens.map(t => t === 4096 ? 0 : null);
  });
  owner.update([pin], windowFor(Array.from({ length: 8200 }, (_, i) => i)));
  await setImmediate();
  assert.deepEqual(sizes, [4096, 4096, 8]);
  assert.deepEqual([...owner.snapshot().values()][0]?.values.slice(4095, 4098), [null, 0, null]);
  owner.dispose();
});

test("a transient second-page failure preserves the prefix, then retries only the tail", async () => {
  const calls: number[] = [];
  const owner = watchReleasePages(market, async (_, _pin, next) => {
    calls.push(next.opens.length);
    if (calls.length === 2) throw new PluginPlatformApiError("busy", 409, "BUSY");
    return next.opens.map(() => 60);
  });
  owner.update([pin], windowFor(Array.from({ length: 4100 }, (_, i) => i)));
  await setImmediate();
  assert.equal([...owner.snapshot().values()][0]?.error, "BUSY");
  assert.equal([...owner.snapshot().values()][0]?.values.length, 4096);
  await new Promise(resolve => setTimeout(resolve, 450));
  assert.deepEqual(calls, [4096, 4, 4]);
  assert.equal([...owner.snapshot().values()][0]?.values.length, 4100);
  owner.dispose();
});

test("catalog eligibility binds a reviewed public field to its exact source and market", () => {
  const base = { pluginId: "example.data", instanceId: "x", credentialRevision: "" };
  const source = { ...base, kind: "series-provider/1", modes: ["live"], id: "daily",
    archive: { approved: true, sha256: "a".repeat(64), assets: [
      { authority: "demo", asset: "btc", tier: "public", license: "redistributable", basis: "publication",
        count: 3, startMs: 0, throughMs: 10000, firstEvidence: "first", lastEvidence: "last" }] },
    configuration: { title: "Day", timing: "published", cacheTtlSeconds: 60,
      bindings: [{ ...market, asset: "btc" }], fields: [{ id: "value", unit: "count" }] } };
  const indicator = { ...base, kind: "indicator/1", modes: ["live", "alert", "replay", "backtest"], id: "plot",
    history: [{ ...pin, asset: "btc" }], signalId: "f".repeat(64), configuration: { title: "Index", color: "#336600", plot: "line",
      input: { type: "series", source: "daily", field: "value", maxAgeMs: 2000 } } };
  const items = parseExtensions({ contributions: [indicator, source] });
  assert.deepEqual(marketSignals(items, market), [indicator]);
  assert.deepEqual(marketSignals(items, { ...market, symbol: "ETHUSDT" }), []);
  for (const invalid of [{ ...indicator, modes: ["live"] }, { ...indicator, instanceId: "y" },
    { ...indicator, history: { ...pin, approvalId: "" } }, { ...indicator, signalId: "bogus" }]) {
    assert.throws(() => parseExtensions({ contributions: [invalid, source] }));
  }
  assert.throws(() => parseExtensions({ contributions: [indicator,
    { ...source, archive: { ...source.archive, approved: false } }] }));
});
