import { getNumberLocale } from "../../../i18n/index.js";
import { parseIntervalSeconds } from "../../../utils/intervals.js";
import type { ExportScope } from "../../export/exportTypes.js";
import { seriesPricePrecision } from "../../../chart-adapter/mainSeriesPriceFormat.js";
import type { BacktestChartBar, BacktestChartData, BacktestReport } from "../backtestTypes.js";

export const CHART_STRATEGY_TRADE_ROW_HEIGHT = 38;
export const TRADE_DETAIL_ROWS = 3;
export const CHART_STRATEGY_TRADE_OVERSCAN_ROWS = 6;

export interface VirtualTradeWindow {
  start: number;
  end: number;
  offsetTop: number;
  totalHeight: number;
}

export function chartStrategyVirtualTradeWindow({
  count,
  scrollTop,
  viewportHeight,
  rowHeight = CHART_STRATEGY_TRADE_ROW_HEIGHT,
  overscan = CHART_STRATEGY_TRADE_OVERSCAN_ROWS,
}: {
  count: number;
  scrollTop: number;
  viewportHeight: number;
  rowHeight?: number;
  overscan?: number;
}): VirtualTradeWindow {
  const safeCount = Math.max(0, Math.floor(count));
  const safeHeight = Math.max(1, rowHeight);
  const first = Math.max(0, Math.floor(Math.max(0, scrollTop) / safeHeight) - overscan);
  const visibleRows = Math.ceil(Math.max(0, viewportHeight) / safeHeight);
  const end = Math.min(safeCount, first + visibleRows + overscan * 2);
  return {
    start: Math.min(first, end),
    end,
    offsetTop: Math.min(first, end) * safeHeight,
    totalHeight: safeCount * safeHeight,
  };
}

/** One trade can expose the two order legs inline. Reserve its space even
 * when the real DOM rows are outside the virtual window. */
export function tradeReviewWindow(count: number, scrollTop: number, viewportHeight: number, expanded: number, detailRows = TRADE_DETAIL_ROWS) {
  if (expanded < 0 || expanded >= count) return chartStrategyVirtualTradeWindow({ count, scrollTop, viewportHeight });
  const view = chartStrategyVirtualTradeWindow({ count: count + detailRows, scrollTop, viewportHeight });
  const start = view.start <= expanded ? view.start : Math.max(expanded, view.start - detailRows);
  const end = view.end <= expanded ? view.end : Math.max(expanded + 1, view.end - detailRows);
  return { start, end, totalHeight: view.totalHeight,
    offsetTop: (start + (start > expanded ? detailRows : 0)) * CHART_STRATEGY_TRADE_ROW_HEIGHT };
}

export function chartStrategyMetricValue(value: unknown, fallback = "—"): string {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    const metric = value as { value?: unknown; reason?: unknown };
    if (metric.value !== null && metric.value !== undefined) return String(metric.value);
    if (metric.reason) return fallback;
  }
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

export function chartStrategyWinRate(value: unknown, locale: string): string {
  const raw = chartStrategyMetricValue(value);
  if (raw === "—" || raw.endsWith("%")) return raw;
  const ratio = Number(raw);
  return Number.isFinite(ratio) && ratio >= 0 && ratio <= 1
    ? new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 }).format(ratio)
    : "—";
}

/** The maximum drawdown as a ratio (0.12 is 12%), read from the same fields as the overview; null when the report has none. */
export function chartStrategyMaxDrawdownRatio(report: BacktestReport): number | null {
  const risk = report.performance?.risk ?? {};
  const metric = risk.max_drawdown ?? risk.max_drawdown_percent ?? risk.maximum_drawdown;
  const raw = metric === undefined || metric === null
    ? sampledReportDrawdown(report)?.maximum
    : chartStrategyMetricValue(metric);
  if (raw === undefined || raw === "—") return null;
  const value = Number(raw);
  if (!Number.isFinite(value)) return null;
  return risk.max_drawdown_percent != null && risk.max_drawdown == null ? value / 100 : value;
}

export function chartStrategyMaxDrawdown(report: BacktestReport): string {
  const ratio = chartStrategyMaxDrawdownRatio(report);
  return ratio === null ? "—" : formatChartStrategyNumber(ratio, "percent");
}

