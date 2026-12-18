import assert from "node:assert/strict";
import test from "node:test";

import type { WindowDelta } from "../../market-data/klineContracts.js";
import { parseReplayEvent, parseReplaySessionResponse } from "../replayParser.js";
import { ReplayStore } from "../replayStore.js";
import type { ReplayStoreScheduler } from "../replayStore.js";
import {
  BASE_TIME_MS,
  replayDeltaEvent,
  replayEndedEvent,
  replayFill,
  replayBar,
  replayFinalStateEvent,
  replaySessionResponse,
  replayTradeDeltaEvent,
  replayTradeSessionResponse,
} from "./fixtures.js";

class FakeScheduler implements ReplayStoreScheduler {
  private nextId = 1;
  readonly tasks = new Map<number, () => void>();

  setTimeout(callback: () => void): ReturnType<typeof setTimeout> {
    const id = this.nextId;
    this.nextId += 1;
    this.tasks.set(id, callback);
    return id as unknown as ReturnType<typeof setTimeout>;
  }

  clearTimeout(handle: ReturnType<typeof setTimeout>): void {
    this.tasks.delete(handle as unknown as number);
  }

  flushAll(): void {
    const callbacks = [...this.tasks.values()];
    this.tasks.clear();
    for (const callback of callbacks) callback();
  }
}

test("ReplayStore owns read models while SeriesWindowStore remains bar truth", () => {
  const scheduler = new FakeScheduler();
  const store = new ReplayStore({ scheduler });
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  const snapshot = parseReplaySessionResponse(replaySessionResponse()).snapshot;
  assert.equal(store.applyAtomicSnapshot(1, snapshot), true);
  assert.equal(store.seriesStore.barCount, 1);
  assert.equal(store.getSnapshot().sessionConfig?.symbol, "BTCUSDT");
  assert.equal(store.getSnapshot().account?.equity, "10000");
});

test("atomic snapshots label only same-dataset monotonic resets for revealed-prefix retention", () => {
  const store = new ReplayStore();
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse({
    sourceSequence: 1,
    virtualTimeMs: BASE_TIME_MS + 60_000,
  })).snapshot);
  const flags: unknown[] = [];
  const unsubscribe = store.seriesStore.subscribe((delta) => {
    flags.push(delta.preserveRevealedPrefix);
  });

  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse({
    sourceSequence: 2,
    virtualTimeMs: BASE_TIME_MS + 120_000,
  })).snapshot);
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse({
    sourceSequence: 1,
    virtualTimeMs: BASE_TIME_MS + 60_000,
  })).snapshot);
  unsubscribe();

  assert.deepEqual(flags, [true, false]);
});

test("100x-style deltas update chart immediately but ordinary UI at most once per frame", () => {
  const scheduler = new FakeScheduler();
  const store = new ReplayStore({ scheduler });
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse()).snapshot);
  const flushesBefore = store.getSnapshot().uiFlushCount;
  for (let index = 1; index <= 100; index += 1) {
    const event = parseReplayEvent(replayDeltaEvent({
      sequence: index,
      sourceSequence: index,
      openTimeMs: BASE_TIME_MS + index * 60_000,
    }));
    assert.equal(store.applyEvent(1, event), true);
  }
  assert.equal(store.seriesStore.barCount, 101);
  assert.equal(store.getSnapshot().uiFlushCount, flushesBefore);
  assert.equal(scheduler.tasks.size, 1);
  scheduler.flushAll();
  assert.equal(store.getSnapshot().uiFlushCount, flushesBefore + 1);
});

test("aggregate-trade tape updates every chart tick while ordinary UI remains frame-bounded", () => {
  const scheduler = new FakeScheduler();
  const store = new ReplayStore({ scheduler });
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replayTradeSessionResponse()).snapshot);
  const flushesBefore = store.getSnapshot().uiFlushCount;
  for (let index = 1; index <= 100; index += 1) {
    const event = parseReplayEvent(replayTradeDeltaEvent({
      sequence: index,
      sourceSequence: index + 1,
    }));
    assert.equal(store.applyEvent(1, event), true);
  }
  assert.equal(store.seriesStore.barCount, 2);
  assert.equal(store.getSnapshot().uiFlushCount, flushesBefore);
  assert.equal(scheduler.tasks.size, 1);
  scheduler.flushAll();
  assert.equal(store.getSnapshot().uiFlushCount, flushesBefore + 1);
});

test("fills and paused state flush immediately", () => {
  const scheduler = new FakeScheduler();
  const store = new ReplayStore({ scheduler });
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse()).snapshot);
  const before = store.getSnapshot().uiFlushCount;
  const event = parseReplayEvent(replayDeltaEvent({
    fills: [replayFill(BASE_TIME_MS + 119_999)],
  }));
  store.applyEvent(1, event);
  assert.equal(store.getSnapshot().fills.length, 1);
  assert.equal(store.getSnapshot().uiFlushCount, before + 1);
  assert.equal(scheduler.tasks.size, 0);
});

