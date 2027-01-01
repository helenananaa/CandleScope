import { useId, useMemo, useRef, useState } from "react";
import { Icon } from "../../../components/icons/Icon.js";
import { Button, Popover, SegmentedControl, Tabs, tabId, tabPanelId } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { formatIntervalLabel } from "../../../utils/intervals.js";
import { accountSamples, compareSides, performanceSides, realizedSamples, type TradeStats } from "./performanceModel.js";
import { performanceDisplay, sideName, tone, type PerformanceDisplay } from "./performanceDisplay.js";
import { DrawdownChart, ProfitDistribution } from "./PerformanceCharts.js";
import { MonthlyReturns } from "./MonthlyReturns.js";
import type { RunResult } from "./runResult.js";
import { tradeDuration, tradeFee } from "./tradeReviewModel.js";
import type { ReportNavigation } from "./useReportNavigation.js";

type Stats = ReturnType<typeof compareSides>;
type StatRow = {
  key: keyof TradeStats;
  label: string;
  hint?: string;
  group?: boolean;
};

function TradeComparison({ stats, nav, fmt }: { stats: Stats; nav: ReportNavigation; fmt: PerformanceDisplay }) {
  const rows: StatRow[] = [
    { key: "total", label: t("report.closedPnl"), hint: t("strategyPanel.closedNote") },
    { key: "gain", label: t("strategyPanel.grossWin") },
    { key: "loss", label: t("strategyPanel.grossLoss") },
    { key: "fees", label: t("native.cost.fees"), hint: t("strategyPanel.closedNote") },
    { key: "count", label: t("chartTester.result.trades"), group: true },
    { key: "winRate", label: t("report.winRate"), hint: t("report.wins") },
    { key: "factor", label: t("report.factor"), hint: t("report.factorBasis") },
    { key: "average", label: t("strategyPanel.avgTrade") },
    { key: "best", label: t("strategyPanel.largestWin"), group: true },
    { key: "worst", label: t("strategyPanel.largestLoss") },
    { key: "longest", label: t("strategyPanel.losingStreak") },
    { key: "duration", label: t("replay.results.avgHold") },
  ];
  return <div className="performance-comparison">
    <table aria-label={t("strategyPanel.tradeStats")}>
      <thead><tr><th scope="col">{t("strategyPanel.tradeStats")}</th>
        {performanceSides.map(side => <th key={side} scope="col" data-selected={side === nav.selection.side}>
          <Button variant="ghost" size="sm" aria-pressed={side === nav.selection.side}
            onClick={() => nav.update({ side, bin: null })}>{sideName(side)}</Button>
        </th>)}
      </tr></thead>
      <tbody>{rows.map(({ key, label, hint, group }) => <tr key={key} data-group={group}>
        <th scope="row" title={hint ?? label}>{label}</th>
        {performanceSides.map(side => {
          const s = stats[side];
          const extreme = key === "best" || key === "worst" ? s[key] : null;
          const linked = key === "count" ? s.rows : extreme ? [extreme] : [];
          const value = s[key];
          const numeric = typeof value === "number" ? value : extreme?.net ?? null;
          const signed = ["total", "gain", "loss", "average", "best", "worst"].includes(key);
          const text = key === "duration" ? tradeDuration(s.duration, fmt.locale) : key === "winRate" ? fmt.pct(numeric)
            : key === "fees" ? tradeFee(numeric, fmt.locale) : fmt.number(numeric, signed);
          return <td key={side} className={signed ? tone(numeric) : undefined} data-selected={side === nav.selection.side} title={text}>
            {linked.length ? <Button size="sm" variant="ghost" title={t("strategyPanel.viewTrades", { count: linked.length })}
              aria-label={sideName(side) + " · " + label + " · " + text}
              onClick={() => nav.inspect(linked, sideName(side) + " · " + label, !!extreme)}>{text}</Button> : text}
          </td>;
        })}
      </tr>)}</tbody>
    </table>
  </div>;
}

export function BackToOverview({ nav }: { nav: ReportNavigation }) {
  return <Button size="sm" variant="ghost" icon={<Icon name="chevron-left" size={14} />}
    onClick={() => nav.open("overview")}>{t("strategyPanel.backOverview")}</Button>;
}

