// Bundled by bench.mjs with resolveDir set to the frontend revision under test.
import "./src/index.css";
import "./src/styles/fonts.ts";
import { createRef } from "react";
import { createRoot } from "react-dom/client";
import SingleChartPanes from "./src/components/SingleChartPanes.tsx";
import { SeriesWindowStore } from "./src/features/market-data/window/seriesWindowStore.ts";
import { ChartLinkCoordinator } from "./src/features/chart-workspace/chartLinkCoordinator.ts";
import { createChartViewportLinkScheduler } from "./src/features/chart-workspace/useChartViewportLink.ts";
import { DEFAULT_CHART_LINK_GROUP_SETTINGS } from "./src/features/chart-workspace/chartWorkspaceTypes.ts";

const frame = () => new Promise(requestAnimationFrame);
const quantile = (a, q) => a.length ? +a.slice().sort((x, y) => x - y)[Math.ceil(a.length * q) - 1].toFixed(3) : null;
const end = 1_800_000_000;
const base = { from: end - 440 * 60, to: end - 280 * 60 };
let root, refs, policy, workspace, coordinator, samples, request, counts;
let sourceTime, targetTimes, targetCosts, events, chartMinutes;

const studyValue = j => 50 + j % 10 + j / 10000;

// A pane label can mount before the underlying series. Check the rendered
// amber line once, outside timing, using a separate readback canvas.
function hasStudyLine(section) {
  const plot = section.querySelector(".chart-pane");
  const top = plot.getBoundingClientRect().top;
  return Array.from(plot.querySelectorAll("canvas")).some(canvas => {
    const rect = canvas.getBoundingClientRect();
    if (rect.top - top < 80 || rect.height < 40 || rect.width < 200) return false;
    const scratch = document.createElement("canvas");
    scratch.width = canvas.width;
    scratch.height = canvas.height;
    const ctx = scratch.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(canvas, 0, 0);
    const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    let amber = 0;
    for (let i = 0; i < pixels.length; i += 4) {
      if (pixels[i] > 205 && pixels[i + 1] > 120 && pixels[i + 1] < 180 && pixels[i + 2] < 60
        && ++amber >= 25) return true;
    }
    return false;
  });
}

window.indicatorY = () => {
  const section = document.querySelector("#root > section");
  const separator = section.querySelector(".chart-pane-separator").getBoundingClientRect();
  const canvas = Array.from(section.querySelectorAll(".chart-pane canvas"))
    .map(e => e.getBoundingClientRect()).find(r => r.top >= separator.top && r.height > 40 && r.width > 200);
  if (!canvas) throw Error("No indicator canvas for drag");
  const y = Math.round(canvas.top + canvas.height / 2);
  if (!(document.elementFromPoint(250, y) instanceof HTMLCanvasElement)) throw Error("Missing indicator target");
  return y;
};

// Optional timing probe for wheel input only. The chart draws its main
// series before clearing the top canvas to draw the crosshair. Require a
// viewport change before accepting that clear. This measures JS submission,
// not GPU presentation or completion of a DevTools command.
let wheel;
function observeWheelDraw() {
  const ctx = document.elementFromPoint(250, 140).getContext("2d");
  const clear = ctx.clearRect;
  window.addEventListener("wheel", event => {
    wheel?.pending?.push({ received: performance.now(), origin: event.timeStamp });
  }, { capture: true, passive: true });
  ctx.clearRect = function (x, y, width, height) {
    clear.call(this, x, y, width, height);
    if (!wheel?.changed || !wheel.pending.length) return;
    const submitted = performance.now();
    for (const { received, origin } of wheel.pending) {
      wheel.draws.push(submitted - received);
      wheel.total.push(submitted - origin);
    }
    wheel.pending = [];
    wheel.changed = false;
    wheel.paints++;
  };
}

function wheelTiming() {
  if (!wheel?.draws.length) return undefined;
  if (wheel.pending.length) throw Error("Wheel samples still pending");
  const { draws, total, paints } = wheel;
  return { events: draws.length, paints, p50: quantile(draws, 0.5), p95: quantile(draws, 0.95),
    p99: quantile(draws, 0.99), includingDispatchP99: quantile(total, 0.99) };
}

