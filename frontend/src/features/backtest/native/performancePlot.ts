import type { reportAnalytics } from "./nativeReportAnalytics.js";

export type PerformanceMetric = "equity" | "return" | "drawdown";
type Sample = { time: number; value: number | null };
type Analytics = ReturnType<typeof reportAnalytics>;

export function performanceSeries(data: Analytics, metric: PerformanceMetric, compare: boolean) {
  const points = data.series.map(p => ({
    time: p.time, value: metric === "equity" ? p.value : metric === "return" ? p.returnPercent
      : p.drawdownPercent == null ? null : -p.drawdownPercent,
  }));
  const baseline = data.baseline;
  const reference = !compare || metric === "drawdown" ? [] : metric === "return" ? data.benchmark
    : baseline != null && baseline > 0 ? data.benchmark.map(p => ({ time: p.time, value: baseline * (1 + p.value / 100) })) : [];
  let low = metric === "equity" ? Infinity : 0, high = metric === "equity" ? -Infinity : 0;
  const hasValues = points.some(p => p.value != null);
  for (const series of [points, reference]) {
    for (const { value } of series) {
      if (value == null) continue;
      low = Math.min(low, value);
      high = Math.max(high, value);
    }
  }
  if (!hasValues) { low = 0; high = 1; }
  if (high === low) {
    const pad = Math.max(Math.abs(low) * 0.01, 1);
    low -= pad;
    if (metric !== "drawdown") high += pad;
  }
  return { points, reference, hasValues, low, high };
}

// Closing prices have a different unit. Keep their scale independent of
// both equity and return, even for a flat price series.
export function priceComparison(bars: Analytics["closes"]) {
  if (!bars.length) return null;
  let low = Infinity, high = -Infinity;
  const points = bars.map(({ time, close }) => {
    low = Math.min(low, close);
    high = Math.max(high, close);
    return { time, value: close };
  });
  const pad = (high - low || Math.abs(high) || 1) * .04;
  return { points, low: low - pad, high: high + pad };
}

// Keep the first, extrema and last in time order for each pixel column.
// Hit testing always uses the original samples, including duplicate timestamps.
export function plotPaths(points: readonly Sample[], x: (time: number) => number, y: (value: number) => number, base: number) {
  const lines: string[] = [], areas: string[] = [];
  let first = -1, min = -1, max = -1, last = -1, column = -1;
  let startX = "", endX = "", segment = "";
  function flush() {
    if (first < 0) return;
    let previous = -1;
    for (const index of [first, Math.min(min, max), Math.max(min, max), last]) {
      if (previous === index) continue;
      previous = index;
      const p = points[index]!;
      endX = x(p.time).toFixed(2);
      if (!segment) startX = endX;
      segment += (segment ? "L" : "M") + endX + "," + y(p.value!).toFixed(2);
    }
    first = -1;
  }
  function endSegment() {
    flush();
    if (!segment) return;
    lines.push(segment);
    areas.push(segment + "L" + endX + "," + base + "H" + startX + "Z");
    segment = "";
  }
  for (let i = 0; i < points.length; i++) {
    const p = points[i]!;
    if (p.value == null) { endSegment(); continue; }
    const pixel = Math.floor(x(p.time));
    if (pixel !== column) flush();
    if (first < 0) {
      first = min = max = i;
      column = pixel;
    } else {
      if (p.value < points[min]!.value!) min = i;
      if (p.value > points[max]!.value!) max = i;
    }
    last = i;
  }
  endSegment();
  return { line: lines.join(""), area: areas.join("") };
}
