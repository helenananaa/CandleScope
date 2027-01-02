import type { Extension, IndicatorEntry, SeriesEntry } from "./extensionCatalog.js";
import { name, positive, record } from "./extensionValidation.js";

export const symbols = { gte: "≥", gt: ">", lte: "≤", lt: "<" } as const;
export type Comparison = keyof typeof symbols;
export type ScanMode = "live" | "research";
export type Screen = {
  pluginId: string; id: string; instanceId: string; credentialRevision: string;
  runtime: string; approvalId: string | null;
  identity: { pluginId: string; version: string; packageSha256: string; generation: number };
  configuration: { assets: string[]; title: string; indicator: string; threshold: number;
    operator: Comparison; modes: ScanMode[] };
  series: SeriesEntry; plot: IndicatorEntry; field: string; unit: string;
};
export type ScanQuery = {
  pluginId: string; id: string; instanceId: string; credentialRevision: string;
  mode: ScanMode; assets: string[]; operator: Comparison; threshold: number;
  fromMs?: number; throughMs?: number; approvalId?: string;
};

const text = (v: unknown): v is string =>
  typeof v === "string" && !!v.trim() && [...v].length <= 80 && !/[\p{Cc}\p{Cf}]/u.test(v);
const numeric = (n: unknown): n is number => typeof n === "number" && Number.isFinite(n);
const digest = (v: unknown): v is string => typeof v === "string" && /^sha256:[0-9a-f]{64}$/.test(v);
const time = (n: unknown): n is number =>
  numeric(n) && Number.isSafeInteger(n) && n >= 0 && n <= 8_640_000_000_000_000;

function resolve(raw: unknown, index: Map<string, Extension>): Screen | null {
  if (!record(raw) || raw.kind !== "scanner/1" || !name(raw.id) || !name(raw.pluginId)
      || !name(raw.source) || !text(raw.instanceId) || !text(raw.runtime)
      || typeof raw.credentialRevision !== "string" || !record(raw.identity)) return null;
  const i = raw.identity;
  const c = raw.configuration;
  if (i.pluginId !== raw.pluginId || typeof i.version !== "string" || i.version.length > 128
      || !/^\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.+-]+)?$/.test(i.version) || !digest(i.packageSha256)
      || !positive(i.generation, Number.MAX_SAFE_INTEGER) || !record(c) || !name(c.indicator) || !text(c.title)
      || !numeric(c.threshold) || Math.abs(c.threshold) > Number.MAX_SAFE_INTEGER
      || typeof c.operator !== "string" || !Object.hasOwn(symbols, c.operator)
      || !Array.isArray(c.assets) || c.assets.length < 1 || c.assets.length > 24 || !c.assets.every(text)
      || new Set(c.assets).size !== c.assets.length
      || !['["live"]', '["research"]', '["live","research"]'].includes(JSON.stringify(c.modes))) return null;
  const plot = index.get(raw.pluginId + ":" + c.indicator);
  const series = index.get(raw.pluginId + ":" + raw.source);
  if (series?.kind !== "series-provider/1" || series.configuration.timing !== "published"
      || plot?.kind !== "indicator/1" || plot.instanceId !== raw.instanceId || series.instanceId !== raw.instanceId
      || raw.credentialRevision !== series.credentialRevision
      || !c.assets.every(asset => series.configuration.bindings.some(b => b.asset === asset))
      || (raw.approvalId !== (plot.history?.[0]?.approvalId ?? null))
      || plot.history?.some(pin => pin.approvalId !== raw.approvalId)
      || (Array.isArray(c.modes) && c.modes.includes("research") && !series.archive)) return null;
  const input = plot.configuration.input;
  if (input.type !== "series" || input.source !== raw.source) return null;
  const field = series.configuration.fields.find(f => f.id === input.field);
  if (!field) return null;
  return { pluginId: raw.pluginId, id: raw.id, instanceId: raw.instanceId, runtime: raw.runtime,
    credentialRevision: raw.credentialRevision, approvalId: plot.history?.[0]?.approvalId ?? null,
    identity: i as Screen["identity"], configuration: c as Screen["configuration"],
    series, plot, field: field.id, unit: field.unit };
}

export function resolveScanners(raw: unknown, items: Extension[]): Screen[] {
  if (!Array.isArray(raw) || raw.length > 4096) return [];
  const index = new Map(items.map(item => [item.pluginId + ":" + item.id, item]));
  const found = new Map<string, Screen | null>();
  for (const value of raw) {
    const screen = resolve(value, index);
    if (!screen) continue;
    const key = screen.pluginId + ":" + screen.id;
    found.set(key, found.has(key) ? null : screen);
  }
  return [...found.values()].filter((s): s is Screen => !!s);
}

export const screenKey = (s: Screen) => s.pluginId + ":" + s.id;
export const activationKey = (s: Screen) =>
  JSON.stringify([screenKey(s), s.identity, s.instanceId, s.credentialRevision, s.approvalId]);

export function utcInput(ms: number) {
  return new Date(ms).toISOString().slice(0, 23).replace(/\.000$/, "");
}

export function parseUtc(value: string) {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d{1,3})?)?$/.test(value)) return NaN;
  const stamp = Date.parse(value + "Z");
  return time(stamp) && new Date(stamp).toISOString().startsWith(value) ? stamp : NaN;
}

