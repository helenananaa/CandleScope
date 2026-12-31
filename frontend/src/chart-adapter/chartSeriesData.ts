import { chartTimeKey, chartTimesEqual, compareChartTimes, sourceTimeFromChartTime } from "./chartTime.js";
import type {
  ChartSeriesInputRow,
  ChartTime,
  FillRenderEntry,
  FillRenderResult,
  IndicatorBgcolorGroup,
  IndicatorDataEntry,
  IndicatorFillDefinition,
  IndicatorLine,
  IndicatorMarkerGroup,
  NormalizedIndicatorDataEntry,
  NormalizedIndicatorSeriesEntry,
  PerfEventRecorder,
  SeriesDataWriter,
} from "./chartAdapterTypes.js";

interface AllowedTimeKeyCacheEntry {
  size: number;
  keys: ReadonlySet<string>;
}

interface FilteredEntriesCacheEntry {
  allowedTimeSet: object;
  allowedTimeSetSize: number;
  result: unknown[];
}

interface NormalizedLineCacheEntry {
  allowedTimeSet: object | null;
  allowedTimeSetSize: number;
  colorData: object | null;
  histogram: boolean;
  expectedIntervalSeconds: number | null;
  result: NormalizedIndicatorSeriesEntry[];
}

interface AlignedGroupCacheEntry<TResult> {
  allowedTimeSet: ReadonlySet<ChartTime> | null | undefined;
  allowedTimeSize: number;
  result: TResult;
}

const allowedTimeKeyCache = new WeakMap<object, AllowedTimeKeyCacheEntry>();
const filteredEntriesCache = new WeakMap<object, FilteredEntriesCacheEntry>();
const normalizedLineCache = new WeakMap<object, NormalizedLineCacheEntry>();
const orderedNumericLines = new WeakSet<readonly IndicatorDataEntry[]>();
const histogramColorMapCache = new WeakMap<object, ReadonlyMap<string, string>>();
const histogramPointCache = new WeakMap<object, Map<string, NormalizedIndicatorDataEntry>>();
const alignedMarkerCache = new WeakMap<object, AlignedGroupCacheEntry<IndicatorMarkerGroup[]>>();
const alignedBgcolorCache = new WeakMap<object, AlignedGroupCacheEntry<IndicatorBgcolorGroup[]>>();

function allowedTimeKeys(allowedTimeSet: ReadonlySet<ChartTime>): ReadonlySet<string> {
  const cacheKey = allowedTimeSet as object;
  const cached = allowedTimeKeyCache.get(cacheKey);
  if (cached?.size === allowedTimeSet.size) return cached.keys;
  const keys = new Set<string>();
  for (const time of allowedTimeSet) {
    const key = chartTimeKey(time);
    if (key !== null) keys.add(key);
  }
  allowedTimeKeyCache.set(cacheKey, { size: allowedTimeSet.size, keys });
  return keys;
}

function histogramColorMap(
  colorEntries: Array<{ time?: ChartTime; color?: string }>,
): ReadonlyMap<string, string> {
  const cached = histogramColorMapCache.get(colorEntries);
  if (cached) return cached;
  const colors = new Map<string, string>();
  for (const entry of colorEntries) {
    const key = chartTimeKey(entry.time);
    if (key !== null && entry.color) colors.set(key, entry.color);
  }
  histogramColorMapCache.set(colorEntries, colors);
  return colors;
}

function normalizedHistogramPoint(
  point: NormalizedIndicatorDataEntry,
  color: string | undefined,
): NormalizedIndicatorDataEntry {
  if ((point.color || undefined) === color) return point;
  const cacheKey = point as object;
  let byColor = histogramPointCache.get(cacheKey);
  if (!byColor) {
    byColor = new Map();
    histogramPointCache.set(cacheKey, byColor);
  }
  const colorKey = color || "";
  const cached = byColor.get(colorKey);
  if (cached) return cached;
  const normalized: NormalizedIndicatorDataEntry = { time: point.time, value: point.value };
  if (color) normalized.color = color;
  byColor.set(colorKey, normalized);
  return normalized;
}

