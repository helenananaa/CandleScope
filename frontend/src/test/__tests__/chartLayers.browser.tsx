import { useLayoutEffect, useMemo, useState } from "react";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import "../../index.css";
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

import activity from "../../../../examples/unified-plugins/paged-activity/manifest.json";
import channel from "../../../../examples/unified-plugins/range-channel/manifest.json";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}
async function until(check: () => boolean, why: string) {
  const end = performance.now() + 10000;
  while (!check()) {
    assert(performance.now() < end, why + " · " + document.body.innerText.slice(-360));
    await new Promise(resolve => setTimeout(resolve, 15));
  }
}

export async function checkChartLayers(host: { sessionToken: string; csrfToken: string; revision: number }) {
  const day = 86400;
  const today = Math.floor(Date.now() / (day * 1000));
  const bars = Array.from({ length: 151 }, (_, i) => {
    const close = 100 + Math.floor(i / 4) + (i === 129 ? 8 : 0);
    return { time: epochSeconds((today - 150 + i) * day), open: close - 1, close,
      high: close + 2, low: close - 3, volume: 5, is_closed: i < 150 };
  });
  const storage = "chart-layers-browser";
  const persistence = createActiveIndicatorPersistence(storage);
  const root = createRoot(document.getElementById("checks")!);
  let runtime: IndicatorRuntime;
  let liveStore: SeriesWindowStore;
  let calculations = 0, spacing = 0;
  const viewport = (range: { barSpacing?: number }) => { spacing = range.barSpacing ?? spacing; };
  const oldFetch = window.fetch;
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: location.origin + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  window.fetch = async (url, init) => {
    const path = new URL(String(url), location.href).pathname;
    if (path.endsWith("/presets") || path.endsWith("/custom")) return Response.json([]);
    if (path.endsWith("/extensions/read")) {
      const payload = JSON.parse(String(init?.body)) as {
        id: string; bars?: Record<string, unknown>[]; params: Record<string, unknown>;
      };
      if (payload.bars) {
        assert(payload.id === "channel" && Object.keys(payload.params).join() === "period"
          && Object.keys(payload.bars[0]!).join() === "high,low,close,volume,closed", "Undeclared inputs");
        calculations++;
      }
    }
    return oldFetch(url, init);
  };
  function Cell({ symbol, enabled, picker }: { symbol: string; enabled: boolean; picker: boolean }) {
    const store = useMemo(() => {
      const data = new SeriesWindowStore({ intervalSeconds: day, seriesKey: symbol });
      data.replace(bars);
      return data;
    }, [symbol]);
    const meta = useMemo(() => ({
      seriesKey: store.seriesKey, status: "ready", source: "fixture", committedAt: 1, version: 1,
    }), [store]);
    // Like the live chart, the store and metadata keep their identities during a tick.
    const marketData = useMemo(() => structuralMock<MarketDataRuntime>({
      view: { bars: store.snapshot(), seriesStore: store, meta, wsStatus: "live" },
      status: { activeChartReady: true, initialHistoryPending: false }, actions: {},
    }), [store, meta]);
    const [definitions, setDefinitions] = useState(() => persistence.load());
    const controlled = useMemo(() => ({
      controlled: true,
      load: () => definitions,
      save: (list: typeof definitions) => { persistence.save(list); setDefinitions(list); },
    }), [definitions]);
    const current = useIndicatorRuntime({ autoAddVolume: false, liveExtensions: enabled, interval: "1d",
      symbol, sessionKey: symbol, exchange: "binance", marketType: "spot", marketData,
      indicatorPersistence: controlled, seriesReady: 1 });
    useLayoutEffect(() => { runtime = current; liveStore = store; });
    const { view, actions } = current;
    return <>
      <div id="preview" className="extension-manager">
        <div className="extension-item"><header><strong>{activity.name}</strong> {activity.version}</header>
          <ExtensionPreview pluginId={activity.id} />
        </div>
        <small>BTCUSDT · 1D · Simulated data</small>
      </div>
      <div id="chart">
        <SingleChartPanes symbol={symbol} interval="1d" datasetKey={symbol} seriesStore={store} dataMeta={meta}
          theme="dark" customBg="" upColor="#22c9a7" downColor="#ec6173" drawingReadOnly followLatest={false}
          indicatorMarkers={view.markers} indicatorFills={view.fills}
          onViewportRangeChange={viewport} mainOverlayLines={view.mainOverlayLines} subPanes={view.subPanes} />
      </div>
      <IndicatorPanel isOpen={picker} onClose={() => {}} activeIndicators={view.activeIndicators}
        onAddIndicator={actions.addIndicator} onRemoveIndicator={actions.removeIndicator}
        onToggleVisibility={actions.toggleVisibility} onUpdateParams={actions.updateIndicatorParams}
        onUpdateScript={actions.updateIndicatorScript} computing={false} />
    </>;
  }
  const show = (symbol = "BTCUSDT", enabled = true, key = "original", picker = false) =>
    flushSync(() => root.render(<Cell key={key} symbol={symbol} enabled={enabled} picker={picker} />));
  const add = async (id: string) => {
    const selector = '[data-indicator-id$=":' + id + '"] .indicator-add-btn';
    await until(() => !!document.querySelector(selector), "Missing plugin preset " + id);
    document.querySelector<HTMLButtonElement>(selector)!.click();
    await until(() => runtime.view.activeIndicators.some(row => row.id.endsWith(":" + id)
      && !!row.lines?.[0]?.data.length), "No plugin result " + id);
  };
  const line = (name: string) => runtime.view.mainOverlayLines.find(l => l.localId === name);
  const score = () => runtime.view.subPanes[0]?.lines.find(l => l.localId === "score");
  const pages = () => Number(document.querySelector("[data-series-pages]")?.getAttribute("data-series-pages"));
  try {
    show("BTCUSDT", true, "original", true);
    await until(() => !!document.querySelector("[data-series-load]"), "No preview");
    document.querySelector<HTMLButtonElement>("[data-series-load]")!.click();
    await until(() => pages() === 5, "Initial window");
    document.querySelector<HTMLInputElement>("[data-series-range]")!.click();
    await until(() => !!document.querySelector("[data-series-from]"), "Range switch");
    const set = (selector: string, stamp: number) => {
      const input = document.querySelector<HTMLInputElement>(selector)!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, new Date(stamp).toISOString().slice(0, -1));
      input.dispatchEvent(new Event("input", { bubbles: true }));
    };
    set("[data-series-from]", 20000 * day * 1000);
    set("[data-series-until]", 20008 * day * 1000);
    await until(() => !pages(), "Range retained old result");
    document.querySelector<HTMLButtonElement>("[data-series-load]")!.click();
    await until(() => pages() === 2, "Explicit range");
    const rangePages = pages();
    const start = performance.now();
    await add("channel");
    const firstMs = Math.round(performance.now() - start);
    await add("activity-combined");
    show();
    await until(() => !!line("upper") && !!score() && document.querySelectorAll("#chart canvas").length > 2,
      "Missing lines");
    const mainLines = runtime!.view.mainOverlayLines.length;
    assert(mainLines === 3 && runtime!.view.fills.length === 1 && runtime!.view.markers.some(m =>
      m.data.some(p => p.time === bars[129]!.time)), "Chart layers not bound");
    assert(score()!.data.some(p => p.color === "transparent"), "External data gap bridged");
    assert(line("upper")!.data.length === bars.length - 20, "Warmup not respected");
    const id = line("upper")!.indicatorId!;
    const before = calculations;
    flushSync(() => runtime.actions.updateIndicatorParams(id, { period: 20, show_band: false, color_upper: "#e93bc3" }));
    await until(() => !runtime.view.fills.length && line("upper")?.color === "#e93bc3", "Layer toggle");
    await until(() => Array.from(document.querySelectorAll<HTMLCanvasElement>("#chart canvas")).some(canvas => {
      if (!canvas.width || !canvas.height) return false;
      const data = canvas.getContext("2d")?.getImageData(0, 0, canvas.width, canvas.height).data;
      if (!data) return false;
      for (let i = 0; i < data.length; i += 4)
        if (data[i] === 233 && data[i + 1] === 59 && data[i + 2] === 195) return true;
      return false;
    }), "Missing custom color on chart");
    assert(calculations === before, "Recolor caused a calculation");
    const canvas = document.querySelector<HTMLCanvasElement>("#chart canvas")!;
    const rect = canvas.getBoundingClientRect();
    const oldSpacing = spacing;
    const clientX = rect.left + rect.width / 2, clientY = rect.top + rect.height / 2;
    document.elementFromPoint(clientX, clientY)!.dispatchEvent(new WheelEvent("wheel",
      { bubbles: true, cancelable: true, deltaY: -150, clientX, clientY }));
    await until(() => spacing > 0 && spacing !== oldSpacing, "Wheel zoom did not change viewport");
    const zoomedSpacing = spacing;
    assert(line("upper")!.data.length === bars.length - 20, "Zoom changed calculation");
    flushSync(() => runtime.actions.updateIndicatorParams(id, { period: 5, show_band: false, color_upper: "#e93bc3" }));
    await until(() => line("upper")?.data.length === bars.length - 5, "Period change");
    const last = bars.at(-1)!;
    const tick = performance.now();
    liveStore!.applyTick({ ...last, high: 201, close: 200, is_closed: true });
    await until(() => runtime.view.markers.some(m => m.data.at(-1)?.time === last.time), "Missing new marker");
    const tickMs = Math.round(performance.now() - tick);
    const btc = score()!.data.at(-1)!.value;
    show("ETHUSDT", true, "restored");
    await until(() => !!score()?.data.length && score()!.data.at(-1)!.value !== btc
      && line("upper")?.data.length === bars.length - 5, "Rebind new market");
    assert(!runtime!.view.fills.length && line("upper")!.color === "#e93bc3"
      && !/instanceId|credentialRevision|observations|checkpoint/.test(localStorage.getItem(storage)!), "Style restoration");
    flushSync(() => runtime.actions.removeIndicator(id));
    await until(() => !runtime.view.mainOverlayLines.length && !runtime.view.markers.length, "Removal retained output");
    const next = await unifiedManagementRequest("/change",
      { action: "disable", id: activity.id, revision: host.revision }) as { revision: number };
    await unifiedManagementRequest("/change", { action: "disable", id: channel.id, revision: next.revision });
    await until(() => !runtime.view.subPanes.length, "Disabled service retained output");
    return { mainLines, rangePages, calculations, firstMs, tickMs, oldSpacing, zoomedSpacing };
  } finally {
    root.unmount();
    localStorage.removeItem(storage);
    window.fetch = oldFetch;
  }
}
