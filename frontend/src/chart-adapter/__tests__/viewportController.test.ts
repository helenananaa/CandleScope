import assert from "node:assert/strict";
import test from "node:test";

import {
  isFewBarFit,
  isFewBarFitSpacing,
  logicalRangeForLatestBarPosition,
  resolveContentLogicalRange,
  ViewportController,
} from "../viewportController.js";
import {
  malformedFixture,
  mustBeDefined,
  structuralMock,
} from "../../test/testHelpers.js";

type ViewportOptions = NonNullable<ConstructorParameters<typeof ViewportController>[0]>;
type AdapterChart = NonNullable<ReturnType<NonNullable<ViewportOptions["chartProvider"]>>>;
type ViewportTimer = ReturnType<NonNullable<ViewportOptions["setTimer"]>>;

function timerFixture(id: number): ViewportTimer {
  return structuralMock<ViewportTimer>({ id });
}

function createChart() {
  const calls: Array<[string, ...unknown[]]> = [];
  const timeScale = {
    range: { from: 10, to: 20 },
    options: () => ({ barSpacing: 6, rightOffset: 5 }),
    applyOptions: (options: unknown) => { calls.push(["applyOptions", options]); },
    fitContent: () => { calls.push(["fitContent"]); },
    setVisibleRange: (range: unknown) => { calls.push(["setVisibleRange", range]); },
    setVisibleLogicalRange: (range: { from: number; to: number }) => {
      calls.push(["setVisibleLogicalRange", range]);
      timeScale.range = range;
    },
    getVisibleLogicalRange: () => timeScale.range,
    width: () => 600,
    scrollToPosition: (position: number, animated: boolean) => {
      calls.push(["scrollToPosition", position, animated]);
    },
  };
  return {
    calls,
    chart: structuralMock<AdapterChart>({ timeScale: () => timeScale }),
    timeScale,
  };
}

test("fitOnce is idempotent per session", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });

  assert.equal(controller.fitOnce("a"), true);
  assert.equal(controller.fitOnce("a"), false);
  assert.equal(controller.fitOnce("b"), true);
  assert.deepEqual(calls, [["fitContent"], ["fitContent"]]);
});

test("gesture snapshots reuse the callback range without reading a different frame", () => {
  const { chart, timeScale } = createChart();
  const controller = new ViewportController({
    chartProvider: () => chart,
    contentLogicalRangeProvider: () => ({ from: 0, to: 100 }),
  });
  let reads = 0;
  timeScale.getVisibleLogicalRange = () => { reads++; return { from: 80, to: 105 }; };
  const captured = { from: 15.5, to: 90.25 };
  assert.equal(controller.captureRightOffset(captured), -9.75);
  assert.equal(controller.isScrolledAwayFromLatest(captured), true);
  assert.equal(reads, 0);
  assert.equal(controller.captureRightOffset(), 5);
  assert.equal(controller.isScrolledAwayFromLatest(), false);
  assert.equal(reads, 2);
});

test("semantic fit excludes render-only future time-axis points", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({
    chartProvider: () => chart,
    contentLogicalRangeProvider: () => ({ from: 0, to: 99 }),
  });

  assert.equal(controller.fitOnce("semantic"), true);
  assert.deepEqual(calls, [
    ["setVisibleLogicalRange", { from: 0, to: 104 }],
  ]);
});

test("semantic fit falls back when the content provider has no usable range", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({
    chartProvider: () => chart,
    contentLogicalRangeProvider: () => null,
  });

  assert.equal(controller.fitOnce("fallback"), true);
  assert.deepEqual(calls, [["fitContent"]]);
});

