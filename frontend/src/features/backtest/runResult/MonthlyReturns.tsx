import { memo, useMemo, useState, type CSSProperties } from "react";
import { Icon } from "../../../components/icons/Icon.js";
import { IconButton, OptionButton, SegmentedControl } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { plotPaths } from "../native/performancePlot.js";
import { EmptyPerformance, InspectTrades, Readout, type ChartProps } from "./PerformanceReadout.js";
import { monthlyPerformance, tradeStats, type PerformanceMonth } from "./performanceModel.js";
import { sideName, tone } from "./performanceDisplay.js";

const MonthSpark = memo(function MonthSpark({ month }: { month: PerformanceMonth }) {
  const { samples, start } = month;
  if (start == null) return null;
  let low = start, high = start;
  for (const { value } of samples) { low = Math.min(low, value); high = Math.max(high, value); }
  // Scale partial months to observed samples. Starting at calendar midnight
  // would invent a flat line before the first bar of a late-month backtest.
  const first = samples[0]?.time ?? 0, last = samples.at(-1)?.time ?? first;
  const x = (time: number) => last === first ? 100 : 2 + (time - first) / (last - first) * 98;
  const y = (value: number) => low === high ? 12 : 23 - (value - low) / (high - low) * 21;
  const { line } = plotPaths(samples, x, y, 24);
  return <svg viewBox="0 0 100 25" preserveAspectRatio="none" aria-hidden="true">
    <path d={`M0,${y(start)}H100`} strokeDasharray="3 4" opacity=".4" />
    <path d={`M0,${y(start)}` + line.replace(/^M/, "L") + (!samples.length ? "H100" : "")} />
  </svg>;
});

function change(start: number | null, end: number | null) {
  return start == null || end == null ? null : end - start;
}

function percent(start: number | null, end: number | null) {
  return start != null && start > 0 && end != null ? (end - start) / start * 100 : null;
}

export function MonthlyReturns({ nav, fmt, stats, samples, initial, currency }: ChartProps) {
  const { side, month, amount } = nav.selection;
  const [hover, setHover] = useState<number | null>(null);
  const months = useMemo(() => monthlyPerformance(samples, stats.rows, initial, side !== "all"), [initial, stats, samples, side]);
  const keys = useMemo(() => Array.from(months.keys()), [months]);
  const years = useMemo(() => Array.from(new Set(keys.map(key => Math.floor(key / 12)))), [keys]);
  const selected = month != null && months.has(month) ? month : keys.at(-1);
  const active = selected == null ? null : months.get(hover ?? selected) ?? months.get(selected);
  const trades = useMemo(() => active?.trades.length === stats.count ? stats : tradeStats(active?.trades ?? []), [active, stats]);
  if (selected == null || !active) return <EmptyPerformance stats={stats} />;
  const year = Math.floor(selected / 12), index = years.indexOf(year);
  const switchYear = (to: number) => {
    const options = keys.filter(key => Math.floor(key / 12) === to);
    setHover(null);
    nav.update({ month: options.find(key => key % 12 === selected % 12) ?? options.at(-1) ?? null });
  };
  const series = Array.from({ length: 12 }, (_, i) => months.get(year * 12 + i));
  const known = series.filter((m): m is PerformanceMonth => !!m);
  const from = known[0]!.start, to = known.at(-1)!.end;
  const deltaActive = change(active.start, active.end);
  const value = (start: number | null, end: number | null) => amount ? change(start, end) : percent(start, end);
  const display = (start: number | null, end: number | null, compact = false) =>
    amount ? fmt.number(change(start, end), true, compact) : fmt.pct(percent(start, end), true);
  const max = Math.max(...known.map(m => Math.abs(value(m.start, m.end) ?? 0))) || 1;
  const name = (key: number) => fmt.fullMonth.format(Date.UTC(Math.floor(key / 12), key % 12));
  const unit = currency ?? t("replay.integrity.amount");
  return <>
    <div className="performance-year">
      <IconButton size="sm" disabled={!index} label={String(years[index - 1] ?? year - 1)} icon={<Icon name="chevron-left" size={14} />}
        onClick={() => switchYear(years[index - 1]!)} />
      <strong>{year}</strong>
      <IconButton size="sm" disabled={index === years.length - 1} label={String(years[index + 1] ?? year + 1)}
        icon={<Icon name="chevron-right" size={14} />} onClick={() => switchYear(years[index + 1]!)} />
      <span>{t("strategyPanel.periodReturn")}</span><strong className={tone(change(from, to))}>{display(from, to)}</strong>
      <SegmentedControl size="sm" value={amount ? "amount" : "pct"} label={t("strategyPanel.monthly")}
        options={[{ value: "pct", label: "%" }, { value: "amount", label: unit }]} onChange={v => nav.update({ amount: v === "amount" })} />
    </div>
    <div className="performance-grid">
      {series.map((m, i) => {
        const title = fmt.month.format(Date.UTC(year, i));
        if (!m) return <div key={i} className="performance-month" data-empty><small>{title}</small><b>—</b></div>;
        const delta = change(m.start, m.end), intensity = Math.sqrt(Math.abs(value(m.start, m.end) ?? 0) / max);
        const hint = [name(m.key), fmt.pct(percent(m.start, m.end), true), fmt.number(delta, true) + " " + unit].join(" · ");
        return <OptionButton className="performance-month" key={m.key} selected={m.key === selected} title={hint} aria-label={hint}
          data-tone={tone(delta)} style={{ "--heat": (5 + intensity * 16) + "%" } as CSSProperties}
          onFocus={() => setHover(m.key)} onBlur={() => setHover(null)} onPointerEnter={() => setHover(m.key)}
          onPointerLeave={() => setHover(null)} onClick={() => nav.update({ month: m.key })}>
          <small>{title}</small><b>{display(m.start, m.end, true)}</b>
          <MonthSpark month={m} />
        </OptionButton>;
      })}
    </div>
    <div className="performance-legend">
      <span>{t(side === "all" ? "strategyPanel.monthlyNote" : "strategyPanel.realizedNote")}</span>
      <div>{t("strategyPanel.loss")}{[-3,-2,-1,0,1,2,3].map(v => <i key={v} className={tone(v)} style={{ opacity: v ? Math.abs(v) * .15 : .12 }} />)}{t("strategyPanel.win")}</div>
    </div>
    <div className="performance-readout">
      <Readout label={fmt.month.format(Date.UTC(year, active.key % 12)) + " · " + t("report.change")}
        value={fmt.number(deltaActive, true)} color={tone(deltaActive)} />
      <Readout label={t("report.closedPnl")} value={fmt.number(trades.total, true)} color={tone(trades.total)} />
      <Readout label={t("report.winRate")} value={fmt.pct(trades.winRate)} />
      <InspectTrades rows={trades.rows} nav={nav} label={name(active.key) + " · " + sideName(side)} />
    </div>
  </>;
}
