import type { IndicatorDefinition, IndicatorParams } from "./indicatorTypes.js";
import { studySpec } from "./studyCatalog.js";
import {
  MARKET_PANE_IDS,
  parsePaneArrangement,
  parseSelectedStudies,
  type SelectedMarketStudy,
} from "./marketStudySettings.js";
import { getStrategyStorage } from "../../shared/strategyStorage.js";

export interface PaneArrangement {
  order: string[];
  heights: number[];
}
export interface IndicatorLayout {
  capture(): PaneArrangement | null;
  restore(value: PaneArrangement): void;
}
export interface IndicatorLayoutPort {
  current: IndicatorLayout | null;
}
export interface TemplateEntry {
  id: string;
  engine: string;
  params: IndicatorParams;
  visible: boolean;
}
export interface LibraryTemplate {
  name: string;
  entries: TemplateEntry[];
  /** Omitted by older templates, which leave market selections alone. */
  marketStudies?: SelectedMarketStudy[];
  layout: PaneArrangement | null;
}
export interface LibraryState {
  favorites: string[];
  recent: string[];
  templates: LibraryTemplate[];
}
export const LIBRARY_KEY = "candlescope-indicator-library-v1";
export function templateBuiltin(item: IndicatorDefinition) {
  return !!item.engineName && item.kind !== "script" && item.kind !== "custom" && item.is_builtin !== false;
}

export function templateLayout(
  layout: PaneArrangement | null,
  entries: readonly TemplateEntry[],
  marketStudies: readonly SelectedMarketStudy[] = [],
): PaneArrangement | null {
  if (!layout) return null;
  const order: string[] = [],
    heights: number[] = [];
  layout.order.forEach((pane, i) => {
    if (
      pane !== "main" &&
      !entries.some((e) => e.visible && pane.endsWith("-" + e.id)) &&
      !marketStudies.some((item) => item.visible && MARKET_PANE_IDS[item.id] === pane)
    )
      return;
    order.push(pane);
    heights.push(layout.heights[i]!);
  });
  return order.includes("main") ? { order, heights } : null;
}
export function templateEntries(items: IndicatorDefinition[]): TemplateEntry[] {
  return items.flatMap((item) =>
    item.engineName && templateBuiltin(item)
      ? [
          {
            id: item.id,
            engine: item.engineName,
            params: { ...item.params },
            visible: item.visible !== false,
          },
        ]
      : [],
  );
}

function validEntry(e: TemplateEntry) {
  return (
    e &&
    typeof e.id === "string" &&
    /^[A-Za-z0-9_-]{1,140}$/.test(e.id) &&
    typeof e.engine === "string" &&
    /^[A-Z0-9_]{1,50}$/.test(e.engine) &&
    typeof e.visible === "boolean" &&
    e.params &&
    typeof e.params === "object" &&
    !Array.isArray(e.params) &&
    Object.values(e.params).every(
      (v) => typeof v === "string" || typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v)),
    )
  );
}

export function parseLibrary(raw: string | null): LibraryState {
  const empty: LibraryState = { favorites: [], recent: [], templates: [] };
  if (!raw) return empty;
  try {
    const stored = JSON.parse(raw) as LibraryState;
    const ids = (v: string[]) =>
      Array.isArray(v) ? Array.from(new Set(v.filter((id) => typeof id === "string"))) : [];
    const templates = Array.isArray(stored.templates)
      ? stored.templates.filter((t) => {
          if (
            !t ||
            typeof t.name !== "string" ||
            !t.name.trim() ||
            !Array.isArray(t.entries) ||
            (t.marketStudies !== undefined && !parseSelectedStudies(t.marketStudies)) ||
            (!t.entries.length && !t.marketStudies?.length) ||
            !t.entries.every(validEntry) ||
            new Set(t.entries.map((item) => item.id)).size !== t.entries.length
          )
            return false;
          return t.layout === null || !!parsePaneArrangement(t.layout);
        })
      : [];
    return {
      favorites: ids(stored.favorites),
      recent: ids(stored.recent).slice(0, 12),
      templates: templates.map((t) => ({ ...t, layout: templateLayout(t.layout, t.entries, t.marketStudies) })),
    };
  } catch {
    return empty;
  }
}

export function readLibrary() {
  try {
    return parseLibrary(getStrategyStorage()?.getItem(LIBRARY_KEY) ?? null);
  } catch {
    return parseLibrary(null);
  }
}
export function writeLibrary(library: LibraryState) {
  const storage = getStrategyStorage();
  if (!storage) throw new Error("Indicator storage is unavailable");
  const text = JSON.stringify(library);
  if (new TextEncoder().encode(text).length > 1024 * 1024)
    throw new Error("Indicator library exceeds storage limit");
  return storage.setItem(LIBRARY_KEY, text);
}
export function describeInstance(item: IndicatorDefinition) {
  const p = item.params ?? {};
  const spec = studySpec(item);
  const values = spec
    ? spec.inputs
        .filter((i) => !(spec.code === "DIVERGENCE" && i.key === "period" && p.oscillator !== "RSI"))
        .map((s) => p[s.key])
        .filter((v) => v !== undefined && typeof v !== "boolean")
        .slice(0, 7)
    : [p.period, p.fast, p.slow, p.signal, p.mult, p.source].filter((v) => v !== undefined);
  return values.join(" · ");
}
