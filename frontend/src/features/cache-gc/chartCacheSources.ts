import type { CacheDiagnosticsEntry, CacheTrimOwnerResult, GcVictim } from "./cacheGcTypes.js";

/** One mounted chart pane's K-line window cache. Each pane trims only its own window. */
export interface ChartCacheSource {
  cacheDiagnostics(): Record<string, unknown>;
  trimCacheEntries(victims: GcVictim[]): Record<string, unknown>;
}

export interface ChartCacheSourceSet {
  /** Registers a mounted pane; the returned function unregisters it. */
  register: (source: ChartCacheSource) => () => void;
  /** Chart-cache diagnostics covering every registered pane. */
  snapshot: () => Record<string, unknown>;
  /** Routes each victim to the pane that reported it in the latest snapshot. */
  trim: (victims: GcVictim[]) => CacheTrimOwnerResult;
}

const OWNER = "chart-data-cache";

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function count(value: unknown): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 0;
}

function list<T>(value: unknown): T[] {
  return Array.isArray(value) ? value as T[] : [];
}

/** Every mounted chart pane counts toward the frontend cache budget, not only the focused one. */
export function createChartCacheSourceSet(): ChartCacheSourceSet {
  const sources = new Map<symbol, ChartCacheSource>();
  let ownerByKey = new Map<string, symbol>();

  return {
    register(source) {
      const token = Symbol("chart-cache-source");
      sources.set(token, source);
      return () => {
        sources.delete(token);
      };
    },
    snapshot() {
      const nextOwners = new Map<string, symbol>();
      const entries: CacheDiagnosticsEntry[] = [];
      let totalBars = 0;
      let estimatedBytes = 0;
      for (const [token, source] of sources) {
        const pane = record(source.cacheDiagnostics());
        const paneEntries = list<CacheDiagnosticsEntry>(pane.entries);
        for (const entry of paneEntries) {
          if (typeof entry.key === "string" && entry.key) nextOwners.set(entry.key, token);
          entries.push(entry);
        }
        totalBars += count(pane.totalBars);
        estimatedBytes += count(pane.estimatedBytes);
      }
      ownerByKey = nextOwners;
      return {
        owner: OWNER,
        seriesCount: entries.length,
        totalBars,
        estimatedBytes,
        entries,
      };
    },
    trim(victims) {
      const groups = new Map<ChartCacheSource, GcVictim[]>();
      const skipped: Array<{ key?: string; reason: string }> = [];
      for (const victim of victims) {
        const token = ownerByKey.get(victim.key);
        const source = token === undefined ? undefined : sources.get(token);
        if (!source) {
          // The pane closed (or never reported this key) after the plan was made.
          skipped.push({ key: victim.key, reason: "chart-trim-unavailable" });
          continue;
        }
        const group = groups.get(source) ?? [];
        group.push(victim);
        groups.set(source, group);
      }
      let removedCount = 0;
      let removedBars = 0;
      let removedEstimatedBytes = 0;
      const removed: unknown[] = [];
      for (const [source, group] of groups) {
        const result = record(source.trimCacheEntries(group));
        removedCount += count(result.removedCount);
        removedBars += count(result.removedBars);
        removedEstimatedBytes += count(result.removedEstimatedBytes);
        removed.push(...list(result.removed));
        skipped.push(...list<{ key?: string; reason: string }>(result.skipped));
      }
      return { owner: OWNER, removedCount, removedBars, removedEstimatedBytes, removed, skipped };
    },
  };
}