// Count a linked update only after every follower has drawn the requested range.
let tracking;
const matches = (a, b) => a && b && Math.abs(a.from - b.from) <= 0.001 && Math.abs(a.to - b.to) <= 0.001;
function trackTargets() {
  window.addEventListener("mousemove", e => {
    if (!tracking || !(e.buttons & 1)) return;
    tracking.events++;
    tracking.input = { at: performance.now(), origin: e.timeStamp };
  }, { capture: true, passive: true });
  const sections = document.querySelectorAll("#root > section");
  for (let i = 1; i < sections.length; i++) {
    const r = sections[i].querySelector(".chart-pane").getBoundingClientRect();
    const canvas = document.elementFromPoint(r.left + 250, r.top + 140);
    if (!(canvas instanceof HTMLCanvasElement)) throw Error("Missing target surface " + i);
    const ctx = canvas.getContext("2d");
    const clear = ctx.clearRect;
    ctx.clearRect = function (x, y, w, h) {
      clear.call(this, x, y, w, h);
      const step = tracking?.waiting?.[i];
      if (!step || !matches(refs[i].current.getVisibleRange()?.time, step.range)) return;
      tracking.waiting[i] = null;
      if (++step.seen === refs.length - 1) {
        const now = performance.now();
        tracking.complete.push(now - step.at);
        tracking.total.push(now - step.origin);
        tracking.last = step;
      }
    };
  }
}

function linkedTiming(action) {
  if (!tracking || action !== "drag") return;
  const { complete, total, last, latest, events, published } = tracking;
  if (!complete.length || last !== latest) throw Error("Unconfirmed last draw " + JSON.stringify({ events, published, complete: complete.length, last, latest }));
  return { events, published, completed: complete.length, p50: quantile(complete, 0.5),
    p95: quantile(complete, 0.95), p99: quantile(complete, 0.99), max: quantile(complete, 1),
    includingDispatchP99: quantile(total, 0.99) };
}

