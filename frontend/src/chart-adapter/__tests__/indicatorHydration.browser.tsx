import { createRef } from "react";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import SingleChartPanes from "../../components/SingleChartPanes.js";
import { SeriesWindowStore } from "../../features/market-data/window/seriesWindowStore.js";
import type { KlineBar } from "../../features/market-data/marketDataTypes.js";
import type { ChartSurfaceHandle } from "../useChartSurfaceRuntime.js";
import type { IndicatorLine } from "../../features/indicators/indicatorTypes.js";
import type { PaneArrangement } from "../../features/indicators/indicatorLibrary.js";

/** Actual chart component, controlled cold-history and async indicator publication. */
export async function checkIndicatorHydration() {
  const host = document.createElement("div"), style = document.createElement("style");
  host.className = "qa-indicator-hydration";
  host.style.cssText = "width:700px;height:400px;position:relative;display:flex";
  style.textContent = ".qa-indicator-hydration .chart-area{position:relative;flex:1;height:100%;min-width:0}.qa-indicator-hydration .chart-pane{position:absolute;inset:0}";
  style.textContent += ".qa-indicator-hydration .chart-pane-scroll-viewport{display:flex;flex-direction:column;overflow-y:auto}"
    + ".qa-indicator-hydration .multi-pane-chart{flex:1 0 0px;height:0;overflow:hidden}"
    + ".qa-indicator-hydration .chart-pane-separator{position:absolute}";
  document.head.append(style); document.body.append(host);
  const root = createRoot(host), surface = createRef<ChartSurfaceHandle>();
  const settle = async () => { for (let i = 0; i < 3; i++) await new Promise(requestAnimationFrame); };
  let dataset = "cold-btc", interval = "1m", store = new SeriesWindowStore({ intervalSeconds: 60, seriesKey: dataset });
  let lines: IndicatorLine[] = [];
  const changes: PaneArrangement[] = [];
  const render = (withPane = false) => flushSync(() => root.render(<SingleChartPanes ref={surface} seriesStore={store}
    symbol={dataset} interval={interval} datasetKey={dataset} theme="dark" customBg=""
    dataMeta={{ seriesKey: store.seriesKey, version: store.version, status: "ready", source: "test", committedAt: null }}
    subPanes={withPane ? [{ id: "trade-flow-delta", label: "Delta",
      lines: [{ ...lines[0]!, id: "delta", indicatorId: "trade-flow-delta", pane: "separate" }] }] : []}
    onIndicatorLayoutChange={({ layout }) => { changes.push(layout); }}
    upColor="#00aa00" downColor="#aa0000" drawingReadOnly followLatest={false} mainOverlayLines={lines} />));
  const corpus = (step: number): KlineBar[] => Array.from({ length: 1500 }, (_, i) => ({
    time: (1_800_000_000 - (1500 - i) * step) as KlineBar["time"], open: 100, high: 102, low: 98,
    close: 100 + Math.sin(i), volume: 10, is_closed: true,
  }));
  const line = (rows: KlineBar[]): IndicatorLine[] => [{ indicatorId: "close", name: "close", type: "line",
    pane: "main", color: "#f59e0b", data: rows.map(b => ({time:b.time,value:b.close!})) }];
  try {
    const old = corpus(60); store.replace(old); lines = line(old); render(); await settle();
    surface.current!.setLinkedVisibleTimeRange({from:Number(old[100]!.time),to:Number(old[200]!.time)}); await settle();
    for (const seconds of [300,900,60,300]) {
      dataset += "-next"; interval = seconds === 60 ? "1m" : seconds === 300 ? "5m" : "15m";
      store = new SeriesWindowStore({ intervalSeconds: seconds, seriesKey: dataset }); lines = []; render(); await settle();
      const rows = corpus(seconds); store.replace(rows.slice(-500)); render(); await settle();
      lines = line(rows.slice(-500)); render(); await settle();
      const canvas = host.querySelector("canvas")!;
      const rect = canvas.getBoundingClientRect();
      canvas.dispatchEvent(new MouseEvent("mousemove", { bubbles: true, clientX: rect.left + 250, clientY: rect.top + 120 }));
      // A shared-cache calculation may arrive before or after chart hydration.
      lines = line(rows); render();
      store.replace(rows); render(); await settle();
      lines = line(rows); render(); await settle();
      if (!surface.current?.getVisibleRange()?.time) throw new Error("cold hydration lost the chart surface");
    }
    render(true); await settle();
    // A live follower owns exact fractional dates even with native subpanes.
    // Replacing the last candle must not resize either canvas to flush a tick.
    const latest = store.last()!;
    const linked = { from: Number(latest.time) - 152.25 * 300, to: Number(latest.time) - 7.75 * 300 };
    if (!surface.current!.setLinkedVisibleTimeRange(linked)) throw new Error("Linked view was rejected");
    await settle();
    const verifyDates = () => {
      const range = surface.current!.getVisibleRange()?.time;
      if (!range || Math.abs(range.from - linked.from) > .001 || Math.abs(range.to - linked.to) > .001) {
        throw new Error("Tick moved the linked dates " + JSON.stringify({ range, linked }));
      }
    };
    verifyDates();
    const sizes: MutationRecord[] = [];
    const observer = new MutationObserver(records => sizes.push(...records));
    const canvases = host.querySelectorAll(".chart-pane canvas");
    if (canvases.length < 6) throw new Error("Missing native subpane canvases");
    for (const canvas of canvases) observer.observe(canvas, { attributes: true, attributeFilter: ["width", "height"] });
    try {
      for (const close of [100.25, 100.5, 100.75]) {
        store.applyTick({ ...latest, close });
        await settle();
        verifyDates();
      }
      if (sizes.length) throw new Error("Same-bar updates resized canvas bitmaps " + sizes.length + " times");
    } finally { observer.disconnect(); }
    // An append changes the time axis. A later history correction must still
    // update the projected series and leave the user-owned range in place.
    const live = { ...latest, time: (Number(latest.time) + 300) as KlineBar["time"], is_closed: false };
    store.applyTick(live);
    await settle(); verifyDates();
    store.applyTick({ ...latest, close: 99.25 });
    await settle(); verifyDates();
    // Move the linked cursor to a visible forming candle. Its pixels and
    // price must change immediately, before the indicator catches up.
    linked.to = Number(live.time) + 2.25 * 300;
    if (!surface.current!.setLinkedVisibleTimeRange(linked)) throw new Error("Live view was rejected");
    await settle();
    if (!surface.current!.setLinkedCrosshairTime(Number(live.time))) throw new Error("Missing live crosshair");
    await settle();
    const plot = [...host.querySelectorAll<HTMLCanvasElement>(".chart-pane canvas")]
      .find(canvas => canvas.clientWidth > 250 && canvas.clientHeight > 50);
    if (!plot) throw new Error("Missing main plot");
    const beforeTick = plot.toDataURL();
    store.applyTick({ ...live, close: 101.75 });
    await settle(); verifyDates();
    if (plot.toDataURL() === beforeTick
      || !host.querySelector(".chart-main-ohlcv")?.textContent?.includes("101.75")) {
      throw new Error("Live candle or linked price did not repaint");
    }
    lines = line(store.snapshot()); render(true); await settle(); verifyDates();
    if (!host.querySelector(".indicator-pane-label")?.getAttribute("aria-label")?.includes("101.75")) {
      throw new Error("Subpane did not pick up the updated cursor value");
    }
    // A data publication during a drag must not discard its pointer-up handler.
    const handle = host.querySelector<HTMLElement>('.chart-pane-separator');
    if (!handle) throw new Error("No pane separator");
    const rect = handle.getBoundingClientRect();
    const start = { bubbles: true, button: 0, buttons: 1, clientX: rect.left + 100, clientY: rect.top + 4 };
    const end = { ...start, clientY: start.clientY - 30 };
    handle.dispatchEvent(new PointerEvent("pointerdown", start));
    handle.dispatchEvent(new PointerEvent("pointermove", end));
    render(true); await settle();
    handle.dispatchEvent(new PointerEvent("pointerup", { ...end, buttons: 0 }));
    await settle();
    const layout = changes[0];
    if (changes.length !== 1 || !layout || layout.order.join(",") !== "main,trade-flow-delta"
      || layout.heights.length !== 2 || layout.heights.some((h) => h <= 0)) {
      throw new Error("Pane resize was not published once after a live update: " + JSON.stringify(changes));
    }
    // Reproduce the constrained chart with a real native pane budget. A drag
    // must not be pushed back to 80px by an observer after the next paint.
    host.style.height = "270px";
    const viewport = host.querySelector<HTMLElement>(".chart-pane-scroll-viewport")!;
    handle.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
    await settle();
    viewport.scrollTop = viewport.scrollHeight;
    const offset = viewport.scrollTop;
    if (offset <= 0) throw new Error("Expected a scrolling chart");
    const before = changes.length;
    const down = { ...start, clientY: start.clientY + 65 };
    handle.dispatchEvent(new PointerEvent("pointerdown", start));
    handle.dispatchEvent(new PointerEvent("pointermove", down));
    await settle();
    handle.dispatchEvent(new PointerEvent("pointercancel", down));
    await settle();
    if (changes.length !== before || viewport.scrollTop !== offset) {
      throw new Error("Cancelled resize changed the saved layout or scroll position");
    }
    handle.dispatchEvent(new PointerEvent("pointerdown", start));
    handle.dispatchEvent(new PointerEvent("pointermove", down));
    await settle();
    const dragged = handle.style.top;
    handle.dispatchEvent(new PointerEvent("pointerup", { ...down, buttons: 0 }));
    await settle();
    if (changes.length !== before + 1 || changes.at(-1)?.heights[1] !== 50
      || viewport.scrollHeight !== viewport.clientHeight || handle.style.top !== dragged) {
      throw new Error("Scrolled pane resize bounced or lost its compact layout: " + JSON.stringify(changes));
    }
    handle.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
    await settle();
    if (viewport.scrollHeight <= viewport.clientHeight || changes.at(-1)!.heights[1]! < 79) {
      throw new Error("Double-click did not restore readable defaults");
    }
    return "real chart survives cold history, indicator publication and live, cancelled and scrolled pane resizes";
  } finally { flushSync(() => root.unmount()); host.remove(); style.remove(); }
}