test("session persistence anchors at real rows rather than a future carrier tail", () => {
  const { chart, timeScale, calls } = createChart();
  const controller = new ViewportController({
    chartProvider: () => chart,
    contentLogicalRangeProvider: () => ({ from: 0, to: 5 }),
  });
  timeScale.range = { from: -89, to: 10 };
  assert.equal(controller.captureRightOffset(), 5);
  controller.applySessionRestore({ mode: "anchor", rightOffset: 5 });
  assert.deepEqual(timeScale.range, { from: -89, to: 10 });
  assert.equal(calls.some(([name]) => name === "scrollToPosition"), false);
  // Legacy saved negative engine offsets are normalized to zero by the
  // persistence policy; zero still means the real final candle.
  controller.applySessionRestore({ mode: "anchor", rightOffset: 0 });
  assert.deepEqual(timeScale.range, { from: -94, to: 5 });
});

test("semantic default reset keeps default zoom and real-content padding", () => {
  const { timeScale } = createChart();
  const scale = { ...timeScale, resetTimeScale: () => { scale.range = { from: 100, to: 199 }; } };
  scale.getVisibleLogicalRange = () => scale.range;
  scale.setVisibleLogicalRange = (range) => { scale.range = range; };
  const controller = new ViewportController({
    chartProvider: () => structuralMock<AdapterChart>({ timeScale: () => scale }),
    contentLogicalRangeProvider: () => ({ from: 0, to: 5 }),
  });
  controller.resetToDefault();
  assert.deepEqual(scale.range, { from: -89, to: 10 });
  assert.equal(controller.captureRightOffset(), 5);
});

test("reopen recovers a saved future-only window without changing zoom", () => {
  const { chart, timeScale } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart,
    contentLogicalRangeProvider: () => ({ from: 0, to: 49 }),
  });
  controller.applySessionRestore({ mode: "anchor", barSpacing: 6, rightOffset: 190 });
  assert.deepEqual(timeScale.range, { from: -45, to: 54 });
  assert.equal(controller.captureRightOffset(), 5);
  // Intentional whitespace that still leaves market content visible survives.
  controller.applySessionRestore({ mode: "anchor", barSpacing: 6, rightOffset: 75 });
  assert.deepEqual(timeScale.range, { from: 25, to: 124 });
});

test("interaction lock queues the highest priority intent", () => {
  const { chart, calls } = createChart();
  let unlock: (() => void) | undefined;
  const timer = timerFixture(1);
  const controller = new ViewportController({
    chartProvider: () => chart,
    setTimer: (fn) => {
      unlock = fn;
      return timer;
    },
    clearTimer: () => {},
  });

  controller.markUserInteracting();
  assert.equal(controller.fitOnce("a"), false);
  controller.queueShift(3);
  assert.deepEqual(calls, []);

  mustBeDefined(unlock)();
  assert.deepEqual(calls, [["setVisibleLogicalRange", { from: 13, to: 23 }]]);
});

test("resetSession drops interaction state and queued intents between datasets", () => {
  const { chart, calls } = createChart();
  let unlock: (() => void) | undefined;
  const timer = timerFixture(7);
  const clearedTimers: ViewportTimer[] = [];
  const controller = new ViewportController({
    chartProvider: () => chart,
    setTimer: (fn) => {
      unlock = fn;
      return timer;
    },
    clearTimer: (timer) => clearedTimers.push(timer),
  });

  assert.equal(controller.fitOnce("shared-key"), true);
  controller.markUserInteracting();
  assert.equal(controller.applySessionRestore(malformedFixture<
    Parameters<ViewportController["applySessionRestore"]>[0]
  >({
    mode: "logical",
    logicalRange: { from: 30, to: 40 },
  }), { sessionKey: "old-dataset" }), false);
  assert.equal(controller.isLocked(), true);

  controller.resetSession();

  assert.deepEqual(clearedTimers, [timer]);
  assert.equal(controller.isLocked(), false);

  // Even if a test invokes the captured callback after clearTimer, the old
  // queued restore has already been discarded and cannot affect the dataset.
  mustBeDefined(unlock)();
  assert.deepEqual(calls, [["fitContent"]]);

  // Fit state is session-local, so the same key is eligible in the new data
  // session instead of inheriting the previous dataset's completed fit.
  assert.equal(controller.fitOnce("shared-key"), true);
  assert.deepEqual(calls, [["fitContent"], ["fitContent"]]);
});

