import { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { OptionButton } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { nearestPoint } from "../native/nativeReportTimeline.js";
import { plotPaths } from "../native/performancePlot.js";
import { tradeDuration } from "./tradeReviewModel.js";
import { EmptyPerformance, InspectTrades, Readout, type ChartProps } from "./PerformanceReadout.js";
import { sideName, tone } from "./performanceDisplay.js";
import { drawdownAnalysis, profitDistribution, tradeStats, type ProfitBin } from "./performanceModel.js";

export function ProfitDistribution({ stats, fmt, nav, currency }: ChartProps) {
  const bins = useMemo(() => profitDistribution(stats), [stats]);
  const [hover, setHover] = useState<number | null>(null);
  const { side, bin } = nav.selection;
  const largest = Math.max(...bins.map(b => b.rows.length));
  const selected = bin != null && bins[bin]?.rows.length ? bin : bins.findIndex(b => b.rows.length === largest);
  const active = bins[hover ?? selected];
  const inspected = useMemo(() => tradeStats(active?.rows ?? []), [active]);
  if (!active) return <EmptyPerformance stats={stats} />;
  const max = Math.ceil(largest / 4) * 4;
  const bound = (n: number) => n.toLocaleString(fmt.locale, { maximumSignificantDigits: 6 });
  const range = ({ from, to }: ProfitBin) => from === to ? t("strategyPanel.flat") :
    (from < 0 ? "[" : "(") + bound(from) + " … " + bound(to) + (from < 0 ? ")" : "]");
  const unit = currency ? " · " + currency : "";
  const description = range(active) + unit;
  return <>
    <div className="performance-readout performance-summary">
      <Readout label={t("chartTester.result.trades")} value={fmt.number(stats.count)} />
      <Readout label={t("strategyPanel.avgWin")} value={fmt.number(stats.avgWin, true)} color={tone(stats.avgWin)} />
      <Readout label={t("strategyPanel.avgLoss")} value={fmt.number(stats.avgLoss, true)} color={tone(stats.avgLoss)} />
    </div>
    <div className="performance-distribution" role="group" aria-label={t("strategyPanel.distribution")}>
      {[0,1,2,3,4].map(n => <div className="performance-guide" key={n} style={{ bottom: n * 25 + "%" }}>
        <small>{fmt.number(max * n / 4, false, true)}</small></div>)}
      {bins.map((b, i) => {
        const label = range(b) + unit + " · " + t("strategyPanel.viewTrades", { count: b.rows.length });
        return <OptionButton key={i} variant="row" className="performance-bar" title={label} aria-label={label}
          data-tone={tone(i - 7)} selected={i === selected} disabled={!b.rows.length}
          onPointerEnter={() => setHover(i)} onPointerLeave={() => setHover(null)}
          onFocus={() => setHover(i)} onBlur={() => setHover(null)}
          onClick={() => nav.update({ bin: i })}>
          <i style={{ height: b.rows.length / max * 100 + "%" }}>
            {b.rows.length > 0 && <b>{fmt.number(b.rows.length, false, true)}</b>}
          </i>
        </OptionButton>;
      })}
      <div className="performance-xaxis">{[0, 4, 7, 10, 14].map(i => <small key={i}>
        {bound(i <= 7 ? bins[i]!.from : bins[i]!.to)}</small>)}</div>
    </div>
    <div className="performance-legend"><span>{t("strategyPanel.distributionNote")}{unit}</span></div>
    <div className="performance-readout">
      <Readout label={t("strategyPanel.distribution")} value={description} />
      <Readout label={t("chartTester.result.trades")} value={fmt.number(inspected.count)} />
      <Readout label={t("report.closedPnl")} value={fmt.number(inspected.total, true)} color={tone(inspected.total)} />
      <InspectTrades rows={active.rows} nav={nav} label={sideName(side) + " · " + description} />
    </div>
  </>;
}

function RiskPlot({ analysis, fmt }: { analysis: ReturnType<typeof drawdownAnalysis>; fmt: ChartProps["fmt"] }) {
  const { series, deepest, end } = analysis;
  const ref = useRef<HTMLDivElement>(null);
  const gradient = useId();
  const [{ width, height }, setSize] = useState({ width: 520, height: 200 });
  const [index, setIndex] = useState<number | null>(null);
  useLayoutEffect(() => {
    const host = ref.current;
    if (!host) return;
    const observer = new ResizeObserver(([entry]) => {
      if (!entry?.contentRect.width || !entry.contentRect.height) return;
      setSize({ width: entry.contentRect.width, height: entry.contentRect.height });
    });
    observer.observe(host);
    return () => observer.disconnect();
  }, []);
  const start = series[0]!.time, finish = series.at(-1)!.time;
  const low = (deepest?.percent ?? -1) * 1.08;
  const right = Math.max(40, width - Math.max(55, fmt.pct(low).length * 7 + 8));
  const bottom = Math.max(35, height - 23), top = 10;
  const { line, area, x, y } = useMemo(() => {
    const x = (ms: number) => 4 + (ms - start) / (finish - start || 1) * (right - 4);
    const y = (v: number) => top + v / low * (bottom - top);
    return { x, y, ...plotPaths(series, x, y, top) };
  }, [series, start, finish, low, right, bottom]);
  const current = index == null ? null : series[index];
  const count = Math.max(1, Math.min(6, Math.floor((bottom - top) / 36)));
  const labels = Math.min(8, Math.max(1, Math.floor(right / 106)));
  const timeFormat = new Intl.DateTimeFormat(fmt.locale, { timeZone: "UTC", dateStyle: "short", timeStyle: "medium" });
  const axis = finish - start < 86400000 ? new Intl.DateTimeFormat(fmt.locale, { timeZone: "UTC", timeStyle: "short" }) : fmt.date;
  return <div className="native-performance-plot performance-risk" ref={ref}>
    <svg viewBox={`0 0 ${width} ${height}`} role="img" tabIndex={0} aria-label={t("report.chartHelp") + " · " + t("strategyPanel.drawdowns")}
      onMouseLeave={() => setIndex(null)} onBlur={() => setIndex(null)} onMouseMove={e => {
        const box = e.currentTarget.getBoundingClientRect();
        const offset = (e.clientX - box.left) * width / box.width - 4;
        setIndex(nearestPoint(series, start + offset / (right - 4) * (finish - start)));
      }} onKeyDown={event => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const last = series.length - 1;
        setIndex(event.key === "Home" ? 0 : event.key === "End" ? last :
          Math.max(0, Math.min(last, (index ?? last) + (event.key === "ArrowLeft" ? -1 : 1))));
      }}>
      <defs><linearGradient id={gradient} x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stopColor="currentColor" stopOpacity=".03" />
        <stop offset="100%" stopColor="currentColor" stopOpacity=".23" />
      </linearGradient></defs>
      {Array.from({ length: count + 1 }, (_, i) => {
        const v = i === 0 ? 0 : low * i / count;
        return <g key={i}><line x1={4} x2={right} y1={y(v)} y2={y(v)} className="native-chart-grid" />
          <text x={width - 1} y={y(v) + 4} textAnchor="end">{fmt.pct(v)}</text></g>;
      })}
      {Array.from({ length: labels + 1 }, (_, i) => {
        const ms = start + (finish - start) * i / labels;
        return <text key={i} x={x(ms)} y={height - 4} textAnchor={!i ? "start" : i === labels ? "end" : "middle"}>{axis.format(ms)}</text>;
      })}
      {deepest && <rect x={x(deepest.peakTime)} y={top} width={Math.max(1, x(end) - x(deepest.peakTime))} height={bottom - top}
        fill="currentColor" opacity=".09" />}
      <path d={area} fill={`url(#${gradient})`} /><path d={line} className="native-performance-line" />
      {deepest && <circle cx={x(deepest.trough)} cy={y(deepest.percent)} r="4" fill="currentColor" stroke="var(--surface-0)" strokeWidth="1.5" />}
      {current?.value != null && <g>
        <line className="native-chart-cursor" x1={x(current.time)} x2={x(current.time)} y1={top} y2={bottom} />
        <circle cx={x(current.time)} cy={y(current.value)} r="3" fill="currentColor" />
      </g>}
    </svg>
    {current && <div className="native-performance-readout" style={x(current.time) > width / 2 ? { left: 10 } : { right: 10 }}>
      <time>{timeFormat.format(current.time)} UTC</time><span>{t("report.drawdown")} <strong>{fmt.pct(current.value)}</strong></span>
    </div>}
  </div>;
}

