import { loadPaneHeights, savePaneHeights } from "../../features/chart-session/paneLayoutStorage.js";
import { act, createRef } from "react";
import { createRoot } from "react-dom/client";
import SingleChartPanes from "../../components/SingleChartPanes.js";
import type { ChartSurfaceHandle } from "../useChartSurfaceRuntime.js";
import { SeriesWindowStore } from "../../features/market-data/window/seriesWindowStore.js";
import type { KlineBar } from "../../features/market-data/marketDataTypes.js";

const assert = (condition: unknown, message: string) => { if (!condition) throw new Error(message); };

/** Exercise the production React surface, not a copy of its range calculation. */
export async function checkReplayInitialPane() {
  for (const scenario of ["linked", "restore", "reorder", "resize"] as const) await checkPaneChange(scenario);
  const host = document.createElement("div"), style = document.createElement("style");
  host.style.cssText = "width:700px;height:400px;position:relative;display:flex";
  style.textContent = ".qa-initial-pane .chart-area{position:relative;flex:1;height:100%;min-width:0}.qa-initial-pane .chart-pane{position:absolute;inset:0}.qa-initial-pane .chart-return-to-realtime{position:absolute;bottom:0;right:0}.qa-initial-pane .pane-overlay-anchor{position:absolute;left:10px}";
  host.className = "qa-initial-pane"; document.head.append(style); document.body.append(host);
  const root = createRoot(host), surface = createRef<ChartSurfaceHandle>();
  const rows: KlineBar[] = Array.from({ length: 628 }, (_, i) => ({ time: (1_800_000_000 + i * 60) as KlineBar["time"],
    open: 100 + i, high: 102 + i, low: 99 + i, close: 101 + i, volume: 10 }));
  const store = new SeriesWindowStore({ seriesKey: "initial-pane" }); store.replace(rows.slice(-128));
  const paneId = "separate-initial-rsi";
  const render = (ready: boolean) => root.render(<SingleChartPanes ref={surface} seriesStore={store}
    symbol="FIXTURE" interval="1m" datasetKey="initial-pane" theme="dark" customBg="" upColor="#00aa00" downColor="#aa0000"
    drawingReadOnly followLatest={false} subPanes={[{ id: paneId, label: "RSI", statusText: ready ? null : "Calculating 25%",
      lines: ready ? [{ id: "rsi", pane: "separate", name: "RSI", data: rows.slice(-128).map(row => ({ time: Number(row.time), value: 50 })) }] : [] }]} />);
  const settle = async () => { await act(async () => { await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))); }); };
  try {
    await act(async () => render(false)); await settle();
    const label = host.querySelector(`.indicator-pane-label[data-pane-id="${paneId}"]`);
    assert(label?.textContent?.includes("Calculating 25%"), "configured pending pane is missing on the real chart");
    assert(surface.current?.setLinkedVisibleTimeRange({ from: Number(rows[510]!.time), to: Number(rows[550]!.time) }), "chart viewport was not ready");
    await settle();
    assert(host.querySelector(".chart-return-to-realtime"), "historical view has no return control before prepend");
    const before = surface.current!.getVisibleRange();
    await act(async () => { store.applyRange(rows.slice(0, 500)); }); await settle();
    const after = surface.current!.getVisibleRange();
    assert(host.querySelector(".chart-return-to-realtime"), "history prepend hid the return control although the latest bar is off screen");
    assert(JSON.stringify(before?.time) === JSON.stringify(after?.time), `prepend moved the time viewport: ${JSON.stringify({ before, after })}`);
    await act(async () => render(true)); await settle();
    assert(host.querySelector(`.indicator-pane-label[data-pane-id="${paneId}"]`) === label, "ready indicator remounted its label/pane");
    assert(!label?.textContent?.includes("Calculating"), "ready pane retained its preparation label");
    await act(async () => { (host.querySelector(".chart-return-to-realtime") as HTMLButtonElement).click(); }); await settle();
    const latest = surface.current!.getVisibleRange();
    assert(!host.querySelector(".chart-return-to-realtime") && (latest?.logical?.to ?? 0) >= 627, "return control did not restore the real latest bar");
    return { name: "real chart keeps preparation pane, historical viewport and return control through prepend", status: "PASS", before, after, latest };
  } finally { await act(async () => root.unmount()); host.remove(); style.remove(); }
}

