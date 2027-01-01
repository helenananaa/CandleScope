/** Real service review, native indicator picker and chart over the guarded desktop test server. */
import { useLayoutEffect, useMemo, useState } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import SingleChartPanes from "../../components/SingleChartPanes.js";
import { SeriesWindowStore } from "../../features/market-data/window/seriesWindowStore.js";
import type { MarketDataRuntime } from "../../features/market-data/useMarketDataRuntime.js";
import IndicatorPanel from "../../features/indicators/IndicatorPanel.js";
import { createActiveIndicatorPersistence } from "../../features/indicators/activeIndicatorStore.js";
import { useIndicatorRuntime } from "../../features/indicators/useIndicatorRuntime.js";
import type { IndicatorRuntime } from "../../features/indicators/indicatorRuntimeContract.js";
import { ExtensionPreview } from "../../features/plugins/ExtensionPreview.js";
import { unifiedManagementRequest } from "../../features/plugins/pluginPlatformApi.js";
import { epochSeconds, structuralMock } from "../testHelpers.js";

const board = "example.funding-board";
const source = "example.funding-rates";
const find = (selector: string) => document.querySelector<HTMLElement>(selector);

async function until(check: () => boolean, message: string) {
  const end = performance.now() + 8000;
  while (!check()) {
    if (performance.now() > end) throw Error(message + " · " + document.body.innerText.slice(0, 480));
    await new Promise(resolve => setTimeout(resolve, 20));
  }
}

