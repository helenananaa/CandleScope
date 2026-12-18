import assert from "node:assert/strict";
import test from "node:test";

import type { WindowDelta } from "../../market-data/klineContracts.js";
import { SeriesWindowStore } from "../../market-data/window/seriesWindowStore.js";
import { parseReplayEvent } from "../replayParser.js";
import { replaceReplaySeriesFromSnapshot } from "../replaySeriesProjection.js";
import { TapeSnapshotDecoder } from "../replaySnapshotBars.js";
import type { ReplayDisplayBar, ReplaySessionSnapshot, ReplayTradeBarBuilderSnapshot } from "../replayTypes.js";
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

type TapeBars = { nested: readonly ReplayDisplayBar[]; projection: readonly ReplayDisplayBar[] };
function tapeBars(event: ReturnType<typeof parseReplayEvent>): TapeBars {
  const builder = (event.data as { snapshot: ReplaySessionSnapshot }).snapshot.components.bar_builder as ReplayTradeBarBuilderSnapshot;
  return { nested: builder.bar_builder.closed_bars, projection: builder.public_projection.bars };
}

test("closed bars carried between compact frames are checked once and parse to the same result", () => {
  const decoder = new TapeSnapshotDecoder();
  const first = parseReplayEvent(decoder.decode(full(10)), "$", decoder.displayBarCache);
  assert.deepEqual(first, parseReplayEvent(full(10)));
  const second = parseReplayEvent(decoder.decode(compact(11)), "$", decoder.displayBarCache);
  assert.deepEqual(second, parseReplayEvent(full(11)));
  const [a, b] = [tapeBars(first), tapeBars(second)];
  // One parsed object per carried closed bar, shared by both lists of a frame.
  assert.ok(b.nested.every((bar, i) => bar === a.nested[i] && bar === b.projection[i]));
  // The forming bar is new in every frame and never cached.
  assert.notEqual(b.projection.at(-1), a.projection.at(-1));
  assert.equal(b.projection.at(-1)!.is_closed, false);
  const rolled = compact(12);
  const appending = full(12, 1);
  rolled.event = structuredClone(appending);
  const builder = rolled.event.data.snapshot.components.bar_builder;
  builder.bar_builder.closed_bars = builder.bar_builder.closed_bars.slice(-1);
  builder.public_projection.bars = builder.public_projection.bars.slice(-1);
  const third = parseReplayEvent(decoder.decode(rolled), "$", decoder.displayBarCache);
  assert.deepEqual(third, parseReplayEvent(appending));
  const c = tapeBars(third);
  assert.ok(c.nested.slice(0, -1).every((bar, i) => bar === b.nested[i + 1]));
  assert.ok(!b.nested.includes(c.nested.at(-1)!));
});

test("carried closed bars still face the public-time scan and new bars the full check", () => {
  const decoder = new TapeSnapshotDecoder();
  parseReplayEvent(decoder.decode(full(10)), "$", decoder.displayBarCache);
  const rewound = compact(11);
  const time = BASE_TIME_MS - 5 * 60_000;
  rewound.event.virtual_time_ms = time;
  rewound.event.data.snapshot.cursor.virtual_time_ms = time;
  assert.throws(() => parseReplayEvent(decoder.decode(rewound), "$", decoder.displayBarCache),
    // Index 15 is a closed bar carried from frame 10, not the forming bar.
    /public_bars\[15\]: contains unrevealed bar time/);

  parseReplayEvent(decoder.decode(full(10)), "$", decoder.displayBarCache);
  const broken = compact(11);
  const appending = full(11, 1);
  broken.event = structuredClone(appending);
  const builder = broken.event.data.snapshot.components.bar_builder;
  const added = { ...builder.bar_builder.closed_bars.at(-1)!, component_count: 2 };
  builder.bar_builder.closed_bars = [added];
  builder.public_projection.bars = builder.public_projection.bars.slice(-1);
  assert.throws(() => parseReplayEvent(decoder.decode(broken), "$", decoder.displayBarCache),
    /component count exceeds expected count/);
});

test("only a decoded tape snapshot offers the connection's bar cache", () => {
  const decoder = new TapeSnapshotDecoder();
  assert.equal(decoder.displayBarCache, undefined);
  decoder.decode(full(10));
  const cache = decoder.displayBarCache;
  assert.notEqual(cache, undefined);
  decoder.decode({ type: "replay.status" });
  assert.equal(decoder.displayBarCache, undefined);
  decoder.decode(full(10));
  assert.equal(decoder.displayBarCache, cache);
  const bad = compact(11);
  bad.base_sequence -= 1;
  assert.throws(() => decoder.decode(bad));
  assert.equal(decoder.displayBarCache, undefined);
});

function tapeFrame(sequence: number, first: number, formingClose = "100.5") {
  const event = full(sequence);
  const builder = event.data.snapshot.components.bar_builder;
  const bars = Array.from({ length: 20 }, (_, i) => replayBar(BASE_TIME_MS - (40 - first - i) * 60_000));
  builder.bar_builder.closed_bars = bars;
  builder.bar_builder.closed_prefix_count = first;
  builder.bar_builder.closed_count = first + bars.length;
  builder.public_projection.closed_prefix_count = first;
  builder.public_projection.closed_count = first + bars.length;
  const forming = { ...builder.public_projection.bars.at(-1)!, close: formingClose };
  builder.public_projection.bars = [...bars, forming];
  return event;
}

function packed(event: ReturnType<typeof tapeFrame>, added: number) {
  const packet = { encoding: "replay.tape-bars.v1", base_sequence: event.sequence - 1,
    base_state_hash: event.state_hash, event: structuredClone(event) };
  const builder = packet.event.data.snapshot.components.bar_builder;
  builder.bar_builder.closed_bars = added ? builder.bar_builder.closed_bars.slice(-added) : [];
  builder.public_projection.bars = builder.public_projection.bars.slice(-1);
  return packet;
}

test("a series fed carried closed bars ends with the same rows as one fed fresh frames", () => {
  const decoder = new TapeSnapshotDecoder();
  const live = new SeriesWindowStore();
  const deltas: WindowDelta[] = [];
  live.subscribe(delta => { deltas.push(delta); });
  const plain = [tapeFrame(10, 0), tapeFrame(11, 0, "100.75"), tapeFrame(12, 1), tapeFrame(13, 3, "101")];
  const packets = [plain[0], packed(plain[1]!, 0), packed(plain[2]!, 1), packed(plain[3]!, 2)];
  for (const [index, packet] of packets.entries()) {
    const event = parseReplayEvent(decoder.decode(packet), "$", decoder.displayBarCache);
    replaceReplaySeriesFromSnapshot(live, (event.data as { snapshot: ReplaySessionSnapshot }).snapshot,
      { preserveRevealedPrefix: index > 0 });
    const fresh = new SeriesWindowStore();
    replaceReplaySeriesFromSnapshot(fresh, (parseReplayEvent(structuredClone(plain[index])).data as { snapshot: ReplaySessionSnapshot }).snapshot);
    assert.deepEqual(live.snapshot(), fresh.snapshot());
    assert.equal(live.barCount, 21);
  }
  assert.deepEqual(deltas.map(delta => [delta.type, delta.preserveRevealedPrefix]),
    [["replace", false], ["replace", true], ["replace", true], ["replace", true]]);
  assert.equal(live.last()?.close, 101);
});
