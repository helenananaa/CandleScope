import assert from "node:assert/strict";
import test from "node:test";

import { parseReplayEvent } from "../replayParser.js";
import { TapeSnapshotDecoder } from "../replaySnapshotBars.js";
import { BASE_TIME_MS, replayBar, replayDigest, replayTradeSessionResponse } from "./fixtures.js";

function full(sequence: number, dropped = 0) {
  const snapshot = replayTradeSessionResponse().snapshot;
  snapshot.sequence = sequence;
  snapshot.revision = sequence;
  snapshot.status_reason = "tape_cohort_batch_complete";
  const builder = snapshot.components.bar_builder;
  const bars = Array.from({ length: 20 }, (_, i) => replayBar(BASE_TIME_MS - (19 - i - dropped) * 60_000));
  builder.bar_builder.closed_bars = bars;
  builder.bar_builder.closed_prefix_count = dropped;
  builder.bar_builder.closed_count = dropped + bars.length;
  builder.public_projection.closed_prefix_count = dropped;
  builder.public_projection.closed_count = dropped + bars.length;
  builder.public_projection.bars = [...bars, builder.public_projection.bars[1]!];
  return {
    type: "replay.snapshot", protocol: "replay.v1", session_id: snapshot.session_id,
    sequence, revision: snapshot.revision, state_hash: snapshot.state_hash,
    data_epoch: snapshot.data_epoch, virtual_time_ms: snapshot.cursor.virtual_time_ms,
    data: { reset: true, snapshot },
  };
}

function compact(sequence: number) {
  const event = full(sequence);
  const builder = event.data.snapshot.components.bar_builder;
  builder.bar_builder.closed_bars = [];
  builder.public_projection.bars = builder.public_projection.bars.slice(-1);
  return {
    encoding: "replay.tape-bars.v1",
    base_sequence: sequence - 1,
    base_state_hash: event.state_hash,
    event,
  };
}

test("compact tape reset is reconstructed before normal replay.v1 validation", () => {
  const decoder = new TapeSnapshotDecoder();
  const original = full(10);
  assert.deepEqual(parseReplayEvent(decoder.decode(original)), parseReplayEvent(full(10)));
  const packet = compact(11);
  const next = decoder.decode(packet);
  assert.deepEqual(next, full(11));
  assert.deepEqual(parseReplayEvent(next), parseReplayEvent(full(11)));
  assert.deepEqual(original, full(10));
  // A rolled window discards a prefix and adds the newly closed tail.
  const rolled = compact(12);
  const appending = full(12, 1);
  rolled.event = structuredClone(appending);
  const builder = rolled.event.data.snapshot.components.bar_builder;
  builder.bar_builder.closed_bars = builder.bar_builder.closed_bars.slice(-1);
  builder.public_projection.bars = builder.public_projection.bars.slice(-1);
  assert.deepEqual(decoder.decode(rolled), appending);
});

test("a socket cannot borrow a different session, time range or generation", () => {
  const decoder = new TapeSnapshotDecoder();
  decoder.decode(full(10));
  assert.throws(() => new TapeSnapshotDecoder().decode(compact(11)));
  const heartbeat = { type: "replay.status" };
  assert.equal(decoder.decode(heartbeat), heartbeat);
  assert.throws(() => decoder.decode(compact(11)));
  const changes: Array<(packet: ReturnType<typeof compact>) => void> = [
    packet => { packet.base_sequence -= 1; },
    packet => { packet.base_state_hash = replayDigest("0"); },
    packet => { packet.event.session_id = "different"; },
    packet => { packet.event.data_epoch = replayDigest("0"); },
    packet => { packet.event.sequence += 1; },
    packet => { packet.event.data.snapshot.status_reason = "seek_complete"; },
    packet => { packet.event.data.snapshot.components.bar_builder.bar_builder.closed_prefix_count = -1; },
    packet => { packet.event.data.snapshot.components.bar_builder.bar_builder.closed_count += 1; },
    packet => { packet.event.data.snapshot.components.bar_builder.public_projection.bars.push(replayBar()); },
  ];
  for (const change of changes) {
    decoder.decode(full(10));
    const message = compact(11);
    change(message);
    assert.throws(() => decoder.decode(message));
    assert.throws(() => decoder.decode(compact(11)));
  }
});

test("compressed messages still go through future-bar and payload checks", () => {
  const decoder = new TapeSnapshotDecoder();
  decoder.decode(full(10));
  const packet = compact(11);
  packet.event.data.snapshot.components.bar_builder.public_projection.bars = [replayBar(BASE_TIME_MS + 900_000)];
  assert.throws(() => parseReplayEvent(decoder.decode(packet)));
});
