import type { NativeRun } from "./nativeBacktestApi.js";
import { readSma } from "./nativeQuickSettings.js";
import { finishedAnalytics, reportInitialCapital } from "./nativeReportAnalytics.js";

export type HistoryItem = Pick<NativeRun, "run_id" | "state" | "created_at_ms"> & {
  symbol?: string;
  interval?: string;
  fast?: number;
  slow?: number;
  size?: number;
  capital?: number | null;
  change?: number | null;
  drawdown?: number | null;
  trades?: number;
};

const STORAGE = "candlescope.strategy.history-preview.v1";

// The server's list intentionally omits scripts, inputs and results. Keep only
// display values from manual reports that the user has already opened here.
// This cache never supplies run IDs to the list, the chart or the executor.
function previews(): HistoryItem[] {
  try {
    const items: unknown = JSON.parse(localStorage.getItem(STORAGE) ?? "[]");
    if (!Array.isArray(items)) return [];
    return items.filter((value: unknown): value is HistoryItem => {
      if (!value || typeof value !== "object") return false;
      const item = value as Record<string, unknown>;
      return typeof item.run_id === "string" && typeof item.state === "string" && Number.isFinite(item.created_at_ms)
      && [item.symbol, item.interval].every(value => value == null || typeof value === "string")
      && [item.fast, item.slow, item.size, item.capital, item.change, item.drawdown, item.trades].every(value => value == null || Number.isFinite(value));
    });
  } catch { return []; }
}

function identity({ run_id, state, created_at_ms }: NativeRun) {
  return { run_id, state, created_at_ms };
}

export function historyRows(runs: NativeRun[]): HistoryItem[] {
  const cached = new Map(previews().map(row => [row.run_id, row]));
  return runs.map(run => {
    const row = cached.get(run.run_id);
    return row?.created_at_ms === run.created_at_ms && row.state === run.state ? row : identity(run);
  });
}

export function manualHistoryItem(run: NativeRun): HistoryItem {
  const row: HistoryItem = identity(run);
  const { config, result } = run;
  if (config) {
    if (config.context?.symbol) row.symbol = config.context.symbol;
    if (config.interval) row.interval = config.interval;
    const sma = readSma(config.source);
    if (sma) {
      row.fast = sma.fast;
      row.slow = sma.slow;
      row.size = sma.size;
    }
    row.capital = reportInitialCapital(run);
  }
  if (result) {
    const data = finishedAnalytics(result, run.execution_mode === "CANDLESCOPE");
    row.change = data.equity.length > 1 ? data.series.at(-1)?.returnPercent ?? null : null;
    row.drawdown = data.maxDrawdownPercent;
    row.trades = data.closedCount;
  }
  try {
    const recent = [row, ...previews().filter(item => item.run_id !== row.run_id)].slice(0, 150);
    localStorage.setItem(STORAGE, JSON.stringify(recent));
  } catch { /* The list still works in a profile with no writable storage. */ }
  return row;
}
