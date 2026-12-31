import { useEffect, useMemo, useSyncExternalStore } from "react";
import { extensionError, type Market, type ReleasePin } from "../plugins/extensionCatalog.js";
import { PluginPlatformApiError, unifiedBackgroundRequest } from "../plugins/pluginPlatformApi.js";
import type { StudyBar } from "./studyCalculation.js";

export type ReplayStudyClock = {
  runId: string; sessionId: string; trackId: string; dataEpoch: string;
  cursorMs: number; sourceSequence: number;
};
type Window = { clock: ReplayStudyClock; opens: number[] };
type Result = Window & { values: (number | null)[]; error?: string };
type Reader = (market: Market, pin: ReleasePin, window: Window, signal: AbortSignal) => Promise<(number | null)[]>;
const MAX_PAGE = 4096;

export const fetchReleasePage: Reader = async (market, pin, { clock, opens }, signal) => {
  const target = { ...clock, ...pin };
  const raw = await unifiedBackgroundRequest("/extensions/replay", { ...target, market, opensMs: opens }, signal);
  if (!raw || typeof raw !== "object" || Array.isArray(raw))
    throw new PluginPlatformApiError("Missing release receipt", 409, "INVALID_DATA");
  const row = raw as Record<string, unknown>;
  if (Object.entries(target).some(([k, v]) => row[k] !== v) || !Number.isSafeInteger(row.revision)
    || !Array.isArray(row.points) || row.points.length !== opens.length)
    throw new PluginPlatformApiError("Invalid release receipt", 409, "INVALID_DATA");
  return row.points.map((point: unknown) => {
    if (Array.isArray(point) && point.length === 2 && typeof point[0] === "string") {
      if (point[0] === "value" && Number.isFinite(point[1])) return point[1] as number;
      if (["missing", "withdrawn", "expired", "unreleased"].includes(point[0]) && point[1] === null) return null;
    }
    throw new PluginPlatformApiError("Invalid release point", 409, "INVALID_DATA");
  });
};

function prefix(old: Window, next: Window): boolean {
  const a = old.clock, b = next.clock;
  return a.runId === b.runId && a.sessionId === b.sessionId && a.trackId === b.trackId
    && a.dataEpoch === b.dataEpoch && a.cursorMs <= b.cursorMs && a.sourceSequence <= b.sourceSequence
    && old.opens.length <= next.opens.length && old.opens.every((open, i) => open === next.opens[i]);
}

type Job = {
  controller: AbortController; latest: Window; result?: Result; running: boolean;
  retries: number; retry?: ReturnType<typeof setTimeout> | undefined;
};
const keyOf = (pin: ReleasePin) => pin.snapshotId + "/" + pin.approvalId;

/** Only open times matter. Coalesce appends while a page is running. Abort on any invalidation. */
export function watchReleasePages(market: Market, read = fetchReleasePage) {
  const jobs = new Map<string, Job>();
  const listeners = new Set<() => void>();
  let results = new Map<string, Result>();
  function publish() {
    results = new Map([...jobs].flatMap(([key, job]) => job.result ? [[key, job.result] as const] : []));
    for (const notify of listeners) notify();
  }
  async function pump(pin: ReleasePin, job: Job) {
    job.running = true;
    const signal = job.controller.signal;
    try {
      while (!signal.aborted) {
        const { clock, opens } = job.latest;
        const previous = job.result?.values ?? [];
        if (opens.length <= previous.length) break;
        const part = opens.slice(previous.length, previous.length + MAX_PAGE);
        const page = await read(market, pin, { clock, opens: part }, signal);
        if (signal.aborted) return;
        job.retries = 0;
        job.result = { clock, opens: opens.slice(0, previous.length + part.length), values: previous.concat(page) };
        publish();
      }
    } catch (error) {
      if (!signal.aborted) {
        const code = extensionError(error);
        const temporary = ["BUSY", "TIMEOUT", "SERVICE_UNAVAILABLE"].includes(code);
        // A transport failure cannot erase a previously verified prefix.
        // A changed replay or activation invalidates the whole publication.
        job.result = temporary && job.result ? { ...job.result, error: code }
          : { ...job.latest, values: [], error: code };
        if ((temporary || code === "REPLAY_CHANGED") && job.retries < 2) {
          job.retry = setTimeout(() => {
            job.retry = undefined;
            if (!signal.aborted) void pump(pin, job);
          }, ++job.retries * 350);
        }
        publish();
      }
    } finally {
      job.running = false;
    }
  }
  function update(pins: ReleasePin[], next: Window | null) {
    const active = new Map(pins.map(pin => [keyOf(pin), pin]));
    let changed = false;
    for (const [key, job] of jobs) {
      if (!active.has(key) || !next || !prefix(job.latest, next)) {
        job.controller.abort();
        clearTimeout(job.retry);
        jobs.delete(key);
        changed = true;
      }
    }
    if (changed) publish();
    if (!next || !next.opens.length) return;
    for (const [key, pin] of active) {
      let job = jobs.get(key);
      if (!job) {
        job = { controller: new AbortController(), latest: next, running: false, retries: 0 };
        jobs.set(key, job);
      }
      const same = job.latest.opens.length === next.opens.length;
      job.latest = next;
      if (!job.running && !job.retry && !(same && job.result?.error)) void pump(pin, job);
    }
  }
  return {
    subscribe: (notify: () => void) => { listeners.add(notify); return () => { listeners.delete(notify); }; },
    snapshot: () => results,
    update,
    dispose: () => update([], null),
  };
}

export function useReleasePages(market: Market, pins: ReleasePin[], clock: ReplayStudyClock | null,
  rows: StudyBar[], scope: string) {
  const { exchange, marketType, symbol } = market;
  const owner = useMemo(() => {
    void scope;
    return watchReleasePages({ exchange, marketType, symbol });
  }, [scope, exchange, marketType, symbol]);
  const opens = useMemo(() => pins.length ? rows.map(row => row.time * 1000) : [], [rows, pins.length]);
  const results = useSyncExternalStore(owner.subscribe, owner.snapshot, owner.snapshot);
  useEffect(() => () => owner.dispose(), [owner]);
  useEffect(() => {
    owner.update(pins, clock && opens.length ? { clock, opens } : null);
  }, [owner, pins, clock, opens]);
  return useMemo(() => (pin: ReleasePin) => {
    const result = results.get(keyOf(pin));
    // Render can precede effect cleanup. Fence the old publication here too.
    if (!result || !clock || !prefix(result, { clock, opens })) return undefined;
    return result;
  }, [clock, opens, results]);
}
