import { useEffect, useLayoutEffect, useRef } from "react";
import type { ChartCacheSource, ChartCacheSourceSet } from "./chartCacheSources.js";

/** Keeps one mounted chart pane registered for the whole-window cache budget.
 * Registers once per mount; trims and diagnostics always reach the pane's current window. */
export function useChartCacheSourceRegistration(
  sources: ChartCacheSourceSet | null | undefined,
  source: ChartCacheSource,
): void {
  const latest = useRef(source);
  useLayoutEffect(() => {
    latest.current = source;
  }, [source]);
  useEffect(() => sources?.register({
    cacheDiagnostics: () => latest.current.cacheDiagnostics(),
    trimCacheEntries: (victims) => latest.current.trimCacheEntries(victims),
  }), [sources]);
}