export async function checkSharedSeries(host: { sessionToken: string; csrfToken: string; revision: number }) {
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: location.origin + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const interval = 8 * 3600;
  const end = Math.floor(Date.now() / 1000 / interval) * interval;
  const storage = "p6-service-study";
  const persistence = createActiveIndicatorPersistence(storage);
  const root = createRoot(document.getElementById("checks")!);
  let runtime: IndicatorRuntime;
  let liveStore: SeriesWindowStore;
  const heap = () => (performance as Performance & { memory?: { usedJSHeapSize: number } }).memory?.usedJSHeapSize ?? null;
  let reads = 0, writes = 0;
  const requested: string[] = [];
  const original = window.fetch;
  window.fetch = async (url, init) => {
    const path = new URL(String(url), location.href).pathname;
    if (path.endsWith("/presets") || path.endsWith("/custom")) return Response.json([]);
    if (path.endsWith("/extensions/service")) writes++;
    if (path.endsWith("/extensions/read")) {
      if (!String(init?.body).includes('"pluginId":"' + board + '"')) throw Error("Unexpected provider call");
      requested.push((JSON.parse(String(init?.body)) as { market: { symbol: string } }).market.symbol);
      reads++;
    }
    return original(url, init);
  };
  function Chart({ symbol, picker }: { symbol: string; picker: boolean }) {
    const store = useMemo(() => {
      const data = new SeriesWindowStore({ intervalSeconds: interval, seriesKey: symbol });
      data.replace(Array.from({ length: 42 }, (_, i) => ({ time: epochSeconds(end - (41 - i) * interval),
        open: 100, close: 101, high: 102, low: 98 })));
      return data;
    }, [symbol]);
    const meta = useMemo(() => ({
      seriesKey: store.seriesKey, status: "ready", source: "fixture", committedAt: 1, version: 1,
    }), [store]);
    const marketData = useMemo(() => structuralMock<MarketDataRuntime>({
      view: { bars: store.snapshot(), seriesStore: store, meta, wsStatus: "live" },
      status: { activeChartReady: true, initialHistoryPending: false }, actions: {},
    }), [meta, store]);
    const [active, setActive] = useState(() => persistence.load());
    const controlled = useMemo(() => ({
      controlled: true, load: () => active, save: (items: typeof active) => { persistence.save(items); setActive(items); },
    }), [active]);
    const current = useIndicatorRuntime({ autoAddVolume: false, liveExtensions: true, interval: "8h",
      symbol, sessionKey: symbol, exchange: "binance", marketType: "spot", marketData,
      indicatorPersistence: controlled, seriesReady: 1 });
    useLayoutEffect(() => { runtime = current; liveStore = store; });
    const { view, actions } = current;
    return <>
      <div id="preview" className="extension-manager"><ExtensionPreview pluginId={board} /></div>
      <div id="chart"><SingleChartPanes symbol={symbol} interval="8h" datasetKey={symbol} seriesStore={store}
        dataMeta={meta} theme="dark" customBg="" upColor="#22c9a7" downColor="#ec6173"
        drawingReadOnly followLatest={false} mainOverlayLines={view.mainOverlayLines} subPanes={view.subPanes} /></div>
      <IndicatorPanel isOpen={picker} onClose={() => {}} activeIndicators={view.activeIndicators}
        onAddIndicator={actions.addIndicator} onRemoveIndicator={actions.removeIndicator}
        onToggleVisibility={actions.toggleVisibility} onUpdateParams={actions.updateIndicatorParams}
        onUpdateScript={actions.updateIndicatorScript} computing={false} />
    </>;
  }
  const show = (symbol: string, picker = false, key = "first") =>
    flushSync(() => root.render(<Chart key={key} symbol={symbol} picker={picker} />));
  const series = () => runtime.view.subPanes.find(p => p.owner?.id.endsWith(":histogram"))?.lines[0];
  const latest = () => series()?.data.at(-1)?.value;
  async function approve() {
    await until(() => !!find('[data-service-state="pending"]'), "No service review");
    find("#preview input[type=checkbox]")!.click();
    await until(() => !!find("#preview .extension-service button:enabled"), "No approval button");
    find("#preview .extension-service button")!.click();
    await until(() => !!find('[data-service-state="approved"]'), "Approval failed");
  }
  try {
    show("BTCUSDT", true);
    const selector = '[data-indicator-id$=":histogram"] .indicator-add-btn';
    await until(() => !!find('[data-service-state="pending"]'), "Missing pending request");
    if (find(selector) || reads) throw Error("Shared source before approval");
    await approve();
    await until(() => !!find(selector), "No shared study in picker");
    const start = performance.now();
    find(selector)!.click();
    await until(() => latest() === 0.012 && !!find("#chart .indicator-pane-label"), "No shared histogram");
    const firstStudyMs = Math.round(performance.now() - start);
    const points = series()!.data.length;
    if (series()?.type !== "histogram" || points !== 42) throw Error("Incorrect shared plot");
    const heapBefore = heap();
    const tickStart = performance.now();
    const last = liveStore!.snapshot().at(-1)!;
    // Mutate the live bar, keeping the eight-hour settlement and the asset fixed.
    // Rendering ticks should never spend additional source quota.
    const ticks = 1000;
    for (let n = 1; n <= ticks; n++) {
      liveStore!.applyTick({ ...last, close: 101 + n / ticks, is_closed: false });
      if (!(n % 50)) {
        await new Promise(resolve => requestAnimationFrame(resolve));
        if (latest() !== 0.012 || reads !== 1) throw Error("A tick discarded or reloaded the settlement");
      }
    }
    const tickMs = Math.round(performance.now() - tickStart);
    const heapAfter = heap();
    if (liveStore!.snapshot().at(-1)?.close !== 102) throw Error("Live bar did not advance");
    show("ETHUSDT");
    await until(() => latest() === -0.008, "Symbol change did not rebind");
    show("XRPUSDT");
    await until(() => latest() === undefined, "Unapproved asset retained a value");
    show("BTCUSDT");
    await until(() => latest() === 0.012, "Missing original market");
    find("#preview .extension-service button")!.click();
    await until(() => !series() && !!find('[data-service-state="pending"]'), "Revoked data still visible");
    const saved = localStorage.getItem(storage) ?? "";
    if (!saved.includes("indicator/1") || /reviewId|credentialRevision|instanceId|observations/.test(saved))
      throw Error("Unsafe saved study");
    show("BTCUSDT", false, "restored");
    await approve();
    await until(() => latest() === 0.012, "Saved study was not restored after a new grant");
    await unifiedManagementRequest("/change", { action: "disable", id: source, revision: host.revision });
    await until(() => !series() && !!find('[data-service-state="SERVICE_UNAVAILABLE"]'), "Provider disable failed");
    if (writes !== 3) throw Error("Unexpected grant writes");
    if (requested.join(",") !== "BTCUSDT,ETHUSDT,BTCUSDT,BTCUSDT") throw Error("Unexpected reads " + requested.join(","));
    return { firstStudyMs, points, reads, writes, ticks, tickMs, heapBefore, heapAfter, heapAfterDisable: heap() };
  } finally {
    root.unmount();
    window.fetch = original;
  }
}
