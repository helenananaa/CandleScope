import test from "node:test";
import assert from "node:assert/strict";
import { checkPerformance, compareContracts } from "./desktop-extension-evidence.mjs";

function desktop() {
  const ids = ["normal", "previous", "upgrade", "safe", "recovery"];
  return { crossBuild: true, averageMs: 21, previousAverageMs: 22, recoveredAverageMs: 23,
    starts: ids.map(mode => ({ mode, elapsedMs: 12_000 })), exits: ids.map(() => ({ processes: 5, elapsedMs: 2_000 })),
    paging: { initial: 5, backfill: 2, incremental: 1, observations: 30, firstMs: 80 },
    channel: { bars: 512, period: 20, firstMs: 60, p50Ms: 45, p95Ms: 45, maxMs: 45,
      processes: 10, samples: Array(120).fill(45), heapBefore: 3000, heapAfter: 4000 },
    disableMs: 615, retired: 1, traffic: { commands: 1, open: 1, next: 2, close: 1, query: 4 } };
}

test("desktop evidence recomputes percentiles and rejects incomplete recovery or resource checks", () => {
  checkPerformance(desktop());
  for (const change of [
    r => r.starts.splice(2, 1), r => r.exits.pop(), r => r.exits[0].elapsedMs = 30001,
    r => r.crossBuild = false, r => r.traffic.commands++, r => r.traffic.close--, r => r.retired = 0,
    r => r.channel.samples.pop(), r => r.channel.samples[2] = -10, r => r.channel.samples[5] = 8001,
    r => r.channel.heapAfter += 64 * 1024 * 1024, r => r.paging.incremental = 5,
    r => r.channel.samples.fill(1501, -7), r => r.channel.p95Ms = 1, r => r.disableMs = 12001,
    r => r.channel.processes = 2, r => r.paging.observations = 9,
  ]) {
    const report = desktop();
    change(report);
    assert.throws(() => checkPerformance(report), assert.AssertionError);
  }
  const edge = desktop();
  edge.channel.samples.fill(2000, -6);
  edge.channel.maxMs = 2000;
  checkPerformance(edge);
  edge.channel.samples.fill(2000, -7);
  edge.channel.p95Ms = 2000;
  assert.throws(() => checkPerformance(edge), assert.AssertionError);
});

test("a portable check never substitutes for running a desktop or matching sources", () => {
  const linux = { schema: "candlescope.public-plugins.portable/1", system: "Linux", arch: "x86_64",
    implementation: "CPython", python: "3.11.1", sdkSha256: "a".repeat(64), manifestsSha256: "b".repeat(64),
    activationOrder: ["example.metrics-desk"], rejected: ["wss-wildcard", ...Array.from({ length: 9 }, (_, i) => String(i))],
    result: "passed", executedPlugins: false, desktopQualified: false };
  const win = { ...linux, system: "Windows", arch: "AMD64" };
  assert.equal(compareContracts([linux, win]).length, 2);
  for (const report of [[], [win, win], [linux, { ...win, sdkSha256: "0".repeat(64) }],
    [linux, { ...win, manifestsSha256: "" }], [linux, { ...win, rejected: [] }],
    [{ ...win, desktopQualified: true }], [{ ...linux, executedPlugins: true }]])
    assert.throws(() => compareContracts(report), assert.AssertionError);
});
