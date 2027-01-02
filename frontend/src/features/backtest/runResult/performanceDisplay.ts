import { t } from "../../../i18n/index.js";
import { formatReportPercent } from "../native/nativeReportAnalytics.js";
import type { PerformanceSide } from "./performanceModel.js";

export function sideName(side: PerformanceSide) {
  return t(side === "all" ? "trade.all" : side === "LONG" ? "report.long" : "report.short");
}

export function tone(value: number | null) {
  return value == null || value === 0 ? undefined : value > 0 ? "positive" : "negative";
}

export function performanceDisplay(locale: string) {
  const amount = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const precise = new Intl.NumberFormat(locale, { maximumSignificantDigits: 4 });
  const compact = new Intl.NumberFormat(locale, { maximumSignificantDigits: 4, notation: "compact" });
  const date = new Intl.DateTimeFormat(locale, { timeZone: "UTC", year: "numeric", month: "2-digit", day: "2-digit" });
  const month = new Intl.DateTimeFormat(locale, { timeZone: "UTC", month: "short" });
  const fullMonth = new Intl.DateTimeFormat(locale, { timeZone: "UTC", year: "numeric", month: "long" });
  const number = (value: number | null, signed = false, short = false) => {
    if (value == null) return "—";
    const fmt = Math.abs(value) < .01 ? precise : short && Math.abs(value) >= 10000 ? compact : amount;
    return (signed && value > 0 ? "+" : "") + fmt.format(value || 0);
  };
  const pct = (value: number | null, signed = false) =>
    (signed && value != null && value >= .01 ? "+" : "") + formatReportPercent(value, locale);
  return { locale, date, month, fullMonth, number, pct };
}
export type PerformanceDisplay = ReturnType<typeof performanceDisplay>;