function insertLineGapBreaks(
  data: NormalizedIndicatorDataEntry[],
  expectedIntervalSeconds: number | null | undefined,
): NormalizedIndicatorSeriesEntry[] {
  if (!expectedIntervalSeconds
    || !Number.isFinite(expectedIntervalSeconds)
    || expectedIntervalSeconds <= 0
    || data.length < 2) {
    return data;
  }

  let previousNumericTime: number | null = null;
  let result: NormalizedIndicatorSeriesEntry[] | null = null;
  for (let index = 0; index < data.length; index += 1) {
    const point = data[index];
    if (!point) continue;
    const numericTime = typeof point.time === "number" && Number.isFinite(point.time)
      ? point.time
      : null;
    if (
      previousNumericTime !== null
      && numericTime !== null
      && numericTime - previousNumericTime > expectedIntervalSeconds * 1.5
    ) {
      if (result === null) result = data.slice(0, index);
      result.push({ time: previousNumericTime + expectedIntervalSeconds });
    }
    result?.push(point);
    previousNumericTime = numericTime;
  }
  return result ?? data;
}

export function toCandlePoint(d: ChartSeriesInputRow): ChartSeriesInputRow {
  const time = d.time;
  if (time == null) return {};
  if (
    d?.__whitespace
    || d?.open == null
    || d?.high == null
    || d?.low == null
    || d?.close == null
  ) {
    return { time };
  }
  return { time, open: d.open, high: d.high, low: d.low, close: d.close };
}

export function filterEntriesByTime<TEntry extends { time?: ChartTime }>(
  entries: TEntry[] = [],
  allowedTimeSet: ReadonlySet<ChartTime> | null | undefined,
  allowedKeysInput?: ReadonlySet<string> | null,
): TEntry[] {
  if (!allowedTimeSet) return entries || [];
  const source = entries || [];
  const allowedTimeSetKey = allowedTimeSet as object;
  const cached = filteredEntriesCache.get(source);
  if (cached?.allowedTimeSet === allowedTimeSetKey
    && cached.allowedTimeSetSize === allowedTimeSet.size) {
    return cached.result as TEntry[];
  }
  const allowedKeys = allowedKeysInput ?? allowedTimeKeys(allowedTimeSet);
  const result = source.filter((entry) => {
    if (entry?.time == null) return false;
    if (allowedTimeSet.has(entry.time)) return true;
    const key = chartTimeKey(entry.time);
    return key !== null && allowedKeys?.has(key) === true;
  });
  filteredEntriesCache.set(source, {
    allowedTimeSet: allowedTimeSetKey,
    allowedTimeSetSize: allowedTimeSet.size,
    result,
  });
  return result;
}

export function buildAllowedTimeKeys(
  allowedTimeSet: ReadonlySet<ChartTime> | null | undefined,
): ReadonlySet<string> | null {
  if (!allowedTimeSet) return null;
  return allowedTimeKeys(allowedTimeSet);
}

