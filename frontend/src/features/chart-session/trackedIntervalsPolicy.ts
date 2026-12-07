import {
  canResolveIntervalFromNativeValues,
  canonicalizeIntervalValue,
} from "../../utils/intervals.js";

export function buildRealtimeTrackedIntervals(
  interval: unknown,
  realtimeNativeIntervals: readonly unknown[],
  fallbackInterval: unknown = "1m",
  tradeCandlesAvailable = false,
  basisUnknownIntervals: readonly unknown[] = [],
): string[] {
  const desired = [interval, fallbackInterval]
    .map((value) => canonicalizeIntervalValue(value))
    .filter((value) => (
      Boolean(value)
      && canResolveIntervalFromNativeValues(
        value,
        realtimeNativeIntervals,
        tradeCandlesAvailable,
        basisUnknownIntervals,
      )
    ));
  return Array.from(new Set(desired));
}
