import type { StrategyTradeFocus } from "./strategyTradeReview.js";
import { floorIntervalTime } from "../../../utils/intervalTimeline.js";
import type {
  ExternalMarkerSnapshot,
  ExternalMarkerSource,
  ExternalSeriesMarker,
} from "../../../chart-adapter/externalMarkerSource.js";
import type { ChartSurfaceVisibleRange } from "../../../chart-adapter/useChartSurfaceRuntime.js";
import { parseIntervalSeconds } from "../../../utils/intervals.js";
import type { SeriesWindowView } from "../../market-data/window/seriesWindowView.js";
import type { BacktestChartData } from "../backtestTypes.js";
import type { TradeExplanationV1 } from "../backtestTypes.js";
import {
  projectBacktestResultMarkers,
  type BacktestMarkerLabels,
  type BacktestMarkerChart,
} from "./chartStrategyResultProjection.js";
import type { ChartStrategyTesterMarkerSource } from "./ChartStrategyTesterRuntime.js";

const EMPTY_SNAPSHOT: ExternalMarkerSnapshot = Object.freeze({
  markers: Object.freeze([]),
  revision: 0,
});

export const CHART_STRATEGY_MARKER_OVERSCAN_BARS = 20;
export const CHART_STRATEGY_VISIBLE_MARKER_LIMIT = 5_000;

function lowerBound(markers: readonly ExternalSeriesMarker[], value: number): number {
  let left = 0;
  let right = markers.length;
  while (left < right) {
    const middle = (left + right) >> 1;
    if (Number(markers[middle]?.time) < value) left = middle + 1;
    else right = middle;
  }
  return left;
}

function upperBound(markers: readonly ExternalSeriesMarker[], value: number): number {
  let left = 0;
  let right = markers.length;
  while (left < right) {
    const middle = (left + right) >> 1;
    if (Number(markers[middle]?.time) <= value) left = middle + 1;
    else right = middle;
  }
  return left;
}

export function boundVisibleBacktestMarkers(
  markers: readonly ExternalSeriesMarker[],
  range: { from: number; to: number } | null,
  intervalSeconds: number,
  limit = CHART_STRATEGY_VISIBLE_MARKER_LIMIT,
): readonly ExternalSeriesMarker[] {
  if (markers.length === 0 || limit <= 0) return [];
  let visible = markers;
  if (range) {
    const span = Math.max(intervalSeconds, range.to - range.from);
    const overscan = Math.max(
      intervalSeconds * CHART_STRATEGY_MARKER_OVERSCAN_BARS,
      span * 0.25,
    );
    const start = lowerBound(markers, range.from - overscan);
    const end = upperBound(markers, range.to + overscan);
    visible = markers.slice(start, end);
  }
  if (visible.length <= limit) return visible;
  if (limit === 1) return [visible[visible.length - 1]!];
  const sampled: ExternalSeriesMarker[] = [];
  const last = visible.length - 1;
  for (let index = 0; index < limit; index += 1) {
    sampled.push(visible[Math.round((index / (limit - 1)) * last)]!);
  }
  return sampled;
}

/** Fill labels are about 120 px wide: past a dozen in view they overlap into a block that hides the candles. */
export const CHART_STRATEGY_TEXT_MARKER_LIMIT = 12;

/**
 * Keep marker text only while the markers inside the visible range are few enough to
 * read. Beyond that the arrows stay and the text returns when the user zooms in.
 * `markers` must be sorted by time.
 */
export function declutterMarkerText(
  markers: readonly ExternalSeriesMarker[],
  range: { from: number; to: number } | null,
  limit = CHART_STRATEGY_TEXT_MARKER_LIMIT,
): readonly ExternalSeriesMarker[] {
  const inView = range ? upperBound(markers, range.to) - lowerBound(markers, range.from) : markers.length;
  if (inView <= limit) return markers;
  return markers.map((marker) => {
    if (!marker.text) return marker;
    const { text: _text, ...shape } = marker;
    return shape;
  });
}

export interface StrategyMarkerRange {
  from: number;
  to: number;
  barSpacing?: number;
}

export function normalizedTimeRange(
  value: ChartSurfaceVisibleRange | null,
): StrategyMarkerRange | null {
  const from = Number(value?.time?.from);
  const to = Number(value?.time?.to);
  if (!Number.isFinite(from) || !Number.isFinite(to)) return null;
  const spacing = value?.barSpacing;
  return {
    from: Math.min(from, to), to: Math.max(from, to),
    ...(spacing !== undefined && Number.isFinite(spacing) && spacing > 0 ? { barSpacing: spacing } : {}),
  };
}

export function sameMarkerRange(
  left: StrategyMarkerRange | null,
  right: StrategyMarkerRange | null,
): boolean {
  return left?.from === right?.from && left?.to === right?.to && left?.barSpacing === right?.barSpacing;
}

/** Reserve the reviewed trade first. Each side of the candles has its own
 * lane. The full, unsampled trades and their evidence stay in the run. */
