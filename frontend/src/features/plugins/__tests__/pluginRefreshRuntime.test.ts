import assert from "node:assert/strict";
import test from "node:test";

import { createDeferredAbortableTask } from "../pluginRefreshRuntime.js";

test("deferred bootstrap cancels the StrictMode rehearsal before it starts HTTP", async () => {
  let scheduled: (() => void) | null = null;
  let calls = 0;
  let clears = 0;
  const timers = {
    setTimeout(callback: () => void) {
      scheduled = callback;
      return 1 as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimeout() {
      clears += 1;
      scheduled = null;
    },
  };

  const rehearsal = createDeferredAbortableTask(async () => {
    calls += 1;
  }, { timers });
  rehearsal.start();
  rehearsal.stop();
  assert.equal(calls, 0);
  assert.equal(clears, 1);
  assert.equal(scheduled, null);

  const committed = createDeferredAbortableTask(async () => {
    calls += 1;
  }, { timers });
  committed.start();
  assert.equal(typeof scheduled, "function");
  const run = scheduled as unknown as () => void;
  scheduled = null;
  run();
  await Promise.resolve();
  assert.equal(calls, 1);
  committed.stop();
});

test("deferred bootstrap aborts an in-flight request group on cleanup", async () => {
  let scheduled: (() => void) | null = null;
  const observed: { signal?: AbortSignal } = {};
  let release!: () => void;
  const timers = {
    setTimeout(callback: () => void) {
      scheduled = callback;
      return 1 as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimeout() {
      scheduled = null;
    },
  };
  const task = createDeferredAbortableTask(
    (signal) => new Promise<void>((resolve) => {
      observed.signal = signal;
      release = resolve;
    }),
    { timers },
  );

  task.start();
  const run = scheduled as unknown as () => void;
  scheduled = null;
  run();
  await Promise.resolve();
  const observedSignal = observed.signal;
  assert.ok(observedSignal);
  task.stop();
  assert.equal(observedSignal.aborted, true);
  release();
  await Promise.resolve();
});