function CalculationNotes({ currency, base }: { currency: string | undefined; base: string }) {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  return <div className="performance-notes">
    {currency && <strong>{currency}</strong>}
    <span title={t("strategyPanel.closedNote")}>{t("strategyPanel.closedNote")}</span>
    <Button variant="ghost" size="sm" ref={anchor} aria-haspopup="dialog" aria-expanded={open}
      onClick={() => setOpen(!open)} icon={<Icon name="info" size={13} />}>{t("strategyPanel.rules")}</Button>
    <Popover open={open} label={t("strategyPanel.rules")} anchorRef={anchor} placement="top-end" onClose={() => setOpen(false)}>
      <div className="performance-rules">
        <strong>{base}{currency && " " + currency}</strong>
        <span>{t("strategyPanel.monthlyRule")}</span><span>{t("strategyPanel.closedNote")}</span>
        <span>{t("strategyPanel.tradeRange")}</span><span>{t("report.factor")} · {t("report.factorBasis")}</span>
      </div>
    </Popover>
  </div>;
}

export interface PerformanceProps {
  nav: ReportNavigation;
  result: RunResult | undefined;
  initial: number | null;
  symbol?: string | undefined;
  currency?: string | undefined;
}

export function StrategyPerformance({ result, ...props }: PerformanceProps) {
  if (!result) return <div className="performance-return"><BackToOverview nav={props.nav} />
    <span role="status">{t("native.loading")}</span></div>;
  return <PerformanceBody {...props} result={result} />;
}

function PerformanceBody({ nav, result, initial, symbol, currency }: PerformanceProps & { result: RunResult }) {
  const locale = useLocale();
  const fmt = useMemo(() => performanceDisplay(locale), [locale]);
  const tabsId = useId();
  const { side, chart } = nav.selection;
  const stats = useMemo(() => compareSides(result.trades), [result.trades]);
  const selected = stats[side];
  const account = useMemo(() => accountSamples(result), [result]);
  const base = initial ?? account[0]?.value ?? null;
  const samples = useMemo(() => side === "all" ? account : realizedSamples(account, selected, base), [account, base, side, selected]);
  const label = t(initial == null ? "report.sample" : "native.external.initial_balance") + " · " + fmt.number(base);
  const common = { fmt, nav, stats: selected, samples, initial: base, currency };
  const tabs = (["monthly", "distribution", "drawdowns"] as const).map(value => ({ value, label: t(`strategyPanel.${value}`) }));
  return <section className="strategy-performance" aria-label={t("strategyPanel.performance")}>
    <div className="performance-header">
      <BackToOverview nav={nav} />
      <h3>{t("strategyPanel.performance")}</h3>
      <SegmentedControl size="sm" label={t("report.trade")} value={side}
        options={performanceSides.map(value => ({ value, label: sideName(value) }))}
        onChange={value => nav.update({ side: value, bin: null })} />
      <span>{symbol} · {formatIntervalLabel(result.interval)}</span>
      {account.length > 0 && <time>{fmt.date.format(account[0]!.time)} – {fmt.date.format(account.at(-1)!.time)} UTC</time>}
    </div>
    <div className="performance-stage">
      <TradeComparison stats={stats} fmt={fmt} nav={nav} />
      <section className="performance-visuals">
        <div className="performance-tabs">
          <Tabs id={tabsId} label={t("strategyPanel.performance")} value={chart} tabs={tabs}
            onChange={value => nav.update({ chart: value })} />
          <span>{sideName(side)} · {t(chart === "distribution" || side !== "all" ? "report.closedPnl" : "report.equity")}</span>
        </div>
        <div className="performance-view" role="tabpanel" id={tabPanelId(tabsId, chart)} aria-labelledby={tabId(tabsId, chart)}>
          {chart === "distribution" ? <ProfitDistribution {...common} /> : chart === "drawdowns"
            ? <DrawdownChart {...common} /> : <MonthlyReturns {...common} />}
        </div>
      </section>
    </div>
    <CalculationNotes currency={currency} base={label} />
  </section>;
}
