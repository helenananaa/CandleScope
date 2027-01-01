import { Icon } from "../../../components/icons/Icon.js";
import { Button } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import type { EquitySample, TradeStats } from "./performanceModel.js";
import type { PerformanceDisplay } from "./performanceDisplay.js";
import type { TradeRow } from "./tradeReviewModel.js";
import type { ReportNavigation } from "./useReportNavigation.js";

export interface ChartProps {
  fmt: PerformanceDisplay;
  nav: ReportNavigation;
  stats: TradeStats;
  samples: readonly EquitySample[];
  initial: number | null;
  currency: string | undefined;
}

export function Readout({ label, value, color, hint }: { label: string; value: string; color?: string | undefined; hint?: string | undefined }) {
  return <div title={hint ?? label + " · " + value}><small>{label}</small><strong className={color}>{value}</strong></div>;
}

export function InspectTrades({ rows, nav, label }: { rows: readonly TradeRow[]; nav: ReportNavigation; label: string }) {
  return <Button size="sm" variant="ghost" disabled={!rows.length} title={label}
    onClick={() => nav.inspect(rows, label)}>{t("strategyPanel.viewTrades", { count: rows.length })}<Icon name="chevron-right" size={14} /></Button>;
}

export function EmptyPerformance({ stats }: Pick<ChartProps, "stats">) {
  return <p className="performance-empty">{t(stats.count ? "report.unavailable" : "replay.wb.noClosed")}</p>;
}