export function normalizeLineSeriesData(
  line: IndicatorLine | null | undefined,
  allowedTimeSet: ReadonlySet<ChartTime> | null | undefined,
  allowedKeysInput?: ReadonlySet<string> | null,
  expectedIntervalSeconds: number | null = null,
): NormalizedIndicatorSeriesEntry[] {
  const allowedKeys = allowedKeysInput ?? buildAllowedTimeKeys(allowedTimeSet);
  const isHistogram = line?.type === "histogram";
  const source = line?.data || [];
  const allowedTimeSetKey = allowedTimeSet ? allowedTimeSet as object : null;
  const colorDataKey = Array.isArray(line?.colorData) ? line.colorData : null;
  const cached = normalizedLineCache.get(source);
  if (cached?.allowedTimeSet === allowedTimeSetKey
    && cached.allowedTimeSetSize === (allowedTimeSet?.size ?? -1)
    && cached.colorData === colorDataKey
    && cached.histogram === isHistogram
    && cached.expectedIntervalSeconds === expectedIntervalSeconds) {
    return cached.result;
  }
  const sourceData = filterEntriesByTime(source, allowedTimeSet, allowedKeys);
  // Certify the normalized snapshot while filtering it. A cursor move should
  // not have to visit the whole line, even the first time it enters a pane.
  let previousTime = -Infinity;
  let ordered = true;
  const validData = sourceData.filter((point): point is NormalizedIndicatorDataEntry => {
    if (point?.time == null || point.value == null || !isFinite(point.value)) return false;
    if (typeof point.time !== "number" || !Number.isFinite(point.time) || point.time < previousTime) ordered = false;
    else previousTime = point.time;
    return true;
  });
  let result: NormalizedIndicatorSeriesEntry[];
  if (isHistogram && line.colorData && Array.isArray(line.colorData)) {
    const colorMap = histogramColorMap(
      filterEntriesByTime(line.colorData, allowedTimeSet, allowedKeys),
    );
    result = validData.map((d) => {
      const key = chartTimeKey(d.time);
      // Realtime histogram updates carry their color on the value point,
      // while historical snapshots carry a parallel colorData series.  A
      // snapshot can therefore have colorData without yet containing the
      // newest realtime timestamp.  Keep the point color authoritative and
      // use colorData only as the historical fallback; otherwise the newest
      // volume/MACD bars silently fall back to the series default color.
      const color = d.color || (key === null ? undefined : colorMap.get(key));
      return normalizedHistogramPoint(d, color);
    });
  } else {
    result = isHistogram
      ? validData
      : insertLineGapBreaks(validData, expectedIntervalSeconds);
  }
  if (ordered) orderedNumericLines.add(result);
  normalizedLineCache.set(source, {
    allowedTimeSet: allowedTimeSetKey,
    allowedTimeSetSize: allowedTimeSet?.size ?? -1,
    colorData: colorDataKey,
    histogram: isHistogram,
    expectedIntervalSeconds,
    result,
  });
  return result;
}

/** Preserve the first exact match, including whitespace. Ordinal source times
 * can repeat or run backwards, and unnormalized inputs have no ordering contract. */
export function indicatorPointAtTime(
  points: readonly IndicatorDataEntry[], time: number,
): IndicatorDataEntry | undefined {
  if (!Number.isFinite(time)) return undefined;
  if (!orderedNumericLines.has(points)) {
    return points.find(point => sourceTimeFromChartTime(point.time) === time);
  }
  let lo = 0, hi = points.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (Number(points[mid]!.time) < time) lo = mid + 1;
    else hi = mid;
  }
  return points[lo]?.time === time ? points[lo] : undefined;
}

export function alignIndicatorLinesToTimes(
  indicatorLines: IndicatorLine[] = [],
  allowedTimeSet: ReadonlySet<ChartTime> | null | undefined,
  allowedKeysInput?: ReadonlySet<string> | null,
  expectedIntervalSeconds: number | null = null,
): IndicatorLine[] {
  const allowedKeys = allowedKeysInput ?? buildAllowedTimeKeys(allowedTimeSet);
  return (indicatorLines || []).map((line) => ({
    ...line,
    data: normalizeLineSeriesData(
      line,
      line.inputAxis === "display-ordinal" ? null : allowedTimeSet,
      line.inputAxis === "display-ordinal" ? null : allowedKeys,
      line.inputAxis === "display-ordinal" ? 1 : expectedIntervalSeconds,
    ),
    ...(Array.isArray(line?.colorData)
      ? { colorData: line.inputAxis === "display-ordinal" ? line.colorData : filterEntriesByTime(line.colorData, allowedTimeSet, allowedKeys) }
      : {}),
  }));
}

