import { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Icon } from "../../../components/icons/Icon.js";
import { Button, IconButton, Menu, SegmentedControl } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { atOrBefore, nearestPoint } from "./nativeReportTimeline.js";
import type { reportAnalytics } from "./nativeReportAnalytics.js";
import { performanceSeries, plotPaths, priceComparison, type PerformanceMetric } from "./performancePlot.js";

interface Props {
  data: ReturnType<typeof reportAnalytics>;
  expanded?: boolean;
  onExpand?: () => void;
}

export function NativePerformanceChart({ data, expanded, onExpand }: Props) {
  const locale = useLocale();
  const gradient = useId();
  const [metric, setMetric] = useState<PerformanceMetric>("equity");
  const [benchmark, setBenchmark] = useState(false);
  const [comparePrice, setComparePrice] = useState(false);
  const [menu, setMenu] = useState(false);
  const anchor = useRef<HTMLButtonElement>(null);
  const price = useMemo(() => benchmark && comparePrice && metric !== "drawdown" ? priceComparison(data.closes) : null,
    [benchmark, comparePrice, metric, data.closes]);
  const priceNumber = useMemo(() => new Intl.NumberFormat(locale, { maximumSignificantDigits: 7 }), [locale]);
  const leftAxis = price ? Math.max(53, 12 + 7 * Math.max(priceNumber.format(price.low).length, priceNumber.format(price.high).length)) : 5;
  const [selected, setSelected] = useState<number | null>(null);
  const host = useRef<HTMLDivElement>(null);
  const [{ width, height }, setSize] = useState({ width: 800, height: 180 });
  useLayoutEffect(() => {
    const element = host.current;
    if (!element) return;
    const measure = () => {
      const width = element.clientWidth, height = element.clientHeight;
      if (width && height) setSize(prev => prev.width === width && prev.height === height ? prev : { width, height });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const { points, reference, hasValues, low, high } = useMemo(() =>
    performanceSeries(data, metric, benchmark && !comparePrice), [data, metric, benchmark, comparePrice]);
  const start = points[0]?.time ?? 0, end = points.at(-1)?.time ?? start;
  const isDD = metric === "drawdown";
  const number = useMemo(() => new Intl.NumberFormat(locale, {
    maximumFractionDigits: Math.min(8, Math.max(2, 2 - Math.floor(Math.log10(high - low)))),
  }), [locale, low, high]);
  const format = (value: number | null | undefined) => value == null ? "—" : number.format(value || 0) + (metric === "equity" ? "" : "%");
  const axis = Math.max(68, 14 + 7 * Math.max(format(low).length, format(high).length, format(points.at(-1)?.value).length));
  const { left, top, right, bottom, x, y, line, area, comparison } = useMemo(() => {
    const left = leftAxis, top = 12, right = Math.max(left + 50, width - axis - 6), bottom = Math.max(34, height - 25);
    const x = (time: number) => left + (time - start) / (end - start || 1) * (right - left);
    const y = (value: number) => bottom - (value - low) / (high - low) * (bottom - top);
    const py = (v: number) => price ? bottom - (v - price.low) / (price.high - price.low) * (bottom - top) : y(v);
    return { left, top, right, bottom, x, y, ...plotPaths(points, x, y, isDD ? top : bottom),
      comparison: plotPaths(price?.points ?? reference, x, py, bottom).line };
  }, [points, start, end, reference, low, high, width, height, axis, isDD, price, leftAxis]);
  const last = points.at(-1);
  const current = selected == null ? null : points[Math.min(selected, points.length - 1)];
  const compared = current ? atOrBefore(price?.points ?? reference, current.time) : null;
  const compareLabel = t(comparePrice ? "native.price" : "report.benchmark");
  const compareHint = t(comparePrice ? "strategyPanel.priceAxis" : "report.benchmarkBasis");
  const divisions = Math.min(10, Math.max(1, Math.floor((bottom - top) / 40)));
  const dates = end === start ? 0 : Math.min(14, Math.max(1, Math.floor((right - left) / 115)));
  const dateLabel = useMemo(() => new Intl.DateTimeFormat(locale,
    end - start < 86400 ? { hour: "2-digit", minute: "2-digit", second: end - start < 120 ? "2-digit" : undefined }
      : end - start > 31536000 ? { year: "numeric", month: "2-digit", day: "2-digit" } : { month: "2-digit", day: "2-digit" }), [locale, end, start]);
  const hint = t(metric === "return" ? "report.returnBasis" : metric === "equity" ? "report.equityBasis" : "report.drawdownBasis");
  const canHold = data.benchmark.length > 0 && data.baseline != null && data.baseline > 0;
  const canCompare = !isDD && data.closes.length > 0;
  const negative = isDD || (data.equityChange ?? 0) < 0;
  return <div className="native-performance" data-negative={negative}>
    <div className="native-performance-heading">
      <SegmentedControl size="sm" label={t("report.change")} value={metric} onChange={value => { setSelected(null); setMetric(value); }}
        options={(["equity", "return", "drawdown"] as const).map(item => ({ value: item, label: t(`report.${item}`) }))} />
      {canCompare && <div className="native-compare-controls">
        <Button size="sm" variant="ghost" className="native-benchmark-toggle" aria-pressed={benchmark}
          disabled={!canHold && !comparePrice} title={compareHint} onClick={() => setBenchmark(!benchmark)}>
          <i aria-hidden="true" />{compareLabel}<Icon name={benchmark ? "check" : "plus"} size={13} />
        </Button>
        <IconButton ref={anchor} size="sm" label={t("local.compare")} aria-expanded={menu} aria-haspopup="menu"
          icon={<Icon name="chevron-down" size={13} />} onClick={() => setMenu(!menu)} />
        <Menu open={menu} onClose={() => setMenu(false)} label={t("local.compare")} anchorRef={anchor} placement="bottom-end"
          items={[false, true].map(isPrice => ({
            id: isPrice ? "price" : "hold", label: t(isPrice ? "native.price" : "report.benchmark"),
            disabled: !isPrice && !canHold, icon: isPrice === comparePrice ? <Icon name="check" size={14} /> : null,
            onSelect: () => { setComparePrice(isPrice); setBenchmark(true); },
          }))} />
      </div>}
      {onExpand && <IconButton label={t(expanded ? "strategyPanel.showStats" : "strategyPanel.zoom")} size="sm"
        icon={<Icon name={expanded ? "minimize" : "maximize"} size={14} />} onClick={onExpand} aria-pressed={expanded} />}
    </div>
    <div className="native-performance-plot" ref={host}>
      {!hasValues ? <p>{t("report.unavailable")}</p> : <svg viewBox={`0 0 ${width} ${height}`} role="img" tabIndex={0}
        aria-label={t("report.chartHelp") + " · " + hint}
        onMouseLeave={() => setSelected(null)} onBlur={() => setSelected(null)}
        onKeyDown={event => {
          if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
            event.preventDefault();
            setSelected(event.key === "Home" ? 0 : event.key === "End" ? points.length - 1 :
              Math.max(0, Math.min(points.length - 1, (selected ?? points.length - 1) + (event.key === "ArrowLeft" ? -1 : 1))));
          }
        }} onMouseMove={event => {
          const bounds = event.currentTarget.getBoundingClientRect();
          const cursor = (event.clientX - bounds.left) * width / bounds.width;
          setSelected(nearestPoint(points, start + (cursor - left) / (right - left) * (end - start)));
        }}>
        <defs><linearGradient id={gradient} x1="0" y1={isDD ? 1 : 0} x2="0" y2={isDD ? 0 : 1}>
          <stop offset="0%" stopColor="currentColor" stopOpacity=".19" /><stop offset="100%" stopColor="currentColor" stopOpacity=".02" />
        </linearGradient></defs>
        {Array.from({ length: divisions + 1 }, (_, i) => {
          const value = low + (high - low) * i / divisions;
          return <g key={i}><line x1={left} x2={right} y1={y(value)} y2={y(value)} className="native-chart-grid" />
            {price && <text className="native-price-scale" x={left - 7} y={y(value) + 4} textAnchor="end">
              {priceNumber.format(price.low + (price.high - price.low) * i / divisions)}</text>}
            {(last?.value == null || Math.abs(y(value) - y(last.value)) > 19) && <text x={width - 6} y={y(value) + 4} textAnchor="end">{format(value)}</text>}
          </g>;
        })}
        {Array.from({ length: dates + 1 }, (_, i) => {
          const time = start + i / (dates || 1) * (end - start);
          return <text key={i} x={x(time)} y={height - 6} textAnchor={!i ? "start" : i === dates ? "end" : "middle"}>{dateLabel.format(time * 1000)}</text>;
        })}
        <path d={area} fill={`url(#${gradient})`} />
        {comparison && <path d={comparison} className="native-benchmark-line" />}
        <path d={line} className="native-performance-line" />
        {last?.value != null && <g>
          <circle cx={x(last.time)} cy={y(last.value)} r="2.6" fill="currentColor" />
          <rect x={right + 5} y={y(last.value) - 10} width={axis} height="20" rx="3" fill="currentColor" />
          <text x={width - 6} y={y(last.value) + 4} textAnchor="end" className="native-chart-last">{format(last.value)}</text>
        </g>}
        {current?.value != null && <g><line x1={x(current.time)} x2={x(current.time)} y1={top} y2={bottom} className="native-chart-cursor" />
          <circle cx={x(current.time)} cy={y(current.value)} r="4" fill="currentColor" stroke="var(--surface-0)" strokeWidth="1.5" /></g>}
      </svg>}
      {current && <div className="native-performance-readout" aria-live="off" style={x(current.time) > width / 2 ? { right: width - x(current.time) + 12 } : { left: x(current.time) + 12 }}>
        <time>{new Date(current.time * 1000).toLocaleString(locale)}</time>
        <span>{t(`report.${metric}`)} <strong>{format(current.value)}</strong></span>
        {compared && <span>{compareLabel} <strong>{price ? priceNumber.format(compared.value) : format(compared.value)}</strong></span>}
      </div>}
    </div>
    {!onExpand && <p className="native-report-caption">{hint}{canCompare && benchmark && <> · {compareHint}</>}</p>}
  </div>;
}