export function layoutStrategyMarkers(
  markers: readonly ExternalSeriesMarker[],
  focus: readonly ExternalSeriesMarker[],
  range: StrategyMarkerRange | null,
  intervalSeconds: number,
  series?: Partial<Pick<SeriesWindowView, "indexOfTime">> | null,
): readonly ExternalSeriesMarker[] {
  const visible = declutterMarkerText(boundVisibleBacktestMarkers(markers, range, intervalSeconds), range);
  if (!range?.barSpacing) return [...visible, ...focus];
  const spacing = range.barSpacing;
  const x = (marker: ExternalSeriesMarker) => {
    const index = series?.indexOfTime?.(marker.time);
    return (index !== undefined && index >= 0 ? index : Number(marker.time) / intervalSeconds) * spacing;
  };
  const reserved = focus.map(marker => ({ position: marker.position, x: x(marker) }));
  const last = new Map<ExternalSeriesMarker["position"], number>();
  const plotted: ExternalSeriesMarker[] = [];
  const iconGap = Math.max(22, Math.min(30, spacing) + 4);
  const labelGap = 120;
  for (const marker of visible) {
    const at = x(marker);
    const previous = last.get(marker.position) ?? -Infinity;
    const distance = at - previous;
    if (distance < iconGap) continue;
    if (reserved.some(point => point.position === marker.position && Math.abs(point.x - at) < labelGap)) continue;
    last.set(marker.position, at);
    const { text, ...icon } = marker;
    const roomForText = text && distance >= labelGap && focus.length === 0;
    plotted.push({ ...icon, size: Math.min(marker.size ?? 1, 0.85), ...(roomForText ? { text } : {}) });
  }
  return [...plotted, ...focus];
}

export interface ChartStrategyResultMarkerSource
  extends ExternalMarkerSource, ChartStrategyTesterMarkerSource {
  setTradeFocus(trade: StrategyTradeFocus | null, interval: string, entryLabel: string, exitLabel: string): void;
  setResult(chart: BacktestChartData | null): void;
  setContinuousResult(chart: BacktestMarkerChart | null | undefined): void;
  setVisibleRange(range: ChartSurfaceVisibleRange | null): void;
  clear(): void;
  dispose(): void;
  diagnostics(): {
    runId: string | null;
    projectedMarkers: number;
    visibleMarkers: number;
    hasVisibleRange: boolean;
  };
}

export interface ChartStrategyMarkerEvidence {
  markerId: string;
  kind: "FILL" | "REJECTION";
  explanation: TradeExplanationV1;
}

