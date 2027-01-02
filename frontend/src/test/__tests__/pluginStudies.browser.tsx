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
import { providedBarsIndicatorSupport } from "../../features/indicators/useProvidedBarsIndicatorRuntime.js";
import type { IndicatorRuntime } from "../../features/indicators/indicatorRuntimeContract.js";
import { ExtensionPreview } from "../../features/plugins/ExtensionPreview.js";
import { unifiedManagementRequest } from "../../features/plugins/pluginPlatformApi.js";
import { epochSeconds, structuralMock } from "../testHelpers.js";
import social from "../../../../examples/unified-plugins/social-data/manifest.json";
import average from "../../../../examples/unified-plugins/close-average/manifest.json";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}
async function until(check: () => boolean, why: string) {
  const end = performance.now() + 4000;
  while (!check()) {
    assert(performance.now() < end, why + " · " + document.body.innerText.slice(-360));
    await new Promise(resolve => setTimeout(resolve, 15));
  }
}

/** The Windows integration test supplies an ephemeral test host. In browser-only CI
 * the same UI runs with controlled receipts built from the public examples. */
export async function checkPluginStudies(host?: { sessionToken: string; csrfToken: string; revision: number }) {
  const oldFetch = window.fetch;
  const start = 1704067200, day = 86400;
  const price = (i: number) => Math.round(900 + i * 2 + 37 * Math.sin(i / 6)
    + 16 * Math.cos(i / 2) + 13 * Math.sin(i * 2.1));
  const bars = Array.from({ length: 97 }, (_, i) => {
    const open = price(i - 1), close = price(i);
    return { time: epochSeconds(start + i * day), open, close,
      high: Math.max(open, close) + 7, low: Math.min(open, close) - 6, volume: 5 };
  });
  const averageOf = (period: number) => bars.slice(-period).reduce((sum, bar) => sum + bar.close, 0) / period;
  const storage = "plugin-studies-browser";
  const persistence = createActiveIndicatorPersistence(storage);
  const root = createRoot(document.getElementById("checks")!);
  let runtime: IndicatorRuntime;
  let active = true, requests = 0, calculations = 0, unexpected = 0;
  let denied = false;
  const rejectedReads: { id: string; at: number; signal?: AbortSignal | null }[] = [];
  let liveStore: SeriesWindowStore;
  let pending: (() => void) | undefined;
  const sessionToken = host?.sessionToken ?? "s".repeat(40);
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: location.origin + "/api/v2/plugins", sessionToken, csrfToken: host?.csrfToken ?? "c".repeat(40),
  };
  const catalog = [social, average].flatMap(plugin => plugin.contributions.map(item => ({
    ...item, pluginId: plugin.id, instanceId: "a".repeat(32), credentialRevision: "", modes: ["live"],
  })));
  window.fetch = async (url, init) => {
    const path = new URL(String(url), location.href).pathname;
    if (path.endsWith("/presets") || path.endsWith("/custom")) return Response.json([]);
    if (!path.startsWith("/api/")) return oldFetch(url, init);
    if (new Headers(init?.headers).get("X-CandleScope-Plugin-Session") !== sessionToken) {
      unexpected++;
      throw new Error("Missing desktop session");
    }
    if (host && (path.endsWith("/extensions") || path.endsWith("/change"))) return oldFetch(url, init);
    if (path.endsWith("/extensions")) return Response.json({ contributions: active ? catalog : [] });
    if (!path.endsWith("/extensions/read")) {
      unexpected++;
      throw new Error("Unexpected indicator path " + path);
    }
    const request = JSON.parse(String(init?.body)) as {
      id: string; instanceId: string; mode: string; market?: { symbol: string }; close?: number[];
      params?: { period: number };
    };
    const { id, instanceId, close, market, params } = request;
    assert(request.mode === "live", "Non-live request");
    if (close) calculations++;
    if (denied && market?.symbol === "BTCUSDT") {
      rejectedReads.push({ id, at: performance.now(), signal: init?.signal ?? null });
      return Response.json({ detail: { code: "AUTH_REFUSED" } }, { status: 403 });
    }
    if (host) {
      if (market) requests++;
      const response = await oldFetch(url, init);
      if (market?.symbol === "ETHUSDT") await new Promise<void>(done => { pending = done; });
      return response;
    }
    if (id === "average" && close && params && !market) {
      const values = close.map((_, i) => i + 1 < params.period ? null
        : close.slice(i + 1 - params.period, i + 1).reduce((a, b) => a + b, 0) / params.period);
      return Response.json({ id, instanceId, result: { values } });
    }
    assert(id === "social" && market && !close, "Provider received chart inputs");
    requests++;
    if (market.symbol === "ETHUSDT") await new Promise<void>(done => { pending = done; });
    const observations = Array.from({ length: 96 }, (_, i) => ({
      eventTimeMs: (start + i * day) * 1000, availableAtMs: (start + i * day + 1) * 1000, revision: 1,
      values: { mentions: 100 + (i * 17) % 91 + (i % 11 === 0 ? 400 : 0),
        sentiment: i === 0 ? 0 : i === 2 ? null : i === 95 ? 63 : Math.round(55 + 22 * Math.sin(i / 6) + 7 * Math.sin(i)) },
    }));
    return Response.json({ id, instanceId, result: { asset: market.symbol === "BTCUSDT" ? "bitcoin" : "ethereum",
      observedAtMs: Date.now(), observations } });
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
        <div className="extension-item"><header><strong>{social.name}</strong> {social.version}</header>
          <ExtensionPreview pluginId={social.id} />
        </div>
        <small>BTCUSDT · 1D · Simulated data</small>
      </div>
      <div id="chart">
        <SingleChartPanes symbol={symbol} interval="1d" datasetKey={symbol} seriesStore={store} dataMeta={meta}
          theme="dark" customBg="" upColor="#22c9a7" downColor="#ec6173" drawingReadOnly followLatest={false}
          mainOverlayLines={view.mainOverlayLines} subPanes={view.subPanes} />
      </div>
      <IndicatorPanel initialTab={definitions.length ? "active" : "presets"} isOpen={picker} onClose={() => {}} activeIndicators={view.activeIndicators}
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
    await until(() => runtime.view.subPanes.some(p => p.owner?.id.endsWith(":" + id)
      && p.lines[0]?.data.length), "No plugin result " + id);
  };
  const series = (id: string) => runtime.view.subPanes.find(p => p.owner?.id.endsWith(":" + id))?.lines[0];
  try {
    show("BTCUSDT", true, "original", true);
    await until(() => !!document.querySelector("#preview button"), "Preview unavailable");
    assert(requests === 0, "Opening plugin UI spent quota");
    const previewStart = performance.now();
    document.querySelector<HTMLButtonElement>("#preview button")!.click();
    await until(() => document.querySelector("#preview")!.textContent!.includes("63"), "No preview value");
    const previewMs = Math.round(performance.now() - previewStart);
    await add("mentions");
    const afterFirstSource = requests;
    await add("sentiment");
    const averageStart = performance.now();
    await add("average");
    const firstAverageMs = Math.round(performance.now() - averageStart);
    show();
    assert(requests === afterFirstSource, "Adding another plot restarted the series subscription");
    assert(series("mentions")?.type === "histogram" && series("sentiment")?.type === "line", "Plot type lost");
    const data = series("sentiment")!.data;
    assert(data[0]?.time === start + day && data[0].value === 0, "Premature publication or zero lost");
    assert(!data.some(v => v.time === start + day * 3) && data.at(-1)?.value === 63, "Null gap lost");
    assert(data[1]?.color === "transparent", "Line connects across missing data");
    assert(series("average")?.data.at(-1)?.value === averageOf(20), "Wrong close average");
    await until(() => document.querySelectorAll("#chart .indicator-pane-label").length === 3
      && !!document.querySelector("#chart canvas"), "Missing rendered panes");
    const painted = new Set<string>();
    if (new URLSearchParams(location.search).has("capture")) {
      await new Promise(resolve => setTimeout(resolve, 500));
      const capture = window as Window & { __replayNoteCapture?: string };
      capture.__replayNoteCapture = "plugin-studies";
      await until(() => !capture.__replayNoteCapture, "No screenshot receipt");
    }
    await until(() => {
      for (const canvas of document.querySelectorAll<HTMLCanvasElement>("#chart canvas")) {
        if (!canvas.width || !canvas.height) continue;
        const ctx = canvas.getContext("2d");
        if (!ctx) continue;
        const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        for (let i = 0; i < pixels.length; i += 4) {
          const rgb = (pixels[i]! << 16) | (pixels[i + 1]! << 8) | pixels[i + 2]!;
          if (rgb === 0x3b82f6) painted.add("histogram");
          if (rgb === 0xf59e0b) painted.add("line");
        }
      }
      return painted.size === 2;
    }, "Missing histogram or sentiment pixels").catch((error: unknown) => {
      throw new Error("Detected plots " + [...painted].join(", ") + " · " + String(error));
    });
    assert(!providedBarsIndicatorSupport(runtime!.view.activeIndicators[0]!).supported, "Replay was enabled");
    const saved = localStorage.getItem(storage)!;
    assert(saved.includes("indicator/1") && !/instanceId|credentialRevision|observations/.test(saved), "Bad persistence");
    const averageId = series("average")!.indicatorId!;
    flushSync(() => runtime.actions.updateIndicatorParams(averageId, { period: 3 }));
    await until(() => series("average")?.data.at(-1)?.value === averageOf(3), "Parameters ignored");
    assert(requests === afterFirstSource && series("sentiment")?.data.at(-1)?.value === 63,
      "Editing the calculation discarded unrelated output");
    const baseline = { requests, calculations };
    const last = bars.at(-1)!;
    const tickMs = [];
    for (let batch = 1; batch <= 3; batch++) {
      const at = performance.now();
      for (let n = 1; n <= 12; n++) {
        const close = last.close + (batch - 1) * 12 + n;
        liveStore!.applyTick({ ...last, high: Math.max(last.high, close), close, is_closed: false });
      }
      await until(() => Math.abs((series("average")?.data.at(-1)?.value ?? NaN) - (averageOf(3) + batch * 4)) < 1e-8,
        "Store ticks did not advance the calculation");
      tickMs.push(Math.round(performance.now() - at));
    }
    const tickCalls = calculations - baseline.calculations;
    assert(tickCalls === 3 && requests === baseline.requests, "Ticks were not coalesced or consumed source quota");
    show("ETHUSDT");
    await until(() => !!pending, "No new market request");
    assert(!series("mentions")?.data.length, "Old BTC result shown for ETH");
    show("BTCUSDT", false);
    pending?.();
    await until(() => runtime.view.subPanes.length === 0, "Hidden/replay chart retained plugin plots");
    denied = true;
    show("BTCUSDT", true, "restored", true);
    await until(() => document.querySelectorAll("[data-extension-retry]").length === 2, "No retry in the two failed panes");
    await new Promise(resolve => setTimeout(resolve, 700));
    assert(rejectedReads.length === 1, "Denied reads retried automatically " + JSON.stringify(
      rejectedReads.map(row => [row.id, Math.round(row.at - rejectedReads[0]!.at), row.signal?.aborted])));
    const beforeRetry = requests;
    denied = false;
    const retry = document.querySelectorAll<HTMLButtonElement>("[data-extension-retry]");
    retry[0]!.click();
    retry[1]!.click();
    await until(() => series("average")?.data.at(-1)?.value === averageOf(3) && series("sentiment")?.data.at(-1)?.value === 63
      && !!series("mentions")?.data.length, "Workspace did not restore");
    assert(requests === beforeRetry + 1, "Retry did not coalesce the two panes");
    show("BTCUSDT", true, "restored");
    if (host) {
      const change = await unifiedManagementRequest("/change",
        { action: "disable", id: social.id, revision: host.revision }) as { revision: number };
      await unifiedManagementRequest("/change", { action: "disable", id: average.id, revision: change.revision });
    } else {
      active = false;
      window.dispatchEvent(new Event("candlescope:extensions-changed"));
    }
    await until(() => runtime.view.subPanes.length === 0, "Disabled source retained output");
    assert(runtime!.view.activeIndicators.length === 3 && !unexpected, "Missing placeholder or wrong execution route");
    const calls = requests + calculations;
    liveStore!.applyTick({ ...last, close: last.close + 1 });
    await new Promise(resolve => setTimeout(resolve, 240));
    assert(requests + calculations === calls, "Disabled study still consuming ticks");
    return { checks: ["user-triggered preview", "native picker and three panes", "publication, zero, gaps",
      "live tick coalescing", "market switch and hidden context", "one retry for two panes", "parameter restoration", "revocation"],
      requests, previewMs, firstAverageMs, tickCalls, tickMs };
  } finally {
    pending?.();
    root.unmount();
    localStorage.removeItem(storage);
    window.fetch = oldFetch;
  }
}
