import type { AxisTime } from "../../features/chart-representation/chartRepresentationTypes.js";
import test from "node:test";
import assert from "node:assert/strict";
import {
  createPaneCrosshairStore,
  type PaneCrosshairFrameScheduler,
} from "../paneCrosshairStore.js";

function controlledScheduler() {
  let nextId = 1;
  const callbacks = new Map<number, () => void>();
  const scheduler: PaneCrosshairFrameScheduler = {
    request(callback) {
      const id = nextId;
      nextId += 1;
      callbacks.set(id, callback);
      return id;
    },
    cancel(id) {
      callbacks.delete(id);
    },
  };
  return {
    scheduler,
    flush() {
      const pending = [...callbacks.values()];
      callbacks.clear();
      for (const callback of pending) callback();
    },
    pendingCount: () => callbacks.size,
  };
}

test("pane crosshair store publishes only the latest value once per frame", () => {
  const frames = controlledScheduler();
  const store = createPaneCrosshairStore(frames.scheduler);
  const snapshots: Array<AxisTime | null> = [];
  store.subscribe(() => snapshots.push(store.getSnapshot()));

  store.publish(10);
  store.publish(20);
  store.publish(30);

  assert.equal(frames.pendingCount(), 1);
  assert.equal(store.getSnapshot(), null);
  frames.flush();
  assert.deepEqual(snapshots, [30]);
  assert.equal(store.getSnapshot(), 30);
});

test("pane crosshair store skips duplicate values and clears synchronously", () => {
  const frames = controlledScheduler();
  const store = createPaneCrosshairStore(frames.scheduler);
  let notifications = 0;
  store.subscribe(() => { notifications += 1; });

  store.publish(10);
  frames.flush();
  store.publish(10);
  assert.equal(frames.pendingCount(), 0);
  store.publish(20);
  store.clear();

  assert.equal(frames.pendingCount(), 0);
  assert.equal(store.getSnapshot(), null);
  assert.equal(notifications, 2);
});

test("main legend publishes axis and corrected volume atomically, including same-time bricks", () => {
  const frames = controlledScheduler();
  const store = createPaneCrosshairStore(frames.scheduler);
  const first = { order: 1, sourceTime: 60, sourceOrdinal: 0 };
  const second = { order: 2, sourceTime: 60, sourceOrdinal: 1 };
  const value = { time: 60, open: 10, low: 9, high: 12, close: 11, volume: 20 };
  const seen: unknown[] = [];
  store.subscribe(() => {
    const legend = store.getLegendSnapshot();
    assert.equal(legend?.time ?? null, store.getSnapshot());
    seen.push(legend);
  });
  store.publish(first, { ...value, volume: null });
  store.publish(second, value);
  frames.flush();
  store.publish(second, { ...value });
  assert.equal(frames.pendingCount(), 0);
  store.publish(second, { ...value, volume: 21 });
  frames.flush();
  store.publish(first, { ...value, volume: null });
  frames.flush();
  store.publish(second, value);
  store.clear();
  frames.flush();
  assert.deepEqual(seen, [
    { time: second, value }, { time: second, value: { ...value, volume: 21 } },
    { time: first, value: { ...value, volume: null } }, null,
  ]);
});
