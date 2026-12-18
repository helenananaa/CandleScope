import { estimateOutputWarmupBars } from "../indicators/indicatorRangePlanning.js";
import type { IndicatorDefinition } from "../indicators/indicatorTypes.js";
import { MAX_SERIES_BARS } from "../market-data/phase1WindowPolicy.js";
import type { ReplayAnyBarBuilderSnapshot, ReplayBarBuilderSnapshot } from "./replayTypes.js";

// Bound automatic work. Longer studies remain available through ordinary
// history paging; a parameter typo must not download an unbounded archive.
export const MAX_AUTOMATIC_REPLAY_WARMUP_BARS = 2_000;

export function replayHistoryWarmupTarget(indicators: readonly IndicatorDefinition[]): number {
  let target = 0;
  for (const indicator of indicators) {
    if (indicator.visible === false) continue;
    const estimate = estimateOutputWarmupBars(indicator);
    if (Number.isFinite(estimate)) target = Math.max(target, Math.floor(estimate) + 1);
  }
  return Math.min(MAX_AUTOMATIC_REPLAY_WARMUP_BARS, Math.max(0, target));
}

/**
 * A BAR builder that checkpoints a closed-bar tail. The server writes one
 * only when history reaches back to the warmup start, so history can restore
 * every row of its window; a whole-window (v1) run may hold warmup rows that
 * only its snapshots carry.
 */
export function replayBarBuilderWritesTail(
  builder: ReplayAnyBarBuilderSnapshot,
): builder is ReplayBarBuilderSnapshot {
  return !("public_projection" in builder) && builder.schema_version === "replay-bar-builder-state.v2";
}

/**
 * BAR rows the chart would show if snapshots still carried the whole window.
 * A replay-bar-builder-state.v2 snapshot holds the last 64 closed bars while
 * the server window keeps max_closed_bars of them. The rows it left out (its
 * closed prefix) plus the rows the execution store holds now, up to that
 * window, is what a whole-window snapshot and the frames after it would have
 * left in that store. History pages fill the difference. Tape charts read
 * their own projection, and v1 snapshots carry the window.
 */
export function replaySnapshotHistoryTarget(
  builder: ReplayAnyBarBuilderSnapshot,
  storedBars: number,
): number {
  if (!replayBarBuilderWritesTail(builder) || builder.closed_prefix_count === 0) return 0;
  return Math.min(builder.closed_prefix_count + storedBars, builder.max_closed_bars, MAX_SERIES_BARS);
}

export function replayHistoryNeedsWarmup(input: {
  barCount: number;
  targetBars: number;
  hasMore: boolean;
  loading: boolean;
  error: string | null;
  rightTruncated: boolean;
}): boolean {
  return input.targetBars > input.barCount && input.hasMore && !input.loading
    && input.error === null && !input.rightTruncated;
}
