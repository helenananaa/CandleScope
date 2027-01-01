/** Read-only, real renderer-to-backend acceptance probes after UI approval.
 * The desktop management credentials never leave the isolated renderer. */
import assert from "node:assert/strict";
import { setTimeout as delay } from "node:timers/promises";
import { pythonTree } from "./desktop-extension-processes.mjs";

const market = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" };
const DAY = 86400000;

async function request(page, payload) {
  return page.evaluate(async body => {
    const session = window.candlescopeDesktop.getPluginManagementSession();
    const endpoint = session.apiBase + "/manage/unified/extensions";
    const headers = { "X-CandleScope-Plugin-Session": session.sessionToken };
    const response = await fetch(endpoint + (body ? "/read" : ""), {
      method: "POST", credentials: "omit", signal: AbortSignal.timeout(10_000),
      headers: { ...headers, "Content-Type": "application/json", "X-CandleScope-CSRF": session.csrfToken },
      body: JSON.stringify(body ?? {}),
    });
    const reply = await response.json();
    if (!response.ok) return { status: response.status, error: reply.detail?.code };
    if (!body) return { status: response.status, entries: reply.contributions.map(
      ({ pluginId, id, instanceId, credentialRevision }) => ({ pluginId, id, instanceId, credentialRevision, mode: "live" })) };
    if (reply.instanceId !== body.instanceId || reply.id !== body.id) throw Error("Wrong activation identity");
    return { status: response.status, result: reply.result };
  }, payload ?? null);
}

async function read(page, payload) {
  const response = await request(page, payload);
  assert.equal(response.status, 200, response.error);
  return response.result;
}

export async function entry(page, pkg, id) {
  const catalog = await request(page);
  assert.equal(catalog.status, 200);
  return catalog.entries.find(r => r.pluginId === pkg.pluginId && r.id === id);
}

export async function stale(page, payload) {
  assert.deepEqual(await request(page, payload), { status: 409, error: "ACTIVATION_CHANGED" });
}

export async function movingAverage(page, pkg) {
  const current = await entry(page, pkg, "average");
  assert.ok(current, "Old indicator did not load");
  const body = { ...current, params: { period: 2 }, close: [2, 6, 0, 8] };
  const start = performance.now();
  assert.deepEqual((await read(page, body)).values, [null, 4, 3, 4]);
  return { body, ms: Math.ceil(performance.now() - start) };
}

export async function paging(page, pkg) {
  const current = await entry(page, pkg, "activity");
  assert.ok(current, "Missing activity source");
  const body = { ...current, market };
  const start = performance.now();
  const initial = await read(page, body);
  assert.ok([29, 30].includes(initial.observations.length));
  assert.ok(initial.paging.pages === 5 && !initial.paging.incremental);
  const firstMs = Math.ceil(performance.now() - start);
  const startMs = DAY * 19000;
  const window = await read(page, { ...body, range: { startMs, endMs: startMs + DAY * 8 } });
  assert.equal(window.paging.pages, 2);
  assert.equal(window.paging.incremental, false);
  assert.deepEqual(window.observations.map(row => row.eventTimeMs), Array.from({ length: 9 }, (_, i) => startMs + i * DAY));
  await delay(5100);
  const refresh = await read(page, body);
  assert.ok(refresh.paging.pages === 1 && refresh.paging.incremental);
  assert.ok(!JSON.stringify(refresh).includes("checkpoint"));
  return { firstMs, initial: initial.paging.pages, backfill: window.paging.pages,
    incremental: refresh.paging.pages, observations: initial.observations.length };
}

function barsFor(tick) {
  const bars = Array.from({ length: 512 }, () => ({ high: 4, low: 2, close: 3, volume: 5, closed: true }));
  const price = 5 + tick;
  bars[511] = { high: price, low: 1, close: tick % 5 ? price : 1, volume: tick % 4, closed: tick % 3 !== 1 };
  return bars;
}

function verifyChannel(outputs, last) {
  const confirmed = last.volume > 0 && last.closed;
  const tails = { value: 3, upper: 4, lower: 2, breakout: confirmed && last.close > 4 ? last.close : null,
    breakdown: confirmed && last.close < 2 ? last.close : null };
  assert.deepEqual(Object.keys(outputs).sort(), Object.keys(tails).sort());
  for (const [key, value] of Object.entries(tails)) {
    const values = outputs[key];
    assert.equal(values.length, 512);
    assert.ok(values.slice(0, 20).every(n => n === null));
    assert.ok(values.slice(20, -1).every(n => n === (key.startsWith("break") ? null : value)));
    assert.equal(values.at(-1), value);
  }
}

async function heap(page) {
  const bytes = await page.evaluate(() => performance.memory.usedJSHeapSize);
  assert.ok(Number.isSafeInteger(bytes) && bytes > 0);
  return bytes;
}

export async function channel(page, pkg, backend) {
  const current = await entry(page, pkg, "channel");
  assert.ok(current);
  const body = { ...current, params: { period: 20 }, bars: barsFor(0) };
  const start = performance.now();
  verifyChannel((await read(page, body)).outputs, body.bars.at(-1));
  const firstMs = Math.ceil(performance.now() - start);
  const hosts = pythonTree(backend);
  assert.ok(hosts.length >= 4, "Expected active study workers");
  const heapBefore = await heap(page);
  const samples = [];
  for (let i = 1; i <= 120; ++i) {
    body.bars = barsFor(i);
    const before = performance.now();
    const reply = await read(page, body);
    verifyChannel(reply.outputs, body.bars.at(-1));
    samples.push(Math.ceil(performance.now() - before));
  }
  const heapAfter = await heap(page);
  assert.deepEqual(pythonTree(backend), hosts, "Workers changed during sustained use");
  const sorted = [...samples].sort((a, b) => a - b);
  return { body, metrics: { firstMs, bars: 512, period: 20, samples, heapBefore, heapAfter, processes: hosts.length,
    p50Ms: sorted[Math.ceil(samples.length * 0.5) - 1], p95Ms: sorted[Math.ceil(samples.length * 0.95) - 1],
    maxMs: sorted.at(-1) } };
}