test("transient logical-range failures are contained during dataset replacement", () => {
  const chart = structuralMock<AdapterChart>({
    timeScale: () => ({
      getVisibleLogicalRange() {
        throw new Error("Value is null");
      },
    }),
  });
  const controller = new ViewportController({ chartProvider: () => chart });

  assert.equal(controller.captureAnchor([{ time: 100 }]), null);
  assert.equal(controller.applyLogicalShiftNow(1), false);
  assert.equal(controller.queueShift(1), false);
});

test("applySessionRestore applies spacing and time range", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });

  assert.equal(controller.applySessionRestore(malformedFixture<
    Parameters<ViewportController["applySessionRestore"]>[0]
  >({
    mode: "time",
    barSpacing: 8,
    timeRange: { from: 100, to: 200 },
    scrollPosition: 2,
  })), true);

  assert.deepEqual(calls, [
    ["applyOptions", { barSpacing: 8 }],
    ["setVisibleRange", { from: 100, to: 200 }],
    ["scrollToPosition", 2, false],
  ]);
});

test("applySessionRestore applies anchor restore with right offset", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });

  assert.equal(controller.applySessionRestore(malformedFixture<
    Parameters<ViewportController["applySessionRestore"]>[0]
  >({
    mode: "anchor",
    barSpacing: 10,
    rightOffset: 4,
    rightmostTime: 123,
  })), true);

  // rightOffset carries scrollPosition semantics and must never be written
  // into the timeScale rightOffset option (permanent whitespace setting).
  assert.deepEqual(calls, [
    ["applyOptions", { barSpacing: 10 }],
    ["scrollToPosition", 4, false],
  ]);
});

test("restoreProjectionRange owns logical writes and falls back to fit", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });

  assert.equal(controller.restoreProjectionRange(
    { from: 2, to: 12 },
    { barSpacing: 9 },
  ), true);
  assert.equal(controller.restoreProjectionRange(null), true);
  assert.deepEqual(calls, [
    ["applyOptions", { barSpacing: 9 }],
    ["setVisibleLogicalRange", { from: 2, to: 12 }],
    ["fitContent"],
  ]);
});

test("a fine-period transfer can retain more than the default half-pixel density", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });
  assert.equal(controller.restoreProjectionRange({ from: 0, to: 6000 }, { immediate: true }), true);
  assert.deepEqual(calls, [
    ["applyOptions", { minBarSpacing: 0.1 }],
    ["setVisibleLogicalRange", { from: 0, to: 6000 }],
  ]);
});

test("an explicit period hand-off freezes appended bars until the user returns to latest", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });
  assert.equal(controller.restoreProjectionRange({ from: 2, to: 12 }, { freezeOnNewBars: true, immediate: true }), true);
  assert.deepEqual(calls[0], ["applyOptions", { shiftVisibleRangeOnNewBar: false }]);
  assert.equal(controller.followLatest(20), true);
  assert.deepEqual(calls[2], ["applyOptions", { shiftVisibleRangeOnNewBar: true }]);
  calls.length = 0;
  controller.restoreProjectionRange({ from: 2, to: 12 }, { freezeOnNewBars: true });
  controller.resetSession();
  assert.deepEqual(calls.at(-1), ["applyOptions", { shiftVisibleRangeOnNewBar: true }]);
});

