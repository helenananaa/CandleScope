import type { DrawingCoordinateIndex } from "../../chart-adapter/drawingCoordinateIndex.js";
import { getLocale, t } from "../../i18n/index.js";
import type { DrawingDataPoint, RangeMeasureType, ScreenPoint } from "./drawingTypes.js";

export interface RangeMeasurement {
  readonly priceDelta: number;
  readonly percentDelta: number | null;
  readonly elapsedSeconds: number;
}

/** Source time is elapsed wall time, including market closures; never a bar count. */
export function measureDrawingRange(points: readonly DrawingDataPoint[]): RangeMeasurement | null {
  const [a, b] = points;
  if (points.length !== 2 || !a || !b
    || typeof a.time !== "number" || typeof b.time !== "number"
    || ![a.time, b.time, a.price, b.price].every(Number.isFinite)) return null;
  const priceDelta = b.price - a.price;
  const elapsedSeconds = b.time - a.time;
  const percentDelta = a.price === 0 ? null : priceDelta / Math.abs(a.price) * 100;
  if (!Number.isFinite(priceDelta) || !Number.isFinite(elapsedSeconds)
    || (percentDelta !== null && !Number.isFinite(percentDelta))) return null;
  return Object.freeze({ priceDelta, percentDelta, elapsedSeconds });
}

/** Count actual bar boundaries crossed, independently of elapsed clock time. */
export function rangeBarCount(
  points: readonly DrawingDataPoint[],
  index?: Pick<DrawingCoordinateIndex, "searchNumericTime"> | null,
): number | null {
  if (!index || points.length !== 2) return null;
  const position = (time: unknown) => {
    const hit = index.searchNumericTime(time);
    if (!hit || hit.position === "before" || hit.position === "after") return null;
    return hit.exactIndex ?? hit.leftIndex;
  };
  const a = position(points[0]?.time);
  const b = position(points[1]?.time);
  return a === null || b === null ? null : Math.abs(b - a);
}

function signed(value: number, percent = false): string {
  // Avoid long pointer-derived decimals without turning tiny changes into zero.
  const rounded = Math.abs(value) >= (percent ? 0.01 : 100)
    ? Number(value.toFixed(2)) : Number(value.toPrecision(percent ? 3 : 6));
  return `${rounded > 0 ? "+" : ""}${rounded}`;
}

function duration(seconds: number): string {
  let rest = Math.round(Math.abs(seconds));
  const parts: string[] = [];
  const chinese = getLocale().startsWith("zh");
  for (const [size, unit] of [[86400, "d"], [3600, "h"], [60, "m"], [1, "s"]] as const) {
    const count = Math.floor(rest / size);
    if (count || (size === 1 && !parts.length)) {
      parts.push(`${count}${chinese ? t(`interval.unit.${unit}`) : unit}`);
      rest -= count * size;
    }
  }
  return `${seconds < 0 ? "← " : ""}${parts.join(" ")}`;
}

export function rangeMeasurementLabel(value: RangeMeasurement, type: RangeMeasureType, bars: number | null = null): string {
  const percent = value.percentDelta === null ? "—" : `${signed(value.percentDelta, true)}%`;
  const price = `${t("drawing.ruler.price")} ${signed(value.priceDelta)}   ·   ${t("drawing.ruler.change")} ${percent}`;
  if (type === "price") return price;
  const count = bars === null ? "" : `   ·   ${t("drawing.ruler.bars", { count: bars })}`;
  const time = `${t("drawing.ruler.duration")} ${duration(value.elapsedSeconds)}${count}`;
  return type === "time" ? time : `${price}\n${time}`;
}

/** Use the same bounds for preview, committed paint and label hit testing. */
export function rangeLabelBounds(
  a: ScreenPoint, b: ScreenPoint, label: string, paneWidth: number, paneHeight: number,
  measure: (row: string) => number,
) {
  const rows = label.split("\n");
  const width = Math.min(Math.max(1, paneWidth - 8), Math.ceil(Math.max(...rows.map(measure))) + 24);
  const height = rows.length * 18 + 12;
  const left = Math.max(4, Math.min(paneWidth - width - 4, (a.x + b.x - width) / 2));
  const upper = Math.min(a.y, b.y) - height - 8;
  const lower = Math.max(a.y, b.y) + 8;
  const top = Math.max(4, Math.min(paneHeight - height - 4, upper >= 4 ? upper : lower));
  return { left, top, width, height };
}
