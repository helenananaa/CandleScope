// Bundled by bench.mjs with resolveDir set to the frontend revision under test.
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
let sourceTime, targetTimes, targetCosts, events;

window.setup = async (count, mixed) => {
  root?.unmount();
  root = createRoot(document.getElementById("root"));
  refs = Array.from({ length: count }, () => createRef());
  policy = { ...DEFAULT_CHART_LINK_GROUP_SETTINGS };
  const cells = Object.fromEntries(refs.map((_, i) => [i, { id: String(i), linkGroupId: "group" }]));
  workspace = { revision: 0, windows: {}, cells, linkGroups: { group: { id: "group", peerPolicy: policy } } };
  coordinator = new ChartLinkCoordinator(workspace);
  const cursor = (coordinator.scheduleCrosshair ?? coordinator.publishCrosshair).bind(coordinator);
  const viewport = createChartViewportLinkScheduler(coordinator, "0");
  targetTimes = [];
  targetCosts = [];
  root.render(refs.map((ref, i) => {
    const minutes = mixed && i ? 5 : 1;
    const id = "test-" + i;
    const store = new SeriesWindowStore({ seriesKey: id, intervalSeconds: minutes * 60 });
    const rows = Array.from({ length: 10000 }, (_, j) => {
      const open = 102 + Math.sin(j * 0.08);
      return { time: end + (j - 10000) * minutes * 60, open, high: open + 0.5, low: open - 0.5,
        close: open + Math.sin(j) * 0.3, volume: 2, is_closed: true };
    });
    store.replace(rows);
    const subPanes = mixed ? [{ id: "study", label: "Study", lines: [{
      id: "line", name: "Line", pane: "separate", data: rows.map((r, j) => ({ time: r.time, value: 50 + j % 10 })),
    }] }] : [];
    return <section key={id}><SingleChartPanes ref={ref} seriesStore={store} symbol="TEST"
      interval={minutes + "m"} datasetKey={id} theme="dark" customBg="" upColor="#00aa00" downColor="#aa0000"
      drawingReadOnly followLatest={false} subPanes={subPanes} onUserViewportRangeChange={i ? undefined : viewport.schedule}
      onCrosshairMove={i ? undefined : value => {
        events++;
        sourceTime = value?.time ?? null;
        cursor("0", sourceTime);
      }} /></section>;
  }));
  for (let i = 0; i < 150 && !refs.every(r => r.current?.getVisibleRange()?.logical); i++) await frame();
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
        const start = performance.now();
        const ok = ref.current[key](arg);
        targetCosts.push(performance.now() - start);
        return ok;
      };
    }
    coordinator.register(String(i), surface);
  });
  for (let i = 0; i < 12; i++) await frame();
  if (!(document.elementFromPoint(250, 140) instanceof HTMLCanvasElement)) throw Error("Missing pointer target");
};

window.begin = async mode => {
  policy.crosshair = ["both", "cross", "anchor"].includes(mode);
  policy.dateRange = ["both", "date"].includes(mode);
  policy.timeAnchor = mode === "anchor";
  coordinator.updateDocument(workspace);
  for (const ref of refs) ref.current.setLinkedVisibleTimeRange(base);
  for (let i = 0; i < 8; i++) await frame();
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

window.finish = async (mode, action, mixed) => {
  cancelAnimationFrame(request);
  for (let i = 0; i < 8; i++) await frame();
  const delta = coordinator.snapshot().counts;
  for (const key in delta) delta[key] -= counts[key];
  const ranges = refs.map(r => r.current.getVisibleRange().time);
  const legends = Array.from(document.querySelectorAll(".chart-main-legend"), e => e.getAttribute("aria-label"));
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
  return { frames: samples.length, frameP95: quantile(samples.slice(1), 0.95),
    frameOver16: samples.filter(ms => ms > 1000 / 60).length, rawEvents: events, broadcasts: delta.crosshairPublishes,
    targetCalls: targetCosts.length, targetP95: quantile(targetCosts, 0.95), sourceTime,
    range: [ranges[0].from, ranges[0].to].map(n => +n.toFixed(5)) };
};
