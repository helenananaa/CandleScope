import assert from "node:assert/strict";
import test from "node:test";
import { checkAndMerge, optionsFor } from "../portableViews.js";
import { viewKeys } from "../studyViewPreferences.js";
import type { IndicatorEntry, SeriesEntry } from "../extensionCatalog.js";
import { activationKey, parseScan, parseUtc, resolveScanners, scanRange, sortedRows, utcInput,
  type Reading, type ScanQuery, type ScanRow } from "../scanModel.js";
import { defaults, loadDraft, rememberDraft } from "../scanPreferences.js";

const pluginId = "sample.scan";
const instanceId = "current";
const credentialRevision = "current-grant";
const approvalId = "1".repeat(32);
const sha = "2".repeat(64);
const snapshotId = "sha256:" + sha;
const identity = { pluginId, version: "0.1.0", packageSha256: snapshotId, generation: 1 };
const start = Date.UTC(2025, 0, 1);
const end = start + 400_000;
const base = { pluginId, instanceId, credentialRevision };
const series: SeriesEntry = { ...base, id: "scores", kind: "series-provider/1", modes: ["live"],
  configuration: { title: "Score", fields: [{ id: "score", unit: "pts" }], timing: "published", cacheTtlSeconds: 60,
    bindings: [{ exchange: "demo", symbol: "AAA", marketType: "spot", asset: "A" }] },
  archive: { sha256: sha, approved: true, assets: [{ asset: "A", authority: "test", basis: "publication",
    tier: "public", license: "redistributable", count: 1, startMs: start, throughMs: end,
    firstEvidence: "one", lastEvidence: "one" }] },
};
const plot: IndicatorEntry = { ...base, credentialRevision: "", id: "activity", kind: "indicator/1",
  configuration: { title: "Activity", color: "#ee3322", plot: "line",
    input: { type: "series", field: "score", source: "scores", maxAgeMs: 1000000 } },
  modes: ["live", "alert", "replay", "backtest"], history: [{ asset: "A", approvalId, snapshotId }] };
const configuration = { title: "Leaders", indicator: "activity", assets: ["A"], threshold: 50,
  operator: "gte", modes: ["live", "research"] };
const raw = { ...base, id: "leaders", kind: "scanner/1", configuration, approvalId, identity,
  runtime: "node-module", source: "scores" };
const items = [plot, series];
const screen = resolveScanners([raw], items)[0]!;
const query: ScanQuery = { ...base, id: raw.id, mode: "research", assets: ["A"], fromMs: start,
  throughMs: end, approvalId, operator: "gte", threshold: 0 };
const point: Reading = { state: "value", value: 0, eventTimeMs: start, visibleAtMs: start, revision: 1 };
const common = { schema: "candlescope.scan/1", evaluator: "candlescope.as-of/1", id: raw.id, ...identity, instanceId,
  indicator: plot.id, field: "score", unit: "pts", mode: "research", operator: "gte",
  threshold: 0, throughMs: end, receiptId: snapshotId };
const row = { asset: "A", matched: true, reading: point, before: point,
  snapshotId, basis: "publication", samples: Array<number>(17).fill(0) };
const receipt = { ...common, archiveSha256: sha, fromMs: start, rows: [row] };

test("scanner discovery needs a unique local published projection and its exact approval", () => {
  assert.equal(screen.field, "score");
  assert.equal(screen.unit, "pts");
  assert.deepEqual(resolveScanners([raw, raw], items), []);
  for (const change of [
    { id: "" }, { pluginId: "other" }, { instanceId: "retired" }, { kind: "scanner/2" }, { approvalId: "wrong" },
    { source: "other" }, { credentialRevision: "old" }, { identity: { ...identity, generation: 0 } },
    ...[{ modes: ["strategy"] }, { assets: ["X"] }, { assets: ["A", "A"] }, { threshold: false },
      { operator: "toString" }, { indicator: "scores" }].map(c => ({ configuration: { ...configuration, ...c } })),
  ]) assert.deepEqual(resolveScanners([{ ...raw, ...change }], items), []);
  for (const change of [{ instanceId: "new" }, { approvalId: null }, { credentialRevision: "new" }])
    assert.notEqual(activationKey(screen), activationKey({ ...screen, ...change }));
});

test("UTC ranges preserve millisecond boundaries and reject rollover and timezone suffixes", () => {
  assert.deepEqual(scanRange(screen), [utcInput(start), utcInput(end)]);
  for (const t of [0, start, end, end + 2, end + 101]) assert.equal(parseUtc(utcInput(t)), t);
  assert.equal(parseUtc("2025-01-01T00:00"), start);
  assert.equal(parseUtc("2025-01-01T00:00:00.01"), start + 10);
  for (const input of ["2025-02-29T01:00", "2025-01-02T24:00", "2025-01-01T00:00Z",
    "2025-01-01T08:00:00+08:00", "2025-01-01T09:00:00.1234", ""]) assert.ok(Number.isNaN(parseUtc(input)));
});

test("report admission rejects wrong units, stale activations, future releases and altered history", () => {
  assert.equal(parseScan(receipt, screen, query).rows[0]?.reading?.value, 0);
  for (const change of [
    { unit: "%" }, { threshold: "0" }, { mode: "replay" }, { archiveSha256: "other" }, { instanceId: "old" },
    { generation: 2 }, { throughMs: end + 1 }, { rows: [] }, { rows: [row, row] }, { pluginId: "other" },
    ...[{ matched: false }, { basis: "observation" }, { snapshotId: "other" }, { asset: "B" },
      { before: { ...point, visibleAtMs: end } }, { reading: { ...point, visibleAtMs: end + 1 } },
      { samples: [0] }, { samples: [...row.samples.slice(1), null] }, { error: "RATE_LIMITED", matched: false },
    ].map(r => ({ rows: [{ ...row, ...r }] })),
  ]) assert.throws(() => parseScan({ ...receipt, ...change }, screen, query), /INVALID_DATA/);
  assert.throws(() => parseScan(receipt, screen, { ...query, approvalId: "stale" }));
  const gap = { asset: "A", matched: false, error: "NO_COVERAGE" };
  assert.equal(parseScan({ ...receipt, rows: [gap] }, screen, query).rows[0]?.error, "NO_COVERAGE");
});