export function DrawdownChart({ stats, nav, fmt, samples, initial }: ChartProps) {
  const analysis = useMemo(() => drawdownAnalysis(samples, stats.rows, initial), [samples, stats, initial]);
  const { deepest: d, trades, series } = analysis;
  if (series.length < 2 || !series.some(s => s.value != null)) return <EmptyPerformance stats={stats} />;
  const recovery = !d ? "—" : d.recovery == null ? t("strategyPanel.unrecovered") : tradeDuration(d.recovery - d.trough, fmt.locale);
  const date = (ms: number | null | undefined) => ms == null ? "—" : fmt.date.format(ms);
  const stamp = (ms: number | null | undefined) => ms == null ? undefined : new Date(ms).toISOString();
  return <>
    <div className="performance-readout performance-summary">
      <Readout label={t("chartTester.result.maxDrawdown")} value={fmt.pct(d?.percent ?? 0)} color={tone(d?.percent ?? 0)} />
      <Readout label={t("strategyPanel.declineTime")} value={tradeDuration(d ? d.trough - d.peakTime : null, fmt.locale)} />
      <Readout label={t("strategyPanel.recoveryTime")} value={recovery} />
    </div>
    <RiskPlot analysis={analysis} fmt={fmt} />
    <div className="performance-legend"><span>{t(nav.selection.side === "all" ? "strategyPanel.riskNote" : "strategyPanel.realizedNote")}</span></div>
    <div className="performance-readout">
      <Readout label={t("strategyPanel.peak")} value={date(d?.peakTime)} hint={stamp(d?.peakTime)} />
      <Readout label={t("strategyPanel.trough")} value={date(d?.trough)} hint={stamp(d?.trough)} />
      <Readout label={t("strategyPanel.recovered")} value={date(d?.recovery)} hint={stamp(d?.recovery)} />
      <InspectTrades rows={trades} nav={nav} label={[t("chartTester.result.maxDrawdown"), sideName(nav.selection.side),
        date(d?.peakTime) + " – " + date(analysis.end)].join(" · ")} />
    </div>
  </>;
}
