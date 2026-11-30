import { useCallback, useLayoutEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";

/**
 * Desktop `chart.capture` returns the whole window. While a secret such as the AI MCP bearer
 * token is on screen, the main process refuses captures of this window: it is told before the
 * secret is rendered and told again only after a frame without it has been painted.
 */
let holders = 0;
let inheritedCleared = false;

// afterPaint waits two animation frames, so the frame without the secret has been committed,
// then this margin for the compositor to put it on screen.
const PAINT_MARGIN_MS = 250;
// After a reload Chromium can keep the previous page's last frame until the new page paints content.
const RELOAD_MARGIN_MS = 1000;

function report(shown: boolean): Promise<unknown> {
  const bridge = globalThis.window?.candlescopeDesktop;
  // A browser build has no window capture; a desktop shell without the guard cannot refuse one.
  if (!bridge) return Promise.resolve();
  if (!bridge.reportControlCaptureGuard) return Promise.reject(new Error("CAPTURE_GUARD_UNAVAILABLE"));
  return bridge.reportControlCaptureGuard(shown);
}

function afterPaint(marginMs: number, run: () => void): void {
  requestAnimationFrame(() => requestAnimationFrame(() => { setTimeout(run, marginMs); }));
}

function releaseOne(marginMs: number): void {
  afterPaint(marginMs, () => {
    holders -= 1;
    if (holders === 0) void report(false).catch(() => {});
  });
}

/** Resolves once captures of this window are refused. Call the release after the secret is unmounted. */
export async function holdCaptureGuard(): Promise<() => void> {
  holders += 1;
  try { await report(true); } catch (error) { releaseOne(0); throw error; }
  let released = false;
  return () => { if (!released) { released = true; releaseOne(PAINT_MARGIN_MS); } };
}

/**
 * Once per page: a window reloaded while it showed a secret keeps the main-process flag, so the
 * new page clears it after it has painted, unless it shows a secret of its own by then.
 */
export function clearInheritedCaptureGuard(): void {
  if (inheritedCleared || typeof requestAnimationFrame !== "function") return;
  inheritedCleared = true;
  holders += 1;
  releaseOne(RELOAD_MARGIN_MS);
}

/**
 * `useState(false)` for a secret that is rendered only while `shown` is true. Turning it on
 * waits for the capture guard; a failure leaves it hidden and calls `onError`.
 */
export function useCaptureGuardedReveal(onError?: () => void): [boolean, Dispatch<SetStateAction<boolean>>] {
  const [shown, setShown] = useState(false);
  // Changes with every request, so the release runs even when React batches a reveal and a hide into no change.
  const [requests, setRequests] = useState(0);
  const wanted = useRef(false);
  const generation = useRef(0);
  const holds = useRef<{ generation: number; release: () => void }[]>([]);
  const mounted = useRef(true);
  const errorHandler = useRef(onError);
  useLayoutEffect(() => { errorHandler.current = onError; });
  const setter = useCallback<Dispatch<SetStateAction<boolean>>>((next) => {
    const value = typeof next === "function" ? next(wanted.current) : next;
    if (value === wanted.current) return;
    wanted.current = value;
    const current = ++generation.current;
    setRequests((count) => count + 1);
    if (!value) { setShown(false); return; }
    holdCaptureGuard().then((release) => {
      if (!mounted.current) { release(); return; }
      holds.current.push({ generation: current, release });
      setRequests((count) => count + 1);
      if (generation.current === current) setShown(true);
    }, () => {
      if (generation.current !== current) return;
      wanted.current = false;
      if (mounted.current) errorHandler.current?.();
    });
  }, []);
  // In the commit itself: while the secret is in the DOM every hold stays; once it is not, only
  // a reveal still waiting to commit keeps its hold. Each release then waits for a painted frame.
  useLayoutEffect(() => {
    holds.current = holds.current.filter((hold) => {
      const keep = shown || (wanted.current && hold.generation === generation.current);
      if (!keep) hold.release();
      return keep;
    });
  }, [shown, requests]);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      for (const hold of holds.current) hold.release();
      holds.current = [];
    };
  }, []);
  return [shown, setter];
}