test("immediate projection restore supersedes a queued outgoing-dataset intent", () => {
  const { chart, calls } = createChart();
  let unlock: (() => void) | undefined;
  const controller = new ViewportController({
    chartProvider: () => chart,
    setTimer: (fn) => {
      unlock = fn;
      return timerFixture(8);
    },
    clearTimer: () => {},
  });

  controller.markUserInteracting();
  controller.queueShift(3);
  assert.equal(controller.restoreProjectionRange(
    { from: 30, to: 40 },
    { barSpacing: 9, immediate: true },
  ), true);
  assert.deepEqual(calls, [
    ["applyOptions", { barSpacing: 9 }],
    ["setVisibleLogicalRange", { from: 30, to: 40 }],
  ]);

  mustBeDefined(unlock)();
  assert.deepEqual(calls, [
    ["applyOptions", { barSpacing: 9 }],
    ["setVisibleLogicalRange", { from: 30, to: 40 }],
  ]);
});

test("followLatest keeps an underfilled latest bar centered without fitting", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });

  assert.deepEqual(logicalRangeForLatestBarPosition({
    barSpacing: 6,
    contentLastLogical: 9,
    position: 0.5,
    width: 600,
  }), { from: -40.5, to: 58.5 });
  assert.equal(controller.followLatest(9), true);
  assert.equal(controller.followLatest(10), true);
  assert.deepEqual(calls, [
    ["setVisibleLogicalRange", { from: -40.5, to: 58.5 }],
    ["setVisibleLogicalRange", { from: -39.5, to: 59.5 }],
  ]);
});

test("queueShift accumulates shifts during one interaction", () => {
  const { chart, calls } = createChart();
  let unlock: (() => void) | undefined;
  const timer = timerFixture(2);
  const controller = new ViewportController({
    chartProvider: () => chart,
    setTimer: (fn) => {
      unlock = fn;
      return timer;
    },
    clearTimer: () => {},
  });

  controller.markUserInteracting();
  controller.queueShift(3);
  controller.queueShift(-1);
  assert.deepEqual(calls, []);

  mustBeDefined(unlock)();
  assert.deepEqual(calls, [["setVisibleLogicalRange", { from: 12, to: 22 }]]);
});

test("applyAnchorShift shifts by the anchor index delta", () => {
  const { chart, calls } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });

  const anchor = controller.captureAnchor([
    { time: 100 }, { time: 110 }, { time: 120 }, { time: 130 },
    { time: 140 }, { time: 150 }, { time: 160 }, { time: 170 },
    { time: 180 }, { time: 190 }, { time: 200 },
  ]);
  assert.deepEqual(anchor, { time: 200, index: 10, screenOffset: 0 });

  assert.equal(controller.applyAnchorShift(anchor, () => 14), true);
  assert.deepEqual(calls, [["setVisibleLogicalRange", { from: 14, to: 24 }]]);
});

test("applyAnchorShift does not double compensate an auto-rebased prepend", () => {
  const { chart, calls, timeScale } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart });
  const anchor = controller.captureAnchor([
    { time: 100 }, { time: 110 }, { time: 120 }, { time: 130 },
    { time: 140 }, { time: 150 }, { time: 160 }, { time: 170 },
    { time: 180 }, { time: 190 }, { time: 200 },
  ]);

  timeScale.range = { from: 14, to: 24 };

  assert.equal(controller.applyAnchorShift(anchor, () => 14), true);
  assert.deepEqual(calls, []);
});

test("recovery anchors use the shared axis when an indicator has already prepended history", () => {
  const { chart, calls, timeScale } = createChart();
  timeScale.range = { from: 1468.875, to: 1526.875 };
  // Candles still display 500 rows while a faster indicator has expanded the
  // shared timeline. The old candle tail now occupies logical index 1496.
  Object.assign(timeScale, {
    timeToCoordinate: () => 200,
    coordinateToLogical: () => 1496,
  });
  const controller = new ViewportController({ chartProvider: () => chart });
  const anchor = controller.captureAnchor(Array.from({ length: 500 }, (_, time) => ({ time })));
  assert.equal(controller.applyAnchorShift(anchor, () => 1496), true);
  assert.deepEqual(calls, [], "restoring candles must not add the 997-row shift twice");
});