/** Older reports have sampled event equity but no v2 performance block. */
export function sampledReportDrawdown(report: Pick<BacktestReport, "equity_curve" | "account">) {
  const points = report.equity_curve ?? [];
  if (points.length < 2) return null;
  const values = points.map((point) => ({
    equity: Number(point.equity), event_time_ms: Number(point.event_time_ms),
  })).sort((a, b) => a.event_time_ms - b.event_time_ms);
  if (values.some((point) => !Number.isFinite(point.equity) || !Number.isFinite(point.event_time_ms))) return null;
  const initial = Number(report.account?.initial_balance);
  let peak = Number.isFinite(initial) && initial > 0 ? Math.max(initial, values[0]!.equity) : values[0]!.equity;
  if (peak <= 0) return null;
  let maximum = 0;
  const curve = values.map((point) => {
    peak = Math.max(peak, point.equity);
    const drawdown = (point.equity - peak) / peak;
    maximum = Math.max(maximum, -drawdown);
    return { event_time_ms: point.event_time_ms, drawdown: String(drawdown) };
  });
  return { maximum, curve };
}

export function chartStrategyDrawdownDetailKey(report: BacktestReport) {
  const risk = report.performance?.risk ?? {};
  const metric = risk.max_drawdown ?? risk.max_drawdown_percent ?? risk.maximum_drawdown;
  if (metric == null && sampledReportDrawdown(report)) return "chartTester.result.drawdownBasis" as const;
  if (chartStrategyMetricValue(metric) !== "—") return "chartTester.result.drawdownBasis" as const;
  if (metric === null || metric === undefined) return "chartTester.result.drawdownMissing" as const;
  if (typeof metric === "object" && metric.reason === "INSUFFICIENT_EQUITY_SAMPLES") {
    return "chartTester.result.drawdownSamples" as const;
  }
  return "chartTester.result.drawdownUnavailable" as const;
}

export function chartStrategyTradeFocusTimeMs(trade: Record<string, unknown>): number | null {
  const value = Number(trade.entry_time_ms ?? trade.exit_time_ms);
  return Number.isFinite(value) ? value : null;
}

export function chartStrategyResultIncludedInExportScope(scope: ExportScope): boolean {
  return scope === "page";
}

/** `precision` is the chart's price precision; fill prices carry slippage and float digits past it. */
export function formatChartStrategyNumber(value: unknown, kind: "amount" | "price" | "percent" = "amount", precision?: number): string {
  const raw = chartStrategyMetricValue(value);
  const number = Number(raw);
  if (!Number.isFinite(number)) return raw;
  const fixed = kind === "price" && precision !== undefined && Number.isInteger(precision) && precision >= 0 && precision <= 8
    // A real price below the chart's last digit keeps its digits rather than reading as zero.
    && (number === 0 || Number(number.toFixed(precision)) !== 0);
  return new Intl.NumberFormat(getNumberLocale(), kind === "price"
    ? fixed ? { minimumFractionDigits: precision, maximumFractionDigits: precision } : { maximumSignificantDigits: 8 }
    : kind === "percent"
      ? { style: "percent", minimumFractionDigits: 2, maximumFractionDigits: 2 }
      : { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(number);
}

const barPrecision = new WeakMap<readonly BacktestChartBar[], number>();

/**
 * The precision the chart shows for a run's bars. Undefined when the run carries no bars, or only its newest
 * ones (a truncated chart): earlier fills may need digits those bars lack. Scanned once per bar list.
 */
export function chartStrategyPricePrecision(chart: Pick<BacktestChartData, "bars" | "truncated"> | undefined): number | undefined {
  const bars = chart?.bars;
  if (!bars?.length || chart?.truncated) return undefined;
  let precision = barPrecision.get(bars);
  if (precision === undefined) {
    precision = seriesPricePrecision(bars);
    barPrecision.set(bars, precision);
  }
  return precision;
}

const DAY_MS = 86_400_000;

/**
 * Bar-time label shared by the tester's result views. A day or longer bar that opens and closes at
 * UTC midnight is shown as its date: in the reader's time zone its close could be the next day.
 */
export function tradeTimeFormatter(locale: string, interval?: string, compact = false, timeZone?: "UTC") {
  const date = { year: "numeric", month: "2-digit", day: "2-digit" } as const;
  const daily = (parseIntervalSeconds(interval) ?? 0) * 1_000 >= DAY_MS;
  const barDate = new Intl.DateTimeFormat(locale, { ...date, timeZone: "UTC" });
  const precise = new Intl.DateTimeFormat(locale, { ...date, timeZone, year: compact ? undefined : "numeric",
    hour: "2-digit", minute: "2-digit", hour12: false });
  return (value: number) => {
    // A range that ends with its last bar ends one millisecond after that bar's open.
    const wholeDay = daily && [0, 1, DAY_MS - 1].includes(value % DAY_MS);
    return (wholeDay ? barDate : precise).format(value);
  };
}

export function dateTime(value: number, locale: string, interval?: string): string {
  return tradeTimeFormatter(locale, interval)(value);
}

/** CSS tone for a signed money value. */
export function signedClass(value: string): string {
  const number = Number(value);
  return Number.isFinite(number) ? (number > 0 ? "positive" : number < 0 ? "negative" : "flat") : "flat";
}
