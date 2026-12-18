import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { ChartAccountOverlaySettings } from "../chart-workspace/chartAccountOverlaySettings.js";
import { floorIntervalTime } from "../../utils/intervalTimeline.js";
import { replayNoteView, type ReplayNote, type ReplayNotesResponse } from "./replayNotes.js";
import type { ReplayV2ApiClient } from "./replayV2Api.js";

export interface ReplayChartNoteBinding {
  runId: string;
  trackId: string;
  dataEpoch: string;
  reviewId: string | null;
  reviewRevision: number | null;
  timelineSequence: number | null;
}

const EMPTY_NOTES: readonly ReplayNote[] = [];

export function replayChartNoteVersions(
  value: ReplayNotesResponse | undefined,
  binding: ReplayChartNoteBinding | null,
  cutoffMs: number | null,
) {
  if (!value || !binding || cutoffMs === null || value.asOfMs > cutoffMs) return EMPTY_NOTES;
  const context = value.context;
  if (context.runId !== binding.runId || context.trackId !== binding.trackId || context.dataEpoch !== binding.dataEpoch
    || context.reviewId !== binding.reviewId || context.reviewRevision !== binding.reviewRevision
    || (binding.timelineSequence !== null && context.timelineSequence !== binding.timelineSequence)) return EMPTY_NOTES;
  return value.notes;
}

/** The review store can still hold the previous event while the new prefix loads. */
export function replayHeaderPrice<T>(
  displayed: T | null | undefined, live: T | null, reviewKey: string | null, loadedKey: string | null,
) {
  if (reviewKey === null) return displayed ?? live;
  return reviewKey === loadedKey ? displayed ?? null : null;
}

// Resting BAR orders carry a timestamp inside the matching candle (its
// open for entries). Notes and immediate commands use the exclusive cursor.
const matchingBarReasons = new Set([
  "MARKET_NEXT_OPEN", "LIMIT_TOUCH", "LIMIT_GAP", "STOP_TRIGGER", "TAKE_PROFIT_TRIGGER",
]);

export function replayChartEventBarTime(
  eventTimeMs: number, interval: string, closedBarClock: boolean, fillReason?: string,
  revealedThroughMs?: number | null,
): number | null {
  const matchingBar = closedBarClock && fillReason !== undefined && matchingBarReasons.has(fillReason);
  // A coarser chart can already have a point for this bucket even when the
  // base bar beginning exactly at the reveal boundary is still hidden.
  if (matchingBar && revealedThroughMs != null && eventTimeMs >= revealedThroughMs) return null;
  const anchorMs = eventTimeMs - (closedBarClock && !matchingBar ? 1 : 0);
  return floorIntervalTime(interval, Math.floor(anchorMs / 1_000));
}

export type ReplayChartNoteFilter = Pick<ChartAccountOverlaySettings, "noteSource" | "noteFilter">;

export function replayChartNotePoints(
  versions: ReturnType<typeof replayChartNoteVersions>,
  interval: string,
  closedBarClock: boolean,
  hasBar: (time: number) => boolean,
  label: (reviewNote: boolean) => string,
  filter?: ReplayChartNoteFilter,
) {
  return versions.flatMap(note => {
    if ((filter?.noteSource === "original" && note.reviewNote)
      || (filter?.noteSource === "review" && !note.reviewNote)
      || (filter?.noteFilter === "linked" && !note.links?.length)
      || (filter?.noteFilter === "screenshots" && !note.screenshots?.length)) return [];
    const time = replayChartEventBarTime(note.marketTimeMs, interval, closedBarClock);
    return time !== null && hasBar(time) ? [{
      id: note.id, revision: note.revisionCount, time,
      shape: "circle", color: note.reviewNote ? "#a855f7" : "#d97706",
      text: label(note.reviewNote), position: "above",
    }] : [];
  });
}

export function useReplayChartNoteVersions(
  api: Pick<ReplayV2ApiClient, "notesRun">,
  binding: ReplayChartNoteBinding | null,
  cutoffMs: number | null,
  generation: number,
  savedRevision: number,
) {
  const scope = binding && JSON.stringify([binding.runId, binding.trackId, binding.dataEpoch,
    binding.reviewId, generation]);
  const key = scope && JSON.stringify([scope, binding?.reviewRevision, binding?.timelineSequence, savedRevision]);
  const runId = binding?.runId;
  const trackId = binding?.trackId;
  const [loaded, setLoaded] = useState<{ key: string; value: ReplayNotesResponse }>();
  const wake = useRef<(() => void) | null>(null);
  const latest = useEffectEvent(() => ({ scope, key, cutoffMs, view: binding === null ? undefined : replayNoteView(binding) }));

  // Coalesce cursor changes while a read is in flight. Playback can move
  // faster than the read without repeatedly aborting every response.
  useEffect(() => {
    if (!scope || !runId || !trackId) return;
    const controller = new AbortController();
    let timer: number | undefined;
    let pending = false;
    let lastStarted = 0;
    let requested: { key: string; cutoffMs: number } | undefined;
    const schedule = () => {
      const target = latest();
      if (controller.signal.aborted || pending || timer !== undefined
        || target.scope !== scope || !target.key || target.cutoffMs === null
        || (requested?.key === target.key && requested.cutoffMs === target.cutoffMs)) return;
      timer = window.setTimeout(read, Math.max(0, 500 - (Date.now() - lastStarted)));
    };
    const read = () => {
      timer = undefined;
      const target = latest();
      if (target.scope !== scope || !target.key || target.cutoffMs === null) return;
      requested = { key: target.key, cutoffMs: target.cutoffMs };
      pending = true;
      lastStarted = Date.now();
      const requestKey = requested.key;
      void api.notesRun(runId, trackId, requested.cutoffMs, controller.signal, target.view).then(value => {
        if (!controller.signal.aborted && latest().key === requestKey) setLoaded({ key: requestKey, value });
      }).catch(() => {
        if (!controller.signal.aborted && latest().key === requestKey) setLoaded(undefined);
      }).finally(() => { pending = false; schedule(); });
    };
    wake.current = schedule;
    schedule();
    return () => {
      wake.current = null;
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [api, scope, runId, trackId]);
  useEffect(() => { wake.current?.(); }, [scope, key, cutoffMs]);

  return replayChartNoteVersions(loaded?.key === key ? loaded?.value : undefined, binding, cutoffMs);
}