window.setup = async (count, mixed, price, minutesByChart, timeWheel, timeDrag) => {
  if (timeDrag) tracking = {};
  if (timeWheel) wheel = {};
  chartMinutes = minutesByChart;
  await document.fonts.load("12px 'IBM Plex Sans'", "0123456789");
  await document.fonts.load("12px 'JetBrains Mono'", "0123456789");
  root?.unmount();
  root = createRoot(document.getElementById("root"));
  refs = Array.from({ length: count }, () => createRef());
  policy = { ...DEFAULT_CHART_LINK_GROUP_SETTINGS };
  const cells = Object.fromEntries(refs.map((_, i) => [i, { id: String(i), linkGroupId: "group" }]));
  workspace = { revision: 0, windows: {}, cells, linkGroups: { group: { id: "group", peerPolicy: policy } } };
  coordinator = new ChartLinkCoordinator(workspace);
  const cursor = (coordinator.scheduleCrosshair ?? coordinator.publishCrosshair).bind(coordinator);
  const viewport = createChartViewportLinkScheduler(coordinator, "0");
  const publish = timeWheel || timeDrag ? range => {
    if (wheel?.pending?.length) wheel.changed = true;
    if (tracking?.input && range.time) {
      tracking.latest = { ...tracking.input, range: range.time, seen: 0 };
      tracking.published++;
    }
    viewport.schedule(range);
  } : viewport.schedule;
  targetTimes = [];
  targetCosts = [];
  root.render(refs.map((ref, i) => {
    const minutes = mixed ? chartMinutes[i] : 1;
    const id = "test-" + i;
    const store = new SeriesWindowStore({ seriesKey: id, intervalSeconds: minutes * 60 });
    const rows = Array.from({ length: 10000 }, (_, j) => {
      const open = price + Math.sin(j * 0.08);
      return { time: end + (j - 10000) * minutes * 60, open, high: open + 0.5, low: open - 0.5,
        close: open + Math.sin(j) * 0.3, volume: 2, is_closed: true };
    });
    store.replace(rows);
    const subPanes = mixed ? [{ id: "study", label: "Study", lines: [{
      id: "line", name: "Line", type: "line", color: "#f59e0b", indicatorId: "study", pane: "separate",
      data: rows.map((r, j) => ({ time: r.time, value: studyValue(j) })),
    }] }] : [];
    return <section key={id}><SingleChartPanes ref={ref} seriesStore={store} symbol="TEST"
      interval={minutes + "m"} datasetKey={id} theme="dark" customBg="" upColor="#00aa00" downColor="#aa0000"
      dataMeta={{ seriesKey: store.seriesKey, version: store.version, status: "ready", source: "test", committedAt: null }}
      drawingKeyBase={id} followLatest={false} subPanes={subPanes} onUserViewportRangeChange={i ? undefined : publish}
      onCrosshairMove={i ? undefined : value => {
        events++;
        sourceTime = value?.time ?? null;
        cursor("0", sourceTime);
      }} /></section>;
  }));
  for (let i = 0; i < 150 && !refs.every(r => r.current?.getVisibleRange()?.logical); i++) await frame();
  await document.fonts.ready;
  for (let i = 0; i < 60 && mixed && document.querySelectorAll(".indicator-pane-label .chart-legend-values").length !== count; i++) await frame();
  refs.forEach((ref, i) => {
    if (!ref.current?.setLinkedVisibleTimeRange(base)) throw Error("No chart for " + i);
    const surface = {
      setLinkedCrosshairTime(time) {
        targetTimes[i] = time;
        return ref.current.setLinkedCrosshairTime(time);
      },
    };
    for (const key of ["setLinkedVisibleTimeRange", "setLinkedVisibleTimeAnchor"]) {
      surface[key] = arg => {
        if (tracking?.latest && key === "setLinkedVisibleTimeRange" && matches(tracking.latest.range, arg)) {
          tracking.waiting[i] = tracking.latest;
        }
        const start = performance.now();
        const ok = ref.current[key](arg);
        targetCosts.push(performance.now() - start);
        return ok;
      };
    }
    coordinator.register(String(i), surface);
  });
  for (let i = 0; i < 12; i++) await frame();
  if (mixed && !Array.from(document.querySelectorAll("#root > section")).every(hasStudyLine))
    throw Error("Indicator line missing from canvas");
  if (!(document.elementFromPoint(250, 140) instanceof HTMLCanvasElement)) throw Error("Missing pointer target");
  if (timeWheel) observeWheelDraw();
  if (timeDrag) trackTargets();
};

window.begin = async mode => {
  policy.crosshair = ["both", "cross", "anchor"].includes(mode);
  policy.dateRange = ["both", "date"].includes(mode);
  policy.timeAnchor = mode === "anchor";
  coordinator.updateDocument(workspace);
  for (const ref of refs) ref.current.setLinkedVisibleTimeRange(base);
  for (let i = 0; i < 8; i++) await frame();
  if (wheel) wheel = { pending: [], changed: false, draws: [], total: [], paints: 0 };
  if (tracking) tracking = { waiting: [], complete: [], total: [], events: 0, published: 0 };
  events = 0;
  targetCosts = [];
  counts = coordinator.snapshot().counts;
  samples = [];
  let last = performance.now();
  const tick = () => {
    const now = performance.now();
    samples.push(now - last);
    last = now;
    request = requestAnimationFrame(tick);
  };
  request = requestAnimationFrame(tick);
};

// Keep the cost of losing window focus separate from first drag frames.
window.blurChart = async () => {
  cancelAnimationFrame(request);
  const snapshot = () => JSON.stringify(refs.map(r => r.current.getVisibleRange().time));
  const initial = snapshot();
  if (!document.hasFocus()) throw Error("Expected focus before blur");
  let blurs = 0;
  const count = () => { blurs++; };
  window.addEventListener("blur", count);
  await frame();
  let previous = performance.now();
  parent.document.body.focus({ preventScroll: true });
  const gaps = [];
  for (let i = 0; i < 8; i++) {
    await frame();
    const now = performance.now();
    gaps.push(now - previous);
    previous = now;
  }
  window.removeEventListener("blur", count);
  if (document.hasFocus() || blurs !== 1 || initial !== snapshot()) throw Error("Invalid focus transition");
  return { blurs, frameMax: quantile(gaps, 1), frameOver16: gaps.filter(ms => ms > 1000 / 60).length };
};

