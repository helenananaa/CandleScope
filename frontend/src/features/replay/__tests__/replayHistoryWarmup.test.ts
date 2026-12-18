import assert from "node:assert/strict";
import test from "node:test";
import { replayHistoryNeedsWarmup, replayHistoryWarmupTarget, replaySnapshotHistoryTarget } from "../replayHistoryWarmup.js";
import { parseReplaySessionResponse } from "../replayParser.js";
import { replaySessionResponse, replayTradeSessionResponse } from "./fixtures.js";

test("small remote pages keep warming visible studies until their output window is present", () => {
  const target = replayHistoryWarmupTarget([{ id: "sma", engineName: "SMA", params: { period: 20 } }]);
  assert.equal(target, 20);
  const idle = { targetBars: target, hasMore: true, loading: false, error: null, rightTruncated: false };
  assert.deepEqual([6, 11, 16, 21].map(barCount => replayHistoryNeedsWarmup({ ...idle, barCount })),
    [true, true, true, false]);
  assert.equal(replayHistoryNeedsWarmup({ ...idle, barCount: 6, loading: true }), false);
  assert.equal(replayHistoryNeedsWarmup({ ...idle, barCount: 6, hasMore: false }), false);
  assert.equal(replayHistoryNeedsWarmup({ ...idle, barCount: 6, error: "download failed" }), false);
  assert.equal(replayHistoryNeedsWarmup({ ...idle, barCount: 6, rightTruncated: true }), false);
});

test("warmup uses existing recursive and script estimates, ignores hidden studies and is bounded", () => {
  assert.equal(replayHistoryWarmupTarget([]), 0);
  assert.equal(replayHistoryWarmupTarget([{ id: "ma", engineName: "SMA", visible: false }]), 0);
  assert.equal(replayHistoryWarmupTarget([{ id: "ema", engineName: "EMA", params: { period: 20 } }]), 101);
  assert.equal(replayHistoryWarmupTarget([{ id: "pine", engineName: "PINE" }]), 201);
  assert.equal(replayHistoryWarmupTarget([{ id: "pine", engineName: "PINE", params: { warmup: 30 } }]), 31);
  assert.equal(replayHistoryWarmupTarget([{ id: "ma", engineName: "SMA", params: { period: 1e9 } }]), 2000);
});

test("a closed-bar tail snapshot asks history for the window the snapshot no longer carries", () => {
  const builder = (fields: Record<string, unknown>) => {
    const response = replaySessionResponse();
    Object.assign(response.snapshot.components.bar_builder, fields);
    return parseReplaySessionResponse(response).snapshot.components.bar_builder;
  };
  const tail = { schema_version: "replay-bar-builder-state.v2", closed_count: 5_000, closed_prefix_count: 4_936 };
  // Right after the snapshot the execution store holds its 64 closed bars and the forming one.
  assert.equal(replaySnapshotHistoryTarget(builder({ ...tail, max_closed_bars: 3_000 }), 65), 3_000);
  assert.equal(replaySnapshotHistoryTarget(builder({ ...tail, max_closed_bars: 20_000 }), 65), 5_001);
  assert.equal(replaySnapshotHistoryTarget(builder({ ...tail, closed_count: 50_000, closed_prefix_count: 49_936, max_closed_bars: 20_000 }), 65), 10_000);
  // Later frames add rows to that store. The window still bounds the target.
  const early = builder({ ...tail, closed_count: 200, closed_prefix_count: 136, max_closed_bars: 2_048 });
  assert.equal(replaySnapshotHistoryTarget(early, 65), 201);
  assert.equal(replaySnapshotHistoryTarget(early, 1_065), 1_201);
  assert.equal(replaySnapshotHistoryTarget(early, 2_049), 2_048);
  // Every bar is still in the snapshot.
  assert.equal(replaySnapshotHistoryTarget(builder({ ...tail, closed_count: 40, closed_prefix_count: 0 }), 41), 0);
  // v1 snapshots carry the whole window, and tape builders their own projection.
  assert.equal(replaySnapshotHistoryTarget(builder({ ...tail, schema_version: "replay-bar-builder-state.v1" }), 65), 0);
  assert.equal(replaySnapshotHistoryTarget(
    parseReplaySessionResponse(replayTradeSessionResponse()).snapshot.components.bar_builder, 65), 0);
});