test("structural anchors retain a shared-axis prefix outside the candle window", () => {
  const { chart, calls, timeScale } = createChart();
  let logical = 15;
  Object.assign(timeScale, { timeToCoordinate: () => 0, coordinateToLogical: () => logical });
  const controller = new ViewportController({ chartProvider: () => chart });
  const anchor = controller.captureAnchor(Array.from({ length: 11 }, (_, time) => ({ time })));
  logical = 19;
  assert.equal(controller.applyAnchorShift(anchor, () => 14), true);
  assert.deepEqual(calls, [["setVisibleLogicalRange", { from: 14, to: 24 }]],
    "compensation uses the chart timeline rather than the candle-local row index");
});

test("structural compensation bypasses the interaction lock", () => {
  const { chart, calls } = createChart();
  let unlock: (() => void) | undefined;
  const timer = timerFixture(3);
  const controller = new ViewportController({
    chartProvider: () => chart,
    setTimer: (fn) => {
      unlock = fn;
      return timer;
    },
    clearTimer: () => {},
  });

  controller.markUserInteracting();
  assert.equal(controller.compensateInsert(3), true);
  assert.deepEqual(calls, [["setVisibleLogicalRange", { from: 13, to: 23 }]]);

  mustBeDefined(unlock)();
  assert.deepEqual(calls, [["setVisibleLogicalRange", { from: 13, to: 23 }]]);
});

test("a captured live tail follows rows added after the latest bar, keeping zoom and right space", () => {
  const { chart, calls, timeScale } = createChart();
  let content = { from: 0, to: 488 };
  const controller = new ViewportController({ chartProvider: () => chart, contentLogicalRangeProvider: () => content });
  // RC reopen: the restore placed the view on the stored tail with 5 bars of right space.
  timeScale.range = { from: -11, to: 493 };
  const tail = controller.captureLiveTail();
  assert.deepEqual(tail, { rightOffset: 5, span: 504 });

  content = { from: 0, to: 499 };
  assert.equal(controller.followLiveTail(tail), true);
  assert.deepEqual(calls.at(-1), ["setVisibleLogicalRange", { from: 0, to: 504 }]);
});

test("no live tail is captured while the latest bar is off screen or new bars are frozen", () => {
  const { chart, timeScale } = createChart();
  const controller = new ViewportController({ chartProvider: () => chart, contentLogicalRangeProvider: () => ({ from: 0, to: 499 }) });
  timeScale.range = { from: 100, to: 300 };
  assert.equal(controller.captureLiveTail(), null);
  timeScale.range = { from: 0, to: 498.4 };
  assert.equal(controller.captureLiveTail(), null);
  timeScale.range = { from: 0, to: 498.6 };
  assert.notEqual(controller.captureLiveTail(), null);

  assert.equal(controller.restoreProjectionRange({ from: 0, to: 499 }, { immediate: true, freezeOnNewBars: true }), true);
  assert.equal(controller.captureLiveTail(), null);
  assert.equal(controller.followLiveTail(null), false);
});

test("a fit is few-bar when it zooms in past the chart's default spacing", () => {
  // #572 smoke test: a 762 px plot fitted 4 bars + 5 bars of right offset at 84.7 px.
  assert.equal(isFewBarFit({ bars: 4, rightOffset: 5, plotWidth: 762, defaultBarSpacing: 8 }), true);
  assert.equal(isFewBarFit({ bars: 500, rightOffset: 5, plotWidth: 762, defaultBarSpacing: 8 }), false);
  // 762 / (90 + 5) = 8.02: still wider than the default.
  assert.equal(isFewBarFit({ bars: 90, rightOffset: 5, plotWidth: 762, defaultBarSpacing: 8 }), true);
  assert.equal(isFewBarFit({ bars: 91, rightOffset: 5, plotWidth: 762, defaultBarSpacing: 8 }), false);
  assert.equal(isFewBarFit({ bars: 0, rightOffset: 5, plotWidth: 762, defaultBarSpacing: 8 }), false);
  assert.equal(isFewBarFit({ bars: 4, rightOffset: 5, plotWidth: 0, defaultBarSpacing: 8 }), false);
});