window.finish = async (mode, action, mixed, recordGaps) => {
  if (!document.hasFocus()) throw Error("Lost focus during the gesture");
  cancelAnimationFrame(request);
  for (let i = 0; i < 8; i++) await frame();
  const delta = coordinator.snapshot().counts;
  for (const key in delta) delta[key] -= counts[key];
  const ranges = refs.map(r => r.current.getVisibleRange().time);
  const legends = Array.from(document.querySelectorAll(".chart-main-legend"), e => e.getAttribute("aria-label"));
  const indicatorValues = [];
  if (mixed) {
    const labels = document.querySelectorAll(".indicator-pane-label");
    if (labels.length !== refs.length) throw Error("Missing indicator legend");
    labels.forEach((e, i) => {
      // Each value contains a unique row suffix, even for adjacent time buckets.
      const index = 10000 + Math.floor((sourceTime - end) / (chartMinutes[i] * 60));
      const expected = +studyValue(index).toFixed(4);
      const label = e.getAttribute("aria-label");
      if (!label?.endsWith("Line " + expected))
        throw Error("Wrong indicator value " + JSON.stringify({ sourceTime, label, expected, i }));
      indicatorValues.push(expected);
    });
  }
  const cursor = policy.crosshair && refs.length > 1;
  const linked = (policy.dateRange || policy.timeAnchor) && refs.length > 1 && action !== "hover";
  if (delta.viewportTargetFailures || delta.crosshairTargetFailures || !events || !samples.length
    || (action !== "hover" && Math.abs(ranges[0].from - base.from) < 0.001)
    || (linked && !targetCosts.length) || (cursor && (!delta.crosshairPublishes || sourceTime == null))
    || legends.length !== refs.length) throw Error("Incomplete gesture " + JSON.stringify({ mode, action, ranges, delta }));
  for (let i = 1; i < ranges.length; i++) {
    if (policy.dateRange && ["from", "to"].some(key => Math.abs(ranges[i][key] - ranges[0][key]) > 0.001))
      throw Error("Linked dates diverged " + JSON.stringify(ranges));
    if (!linked && Math.abs(ranges[i].from - base.from) > 0.001) throw Error("Unlinked chart moved");
    if (policy.timeAnchor && Math.abs(ranges[i].to - Math.floor(ranges[0].to / 60) * 60) > 0.001)
      throw Error("Right anchor diverged " + JSON.stringify(ranges));
    if (cursor && (targetTimes[i] !== sourceTime || (!mixed && legends[i] !== legends[0])))
      throw Error("Cursor or legend mismatch " + JSON.stringify({ sourceTime, targetTimes, legends }));
  }
  const width = document.querySelector("canvas").getBoundingClientRect().width;
  const gaps = samples.slice(1);
  const priceTags = Array.from(document.querySelectorAll(".chart-axis-price"), tag => [
    tag.dataset.edge, tag.getBoundingClientRect().top, tag.querySelector(".chart-axis-price-value").textContent,
  ]);
  return { wheel: wheelTiming(), linked: linkedTiming(action), width, indicatorValues, priceTags, legends, frames: gaps.length,
    longGaps: recordGaps ? gaps.flatMap((ms, i) => ms > 1000 / 120 ? [[i, +ms.toFixed(2)]] : []) : undefined,
    firstFrameMax: quantile(gaps.slice(0, 5), 1), frameP95: quantile(gaps, 0.95),
    frameP99: quantile(gaps, 0.99), frameMax: quantile(gaps, 1),
    frameOver8: gaps.filter(ms => ms > 1000 / 120).length, frameOver16: gaps.filter(ms => ms > 1000 / 60).length,
    rawEvents: events, broadcasts: delta.crosshairPublishes,
    targetCalls: targetCosts.length, targetP95: quantile(targetCosts, 0.95), sourceTime,
    range: [ranges[0].from, ranges[0].to].map(n => +n.toFixed(5)) };
};
