export const PLUGIN_CATALOG_REVALIDATE_MS = 60_000;

export interface DeferredAbortableTask {
  start(): void;
  stop(): void;
}

interface DeferredTaskTimers {
  setTimeout(
    callback: () => void,
    delayMs: number,
  ): ReturnType<typeof setTimeout>;
  clearTimeout(timer: ReturnType<typeof setTimeout>): void;
}

interface DeferredAbortableTaskOptions {
  delayMs?: number;
  timers?: DeferredTaskTimers;
  onError?: (error: unknown) => void;
}

const DEFAULT_TIMERS: DeferredTaskTimers = {
  setTimeout: (callback, delayMs) => setTimeout(callback, delayMs),
  clearTimeout: (timer) => clearTimeout(timer),
};

/**
 * Defers bootstrap by one task so React StrictMode can tear down its rehearsal
 * effect before any HTTP request starts. Once running, cleanup aborts the
 * complete bootstrap request group.
 */
export function createDeferredAbortableTask(
  task: (signal: AbortSignal) => Promise<void>,
  options: DeferredAbortableTaskOptions = {},
): DeferredAbortableTask {
  const delayMs = options.delayMs ?? 0;
  if (!Number.isSafeInteger(delayMs) || delayMs < 0) {
    throw new Error("deferred task delay must be a non-negative integer");
  }
  const timers = options.timers ?? DEFAULT_TIMERS;
  const onError = options.onError ?? (() => undefined);
  let timer: ReturnType<typeof setTimeout> | null = null;
  let controller: AbortController | null = null;
  let started = false;
  let stopped = false;

  return {
    start() {
      if (started || stopped) return;
      started = true;
      timer = timers.setTimeout(() => {
        timer = null;
        if (stopped) return;
        const current = new AbortController();
        controller = current;
        void task(current.signal)
          .catch(onError)
          .finally(() => {
            if (controller === current) controller = null;
          });
      }, delayMs);
    },
    stop() {
      if (stopped) return;
      stopped = true;
      if (timer !== null) {
        timers.clearTimeout(timer);
        timer = null;
      }
      controller?.abort();
      controller = null;
    },
  };
}
