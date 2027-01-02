import { useEffect, useMemo, useSyncExternalStore } from "react";
import type { ReplayStudyClock } from "../indicators/replayExtensionStudies.js";
import { extensionError, type Market } from "./extensionCatalog.js";
import { name, record } from "./extensionValidation.js";
import { PluginPlatformApiError, unifiedBackgroundRequest } from "./pluginPlatformApi.js";
import type { EventSource } from "./presentationCatalog.js";

export type CalendarClock = ReplayStudyClock & { firstOpenMs: number };
export type ReleaseEvent = {
  eventId: string; eventTimeMs: number; displayTimeMs: number; availableAtMs: number; revision: number;
  title: string; unit: string; evidenceId: string; value: number | null; expected: number | null;
  status: "published" | "withdrawn";
};
export type CalendarPage = { asOfMs: number; events: ReleaseEvent[] };
export type CalendarRequest = { source: EventSource; market: Market; clock: CalendarClock | null };
type Result = CalendarRequest & { page?: CalendarPage; error?: string };
type Reader = (input: CalendarRequest, signal: AbortSignal) => Promise<CalendarPage>;

const ms = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= 8640000000000000;
const value = (x: unknown) => x === null || (typeof x === "number" && Math.abs(x) <= Number.MAX_SAFE_INTEGER);
function invalid(): never {
  throw new PluginPlatformApiError("Invalid event receipt", 409, "INVALID_DATA");
}

export function eventAsset(source: EventSource, market: Market) {
  return source.configuration.bindings.find(b =>
    b.exchange === market.exchange && b.marketType === market.marketType && b.symbol === market.symbol)?.asset;
}

export const readCalendar: Reader = async ({ source, market, clock }, signal) => {
  const { id, pluginId, instanceId, approvalId } = source;
  const mode = clock ? "replay" : "live";
  const asset = eventAsset(source, market);
  const ledger = source.archive.assets.find(a => a.asset === asset);
  if (!approvalId || !ledger) return invalid();
  const target = { id, pluginId, instanceId, approvalId, mode };
  const raw = await unifiedBackgroundRequest("/extensions/events", { ...target, market, clock }, signal);
  if (!record(raw) || Object.entries(target).some(([k, v]) => raw[k] !== v)
    || raw.asset !== asset || !ms(raw.asOfMs) || raw.asOfMs < ledger.startMs || raw.asOfMs > ledger.throughMs
    || !Array.isArray(raw.events) || raw.events.length > ledger.count) return invalid();
  const { market: echoed, clock: returned, asOfMs } = raw;
  if (!record(echoed) || Object.entries(market).some(([k, v]) => echoed[k] !== v)
    || (clock ? !record(returned) || Object.entries(clock).some(([k, v]) => returned[k] !== v) : returned !== null))
    return invalid();
  const ids = new Set<string>();
  const offset = clock ? asOfMs - clock.cursorMs : 0;
  const events = raw.events.map((e: unknown) => {
    if (!record(e) || !name(e.eventId) || ids.has(e.eventId) || !ms(e.eventTimeMs) || !ms(e.availableAtMs)
      || !ms(e.displayTimeMs) || e.eventTimeMs < ledger.startMs || e.eventTimeMs > e.availableAtMs
      || e.availableAtMs > asOfMs || e.displayTimeMs !== e.eventTimeMs - offset
      || (clock && e.displayTimeMs < clock.firstOpenMs)
      || !Number.isSafeInteger(e.revision) || Number(e.revision) < 0
      || ![e.title, e.unit, e.evidenceId].every(v => typeof v === "string" && !!v && [...v].length <= 160)
      || !value(e.value) || !value(e.expected)
      || (e.status !== "published" && (e.status !== "withdrawn" || e.value !== null || e.expected !== null)))
      return invalid();
    ids.add(e.eventId);
    return e as ReleaseEvent;
  });
  return { asOfMs, events };
};

export const sourceKey = (source: EventSource) => source.pluginId + ":" + source.id;
function samePrefix(a: CalendarRequest, b: CalendarRequest) {
  if (a.source.instanceId !== b.source.instanceId || a.source.approvalId !== b.source.approvalId
      || a.market.exchange !== b.market.exchange || a.market.marketType !== b.market.marketType
      || a.market.symbol !== b.market.symbol) return false;
  const x = a.clock, y = b.clock;
  return x && y ? x.runId === y.runId && x.sessionId === y.sessionId && x.trackId === y.trackId
    && x.dataEpoch === y.dataEpoch && x.cursorMs <= y.cursorMs && x.sourceSequence <= y.sourceSequence
    && x.firstOpenMs === y.firstOpenMs : x === y;
}

