import { record } from "./extensionValidation.js";
import { parseUtc, scanRange, screenKey, symbols, utcInput, type Comparison, type Screen, type ScanMode } from "./scanModel.js";

export type ScanDraft = {
  mode: ScanMode; assets: string[]; operator: Comparison; threshold: string; start: string; end: string;
};

const KEY = "candlescope:scan-options:1";
const key = (s: Screen) => JSON.stringify([screenKey(s), s.field, s.unit]);

export function defaults(screen: Screen): ScanDraft {
  const c = screen.configuration;
  const [start, end] = scanRange(screen);
  return { mode: c.modes[0]!, assets: c.assets, operator: c.operator, threshold: String(c.threshold), start, end };
}

function saved() {
  try {
    const raw = globalThis.localStorage?.getItem(KEY);
    if (raw && raw.length <= 65536) {
      const data: unknown = JSON.parse(raw);
      if (Array.isArray(data)) return (data as unknown[]).filter(record).slice(-24);
    }
  } catch { /* storage may be disabled */ }
  return [];
}

export function loadDraft(screen: Screen): ScanDraft {
  const options = defaults(screen);
  const item = saved().find(row => row.key === key(screen));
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
export function rememberDraft(screen: Screen, draft: ScanDraft) {
  const id = key(screen);
  const { mode, assets, operator, threshold, start, end } = draft;
  const rows = saved().filter(row => row.key !== id);
  rows.push({ key: id, mode, assets, operator, threshold: Number(threshold), start, end });
  try {
    while (rows.length > 1 && (rows.length > 24 || JSON.stringify(rows).length > 65536)) rows.shift();
    globalThis.localStorage?.setItem(KEY, JSON.stringify(rows));
  } catch { /* A storage failure cannot change a scan or its approval. */ }
}
