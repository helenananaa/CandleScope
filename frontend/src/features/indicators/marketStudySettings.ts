import type { PaneArrangement } from "./indicatorLibrary.js";

// These are the identifiers used by the existing live and replay pane owners.
// A selection describes user intent only. Data availability belongs to each chart.
export const MARKET_PANE_IDS = {
  "market:funding-rate": "advanced-funding",
  "market:open-interest": "advanced-open-interest",
  "market:liquidations": "advanced-liquidations",
  "trade-flow:cvd": "trade-flow-cvd",
  "trade-flow:delta": "trade-flow-delta",
} as const;

export type MarketStudyId = keyof typeof MARKET_PANE_IDS;
export type StudyMarketSupport = Record<
  "funding_rate" | "open_interest",
  {
    supported: boolean;
    history?: boolean;
    reason: string | null;
  }
>;
export function contractStudyDormancy(
  exchange: string,
  marketType: string,
  provided: boolean,
  support: StudyMarketSupport | undefined,
  zh: boolean,
): Record<string, string> {
  const dormant: Record<string, string> = {};
  const noSource = zh ? "当前数据集没有绑定该合约历史" : "No derivative history in this dataset";
  const needContract = zh
    ? "切换到支持此指标的合约后自动显示"
    : "Available after switching to a supported contract";
  if (provided || exchange !== "binance" || marketType !== "futures") {
    dormant.LSR = provided
      ? noSource
      : zh
        ? "切换到 Binance U 本位合约后自动显示"
        : "Available on Binance USD-M contracts";
  }
  for (const [code, channel] of [
    ["OI_DELTA", "open_interest"],
    ["FUNDING_HEAT", "funding_rate"],
  ] as const) {
    const capability = support?.[channel];
    if (provided) dormant[code] = noSource;
    else if (marketType === "spot" || capability?.supported === false || capability?.history === false)
      dormant[code] = capability?.reason || needContract;
  }
  return dormant;
}
export interface SelectedMarketStudy {
  id: MarketStudyId;
  visible: boolean;
}
export type MarketStudyEdit =
  | { kind: "add" | "remove" | "toggle"; id: MarketStudyId }
  | { kind: "replace" | "initialize"; items: readonly SelectedMarketStudy[] }
  | { kind: "layout"; layout: PaneArrangement };
export interface MarketStudyControl {
  layout?: PaneArrangement | undefined;
  items: readonly SelectedMarketStudy[];
  edit: (action: MarketStudyEdit) => void;
}

export function isMarketStudyId(id: unknown): id is MarketStudyId {
  return typeof id === "string" && Object.hasOwn(MARKET_PANE_IDS, id);
}

export function parseSelectedStudies(value: unknown): SelectedMarketStudy[] | null {
  if (!Array.isArray(value) || value.length > Object.keys(MARKET_PANE_IDS).length) return null;
  const seen = new Set<string>();
  const items: SelectedMarketStudy[] = [];
  for (const item of value as unknown[]) {
    if (!item || typeof item !== "object" || !("id" in item) || !("visible" in item)) return null;
    const { id, visible } = item;
    if (!isMarketStudyId(id) || typeof visible !== "boolean" || seen.has(id)) return null;
    seen.add(id);
    items.push({ id, visible });
  }
  return items;
}

export function parsePaneArrangement(value: unknown): PaneArrangement | null {
  if (!value || typeof value !== "object" || !("order" in value) || !("heights" in value)) return null;
  const { order, heights } = value;
  if (
    !Array.isArray(order) ||
    !Array.isArray(heights) ||
    order.length !== heights.length ||
    !order.includes("main") ||
    new Set(order).size !== order.length ||
    !order.every((id: unknown): id is string => typeof id === "string" && id.length > 0) ||
    !heights.every((h: unknown): h is number => typeof h === "number" && Number.isFinite(h) && h > 0)
  )
    return null;
  return { order: [...order], heights: [...heights] };
}

export function selectedPreference(items: readonly SelectedMarketStudy[], id: MarketStudyId) {
  const stored = items.find((item) => item.id === id);
  return { added: !!stored, visible: stored?.visible ?? false };
}

export function editSelectedStudies(
  items: readonly SelectedMarketStudy[],
  action: MarketStudyEdit,
): SelectedMarketStudy[] {
  switch (action.kind) {
    case "add":
      return items.some((item) => item.id === action.id)
        ? [...items]
        : [...items, { id: action.id, visible: true }];
    case "remove":
      return items.filter((item) => item.id !== action.id);
    case "toggle":
      return items.map((item) => (item.id === action.id ? { ...item, visible: !item.visible } : item));
    case "initialize":
    case "replace":
      return action.items.map((item) => ({ ...item }));
    case "layout":
      return [...items];
  }
}

export function mergeSelectedStudies(
  target: readonly SelectedMarketStudy[],
  source: readonly SelectedMarketStudy[],
  policy: { definitions: boolean; visual: boolean },
): SelectedMarketStudy[] {
  return (policy.definitions ? source : target).map((item) => {
    const match = (policy.visual ? source : target).find((other) => other.id === item.id);
    return { id: item.id, visible: match?.visible ?? item.visible };
  });
}