test("live receipts cannot carry a research pin or a reading newer than observation", () => {
  const live: ScanQuery = { ...base, id: "leaders", mode: "live", assets: ["A"], operator: "gte", threshold: 0 };
  const value = { asset: "A", matched: true, observedAtMs: end, reading: point };
  const result = { ...common, mode: "live", rows: [value] };
  assert.equal(parseScan(result, screen, live).rows.length, 1);
  assert.throws(() => parseScan({ ...result, archiveSha256: sha }, screen, live));
  assert.throws(() => parseScan({ ...result, rows: [{ ...value, observedAtMs: start - 1 }] }, screen, live));
});

test("sorting is stable and does not treat missing, expired or failed rows as zero", () => {
  const input: ScanRow[] = [{ asset: "A", reading: point, matched: true },
    { asset: "B", reading: { ...point, state: "expired", value: null }, matched: false },
    { asset: "C", reading: { ...point, value: -1e-12 }, matched: false },
    { asset: "D", error: "BUSY", matched: false }];
  assert.deepEqual(sortedRows(input, false, true).map(v => v.asset), ["C", "A", "B", "D"]);
  assert.deepEqual(sortedRows(input, false, false).map(v => v.asset), ["A", "C", "B", "D"]);
  assert.deepEqual(sortedRows(input, true, true).map(v => v.asset), ["A"]);
  assert.deepEqual(input.map(v => v.asset), ["A", "B", "C", "D"]);
});

test("saved options are inert and bounded and never restore a result or authority", () => {
  let raw = "";
  const store = { getItem: () => raw, setItem: (_: string, v: string) => { raw = v; } };
  const draft = { ...defaults(screen), threshold: "0", mode: "research" as const };
  rememberDraft(screen, draft, store);
  assert.deepEqual(loadDraft(screen, store), draft);
  assert.doesNotMatch(raw, /credentialRevision|approvalId|instanceId|receiptId|snapshotId|current-grant|observations/);
  assert.deepEqual(loadDraft({ ...screen, unit: "%" }, store), defaults(screen));
  raw = raw.replace('"A"', '"B"').replace('"research"', '"strategy"');
  assert.equal(loadDraft(screen, store).mode, "live");
  assert.deepEqual(loadDraft(screen, store).assets, ["A"]);
  raw = "[{}";
  assert.deepEqual(loadDraft(screen, store), defaults(screen));
  raw = JSON.stringify([{ ...draft, threshold: 0, key: "other", approvalId: "stale" }]);
  rememberDraft(screen, draft, store);
  assert.doesNotMatch(raw, /approvalId|stale/);
  assert.deepEqual(loadDraft(screen, null), defaults(screen));
  const offline = { getItem: () => { throw Error(); }, setItem: () => Promise.reject(Error()) };
  rememberDraft(screen, draft, offline);
  assert.deepEqual(loadDraft(screen, offline), defaults(screen));
});

test("query history keeps the newest choices within the host's UTF-8 budget", () => {
  let raw = "";
  const store = { getItem: () => raw, setItem: (_: string, v: string) => { raw = v; } };
  const assets = Array.from({ length: 24 }, (_, i) => "币".repeat(75) + i);
  const scoped = { ...screen, configuration: { ...screen.configuration, assets } };
  const draft = { ...defaults(scoped), threshold: "1" };
  for (let i = 0; i < 29; i++) rememberDraft({ ...scoped, id: "scan" + i }, draft, store);
  assert.ok(Buffer.byteLength(raw) <= 65536);
  const saved: unknown = JSON.parse(raw);
  assert.ok(Array.isArray(saved) && saved.length < 24);
  assert.deepEqual(loadDraft({ ...scoped, id: "scan28" }, store), draft);
  assert.deepEqual(loadDraft({ ...scoped, id: "scan0" }, store), defaults(scoped));
});

test("portable drafts contain declared options only and reject mismatched units and extra fields", async () => {
  const cells = new Map<string, string>();
  const store = { getItem: (k: string) => cells.get(k) ?? null, setItem: (k: string, v: string) => { cells.set(k, v); } };
  const draft = { ...defaults(screen), assets: ["A"], threshold: "42" };
  rememberDraft(screen, draft, store);
  const catalog = { desks: [], screens: [screen] };
  const pack = optionsFor(catalog, store);
  cells.clear();
  assert.equal(pack.scans.length, 1);
  assert.doesNotMatch(JSON.stringify(pack), /approvalId|instanceId|credential|autoRun/);
  await assert.rejects(checkAndMerge({ ...catalog, screens: [{ ...screen, unit: "other" }] }, pack, store));
  for (const change of [{ autoRun: true }, { assets: ["missing"] }, { threshold: Infinity }, { results: [] }]) {
    await assert.rejects(checkAndMerge(catalog, { ...pack, scans: [{ ...pack.scans[0], ...change }] }, store));
  }
  assert.equal(cells.size, 0);
  await checkAndMerge(catalog, pack, store);
  assert.ok(cells.has(viewKeys.scans));
  assert.deepEqual(loadDraft(screen, store), draft);
});
