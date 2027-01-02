import { getStrategyStorage, type StrategyStorage } from "../../shared/strategyStorage.js";
import { record } from "./extensionValidation.js";

// Fixed host namespaces, never a storage handle or key chosen by a plugin.
export const viewKeys = { panels: "candlescope:chart-presentations:1", scans: "candlescope:scan-options:1",
  workspace: "candlescope:method-layout:1" };
const counts = { panels: 48, scans: 24, workspace: 24 };
const limit = 64 * 1024;
const encoder = new TextEncoder();
type View = keyof typeof viewKeys;

export function readViewOptions(store: StrategyStorage | null, view: View) {
  try {
    const raw = store?.getItem(viewKeys[view]);
    if (!raw || raw.length > limit || encoder.encode(raw).length > limit) return [];
    const rows: unknown = JSON.parse(raw);
    if (Array.isArray(rows)) return (rows as unknown[]).filter(record).slice(-counts[view]);
  } catch { /* Invalid or unavailable settings have no effect on the active view. */ }
  return [];
}

export function writeViewOptions(store: StrategyStorage | null, view: View, rows: unknown[]) {
  if (!store) return;
  const recent = rows.slice(-counts[view]);
  try {
    while (true) {
      const json = JSON.stringify(recent);
      if (encoder.encode(json).length <= limit) {
        void Promise.resolve(store.setItem(viewKeys[view], json)).then(notifyReferences).catch(() => {});
        return;
      }
      if (recent.length <= 1) return;
      recent.shift();
    }
  } catch { /* Keep using the current settings in memory. */ }
}

// Inform the lifecycle owner about inert pins. Never transmit scopes, queries,
// symbols, selected controls, layout data or an approval obtained in another session.
const activeCharts = new Set<readonly string[]>();
const ref = /^[a-z0-9._-]{1,128}:[a-z0-9._-]{1,128}$/;
const pin = /^sha256:[0-9a-f]{64}$/;
export const VIEW_REFERENCES_CHANGED = "candlescope:extension-references-changed";
function notifyReferences() {
  if (typeof window !== "undefined") window.dispatchEvent(new Event(VIEW_REFERENCES_CHANGED));
}

export function markChartReferences(items: readonly string[]) {
  if (!items.length) return;
  activeCharts.add(items);
  notifyReferences();
  return () => {
    activeCharts.delete(items);
    notifyReferences();
  };
}

export function viewReferences(store = getStrategyStorage()): string[] | undefined {
  if (!store) return undefined;
  const result = new Set<string>();
  for (const row of readViewOptions(store, "panels")) {
    if (!Array.isArray(row.keys) || row.keys.length > 8) continue;
    for (const key of row.keys) if (typeof key === "string" && pin.test(key)) result.add(key);
  }
  for (const { viewKey } of readViewOptions(store, "workspace")) {
    if (typeof viewKey === "string" && pin.test(viewKey)) result.add(viewKey);
  }
  for (const { key } of readViewOptions(store, "scans")) {
    if (typeof key !== "string" || key.length > 2048) continue;
    try {
      const fields: unknown = JSON.parse(key);
      if (Array.isArray(fields) && typeof fields[0] === "string" && ref.test(fields[0])) result.add(fields[0]);
    } catch { /* Ignore malformed legacy drafts. */ }
  }
  for (const items of activeCharts) for (const item of items) if (ref.test(item)) result.add(item);
  const keys = [...result].sort();
  return keys.length <= 520 && JSON.stringify(keys).length < 61000 ? keys : undefined;
}

/** Explicit import reports storage failure instead of silently dropping selected settings. */
export async function mergeViewOptions(store: StrategyStorage, workspace: Record<string, unknown>[], scans: Record<string, unknown>[]) {
  const writes: { key: string; previous: string; next: string }[] = [];
  for (const view of ["workspace", "scans"] as const) {
    const updates = view === "workspace" ? workspace : scans;
    if (!updates.length) continue;
    const key = viewKeys[view], previous = store.getItem(key) ?? "[]";
    const rows = readViewOptions(store, view);
    const original: unknown = JSON.parse(previous);
    if (!Array.isArray(original) || original.length !== rows.length) throw Error("Invalid saved view options");
    const keep = rows.filter(row => !updates.some(item => view === "workspace"
      ? row.scope === item.scope && row.viewKey === item.viewKey : row.key === item.key));
    const next = JSON.stringify([...keep, ...updates]);
    if (keep.length + updates.length > counts[view] || encoder.encode(next).length > limit) throw Error("View limit exceeded");
    writes.push({ key, previous, next });
  }
  const saved: typeof writes = [];
  try {
    for (const entry of writes) {
      if ((store.getItem(entry.key) ?? "[]") !== entry.previous) throw Error("Saved view changed");
      await store.setItem(entry.key, entry.next);
      saved.push(entry);
    }
  } catch (error) {
    for (const entry of saved.reverse()) {
      if (store.getItem(entry.key) === entry.next) await store.setItem(entry.key, entry.previous);
    }
    throw error;
  } finally {
    notifyReferences();
  }
}
