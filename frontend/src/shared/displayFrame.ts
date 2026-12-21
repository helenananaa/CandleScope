export const DISPLAY_DEADLINE_MS = 250;

export interface DisplayFrameClock<Handle> {
  request(callback: () => void): Handle;
  cancel(handle: Handle): void;
}

/** Race one scheduled paint against a deadline. Visible desktop windows can
 * stop receiving animation frames while still receiving live data. Never poll,
 * and ignore a late callback even if the host has already queued it. */
export function scheduleDisplayFrame<Handle>(
  clock: DisplayFrameClock<Handle>,
  publish: () => void,
): (() => void) | null {
  let active = true;
  const timeout = setTimeout(() => {
    if (!active || (typeof document !== "undefined" && document.visibilityState === "hidden")) return;
    active = false;
    clock.cancel(handle);
    publish();
  }, DISPLAY_DEADLINE_MS);
  const handle = clock.request(() => {
    if (!active) return;
    active = false;
    clearTimeout(timeout);
    publish();
  });
  if (!active) return null; // Synchronous scheduler.
  return () => {
    if (!active) return;
    active = false;
    clearTimeout(timeout);
    clock.cancel(handle);
  };
}
