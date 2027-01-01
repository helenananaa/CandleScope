import type { StrategyStorage } from "../../shared/strategyStorage.js";
import { record } from "./extensionValidation.js";

// Fixed host namespaces, never a storage handle or key chosen by a plugin.
const keys = { panels: "candlescope:chart-presentations:1", scans: "candlescope:scan-options:1",
  workspace: "candlescope:method-layout:1" };
const counts = { panels: 48, scans: 24, workspace: 24 };
const limit = 64 * 1024;
const encoder = new TextEncoder();
type View = keyof typeof keys;

export function readViewOptions(store: StrategyStorage | null, view: View) {
  try {
    const raw = store?.getItem(keys[view]);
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
        void Promise.resolve(store.setItem(keys[view], json)).catch(() => {});
        return;
      }
      if (recent.length <= 1) return;
      recent.shift();
    }
  } catch { /* Keep using the current settings in memory. */ }
}
