import { estimateOutputWarmupBars } from "../indicators/indicatorRangePlanning.js";
import type { IndicatorDefinition } from "../indicators/indicatorTypes.js";
import { MAX_SERIES_BARS } from "../market-data/phase1WindowPolicy.js";
import type { ReplayAnyBarBuilderSnapshot } from "./replayTypes.js";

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
 * Closed BAR rows the chart showed after a snapshot before checkpoints carried
 * only a closed-bar tail. A replay-bar-builder-state.v2 snapshot holds the last
 * 64 closed bars while the server window keeps max_closed_bars of them; history
 * pages fill the rest. Tape builders and v1 snapshots still carry the window.
 */
export function replaySnapshotHistoryTarget(builder: ReplayAnyBarBuilderSnapshot): number {
  if ("public_projection" in builder
    || builder.schema_version !== "replay-bar-builder-state.v2"
    || builder.closed_prefix_count === 0) return 0;
  return Math.min(builder.closed_count, builder.max_closed_bars, MAX_SERIES_BARS);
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