/** Exercise transitions with the actual chart, including the pane-local pointer origin. */
export async function checkPaneChange(scenario: "linked" | "restore" | "reorder" | "resize") {
  const host = document.createElement("div"), style = document.createElement("style");
  host.className = "qa-pane-change";
  host.style.cssText = "width:800px;height:420px;position:relative;display:flex";
  style.textContent = ".qa-pane-change .chart-area{position:relative;flex:1;height:100%;min-width:0}.qa-pane-change .chart-pane{position:absolute;inset:0}.qa-pane-change .pane-overlay-anchor{position:absolute;left:0}";
  document.head.append(style); document.body.append(host);
  const root = createRoot(host), surface = createRef<ChartSurfaceHandle>();
  const key = "pane-" + crypto.randomUUID();
  const store = new SeriesWindowStore({ seriesKey: key });
  const rows: KlineBar[] = Array.from({ length: 128 }, (_, i) => ({
    time: (1_800_000_000 + i * 60) as KlineBar["time"], open: 100, high: 103, low: 99, close: 101, volume: 10,
  }));
  store.replace(rows);
  let finish!: (ok: boolean) => void;
  const restore = () => new Promise<boolean>(resolve => { finish = resolve; });
  const panes = [{ id: "rsi", label: "RSI", lines: [{ id: "rsi", pane: "separate", name: "RSI",
    data: rows.map((row, i) => ({ time: Number(row.time), value: 50 + i % 10 })) }] }];
  const previous = loadPaneHeights();
  if (scenario === "reorder") {
    panes.push({ id: "macd", label: "MACD", lines: [{ ...panes[0]!.lines[0]!, id: "macd" }] });
    savePaneHeights({ ...previous, [key + ":single-v2:macd,rsi"]: [210, 80, 130] });
  }
  const render = (type: "candlestick" | "renko") => root.render(<SingleChartPanes ref={surface}
    dataMeta={{ seriesKey: store.seriesKey, version: store.version, status: "ready", source: "test", committedAt: null }}
    seriesStore={store} datasetKey={key} symbol="TEST" interval="1m" chartType={type} theme="dark"
    customBg="" upColor="#00aa00" downColor="#aa0000" paneLayoutScope={key} drawingKeyBase={key}
    rightWindowTruncated={scenario === "restore"} onRestoreLatestWindow={restore}
    drawingTool={scenario === "resize" ? "text" : null} drawingSnapEnabled={false}
    subPanes={scenario === "resize" || scenario === "reorder" ? panes : []} />);
  const settle = async () => {
    for (let i = 0; i < 5; i++) await act(async () => { await new Promise(requestAnimationFrame); });
  };
  try {
    await act(async () => render("candlestick")); await settle();
    if (scenario === "linked") {
      const row = rows.at(-2)!;
      await act(async () => { surface.current!.setLinkedCrosshairTime(row.time); });
      await settle();
      const legend = () => host.querySelector(".chart-main-ohlcv")?.textContent ?? "";
      await act(async () => { store.replace(rows.map(item => item === row ? { ...item, volume: 765, high: 109 } : item)); });
      await settle();
      assert(legend().includes("765") && legend().includes("109"), "Linked legend kept stale OHLCV: " + legend());
      await act(async () => { store.replace(rows.map(item => item === row ? { ...item, close: 102.75 } : item)); });
      await settle();
      assert(legend().includes("102.75") && !legend().includes("765"), "Linked close did not refresh");
    } else if (scenario === "restore") {
      const button = () => host.querySelector<HTMLButtonElement>(".chart-return-to-realtime")!;
      await act(async () => { button().click(); });
      assert(button().disabled, "Restore was not pending");
      await act(async () => render("renko")); await settle();
      await act(async () => finish(false)); await settle();
      assert(!button().disabled, "Chart switch left return-to-latest disabled");
    } else if (scenario === "reorder") {
      const bar = (id: string) => host.querySelector<HTMLElement>(`.pane-control-bar[data-pane-id="${id}"]`)!;
      const height = (id: string) => parseFloat(bar(id).style.getPropertyValue("--pane-label-max-height"));
      const macd = height("macd"), rsi = height("rsi");
      assert(macd > rsi, "Expected distinct MACD and RSI heights");
      await act(async () => bar("macd").querySelector("button")!.click()); await settle();
      assert(parseFloat(bar("macd").style.top) < parseFloat(bar("rsi").style.top), "MACD did not move up");
      assert(Math.abs(height("macd") - macd) < 5 && Math.abs(height("rsi") - rsi) < 5,
        "Heights followed positions instead of panes: " + JSON.stringify([macd, rsi, height("macd"), height("rsi")]));
    } else {
      const pane = host.querySelector(".chart-pane")!;
      const pointer = async (kind: string, y: number) => {
        const rect = pane.getBoundingClientRect();
        await act(async () => { pane.dispatchEvent(new PointerEvent(kind, {
          pointerType: "mouse", pointerId: 1, bubbles: true, cancelable: true,
          clientX: rect.left + 380, clientY: rect.top + y, button: 0,
        })); });
      };
      await pointer("pointermove", 335);
      for (let i = 0; i < 30 && !surface.current?.getDrawingPaneApis?.().get("rsi")?.control?.isReady(); i++) await settle();
      assert(surface.current?.getDrawingPaneApis?.().get("rsi")?.control?.isReady(), "RSI drawing host not ready");
      await settle();
      host.style.height = "720px";
      await settle(); await settle();
      await pointer("pointermove", 585); await settle();
      await pointer("pointerdown", 585); await pointer("pointerup", 585); await settle();
      const note = host.querySelector<HTMLElement>(".text-edit-overlay");
      assert(note && Math.abs(parseFloat(note.style.top) - 585) < 2, "Resized lower pane missed the drawing press");
    }
  } finally {
    await act(async () => root.unmount()); host.remove(); style.remove();
    if (scenario === "reorder") savePaneHeights(previous);
  }
}
