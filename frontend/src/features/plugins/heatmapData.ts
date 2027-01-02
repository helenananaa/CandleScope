import { extensionError, readExtension } from "./extensionCatalog.js";
import { PluginPlatformApiError } from "./pluginPlatformApi.js";
import type { HeatPanel } from "./presentationCatalog.js";

export type HeatCell = {
  asset: string; value: number | null; state: "value" | "missing" | "unreleased" | "expired";
  observedAtMs: number; eventTimeMs: number | null; asOfMs: number;
};
export type CellResult = HeatCell | { asset: string; error: string };
type Reader = (panel: HeatPanel, asset: string, signal: AbortSignal) => Promise<HeatCell>;

function invalid(): never {
  throw new PluginPlatformApiError("Invalid heatmap cell", 409, "INVALID_DATA");
}

const time = (v: unknown): v is number =>
  typeof v === "number" && Number.isSafeInteger(v) && v >= 0 && v <= 8640000000000000;

export const readHeatCell: Reader = async (panel, asset, signal) => {
  const source = panel.source;
  const binding = source.configuration.bindings.find(row => row.asset === asset);
  if (!binding || !panel.assets.includes(asset)) return invalid();
  const { exchange, marketType, symbol } = binding;
  const raw = await readExtension(source, { market: { exchange, marketType, symbol }, panelId: panel.id }, signal);
  const { state, value, observedAtMs, eventTimeMs, asOfMs } = raw;
  if (raw.panelId !== panel.id || raw.asset !== asset || !time(observedAtMs) || !time(asOfMs) || observedAtMs > asOfMs
    || (state === "unreleased" ? eventTimeMs !== null : !time(eventTimeMs) || eventTimeMs > asOfMs)
    || (time(eventTimeMs) && ((state === "expired") !== (asOfMs - eventTimeMs >= panel.maxAgeMs)))
    || (state === "value" ? !Number.isFinite(value)
      : value !== null || (state !== "expired" && state !== "unreleased" && state !== "missing"))) return invalid();
  return { asset, value, state, observedAtMs, asOfMs, eventTimeMs } as HeatCell;
};

type Waiting = { start(): void; abort(): void };
const SOURCE_FAILURES = new Set(["RATE_LIMITED", "AUTH_REFUSED", "CREDENTIAL_MISSING", "ACTIVATION_CHANGED"]);

/** Three requests per renderer across charts. Two workers per panel leave room
 * for another panel; the backend still owns cross-window quotas and deduplication. */
export function createHeatPool(read: Reader = readHeatCell) {
  const queue = new Set<Waiting>();
  let running = 0;
  function next() {
    for (const item of queue) {
      if (running >= 3) break;
      item.start();
    }
  }
  function one(panel: HeatPanel, asset: string, signal: AbortSignal): Promise<CellResult | undefined> {
    return new Promise(resolve => {
      if (signal.aborted) return resolve(undefined);
      if (queue.size >= 48) return resolve({ asset, error: "BUSY" });
      const item = {
        start() {
          queue.delete(item);
          signal.removeEventListener("abort", item.abort);
          running++;
          void Promise.resolve().then(() => signal.aborted ? undefined : read(panel, asset, signal))
            .then(resolve, err => resolve({ asset, error: extensionError(err) }))
            .finally(() => { running--; next(); });
        },
        abort() { queue.delete(item); resolve(undefined); },
      };
      signal.addEventListener("abort", item.abort, { once: true });
      queue.add(item);
      next();
    });
  }
  return async (panel: HeatPanel, signal: AbortSignal, publish: (result: CellResult) => void) => {
    let index = 0;
    const stopped = new AbortController();
    const batch = AbortSignal.any([signal, stopped.signal]);
    const received = new Set<string>();
    async function worker() {
      while (!batch.aborted && index < panel.assets.length) {
        const asset = panel.assets[index++];
        if (asset === undefined) return;
        const value = await one(panel, asset, batch);
        if (!value || batch.aborted) return;
        received.add(asset);
        publish(value);
        if ("error" in value && SOURCE_FAILURES.has(value.error)) {
          // Stop only this panel's requests. The host may have other waiters on the same source.
          stopped.abort();
          for (const pending of panel.assets) {
            if (!signal.aborted && !received.has(pending)) publish({ asset: pending, error: value.error });
          }
          return;
        }
      }
    }
    await Promise.all([worker(), worker()]);
  };
}

const shared = createHeatPool();
export type HeatSnapshot = { cells: Map<string, CellResult>; busy: boolean; following: boolean };

/** An explicit refresh reads a snapshot. Repeating it is opt-in and never overlaps.
 * Repeated failures stop automatic work until the user requests another read. */
export function watchHeatmap(panel: HeatPanel, publish: (snapshot: HeatSnapshot) => void, run = shared) {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let busy = false, following = false, failures = 0;
  let cells = new Map<string, CellResult>();
  const send = () => publish({ cells: new Map(cells), busy, following });
  function schedule() {
    clearTimeout(timer);
    if (following && !busy && !controller.signal.aborted)
      timer = setTimeout(() => void refresh(), panel.source.configuration.cacheTtlSeconds * 1000);
  }
  async function refresh() {
    if (controller.signal.aborted || busy) return;
    clearTimeout(timer);
    cells = new Map();
    busy = true;
    send();
    try {
      await run(panel, controller.signal, reading => {
        if (controller.signal.aborted) return;
        cells.set(reading.asset, reading);
        send();
      });
    } finally {
      busy = false;
      if (!controller.signal.aborted) {
        const errors = [...cells.values()].flatMap(c => "error" in c ? [c.error] : []);
        failures = errors.length ? failures + 1 : 0;
        if (failures >= 3 || errors.some(code => !["BUSY", "TIMEOUT", "SERVICE_UNAVAILABLE"].includes(code)))
          following = false;
        send();
        schedule();
      }
    }
  }
  return {
    refresh,
    follow(on: boolean) {
      if (controller.signal.aborted) return;
      following = on;
      failures = 0;
      if (on && !cells.size && !busy) void refresh();
      else { schedule(); send(); }
    },
    dispose() { clearTimeout(timer); controller.abort(); },
  };
}
