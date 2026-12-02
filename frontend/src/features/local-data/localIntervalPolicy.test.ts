import assert from "node:assert/strict";
import test from "node:test";

import {
  getCommonLocalIntervals,
  resolveLocalIntervalSupport,
} from "./localIntervalPolicy.js";


const source15m = { interval: "15m", alignment_offset_ms: 0 };

test("daily bars on a trading calendar offer weeks and months of trading days only", () => {
  const daily = { interval: "1d", alignment_offset_ms: 0, calendar_id: "cn.a-share.exchange-date.utc" };
  assert.equal(resolveLocalIntervalSupport(daily, "1d").supported, true);
  for (const [target, factor] of [["1w", 7], ["2w", 14], ["1M", 31], ["3M", 93]] as const) {
    const support = resolveLocalIntervalSupport(daily, target);
    assert.deepEqual([support.supported, support.derived, support.factor], [true, true, factor], target);
  }
  for (const target of ["2d", "4h", "1w~c1~UTC"]) {
    const support = resolveLocalIntervalSupport(daily, target);
    assert.equal(support.supported, false, target);
    assert.equal(support.code, "interval_not_composable");
  }
  assert.deepEqual(getCommonLocalIntervals(daily), ["1d", "1w", "1M"]);
  // Without a calendar, weeks and months stay unavailable, as on the backend.
  const plain = { interval: "1d", alignment_offset_ms: 0 };
  assert.equal(resolveLocalIntervalSupport(plain, "2d").supported, true);
  assert.equal(resolveLocalIntervalSupport(plain, "1w").supported, false);
  assert.deepEqual(getCommonLocalIntervals(plain), ["1d"]);
  // Host chart snapshots of session markets keep their derived intervals.
  assert.equal(resolveLocalIntervalSupport({ interval: "1m", alignment_offset_ms: 0, calendar_id: "twelvedata.exchange-date.weekdays.utc" }, "5m").supported, true);
});

test("15m local data composes 30m, 1h, and custom 90m", () => {
  assert.deepEqual(
    ["30m", "1h", "90m"].map((value) => {
      const support = resolveLocalIntervalSupport(source15m, value);
      return [support.target, support.factor, support.supported];
    }),
    [["30m", 2, true], ["1h", 4, true], ["90m", 6, true]],
  );
  assert.ok(getCommonLocalIntervals(source15m).includes("90m"));
});

test("15m local data rejects 89m with an explicit integer-multiple reason", () => {
  const support = resolveLocalIntervalSupport(source15m, "89m");

  assert.equal(support.supported, false);
  assert.equal(support.code, "interval_not_composable");
  assert.match(support.message, /89m 不是 15m 的整数倍/);
});

test("derived intervals fail closed when imported timestamps are phase shifted", () => {
  const support = resolveLocalIntervalSupport(
    { interval: "15m", alignment_offset_ms: 5 * 60_000 },
    "30m",
  );

  assert.equal(support.supported, false);
  assert.equal(support.code, "interval_alignment_incompatible");
});