test("compact final-state atomically replaces the retained series and account authority", () => {
  const store = new ReplayStore();
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse()).snapshot);
  const event = parseReplayEvent(replayFinalStateEvent({ state: "ENDED" }));
  assert.equal(store.applyEvent(1, event), true);
  const snapshot = store.getSnapshot();
  assert.equal(store.seriesStore.barCount, 3);
  assert.equal(snapshot.lastPrice?.close, 102);
  assert.equal(snapshot.sourceSequence, 2);
  assert.equal(snapshot.sequence, 1);
  assert.equal(snapshot.state, "ENDED");
  assert.equal(snapshot.cursorAtEnd, true);
  assert.equal(snapshot.controllerClientId, null);
});

test("a closed-bar tail snapshot sets the history target until authority resets", () => {
  const store = new ReplayStore();
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse()).snapshot);
  assert.equal(store.getSnapshot().historyTargetBars, 0);
  const response = replaySessionResponse();
  Object.assign(response.snapshot.components.bar_builder, {
    schema_version: "replay-bar-builder-state.v2", closed_count: 500, closed_prefix_count: 499,
  });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(response).snapshot);
  assert.equal(store.getSnapshot().historyTargetBars, 500);
  store.beginGeneration(2, { resetAuthoritativeState: true, connectionState: "connecting" });
  assert.equal(store.getSnapshot().historyTargetBars, 0);
});

test("a final state after a closed-bar tail keeps the window's older rows and raises the target", () => {
  const tailSnapshot = (maxClosedBars: number) => {
    const response = replaySessionResponse();
    Object.assign(response.snapshot.components.bar_builder, {
      schema_version: "replay-bar-builder-state.v2", max_closed_bars: maxClosedBars,
      closed_count: 200, closed_prefix_count: 198,
      closed_bars: [replayBar(BASE_TIME_MS - 60_000, "99"), replayBar(BASE_TIME_MS, "100")],
    });
    return parseReplaySessionResponse(response).snapshot;
  };
  const run = (maxClosedBars: number, retainedFrom: number) => {
    const store = new ReplayStore();
    store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
    store.applyAtomicSnapshot(1, tailSnapshot(maxClosedBars));
    assert.equal(store.getSnapshot().historyTargetBars, Math.min(200, maxClosedBars));
    assert.equal(store.applyEvent(1, parseReplayEvent(replayFinalStateEvent({ retainedFrom }))), true);
    return store;
  };
  // The step's anchor is the newest row the store holds. The frame replaces
  // from it and retains from the checkpoint tail, after the row before it.
  const store = run(2_048, 0);
  assert.deepEqual(store.seriesStore.snapshot().map(row => row.close), [99, 100, 101, 102]);
  // 198 rows the snapshot left out plus the 4 the execution store holds.
  assert.equal(store.getSnapshot().historyTargetBars, 202);
  // The server window bounds what the store keeps.
  const bounded = run(3, 0);
  assert.deepEqual(bounded.seriesStore.snapshot().map(row => row.close), [100, 101, 102]);
  assert.equal(bounded.getSnapshot().historyTargetBars, 3);
  // A frame that opens right after the newest closed row continues it.
  const next = run(2_048, 1);
  assert.deepEqual(next.seriesStore.snapshot().map(row => row.close), [99, 100, 101, 102]);
  // A frame that starts later left the server window behind (a 16-bar
  // multi-market transport tail does this). Older rows could leave revealed
  // bars missing in between, so the series is replaced as before.
  const jumped = run(2_048, 2);
  assert.deepEqual(jumped.seriesStore.snapshot().map(row => row.close), [102]);
  assert.equal(jumped.historyResets, 1);
});

