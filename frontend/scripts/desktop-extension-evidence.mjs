/** Cross-check local reports, without starting an app or changing release settings. */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile, readdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import checkPluginSdk from "./desktop-plugin-sdk.cjs";
import { readReceipt } from "../desktop/update/windows.mjs";

const sha256 = async file => createHash("sha256").update(await readFile(file)).digest("hex");
const json = async file => JSON.parse((await readFile(file, "utf8")).replace(/^\uFEFF/, ""));
const hex = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
const count = n => Number.isSafeInteger(n) && n > 0;
const checkout = fileURLToPath(new URL("../../", import.meta.url));

// Same framing as the portable Python probe. Match the actual tree, including
// relative names, so a different backend cannot reuse a renderer's report.
async function sources(root, pattern) {
  const names = [];
  async function scan(relative) {
    const children = await readdir(path.join(root, relative), { withFileTypes: true });
    for (const file of children) {
      const name = relative + file.name;
      if (file.isDirectory() && file.name !== "__pycache__") await scan(name + "/");
      else if (pattern.test(name)) {
        assert.ok(file.isFile());
        names.push(name);
      }
    }
  }
  await scan("");
  assert.ok(names.length, "No qualified sources");
  const hash = createHash("sha256");
  for (const name of names.sort()) {
    const body = (await readFile(path.join(root, name), "utf8")).replaceAll("\r\n", "\n");
    hash.update(name + "\0");
    hash.update(createHash("sha256").update(body).digest());
  }
  return hash.digest("hex");
}

export async function desktopIdentity(binary) {
  const resources = path.join(path.dirname(binary), "resources");
  return {
    executable: await sha256(binary),
    application: await sha256(path.join(resources, "app.asar")),
    policy: await sha256(path.join(resources, "backend", "app", "official-plugin-trust.json")),
    runtime: await sha256(path.join(resources, "python-runtime", "python", "python.exe")),
  };
}

export function checkPerformance(report) {
  const { channel, paging, starts, exits, traffic } = report;
  const modes = report.crossBuild ? ["normal", "previous", "upgrade", "safe", "recovery"]
    : ["normal", "fresh", "restart", "safe", "recovery"];
  assert.deepEqual(starts.map(s => s.mode), modes);
  assert.ok(starts.every(s => count(s.elapsedMs) && s.elapsedMs <= 90_000));
  assert.equal(exits.length, modes.length);
  assert.ok(exits.every(e => count(e.processes) && count(e.elapsedMs) && e.elapsedMs <= 30_000));
  assert.ok([report.averageMs, report.previousAverageMs, report.recoveredAverageMs,
    paging.firstMs, channel.firstMs].every(n => count(n) && n <= 8_000));
  assert.deepEqual([paging.initial, paging.backfill, paging.incremental], [5, 2, 1]);
  assert.ok([29, 30].includes(paging.observations));
  assert.equal(channel.bars, 512);
  assert.equal(channel.period, 20);
  assert.ok(Array.isArray(channel.samples) && channel.samples.length >= 120 &&
    channel.samples.every(n => count(n) && n <= 8_000));
  const sorted = [...channel.samples].sort((a, b) => a - b);
  assert.equal(channel.p50Ms, sorted[Math.ceil(sorted.length * 0.5) - 1]);
  assert.equal(channel.p95Ms, sorted[Math.ceil(sorted.length * 0.95) - 1]);
  assert.equal(channel.maxMs, sorted.at(-1));
  assert.ok(channel.p95Ms <= 1_500);
  assert.ok(count(channel.heapBefore) && count(channel.heapAfter) && channel.heapAfter - channel.heapBefore <= 64 * 1024 * 1024);
  assert.ok(count(channel.processes) && channel.processes >= 4 && count(report.retired) && report.retired < channel.processes);
  assert.ok(count(report.disableMs) && report.disableMs <= 12_000);
  assert.ok(traffic.commands === 1 && traffic.open === 1 && count(traffic.next) && traffic.close === 1
    && count(traffic.query) && traffic.query >= 2);
}

