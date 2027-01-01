import assert from "node:assert/strict";
import test from "node:test";
import { createIndicatorBatchKey, indicatorRequestKey } from "../indicatorRequestBroker.js";

const bars = [
  { time: 100, open: 10, high: 12, low: 9, close: 11, volume: 17, is_closed: true },
  { time: 160, open: 11, high: 12, low: 8, close: 9, volume: 21, is_closed: false },
];

test("batch keys match the original exact serialization for groups, scripts and replay", () => {
  const key = createIndicatorBatchKey();
  const nested = { ohlcv: null, model: { b: 2, a: "a,b}\\\"ohlcv\\\":[]" }, missing: undefined };
  const contexts = [undefined, { at: 160, origin: "observed" }, { date: new Date(0) }];
  for (const ohlcv of [bars, [], bars.slice(1), bars.map(row => ({ ...row, sourceTime: 100 }))]) {
    for (const replayContext of contexts) {
      for (const input of [
        { ohlcv }, { series: "binance-spot-BTCUSDT-1m", replayContext, ohlcv },
        { ohlcv, params: nested, script: 'plot("ohlcv")', name: "量价", language: "frontend-js", replayContext },
        { params: { z: [null, undefined], a: -0 }, ohlcv, 10: "x", 2: "y", optional: undefined },
        { a: undefined, ohlcv, script: undefined },
      ]) assert.equal(key(input), indicatorRequestKey(input));
    }
  }
});

test("only the shared OHLCV field is encoded once per synchronous batch", () => {
  let reads = 0;
  const rows = [{ ...bars[0], get close() { reads++; return 11; } }];
  const key = createIndicatorBatchKey();
  const distinct = new Set<string>();
  for (const name of ["EMA", "MA", "BOLL", "MACD", "RSI"]) {
    distinct.add(key({ ohlcv: rows, name, params: { period: 20 } }));
    distinct.add(key({ series: "same", ohlcv: rows }));
  }
  assert.equal(reads, 1);
  assert.equal(distinct.size, 6);
  assert.equal(key({ ohlcv: rows, params: { b: 2, a: 1 } }), key({ params: { a: 1, b: 2 }, ohlcv: rows }));
  assert.notEqual(key({ ohlcv: rows, params: { period: 20 } }), key({ ohlcv: rows, params: { period: 50 } }));
});

test("a new demand observes in-place history corrections, preview updates and finality", () => {
  const ohlcv = structuredClone(bars);
  const input = { ohlcv, mode: "builtin", name: "MA" };
  const first = createIndicatorBatchKey();
  const original = first(input);
  const corrected = structuredClone(input);
  corrected.ohlcv[0]!.volume++;
  assert.notEqual(first(corrected), original);
  assert.equal(first(corrected), indicatorRequestKey(corrected));
  ohlcv[0]!.volume++;
  assert.equal(createIndicatorBatchKey()(input), first(corrected));
  ohlcv[1]!.close++;
  const updated = createIndicatorBatchKey()(input);
  assert.notEqual(updated, first(corrected));
  ohlcv[1]!.is_closed = true;
  assert.notEqual(createIndicatorBatchKey()(input), updated);
  assert.equal(createIndicatorBatchKey()(input), indicatorRequestKey(input));
});