test("a saved spacing is a few-bar fit only when it is exactly a fit of the pane width", () => {
  const pane = { plotWidth: 762, defaultBarSpacing: 8 };
  // The 1.0.0 profile from the smoke test: 762 / 9.
  assert.equal(isFewBarFitSpacing(84.66666666666667, pane), true);
  // A full-window fit is not wider than the default.
  assert.equal(isFewBarFitSpacing(762 / 505, pane), false);
  // A wheel zoom from that fit (LWC scales the spacing by the wheel delta).
  assert.equal(isFewBarFitSpacing(84.66666666666667 * 0.94, pane), false);
  assert.equal(isFewBarFitSpacing(72.90222222222222, { plotWidth: 698, defaultBarSpacing: 8 }), false);
  // The window was resized since the save.
  assert.equal(isFewBarFitSpacing(84.66666666666667, { plotWidth: 800, defaultBarSpacing: 8 }), false);
  // The default spacing itself (a reset view) is not a few-bar fit.
  assert.equal(isFewBarFitSpacing(8, { plotWidth: 800, defaultBarSpacing: 8 }), false);
  assert.equal(isFewBarFitSpacing(Number.NaN, pane), false);
  assert.equal(isFewBarFitSpacing("84.67", pane), false);
});

test("the controller judges fits against the plot width and the chart's own default spacing", () => {
  const { chart } = createChart();
  let content = { from: 0, to: 3 };
  const controller = new ViewportController({ chartProvider: () => chart, contentLogicalRangeProvider: () => content });
  // The mock plot is 600 px with a default spacing of 6: 600 / (4 + 5) = 66.7.
  assert.equal(controller.contentFitIsFewBar(), true);
  content = { from: 0, to: 499 };
  assert.equal(controller.contentFitIsFewBar(), false);
  assert.equal(controller.spacingIsFewBarFit(600 / 9), true);
  assert.equal(controller.spacingIsFewBarFit(600 / 9.3), false);
});

test("refitContent fits the market rows and never waits behind a user gesture", () => {
  const { chart, calls } = createChart();
  let unlock: (() => void) | undefined;
  let content = { from: 0, to: 3 };
  const controller = new ViewportController({
    chartProvider: () => chart,
    contentLogicalRangeProvider: () => content,
    setTimer: (fn) => {
      unlock = fn;
      return timerFixture(11);
    },
    clearTimer: () => {},
  });
  content = { from: 0, to: 499 };
  assert.equal(controller.refitContent(), true);
  assert.deepEqual(calls, [["setVisibleLogicalRange", { from: 0, to: 504 }]]);

  controller.markUserInteracting();
  assert.equal(controller.refitContent(), false);
  mustBeDefined(unlock)();
  assert.equal(calls.length, 1);
});

test("content fit, latest visibility and return use the shared axis, not candle offsets", () => {
  const { chart, timeScale, calls } = createChart();
  const sharedTimes = [5, 10, 12, 17, 20, 30, 40];
  Object.assign(timeScale, {
    timeToIndex: (time: number) => sharedTimes.indexOf(time),
  });
  const rows = [{ time: 10 }, { time: 20 }];
  const controller = new ViewportController({
    chartProvider: () => chart,
    contentLogicalRangeProvider: () => resolveContentLogicalRange(chart.timeScale(), rows),
  });
  timeScale.range = { from: -8, to: 1 };
  assert.equal(controller.isScrolledAwayFromLatest(), true);
  controller.fitOnce("shared");
  assert.deepEqual(calls.at(-1), ["setVisibleLogicalRange", { from: 1, to: 9 }]);
  controller.followLatest(undefined);
  assert.equal((timeScale.range.from + timeScale.range.to) / 2, 4);
  assert.equal(controller.isScrolledAwayFromLatest(), false);
});