export function alignIndicatorMarkersToTimes(
  indicatorMarkers: IndicatorMarkerGroup[] = [],
  allowedTimeSet: ReadonlySet<ChartTime> | null | undefined,
  allowedKeysInput?: ReadonlySet<string> | null,
): IndicatorMarkerGroup[] {
  const cacheKey = indicatorMarkers as object;
  const cached = alignedMarkerCache.get(cacheKey);
  if (
    cached
    && cached.allowedTimeSet === allowedTimeSet
    && cached.allowedTimeSize === (allowedTimeSet?.size ?? -1)
  ) {
    return cached.result;
  }
  const allowedKeys = allowedKeysInput ?? buildAllowedTimeKeys(allowedTimeSet);
  const result = (indicatorMarkers || []).map((group) => ({
    ...group,
    data: group.inputAxis === "display-ordinal" ? group.data ?? [] : filterEntriesByTime(group?.data, allowedTimeSet, allowedKeys),
  }));
  alignedMarkerCache.set(cacheKey, {
    allowedTimeSet,
    allowedTimeSize: allowedTimeSet?.size ?? -1,
    result,
  });
  return result;
}

export function alignIndicatorBgcolorsToTimes(
  indicatorBgcolors: IndicatorBgcolorGroup[] = [],
  allowedTimeSet: ReadonlySet<ChartTime> | null | undefined,
  allowedKeysInput?: ReadonlySet<string> | null,
): IndicatorBgcolorGroup[] {
  const cacheKey = indicatorBgcolors as object;
  const cached = alignedBgcolorCache.get(cacheKey);
  if (
    cached
    && cached.allowedTimeSet === allowedTimeSet
    && cached.allowedTimeSize === (allowedTimeSet?.size ?? -1)
  ) {
    return cached.result;
  }
  const allowedKeys = allowedKeysInput ?? buildAllowedTimeKeys(allowedTimeSet);
  const result = (indicatorBgcolors || []).map((group) => ({
    ...group,
    data: group.inputAxis === "display-ordinal" ? group.data ?? [] : filterEntriesByTime(group?.data, allowedTimeSet, allowedKeys),
    regions: group.inputAxis === "display-ordinal" ? group.regions ?? [] : filterEntriesByTime(group?.regions, allowedTimeSet, allowedKeys),
  }));
  alignedBgcolorCache.set(cacheKey, {
    allowedTimeSet,
    allowedTimeSize: allowedTimeSet?.size ?? -1,
    result,
  });
  return result;
}

export function linePointEquals(
  a: IndicatorDataEntry | null | undefined,
  b: IndicatorDataEntry | null | undefined,
): boolean {
  return chartTimesEqual(a?.time, b?.time)
    && a?.value === b?.value
    && (a?.color || null) === (b?.color || null);
}

export function candlePointEquals(
  a: ChartSeriesInputRow | null | undefined,
  b: ChartSeriesInputRow | null | undefined,
): boolean {
  return chartTimesEqual(a?.time, b?.time)
    && a?.open === b?.open
    && a?.high === b?.high
    && a?.low === b?.low
    && a?.close === b?.close
    && (a?.color || null) === (b?.color || null)
    && (a?.borderColor || null) === (b?.borderColor || null)
    && (a?.wickColor || null) === (b?.wickColor || null);
}

export function canUseTrailingSeriesUpdate(
  previousData: IndicatorDataEntry[] | null | undefined,
  nextData: IndicatorDataEntry[] | null | undefined,
): boolean {
  if (!previousData?.length || !nextData?.length) return false;
  if (nextData.length < previousData.length || nextData.length > previousData.length + 1) return false;
  if (!chartTimesEqual(nextData[0]?.time, previousData[0]?.time)) return false;
  if (!chartTimesEqual(
    nextData[previousData.length - 1]?.time,
    previousData[previousData.length - 1]?.time,
  )) return false;

  const stableCount = Math.max(0, previousData.length - 1);
  for (let i = 0; i < stableCount; i += 1) {
    if (!linePointEquals(previousData[i], nextData[i])) return false;
  }
  return true;
}

