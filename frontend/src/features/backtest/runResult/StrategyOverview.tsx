import { type ReactNode, useState } from "react";
import { Icon } from "../../../components/icons/Icon.js";
import { Button } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { NativePerformanceChart } from "../native/NativePerformanceChart.js";
import { formatReportPercent, type reportAnalytics } from "../native/nativeReportAnalytics.js";
import { tradeDuration, tradeFee, tradeQuantity } from "./tradeReviewModel.js";
import type { RunResult } from "./runResult.js";

export function OverviewDetails({ data }: { data: ReturnType<typeof reportAnalytics> }) {
  const locale = useLocale();
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const display = (value: number | null) => value == null ? "—" : number.format(value || 0);
  return <div className="native-overview-details">
    <div><span>{t("strategyPanel.win")}</span><strong className="positive">{display(data.grossProfit)}</strong></div>
    <div><span>{t("strategyPanel.loss")}</span><strong className="negative">{display(data.grossLoss == null ? null : -data.grossLoss)}</strong></div>
    <div><span>{t("native.cost.fees")}</span><strong>{tradeFee(data.fees, locale)}</strong></div>
    <div><span>{t("replay.results.avgHold")}</span><strong>{tradeDuration(data.averageDuration, locale)}</strong></div>
    <div><span>{t("native.cost.equity")}</span><strong>{display(data.equity.at(-1)?.value ?? null)}</strong></div>
  </div>;
}

export function StrategyOverview({ data, action, position, initial, onPerformance }: {
  data: ReturnType<typeof reportAnalytics>;
  action?: ReactNode;
  position: RunResult["open_position"] | undefined;
  initial: number | null;
  onPerformance: (() => void) | undefined;
}) {
  const locale = useLocale();
  const [expanded, setExpanded] = useState(false);
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const display = (value: number | null) => value == null ? "—" : number.format(value);
  const percent = (value: number | null) => formatReportPercent(value, locale);
  const change = data.equityChange;
  const total = change == null ? null : data.series.at(-1)?.returnPercent ?? null;
  return <div className="native-report-front" data-expanded={expanded}>
    <NativePerformanceChart data={data} expanded={expanded} onExpand={() => setExpanded(!expanded)} />
    {!expanded && <>
      <div className="native-overview-stats">
        <div title={t("report.returnBasis")}>
          <span>{t("report.change")}</span>
          <strong className={change == null || !change ? undefined : change < 0 ? "negative" : "positive"}>
            {change != null && change > 0 && "+"}{display(change)} {total != null && <small>{total > 0 && "+"}{percent(total)}</small>}
          </strong>
        </div>
        <div title={t("report.drawdownBasis") + " · " + display(data.maxDrawdown)}>
          <span>{t("chartTester.result.maxDrawdown")}</span>
          <strong className={data.maxDrawdownPercent ? "negative" : undefined}>{percent(data.maxDrawdownPercent)}</strong>
        </div>
        <div><span>{t("chartTester.result.trades")}</span><strong>{number.format(data.closedCount)}</strong></div>
        <div title={t("report.wins")}><span>{t("report.winRate")}</span><strong>{percent(data.winRate)} {data.winRate != null &&
          <small>{data.wins} / {data.closedCount}</small>}</strong></div>
        <div title={t("report.factorBasis")}><span>{t("report.factor")}</span><strong>{display(data.profitFactor)}</strong></div>
      </div>
      <div className="native-overview-foot">
        <Button variant="ghost" size="sm" className="performance-link" disabled={!onPerformance} onClick={onPerformance}
          icon={<Icon name="chart-line" size={15} />}>{t("strategyPanel.performance")}<Icon name="chevron-right" size={13} /></Button>
        {action}
        <span title={t("report.sample") + " · " + display(data.baseline) + " · " + t("report.returnBasis")}>
          {t("native.external.initial_balance")} <b>{display(initial)}</b>
        </span>
        {position && <span title={position.qty}>{t("replay.shell.position")} {t(position.side === "LONG" ? "report.long" : "report.short")} {tradeQuantity(position.qty, locale)}</span>}
      </div>
    </>}
  </div>;
}
