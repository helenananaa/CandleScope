import { formatZoneOffset, formatZonedDateTimeInput } from "../../utils/zonedDateTimeInput.js";
import { resolveDisplayTimeZone } from "../settings/displayTimeZones.js";

/** The non-UTC choice follows the chart, or the device on standalone replay surfaces. */
export type ChartTimeZoneMode = "utc" | "local";
export const CHART_TIME_ZONE_MODE_KEY = "candlescope.chartTime.zone.v1";

export function readChartTimeZoneMode(): ChartTimeZoneMode {
  try { return localStorage.getItem(CHART_TIME_ZONE_MODE_KEY) === "local" ? "local" : "utc"; } catch { return "utc"; }
}

export function writeChartTimeZoneMode(mode: ChartTimeZoneMode): void {
  try { localStorage.setItem(CHART_TIME_ZONE_MODE_KEY, mode); } catch { /* the choice just isn't remembered */ }
}

/** Snapshot the clock when opening. Typing a date must never reinterpret it mid-edit. */
export function initialChartClock(displayTimezone?: string) {
  const named = !!displayTimezone && displayTimezone !== "UTC" && displayTimezone !== "Local";
  const localZone = resolveDisplayTimeZone(named ? displayTimezone : "Local");
  const mode: ChartTimeZoneMode = displayTimezone === undefined ? readChartTimeZoneMode()
    : displayTimezone === "UTC" ? "utc" : "local";
  return { mode, localZone, named, remember: displayTimezone === undefined };
}

export function chartTimeZone(mode: ChartTimeZoneMode, localZone: string): string {
  return mode === "local" ? localZone : "UTC";
}

/** `2026-03-08 03:30:00 UTC−04:00`: the wall time in the zone and the offset in force then. */
export function chartTimeLabel(timeMs: number, zone: string): string {
  return `${formatZonedDateTimeInput(timeMs, zone).replace("T", " ")} ${formatZoneOffset(timeMs, zone)}`;
}