type Job = {
  latest: CalendarRequest; controller: AbortController; result?: Result; running: boolean; retries: number;
  timer?: ReturnType<typeof setTimeout> | undefined;
};

/** One read per source even when the panel and drawing are both open.
 * Advancing ticks coalesce behind an already committed prefix. A rewind cancels it. */
export function calendarReader(read: Reader = readCalendar) {
  const jobs = new Map<string, Job>();
  const listeners = new Set<() => void>();
  let snapshot = new Map<string, Result>();
  function publish() {
    snapshot = new Map([...jobs].flatMap(([k, j]) => j.result ? [[k, j.result] as const] : []));
    listeners.forEach(notify => notify());
  }
  function defer(job: Job, delay: number) {
    job.timer = setTimeout(() => { job.timer = undefined; void pump(job); }, delay);
  }
  async function pump(job: Job) {
    const input = job.latest, signal = job.controller.signal;
    if (signal.aborted || job.running || job.timer) return;
    job.running = true;
    try {
      const page = await read(input, signal);
      if (signal.aborted) return;
      // A job belongs to one immutable archive and approval. A newer clock
      // with the very same revisions only changes the "as of" timestamp.
      const previous = job.result?.page?.events;
      const unchanged = previous && previous.length === page.events.length && page.events.every((event, i) =>
        event.eventId === previous[i]?.eventId && event.revision === previous[i]?.revision
          && event.displayTimeMs === previous[i]?.displayTimeMs);
      job.result = { ...input, page: unchanged ? { ...page, events: previous } : page };
      job.retries = 0;
      if (job.latest.clock?.cursorMs !== input.clock?.cursorMs) defer(job, 100);
    } catch (cause) {
      if (signal.aborted) return;
      const error = extensionError(cause);
      job.result = { ...input, error };
      if (["TIMEOUT", "SERVICE_UNAVAILABLE", "BUSY", "REPLAY_CHANGED"].includes(error) && job.retries < 2)
        defer(job, 350 * ++job.retries);
      else if (error === "NO_COVERAGE" && job.latest.clock?.cursorMs !== input.clock?.cursorMs)
        defer(job, 100);
    } finally {
      job.running = false;
    }
    publish();
  }
  function update(active: CalendarRequest[]) {
    const requested = new Map(active.map(input => [sourceKey(input.source), input]));
    let changed = false;
    for (const [key, job] of jobs) {
      const next = requested.get(key);
      if (!next || !samePrefix(job.latest, next)) {
        job.controller.abort();
        clearTimeout(job.timer);
        jobs.delete(key);
        changed = true;
      }
    }
    if (changed) publish();
    for (const [key, next] of requested) {
      const job = jobs.get(key);
      if (job) {
        const moved = job.latest.clock?.cursorMs !== next.clock?.cursorMs;
        job.latest = next;
        // A moving cursor can enter a ledger. It must not continually retry
        // a rejected grant or a failed service after its retry budget runs out.
        if (moved && !job.running && !job.timer && (!job.result?.error || job.result.error === "NO_COVERAGE"))
          defer(job, 100);
      } else {
        const fresh = { latest: next, controller: new AbortController(), running: false, retries: 0 };
        jobs.set(key, fresh);
        void pump(fresh);
      }
    }
  }
  return {
    update, dispose: () => update([]),
    retry(key: string) {
      const job = jobs.get(key);
      if (!job?.result?.error || job.running) return;
      clearTimeout(job.timer);
      job.timer = undefined;
      job.retries = 0;
      delete job.result;
      publish();
      void pump(job);
    },
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    snapshot: () => snapshot,
  };
}

export function useCalendarPages(scope: string, active: CalendarRequest[]) {
  const owner = useMemo(() => { void scope; return calendarReader(); }, [scope]);
  const pages = useSyncExternalStore(owner.subscribe, owner.snapshot, owner.snapshot);
  useEffect(() => () => owner.dispose(), [owner]);
  useEffect(() => owner.update(active), [owner, active]);
  // A render can precede effect cleanup. Never show a future frame, even for one paint.
  const visible = useMemo(() => {
    const current = new Map<string, Result>();
    for (const input of active) {
      const key = sourceKey(input.source), page = pages.get(key);
      if (page && samePrefix(page, input)) current.set(key, page);
    }
    return current;
  }, [active, pages]);
  return { pages: visible, retry: owner.retry };
}