export function canUseTrailingCandleUpdate(
  previousData: ChartSeriesInputRow[] | null | undefined,
  nextData: ChartSeriesInputRow[] | null | undefined,
): boolean {
  if (!previousData?.length || !nextData?.length) return false;
  if (nextData.length < previousData.length || nextData.length > previousData.length + 1) return false;
  if (!chartTimesEqual(nextData[0]?.time, previousData[0]?.time)) return false;
  if (!chartTimesEqual(
    nextData[previousData.length - 1]?.time,
    previousData[previousData.length - 1]?.time,
  )) return false;

  const stableCount = Math.max(0, previousData.length - 1);
  for (let i = 0; i < stableCount; i += 1) {
    if (!candlePointEquals(previousData[i], nextData[i])) return false;
  }
  return true;
}

export function applyLineSeriesData(
  series: SeriesDataWriter<IndicatorDataEntry>,
  nextData: IndicatorDataEntry[],
  previousData: IndicatorDataEntry[],
  detail: Readonly<Record<string, unknown>>,
  recordPerfEvent: PerfEventRecorder | null | undefined,
  {
    preferSetData = false,
    trustedTrailingUpdate = false,
    beforeTimeScaleChange,
  }: {
    preferSetData?: boolean;
    trustedTrailingUpdate?: boolean;
    beforeTimeScaleChange?: () => void;
  } = {},
): "clear" | "empty" | "unchanged" | "update" | "setData" {
  if (nextData === previousData) return "unchanged";
  if (!nextData?.length) {
    if (previousData?.length) {
      beforeTimeScaleChange?.();
      series.setData([]);
      recordPerfEvent?.("chart.indicatorSeries.setData", {
        ...detail,
        points: 0,
        reason: "clear",
      });
      return "clear";
    }
    return "empty";
  }
  const trailingShapeMatches = Boolean(
    previousData?.length
    && nextData?.length
    && nextData.length >= previousData.length
    && nextData.length <= previousData.length + 1
    && chartTimesEqual(nextData[0]?.time, previousData[0]?.time)
    && chartTimesEqual(
      nextData[previousData.length - 1]?.time,
      previousData[previousData.length - 1]?.time,
    )
  );
  if (
    (trustedTrailingUpdate && trailingShapeMatches)
    || (!preferSetData && canUseTrailingSeriesUpdate(previousData, nextData))
  ) {
    const start = Math.max(0, previousData.length - 1);
    for (let i = start; i < nextData.length; i += 1) {
      const point = nextData[i];
      if (point) {
        // Lightweight Charts annotates update inputs with private time metadata.
        // Indicator-cache views are intentionally frozen, so keep that mutation
        // inside the chart-adapter boundary instead of handing the cache object
        // to the library directly.
        series.update({ ...point });
      }
    }
    recordPerfEvent?.("chart.indicatorSeries.update", {
      ...detail,
      points: nextData.length - start,
      totalPoints: nextData.length,
    });
    return "update";
  }
  if (nextData.length !== previousData.length
    || nextData.some((point, index) => !chartTimesEqual(point.time, previousData[index]?.time))) {
    beforeTimeScaleChange?.();
  }
  series.setData(nextData);
  recordPerfEvent?.("chart.indicatorSeries.setData", {
    ...detail,
    points: nextData.length,
  });
  return "setData";
}