test("a forward closed-bar tail snapshot that starts after the series replaces it and its history", () => {
  const snapshot = (
    minutes: readonly number[], sourceSequence: number, schemaVersion = "replay-bar-builder-state.v2",
  ) => {
    const last = minutes.at(-1)!;
    const response = replaySessionResponse({ sourceSequence, virtualTimeMs: BASE_TIME_MS + (last + 1) * 60_000 - 1 });
    Object.assign(response.snapshot.components.bar_builder, {
      schema_version: schemaVersion, max_closed_bars: 2_048,
      closed_count: 300 + last, closed_prefix_count: 300 + last - minutes.length,
      closed_bars: minutes.map(minute => replayBar(BASE_TIME_MS + minute * 60_000, String(100 + minute))),
    });
    response.snapshot.cursor.last_base_bar_open_ms = BASE_TIME_MS + last * 60_000;
    return parseReplaySessionResponse(response).snapshot;
  };
  const apply = (store: ReplayStore, next: ReturnType<typeof snapshot>) => {
    const deltas: WindowDelta[] = [];
    const unsubscribe = store.seriesStore.subscribe(delta => { deltas.push(delta); });
    store.applyAtomicSnapshot(1, next);
    unsubscribe();
    return deltas.at(-1)!;
  };
  const opened = () => {
    const store = new ReplayStore();
    store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
    store.applyAtomicSnapshot(1, snapshot([0, 1, 2], 1));
    return store;
  };
  // The tail overlaps the newest row: the series continues, viewers keep theirs.
  const continued = opened();
  const overlap = apply(continued, snapshot([2, 3, 4], 2));
  assert.equal(overlap.preserveRevealedPrefix, true);
  assert.equal(overlap.replayHistoryReset, undefined);
  assert.equal(continued.historyResets, 0);
  // A tail that opens right after the newest closed row leaves no gap.
  const next = apply(opened(), snapshot([3, 4, 5], 2));
  assert.equal(next.preserveRevealedPrefix, true);
  assert.equal(next.replayHistoryReset, undefined);
  // A long step: minutes 3..19 are in neither the series nor the tail.
  // Chart cells read the count when they next rebuild.
  const jumped = opened();
  const reset = apply(jumped, snapshot([20, 21, 22], 2));
  assert.equal(reset.preserveRevealedPrefix, false);
  assert.equal(reset.replayHistoryReset, true);
  assert.equal(jumped.historyResets, 1);
  assert.deepEqual(jumped.seriesStore.snapshot().map(row => row.close), [120, 121, 122]);
  // A whole-window (v1) snapshot keeps the earlier behaviour.
  const whole = apply(opened(), snapshot([20, 21, 22], 2, "replay-bar-builder-state.v1"));
  assert.equal(whole.preserveRevealedPrefix, true);
  assert.equal(whole.replayHistoryReset, undefined);
});

test("a non-convergent compact suffix changes neither store authority nor chart", () => {
  const store = new ReplayStore();
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse()).snapshot);
  const malformed = structuredClone(replayFinalStateEvent());
  malformed.data.projection.series.retained_count = 4;
  const event = parseReplayEvent(malformed);
  assert.throws(() => store.applyEvent(1, event), /does not converge/);
  assert.equal(store.getSnapshot().sourceSequence, 0);
  assert.equal(store.getSnapshot().sequence, 0);
  assert.equal(store.seriesStore.barCount, 1);
});

test("an HTTP journal refresh merges without dropping newer WebSocket entries", () => {
  const store = new ReplayStore();
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse()).snapshot);
  store.applyEvent(1, parseReplayEvent({
    type: "replay.journal",
    protocol: "replay.v1",
    session_id: "session-0001",
    sequence: 1,
    revision: 1,
    virtual_time_ms: BASE_TIME_MS,
    state_hash: `sha256:${"5".repeat(64)}`,
    data_epoch: `sha256:${"c".repeat(64)}`,
    data: { entry_id: "ws-note", virtual_time_ms: BASE_TIME_MS, text: "stream truth" },
  }));

  assert.equal(store.replaceJournal(1, [
    { entry_id: "http-note", virtual_time_ms: BASE_TIME_MS, text: "HTTP history" },
    { entry_id: "ws-note", virtual_time_ms: BASE_TIME_MS, text: "stale copy" },
  ]), true);
  assert.deepEqual(store.getSnapshot().journal, [
    { entry_id: "http-note", virtual_time_ms: BASE_TIME_MS, text: "HTTP history" },
    { entry_id: "ws-note", virtual_time_ms: BASE_TIME_MS, text: "stream truth" },
  ]);
});

test("ended event releases stale local controller ownership immediately", () => {
  const store = new ReplayStore();
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse({
    controllerClientId: "browser-0001",
  })).snapshot);
  assert.equal(store.getSnapshot().controllerClientId, "browser-0001");
  store.applyEvent(1, parseReplayEvent(replayEndedEvent()));
  assert.equal(store.getSnapshot().state, "ENDED");
  assert.equal(store.getSnapshot().controllerClientId, null);
});

test("generation reset clears transient state and rejects late callbacks", () => {
  const store = new ReplayStore();
  store.beginGeneration(1, { resetAuthoritativeState: true, connectionState: "connecting" });
  store.applyAtomicSnapshot(1, parseReplaySessionResponse(replaySessionResponse()).snapshot);
  store.setCrosshairData({ close: 100 });
  store.markVisibleRangePending();
  store.addIndicatorRequest(7);
  store.beginGeneration(2, { resetAuthoritativeState: false, connectionState: "reconnecting" });
  assert.deepEqual(store.transientDiagnostics(), {
    crosshairPresent: false,
    visibleRangePending: false,
    indicatorRequestCount: 0,
    transientRevision: 2,
  });
  assert.equal(store.applyEvent(1, parseReplayEvent(replayDeltaEvent())), false);
  assert.equal(store.seriesStore.barCount, 1);
});