export function createChartStrategyResultMarkerSource({
  seriesStore,
  labels,
  onActivate,
}: {
  seriesStore: SeriesWindowView;
  labels: BacktestMarkerLabels;
  onActivate?: (evidence: ChartStrategyMarkerEvidence) => void;
}): ChartStrategyResultMarkerSource {
  let focus: { trade: StrategyTradeFocus; interval: string; entryLabel: string; exitLabel: string } | null = null;
  let history: BacktestChartData | null = null;
  // Undefined returns ownership to the historical tester. Null reserves the
  // chart for a continuous run whose committed result is not ready.
  let continuous: BacktestMarkerChart | null | undefined;
  const selectedChart = () => continuous === undefined ? history : continuous;
  let visibleRange: StrategyMarkerRange | null = null;
  let projected: readonly ExternalSeriesMarker[] = [];
  let eligible: readonly ExternalSeriesMarker[] = [];
  let checkedSeriesVersion = -1;
  let projectedAxisRevision = -1;
  let projectedRunHash = "";
  let snapshot = EMPTY_SNAPSHOT;
  let snapshotRevision = -1;
  let revision = 0;
  let disposed = false;
  const listeners = new Set<() => void>();

  const publish = () => listeners.forEach((listener) => listener());
  const invalidate = () => {
    revision += 1;
    snapshot = { markers: [], revision };
    snapshotRevision = -1;
    publish();
  };
  const project = () => {
    const chart = selectedChart();
    if (!chart) {
      projected = [];
      projectedAxisRevision = Number(seriesStore.axisRevision);
      projectedRunHash = "";
      return;
    }
    const axisRevision = Number(seriesStore.axisRevision);
    if (projectedAxisRevision === axisRevision && projectedRunHash === chart.chart_hash) return;
    projectedAxisRevision = axisRevision;
    projectedRunHash = chart.chart_hash;
    projected = projectBacktestResultMarkers(chart, {
      hasTime: (time) => seriesStore.hasTime(time),
      labels,
    }).sort((left, right) => Number(left.time) - Number(right.time));
  };
  const confirmedMarkers = () => projected.filter((marker) => seriesStore.getByTime(marker.time)?.is_closed === true);
  const getSnapshot = (): ExternalMarkerSnapshot => {
    if (disposed) return EMPTY_SNAPSHOT;
    const axisChanged = projectedAxisRevision !== Number(seriesStore.axisRevision);
    const seriesVersion = Number(seriesStore.version);
    if (snapshotRevision === revision && !axisChanged) {
      if (!continuous || checkedSeriesVersion === seriesVersion) return snapshot;
      checkedSeriesVersion = seriesVersion;
      const next = confirmedMarkers();
      if (next.length === eligible.length && next.every((marker, index) => marker === eligible[index])) return snapshot;
      eligible = next;
      revision += 1;
    } else {
      if (axisChanged) revision += 1;
      project();
      eligible = continuous ? confirmedMarkers() : projected;
      checkedSeriesVersion = seriesVersion;
    }
    const chart = selectedChart();
    const intervalSeconds = chart ? Math.max(1, parseIntervalSeconds(chart.interval) ?? 1) : 1;
    const focused: ExternalSeriesMarker[] = [];
    if (focus && continuous === undefined) {
      const { trade, interval, entryLabel, exitLabel } = focus;
      for (const [kind, timeMs, label, price] of [["entry", trade.entryTimeMs, entryLabel, trade.entryPrice], ["exit", trade.exitTimeMs, exitLabel, trade.exitPrice]] as const) {
        if (timeMs === null) continue;
        const time = floorIntervalTime(interval, timeMs / 1000);
        if (time === null || !seriesStore.hasTime(time)) continue;
        focused.push({ id: `review:${trade.id}:${kind}`, time, position: kind === "entry" ? "belowBar" : "aboveBar",
          color: kind === "entry" ? "#38bdf8" : "#f59e0b", shape: kind === "entry" ? "arrowUp" : "arrowDown",
          text: `${label}${price === null ? "" : ` ${price}`}`, size: 1 });
      }
    }
    snapshot = { markers: layoutStrategyMarkers(eligible, focused, visibleRange, intervalSeconds, seriesStore), revision };
    snapshotRevision = revision;
    return snapshot;
  };
  let unsubscribeSeries: (() => void) | null = null;
  const observeSeries = () => seriesStore.subscribe((delta) => {
    if (Number(seriesStore.axisRevision) !== projectedAxisRevision) {
      projectedAxisRevision = -1;
      invalidate();
      return;
    }
    // A close can update an existing chart time without changing its axis.
    // Avoid reprojecting or repainting on ticks outside the candidate markers.
    if (!continuous || (delta.bar && !projected.some((marker) => marker.time === delta.bar?.time))) return;
    const previous = snapshot;
    if (getSnapshot() !== previous) publish();
  });

  return {
    getSnapshot,
    subscribe(listener) {
      if (disposed) return () => undefined;
      if (!unsubscribeSeries) unsubscribeSeries = observeSeries();
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
        if (!listeners.size) { unsubscribeSeries?.(); unsubscribeSeries = null; }
      };
    },
    activate(markerId) {
      const chart = selectedChart();
      if (!chart || !markerId.startsWith("backtest:")) return false;
      const index = Number(markerId.slice(markerId.lastIndexOf(":") + 1));
      if (!Number.isSafeInteger(index) || index < 0) return false;
      const rejection = markerId.startsWith("backtest:rejected:");
      const row = rejection
        ? chart.rejected_orders?.[index]
        : chart.fills[index];
      const explanation = row?.explanation;
      if (!explanation || typeof explanation !== "object") return false;
      onActivate?.({
        markerId,
        kind: rejection ? "REJECTION" : "FILL",
        explanation: explanation as TradeExplanationV1,
      });
      return true;
    },
    setTradeFocus(trade, interval, entryLabel, exitLabel) {
      if (disposed) return;
      focus = trade ? { trade, interval, entryLabel, exitLabel } : null;
      invalidate();
    },
    setResult(next) {
      if (disposed || history?.chart_hash === next?.chart_hash) return;
      history = next;
      if (continuous === undefined) invalidate();
    },
    setContinuousResult(next) {
      if (disposed || (continuous === next || (continuous && next && continuous.chart_hash === next.chart_hash))) return;
      continuous = next;
      invalidate();
    },
    setVisibleRange(next) {
      if (disposed) return;
      const normalized = normalizedTimeRange(next);
      if (sameMarkerRange(visibleRange, normalized)) return;
      visibleRange = normalized;
      invalidate();
    },
    clear() {
      if (disposed || (history === null && focus === null)) return;
      focus = null;
      history = null;
      if (continuous === undefined) invalidate();
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      focus = null;
      history = null;
      continuous = undefined;
      projected = [];
      eligible = [];
      listeners.clear();
      unsubscribeSeries?.();
      unsubscribeSeries = null;
    },
    diagnostics() {
      const current = getSnapshot();
      return {
        runId: selectedChart()?.run_id ?? null,
        projectedMarkers: projected.length,
        visibleMarkers: current.markers.length,
        hasVisibleRange: visibleRange !== null,
      };
    },
  };
}