function visibleFillColor(color: string): string {
  return /^(?:transparent|#[\da-f]{3}0|#[\da-f]{6}00|rgba\([^)]*,\s*0(?:\.0*)?\s*\))$/i.test(color.trim())
    ? "transparent"
    : color;
}

export function buildFillRenderEntries(
  indicatorFills: IndicatorFillDefinition[] = [],
  indicatorLines: IndicatorLine[] = [],
  backgroundColor: string,
): FillRenderResult {
  if (!indicatorFills?.length || !indicatorLines?.length) {
    return {
      entries: [],
      signature: "empty",
      structureSignature: "empty",
      matchedFillCount: 0,
      pointCount: 0,
    };
  }

  const plotDataMap = new Map<string, IndicatorDataEntry[] | undefined>();
  for (const line of indicatorLines) {
    if (!line.id) continue;
    const scopedKey = `${line.indicatorId || ""}:${line.id}`;
    plotDataMap.set(scopedKey, line.data);
    if (!line.indicatorId && !plotDataMap.has(line.id)) {
      plotDataMap.set(line.id, line.data);
    }
  }

  const entries: FillRenderEntry[] = [];
  const signatureParts: string[] = [];
  const structureSignatureParts: string[] = [];
  let pointCount = 0;

  for (const fillDef of indicatorFills) {
    const { plot1_id, plot2_id } = fillDef;
    if (!plot1_id || !plot2_id) continue;
    const scope = fillDef.indicatorId || "";
    const data1 = plotDataMap.get(`${scope}:${plot1_id}`) || (!scope ? plotDataMap.get(plot1_id) : null);
    const data2 = plotDataMap.get(`${scope}:${plot2_id}`) || (!scope ? plotDataMap.get(plot2_id) : null);
    if (!data1 || !data2 || data1.length === 0 || data2.length === 0) continue;

    const map1 = new Map<string, { time: ChartTime; value: number }>();
    const map2 = new Map<string, { time: ChartTime; value: number }>();
    for (const d of data1) {
      const key = chartTimeKey(d?.time);
      if (key !== null && d.time != null && d.value != null && isFinite(d.value)) {
        map1.set(key, { time: d.time, value: d.value });
      }
    }
    for (const d of data2) {
      const key = chartTimeKey(d?.time);
      if (key !== null && d.time != null && d.value != null && isFinite(d.value)) {
        map2.set(key, { time: d.time, value: d.value });
      }
    }

    const fallbackColor = fillDef.color || "rgba(59,130,246,0.15)";
    const colorsByTime = fillDef.colorData && histogramColorMap(fillDef.colorData);
    const sharedPoints: Array<{
      key: string;
      first: { time: ChartTime; value: number };
      second: { time: ChartTime; value: number };
      color: string;
    }> = [];
    for (const [key, first] of map1) {
      const second = map2.get(key);
      if (second) sharedPoints.push({ key, first, second, color: colorsByTime
        ? visibleFillColor(colorsByTime.get(key) ?? "transparent")
        : fallbackColor });
    }
    sharedPoints.sort((a, b) => compareChartTimes(a.first.time, b.first.time));
    const firstPoint = sharedPoints[0];
    if (!firstPoint) continue;
    const perBar = sharedPoints.some(({ color }) => color !== firstPoint.color);
    const fillColor = perBar ? fallbackColor : firstPoint.color;
    if (!perBar && visibleFillColor(fillColor) === "transparent") continue;

    // The chart paints a segment with its left point's style. As in Pine, the bar ending a segment owns its color.
    const upperData = sharedPoints.map(({ first, second, color }, index) => ({
      time: first.time,
      value: Math.max(first.value, second.value),
      ...(perBar ? { topColor: sharedPoints[index + 1]?.color ?? color } : {}),
    }));
    const lowerData = sharedPoints.map(({ first, second, color }, index) => {
      const segmentColor = sharedPoints[index + 1]?.color ?? color;
      const maskColor = segmentColor === "transparent" ? "transparent" : backgroundColor;
      return {
        time: first.time,
        value: Math.min(first.value, second.value),
        ...(perBar ? { topColor: maskColor, bottomColor: maskColor } : {}),
      };
    });
    entries.push({ upperData, lowerData, fillColor, backgroundColor });
    structureSignatureParts.push(JSON.stringify([
      scope,
      plot1_id,
      plot2_id,
      fillColor,
      backgroundColor,
    ]));
    signatureParts.push(JSON.stringify([
      scope,
      plot1_id,
      plot2_id,
      fillColor,
      backgroundColor,
      sharedPoints.map(({ key, first, second, color }) => (
        perBar ? [key, first.value, second.value, color] : [key, first.value, second.value]
      )),
    ]));
    pointCount += sharedPoints.length;
  }

  return {
    entries,
    signature: signatureParts.length ? signatureParts.join("|") : "empty",
    structureSignature: structureSignatureParts.length
      ? structureSignatureParts.join("|")
      : "empty",
    matchedFillCount: entries.length,
    pointCount,
  };
}
