import type { AxisTime } from "../../features/chart-representation/chartRepresentationTypes.js";
import test from "node:test";
import assert from "node:assert/strict";
import {
  createMainLegendCrosshairPublisher,
  createPaneCrosshairStore,
  createPaneCrosshairStoreLifecycle,
  type PaneCrosshairFrameScheduler,
  type PaneCrosshairStore,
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

interface StoreGeneration {
  store: PaneCrosshairStore;
  disposeCalls: number;
  activeSubscriptions: number;
}

test("legend teardown cannot enqueue another frame for a detached chart", () => {
  const frames = controlledScheduler();
  const closes: Array<number | null> = [];
  const legend = createMainLegendCrosshairPublisher((value) => closes.push(value?.close ?? null), frames.scheduler);
  const position = { time: 1, open: 1, high: 3, low: 1, close: 2, volume: null };
  const stopRehearsal = legend.activate();
  legend.publish(position);
  assert.equal(frames.pendingCount(), 1);
  stopRehearsal();
  legend.publish(null);
  assert.equal(frames.pendingCount(), 0);

  const stop = legend.activate();
  legend.publish(position);
  legend.publish({ ...position, close: 3 });
  assert.equal(frames.pendingCount(), 1);
  frames.flush();
  assert.deepEqual(closes, [3]);
  legend.publish({ ...position, close: 3 });
  frames.flush();
  assert.deepEqual(closes, [3]);
  legend.publish(null);
  frames.flush();
  assert.deepEqual(closes, [3, null]);
  legend.publish(position);
  frames.flush();
  // The main legend effect has cleaned up. Disposing the old chart then
  // resets the crosshair a second time, with no frame pending to cancel.
  stop();
  legend.publish(null);
  legend.publish(position);
  assert.equal(frames.pendingCount(), 0);
  frames.flush();
  assert.deepEqual(closes, [3, null, 2]);
});

test("legend changes remain synchronous without an animation scheduler", () => {
  const closes: Array<number | null> = [];
  const legend = createMainLegendCrosshairPublisher((value) => closes.push(value?.close ?? null), null);
  const stop = legend.activate();
  const position = { time: 1, open: 1, high: 3, low: 1, close: 2, volume: null };
  legend.publish(position);
  legend.publish({ ...position });
  legend.publish(null);
  stop();
  legend.publish(position);
  assert.deepEqual(closes, [2, null]);
});

test("SingleChartPanes crosshair lifecycle replaces the StrictMode rehearsal generation", () => {
  const frames = controlledScheduler();
  const generations: StoreGeneration[] = [];
  const lifecycle = createPaneCrosshairStoreLifecycle(() => {
    const store = createPaneCrosshairStore(frames.scheduler);
    const generation: StoreGeneration = {
      store,
      disposeCalls: 0,
      activeSubscriptions: 0,
    };
    generations.push(generation);
    return {
      getSnapshot: store.getSnapshot,
      publish: store.publish,
      clear: store.clear,
      subscribe: (listener) => {
        generation.activeSubscriptions += 1;
        const unsubscribe = store.subscribe(listener);
        return () => {
          generation.activeSubscriptions -= 1;
          unsubscribe();
        };
      },
      dispose: () => {
        generation.disposeCalls += 1;
        store.dispose();
      },
    };
  });
  const snapshots: Array<AxisTime | null> = [];
  const unsubscribe = lifecycle.store.subscribe(() => {
    snapshots.push(lifecycle.store.getSnapshot());
  });

  // First setup/cleanup is React StrictMode's development rehearsal.
  const cleanupRehearsal = lifecycle.activate();
  lifecycle.store.publish(101);
  assert.equal(frames.pendingCount(), 1);
  assert.equal(generations[0]?.activeSubscriptions, 1);

  cleanupRehearsal();
  assert.equal(generations[0]?.disposeCalls, 1);
  assert.equal(generations[0]?.activeSubscriptions, 0);
  assert.equal(frames.pendingCount(), 0);

  // The replay must own a fresh, live store instead of the disposed first one.
  const cleanupMounted = lifecycle.activate();
  assert.equal(generations.length, 2);
  assert.notEqual(generations[1]?.store, generations[0]?.store);
  assert.equal(generations[1]?.activeSubscriptions, 1);

  lifecycle.store.publish(202);
  frames.flush();
  assert.deepEqual(snapshots, [202]);
  assert.equal(lifecycle.store.getSnapshot(), 202);

  // A real production unmount cancels pending rAF work and detaches listeners.
  lifecycle.store.publish(303);
  assert.equal(frames.pendingCount(), 1);
  cleanupMounted();
  assert.equal(generations[1]?.disposeCalls, 1);
  assert.equal(generations[1]?.activeSubscriptions, 0);
  assert.equal(frames.pendingCount(), 0);
  frames.flush();
  assert.deepEqual(snapshots, [202]);

  // Effect cleanups are generation-bound and idempotent.
  cleanupRehearsal();
  assert.equal(generations[0]?.disposeCalls, 1);
  unsubscribe();
});
