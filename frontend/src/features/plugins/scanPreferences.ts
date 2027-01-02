import { getStrategyStorage, type StrategyStorage } from "../../shared/strategyStorage.js";
import { readViewOptions, writeViewOptions } from "./studyViewPreferences.js";
import { parseUtc, scanRange, screenKey, symbols, utcInput, type Comparison, type Screen, type ScanMode } from "./scanModel.js";

export type ScanDraft = {
  mode: ScanMode; assets: string[]; operator: Comparison; threshold: string; start: string; end: string;
};

export const scanDraftKey = (s: Screen) => JSON.stringify([screenKey(s), s.field, s.unit]);

export function defaults(screen: Screen): ScanDraft {
  const c = screen.configuration;
  const [start, end] = scanRange(screen);
  return { mode: c.modes[0]!, assets: c.assets, operator: c.operator, threshold: String(c.threshold), start, end };
}

function saved(store: StrategyStorage | null) {
  return readViewOptions(store, "scans").filter(row =>
    Object.keys(row).every(k => ["key", "mode", "assets", "operator", "threshold", "start", "end"].includes(k))
    && typeof row.key === "string" && typeof row.mode === "string" && typeof row.operator === "string"
    && typeof row.threshold === "number" && typeof row.start === "string" && typeof row.end === "string"
    && Array.isArray(row.assets) && row.assets.every((a: unknown) => typeof a === "string"));
}

export function loadDraft(screen: Screen, store = getStrategyStorage()): ScanDraft {
  const options = defaults(screen);
  const item = saved(store).find(row => row.key === scanDraftKey(screen));
  if (!item) return options;
  const { assets, mode, operator, threshold, start, end } = item;
  if (Array.isArray(assets) && assets.length > 0 && assets.length <= 24
      && assets.every((asset: unknown) => typeof asset === "string" && screen.configuration.assets.includes(asset))
      && new Set(assets).size === assets.length) options.assets = assets as string[];
  if ((mode === "live" || mode === "research") && screen.configuration.modes.includes(mode)) options.mode = mode;
  if (typeof operator === "string" && Object.hasOwn(symbols, operator)) options.operator = operator as Comparison;
  if (typeof threshold === "number" && Math.abs(threshold) <= Number.MAX_SAFE_INTEGER) options.threshold = String(threshold);
  if (typeof start === "string" && typeof end === "string" && parseUtc(end) - parseUtc(start) >= 16) {
    options.start = utcInput(parseUtc(start));
    options.end = utcInput(parseUtc(end));
  }
  return options;
}

/** Remember only the user's query. No activation, approvals, results or auto-run flag. */
export function rememberDraft(screen: Screen, draft: ScanDraft, store = getStrategyStorage()) {
  const id = scanDraftKey(screen);
  const { mode, assets, operator, threshold, start, end } = draft;
  const rows = saved(store).filter(row => row.key !== id);
  rows.push({ key: id, mode, assets, operator, threshold: Number(threshold), start, end });
  writeViewOptions(store, "scans", rows);
}