export function scanRange(screen: Screen) {
  const entries = screen.series.archive?.assets.filter(a => screen.configuration.assets.includes(a.asset));
  if (!entries?.length) return ["", ""] as const;
  const first = Math.max(...entries.map(a => a.startMs));
  const last = Math.min(...entries.map(a => a.throughMs));
  const fallback = entries[0]!;
  return first < last ? [utcInput(first), utcInput(last)] as const
    : [utcInput(fallback.startMs), utcInput(fallback.throughMs)] as const;
}

export type Reading = {
  state: "value" | "missing" | "withdrawn" | "expired" | "unreleased";
  value: number | null; eventTimeMs: number | null; visibleAtMs: number | null; revision: number | null;
};
export type ScanRow = {
  asset: string; error?: string; matched: boolean; reading?: Reading; before?: Reading;
  samples?: (number | null)[]; basis?: "publication" | "observation"; snapshotId?: string; observedAtMs?: number;
};
export type ScanReport = { throughMs: number; fromMs?: number; rows: ScanRow[]; receiptId: string };

function reading(v: unknown, at: number): v is Reading {
  if (!record(v)) return false;
  if (v.state === "unreleased") return [v.eventTimeMs, v.visibleAtMs, v.revision, v.value].every(n => n === null);
  return time(v.eventTimeMs) && time(v.visibleAtMs) && v.eventTimeMs <= v.visibleAtMs && v.visibleAtMs <= at
    && numeric(v.revision) && Number.isSafeInteger(v.revision) && v.revision >= 0
    && (v.state === "value" ? numeric(v.value)
      : v.value === null && (v.state === "missing" || v.state === "expired" || v.state === "withdrawn"));
}

function matches(q: ScanQuery, n: number | null) {
  if (n === null) return false;
  switch (q.operator) {
    case "gt": return n > q.threshold;
    case "gte": return n >= q.threshold;
    case "lt": return n < q.threshold;
    case "lte": return n <= q.threshold;
  }
}

function validRow(v: unknown, q: ScanQuery, s: Screen, asset: string, end: number): v is ScanRow {
  if (!record(v) || v.asset !== asset) return false;
  if ("error" in v) return typeof v.error === "string" && v.matched === false && Object.keys(v).length === 3
    && ["TIMEOUT", "BUSY", "SERVICE_UNAVAILABLE", "INVALID_DATA", "NO_COVERAGE", "AUTH_REFUSED",
      "CREDENTIAL_MISSING", "RATE_LIMITED", "NOT_REQUESTED"].includes(v.error);
  if (!reading(v.reading, end) || v.matched !== matches(q, v.reading.value)) return false;
  if (q.mode === "live") return time(v.observedAtMs) && !("samples" in v) && !("before" in v)
    && (v.reading.visibleAtMs === null || v.reading.visibleAtMs <= v.observedAtMs);
  const pin = s.plot.history?.find(h => h.asset === asset);
  const ledger = s.series.archive?.assets.find(a => a.asset === asset);
  return !!pin && !!ledger && pin.snapshotId === v.snapshotId && pin.approvalId === q.approvalId
    && v.basis === ledger.basis && q.fromMs !== undefined && q.fromMs >= ledger.startMs && end <= ledger.throughMs
    && reading(v.before, q.fromMs) && Array.isArray(v.samples) && v.samples.length === 17
    && v.samples.every(n => n === null || numeric(n))
    && v.samples[0] === v.before.value && v.samples[16] === v.reading.value;
}

export function parseScan(v: unknown, s: Screen, q: ScanQuery): ScanReport {
  if (record(v) && v.schema === "candlescope.scan/1" && v.evaluator === "candlescope.as-of/1"
      && v.instanceId === s.instanceId && v.generation === s.identity.generation
      && q.instanceId === s.instanceId && q.credentialRevision === s.credentialRevision
      && q.pluginId === s.pluginId && q.id === s.id && s.configuration.modes.includes(q.mode)
      && v.pluginId === s.pluginId && v.id === s.id && v.packageSha256 === s.identity.packageSha256
      && v.version === s.identity.version && v.indicator === s.plot.id && v.field === s.field && v.unit === s.unit
      && v.mode === q.mode && v.operator === q.operator && v.threshold === q.threshold && digest(v.receiptId)
      && time(v.throughMs) && v.fromMs === q.fromMs && (v.mode === "research"
        ? !!s.approvalId && q.approvalId === s.approvalId
          && v.archiveSha256 === s.series.archive?.sha256 && v.throughMs === q.throughMs
        : !("archiveSha256" in v))
      && Array.isArray(v.rows) && v.rows.length === q.assets.length) {
    const end = v.throughMs;
    if (v.rows.every((r: unknown, i): r is ScanRow => validRow(r, q, s, q.assets[i]!, end)))
      return { throughMs: end, rows: v.rows, receiptId: v.receiptId,
        ...(q.fromMs === undefined ? {} : { fromMs: q.fromMs }) };
  }
  throw new Error("INVALID_DATA");
}

export function sortedRows(rows: ScanRow[], onlyMatches: boolean, ascending: boolean) {
  const list = onlyMatches ? rows.filter(row => row.matched) : rows.slice();
  return list.sort((a, b) => {
    const x = a.reading?.value;
    const y = b.reading?.value;
    return x == null ? (y == null ? 0 : 1) : y == null ? -1 : ascending ? x - y : y - x;
  });
}
