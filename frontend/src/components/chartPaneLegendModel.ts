import type { AxisTime, DisplayRow } from "../features/chart-representation/chartRepresentationTypes.js";
import { sourceTimeFromChartTime } from "../chart-adapter/chartTime.js";
import { t } from "../i18n/index.js";
import type { IndicatorDataEntry, IndicatorLine } from "../chart-adapter/chartAdapterTypes.js";
import { partialSeedRangeAt } from "../features/indicators/indicatorSeedState.js";
import type { IndicatorPartialSeedRange } from "../features/indicators/indicatorTypes.js";

export interface ChartPaneLegendValue {
  color: string | null;
  id: string;
  indicatorId: string | null;
  label: string;
  overlay: boolean;
  pane: string | null;
  type: string | null;
  value: number | null;
  valueFormat: string | null;
  /** Set when the displayed value was computed from a partial seed. */
  partialSeed?: IndicatorPartialSeedRange;
}

export interface ResolveChartPaneLegendOptions {
  overlay?: boolean;
}

export interface ChartPaneLegendGroup {
  entries: readonly ChartPaneLegendValue[];
  id: string;
}

/**
 * Future-time carrier points are intentionally absent from both the rendered
 * projection and the source bar window. They should behave like an inactive
 * crosshair so every chart-pane legend continues to show its latest value.
 */
export function shouldUseLatestChartPaneLegend(
  sourceTime: number | null,
  displayRow: unknown | null,
  sourceRow: unknown | null,
): boolean {
  return sourceTime === null || (displayRow === null && sourceRow === null);
}

/** The axis identifies the aggregate source bar; lineage may end at a later base bar. */
export function resolveChartCrosshairSourceTime(axisTime: AxisTime | null, row: DisplayRow | null = null): number | null {
  const source = sourceTimeFromChartTime(axisTime) ?? sourceTimeFromChartTime(row?.time);
  if (source !== null) return source;
  const fallback = row?.sourceTime ?? row?.customValues?.chartProjection?.sourceToTime
    ?? row?.customValues?.chartProjection?.sourceFromTime;
  return typeof fallback === "number" && Number.isFinite(fallback) ? fallback : null;
}

function finitePoint(point: IndicatorDataEntry | null | undefined): IndicatorDataEntry | null {
  return point && typeof point.value === "number" && Number.isFinite(point.value) ? point : null;
}

function latestFinitePoint(points: readonly IndicatorDataEntry[] | null | undefined): IndicatorDataEntry | null {
  if (!points) return null;
  for (let index = points.length - 1; index >= 0; index -= 1) {
    const point = finitePoint(points[index]);
    if (point) return point;
  }
  return null;
}

function exactFinitePoint(
  points: readonly IndicatorDataEntry[] | null | undefined,
  time: number,
): IndicatorDataEntry | null {
  if (!points) return null;
  for (const point of points) {
    if (sourceTimeFromChartTime(point.time) !== time) continue;
    return finitePoint(point);
  }
  return null;
}

function legendLineLabel(line: IndicatorLine, index: number): string {
  const candidate = line.title || line.name || line.outputName || line.id || line.localId || line.indicatorId;
  return typeof candidate === "string" && candidate.trim().length > 0
    ? candidate
    : t("legend.line", { n: index + 1 });
}

function legendLineId(line: IndicatorLine, index: number): string {
  const candidate = line.id || line.localId || line.outputName || line.name || line.title || line.indicatorId;
  return typeof candidate === "string" && candidate.length > 0
    ? candidate
    : `line-${index + 1}`;
}

function legendIndicatorId(line: IndicatorLine): string | null {
  const candidate = line.indicatorId;
  return typeof candidate === "string" && candidate.trim().length > 0 ? candidate : null;
}

/**
 * Resolves only the exact crosshair point while the crosshair is active.
 * This deliberately avoids silently presenting a latest value for a sparse
 * series at a historical time.
 */
export function resolveChartPaneLegendValues(
  lines: readonly IndicatorLine[] | null | undefined,
  crosshairTime: AxisTime | null,
  options: ResolveChartPaneLegendOptions = {},
): ChartPaneLegendValue[] {
  return (lines || []).map((line, index) => {
    const point = crosshairTime === null
      ? line.latestValueMissing ? null : latestFinitePoint(line.data)
      : exactFinitePoint(line.data, line.inputAxis === "display-ordinal"
        ? (typeof crosshairTime === "object" ? crosshairTime.order + 1 : Number.NaN)
        : sourceTimeFromChartTime(crosshairTime) ?? Number.NaN);
    const partialSeed = point
      ? partialSeedRangeAt(line.partialSeed, sourceTimeFromChartTime(crosshairTime ?? point.time))
      : null;
    return {
      color: point?.color && point.color!=="transparent" ? point.color : line.color || null,
      id: legendLineId(line, index),
      indicatorId: legendIndicatorId(line),
      label: legendLineLabel(line, index),
      overlay: options.overlay === true || line.overlay === true || line.pane === "main",
      pane: line.pane || null,
      type: line.type || null,
      value: point?.value ?? null,
      valueFormat: line.valueFormat || null,
      ...(partialSeed ? { partialSeed } : {}),
    };
  });
}

/** The first partial-seed span behind a legend row's displayed values, if any. */
export function selectLegendPartialSeed(
  entries: readonly ChartPaneLegendValue[],
): IndicatorPartialSeedRange | null {
  return entries.find((entry) => entry.partialSeed)?.partialSeed ?? null;
}

export function partialSeedLegendNotice(range: IndicatorPartialSeedRange): string {
  return t("legend.partialSeed", { seed: range.seedBars, warmup: range.warmupBars });
}

/**
 * Main-pane indicators can produce multiple output lines (for example BOLL's
 * upper, middle, and lower bands). Keep those outputs together so one
 * indicator always occupies one legend row.
 */
export function groupChartPaneLegendValues(
  entries: readonly ChartPaneLegendValue[],
): ChartPaneLegendGroup[] {
  const groups: ChartPaneLegendGroup[] = [];
  const groupsById = new Map<string, number>();

  entries.forEach((entry, index) => {
    const id = entry.indicatorId ? `indicator:${entry.indicatorId}` : `line:${entry.id}:${index}`;
    const groupIndex = groupsById.get(id);
    if (groupIndex === undefined) {
      groupsById.set(id, groups.length);
      groups.push({ id, entries: [entry] });
      return;
    }
    const group = groups[groupIndex];
    if (!group) return;
    groups[groupIndex] = { ...group, entries: [...group.entries, entry] };
  });

  return groups;
}