export function compareContracts(portable) {
  assert.ok(portable.length > 0);
  const targets = new Set();
  for (const item of portable) {
    assert.equal(item.schema, "candlescope.public-plugins.portable/1");
    assert.equal(item.result, "passed");
    assert.equal(item.executedPlugins, false);
    assert.equal(item.desktopQualified, false);
    assert.ok(hex(item.sdkSha256) && hex(item.manifestsSha256));
    assert.ok(Array.isArray(item.activationOrder) && item.activationOrder.includes("example.metrics-desk"));
    assert.ok(Array.isArray(item.rejected) && item.rejected.includes("wss-wildcard") && item.rejected.length >= 10);
    for (const key of ["sdkSha256", "manifestsSha256", "activationOrder", "rejected"])
      assert.deepEqual(item[key], portable[0][key], "Inconsistent contract evidence for " + key);
    assert.ok(["Windows", "Linux", "Darwin"].includes(item.system) && item.arch && item.python);
    const name = [item.system, item.arch, item.implementation, item.python].join(" ");
    assert.ok(!targets.has(name), "Duplicate target");
    targets.add(name);
  }
  return [...targets];
}

export async function verifyEvidence(report, binary, previous, portable) {
  assert.equal(report.schema, "candlescope.public-plugins.desktop/1");
  assert.equal(report.platform, "win32");
  assert.equal(report.arch, "x64");
  assert.equal(report.result, "passed");
  assert.ok(!report.error && Array.isArray(report.checks) && new Set(report.checks).size >= 12);
  assert.equal(report.checks.at(-1), "no test approval remains in the system credential store");
  assert.equal(report.distribution, report.crossBuild ? "unpacked" : "installed");
  assert.deepEqual(report.binaries, await desktopIdentity(binary));
  assert.deepEqual(report.previous, await desktopIdentity(previous));
  assert.equal(report.crossBuild, report.previous.application !== report.binaries.application);
  const resources = path.join(path.dirname(binary), "resources");
  if (!report.crossBuild) {
    const nsis = await readFile(path.join(resources, "windows-install.txt"));
    assert.ok(readReceipt(nsis, report.starts[0].version, binary));
  }
  checkPluginSdk(resources, path.join(resources, "python-runtime"));
  const shipped = await json(path.join(resources, "backend", "app", "official-plugin-trust.json"));
  const source = await json(new URL("../../backend/app/official-plugin-trust.json", import.meta.url));
  assert.deepEqual(shipped.marketKeys, source.marketKeys, "An offline test pin must never ship");
  assert.equal(shipped.revision, source.revision);
  const required = ["close-average", "economic-calendar", "paged-activity", "range-channel", "metrics-desk", "metrics-service"];
  assert.deepEqual(report.packages.map(p => p.pluginId).sort(), required.map(s => "example." + s).sort());
  assert.equal(new Set(report.packages.map(p => p.fingerprint)).size, required.length);
  assert.ok(report.packages.every(p => /^hybrid1:[0-9a-f]{64}$/.test(p.fingerprint) && /^sha256:[0-9a-f]{64}$/.test(p.packageSha256)));
  checkPerformance(report);
  const contracts = compareContracts(portable);
  assert.ok(portable.some(item => item.system === "Windows" && /^(AMD64|x86_64)$/i.test(item.arch)));
  const host = "backend/app/plugins";
  const sdk = "packages/candlescope-plugin-sdk/src";
  const hostSha256 = await sources(path.join(resources, host), /\.py$/);
  assert.equal(hostSha256, await sources(path.join(checkout, host), /\.py$/));
  assert.equal(await sources(path.join(resources, sdk), /^candlescope_plugin_sdk\/.*\.py$/), portable[0].sdkSha256);
  assert.equal(await sources(path.join(checkout, sdk), /^candlescope_plugin_sdk\/.*\.py$/), portable[0].sdkSha256);
  assert.equal(await sources(path.join(checkout, "examples/unified-plugins"), /^[^/]+\/manifest\.json$/),
    portable[0].manifestsSha256);
  return {
    schema: "candlescope.public-plugins.evidence/1", contracts,
    sdkSha256: portable[0].sdkSha256, manifestsSha256: portable[0].manifestsSha256,
    verifiedDesktop: { system: "Windows", arch: "x64", distribution: report.distribution,
      crossBuild: report.crossBuild, hostSha256, application: report.binaries.application, samples: report.channel.samples.length,
      p95Ms: report.channel.p95Ms, disableMs: report.disableMs },
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [file, binary, previous, ...portable] = process.argv.slice(2);
  assert.ok(file && binary && previous && portable.length, "Expected REPORT EXE PREVIOUS_EXE CONTRACT...");
  const summary = await verifyEvidence(await json(file), path.resolve(binary), path.resolve(previous), await Promise.all(portable.map(json)));
  console.log(JSON.stringify(summary, null, 2));
}
