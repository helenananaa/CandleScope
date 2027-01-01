/** Real typed menus, event drawings and widgets over a guarded test desktop session. */
import { useLayoutEffect, useMemo } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import SingleChartPanes from "../../components/SingleChartPanes.js";
import { SeriesWindowStore } from "../../features/market-data/window/seriesWindowStore.js";
import { useChartPresentations } from "../../features/plugins/useChartPresentations.js";
import { ExtensionPreview } from "../../features/plugins/ExtensionPreview.js";
import type { ReleaseFixture } from "./releaseHistory.browser.js";

const calendar = "example.economic-calendar";
const first = Date.UTC(2025, 0, 3, 8, 29);
const market = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" };
const find = (selector: string) => document.querySelector<HTMLElement>(selector);
async function until(check: () => boolean, message: string) {
  const deadline = performance.now() + 14000;
  while (!check()) {
    if (performance.now() > deadline) throw Error(message + " · " + document.body.innerText.slice(0, 450));
    await new Promise(resolve => setTimeout(resolve, 25));
  }
}

export async function checkPresentations(host: { sessionToken: string; csrfToken: string }, fixture: ReleaseFixture) {
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: location.origin + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const root = createRoot(document.getElementById("checks")!);
  const original = window.fetch;
  let cells = 0, active = 0, peak = 0, replayReads = 0, liveReads = 0;
  window.fetch = async (url, init) => {
    const path = new URL(String(url), location.href).pathname;
    if (path.endsWith("/extensions/events")) {
      if (String(init?.body).includes('"mode":"replay"')) replayReads++;
      else liveReads++;
    }
    if (!path.endsWith("/extensions/read")) return original(url, init);
    cells++;
    peak = Math.max(peak, ++active);
    try { return await original(url, init); }
    finally { active--; }
  };
  let markers: ReturnType<typeof useChartPresentations>["markerSource"] = null;
  const drawing = () => markers?.getSnapshot().markers ?? [];
  const activate = (id: string) => markers?.activate?.(id);
  function Workspace({ cursor }: { cursor: number | "live" | "hidden" }) {
    const store = useMemo(() => {
      const value = new SeriesWindowStore({ intervalSeconds: 60, seriesKey: market.symbol });
      value.replace([0, 1].map(i => ({ time: first / 1000 + 60 * i, open: 100, low: 98, high: 103, close: 102 })));
      return value;
    }, []);
    const menu = useChartPresentations({
      market, interval: "1m", series: store, enabled: true, chartType: "candlestick",
      scope: cursor === "live" ? "live:p5" : "training:p5",
      ...(cursor === "live" ? { mode: "live" as const } : { mode: "replay" as const,
        clock: cursor === "hidden" ? "hidden" as const : { ...fixture.clock, cursorMs: cursor, firstOpenMs: first } }),
    });
    useLayoutEffect(() => { markers = menu.markerSource; });
    const meta = useMemo(() => ({
      seriesKey: store.seriesKey, status: "ready", source: "fixture", committedAt: 1, version: 1,
    }), [store]);
    return <>
      <div id="preview" className="extension-manager">
        {menu.control}
        <ExtensionPreview pluginId={calendar} />
      </div>
      <div id="chart">
        <SingleChartPanes symbol={market.symbol} interval="1m" datasetKey={market.symbol} seriesStore={store}
          dataMeta={meta} externalMarkerSource={menu.markerSource} theme="dark" customBg=""
          upColor="#22c9a7" downColor="#ec6173" drawingReadOnly followLatest={false} />
        {menu.panels}
      </div>
    </>;
  }
  const show = (cursor: number | "live" | "hidden") => flushSync(() => root.render(<Workspace cursor={cursor} />));
  async function toggle(label: string) {
    await until(() => !!find(".ext-view-menu"), "No chart menu");
    find(".ext-view-menu")!.click();
    const choices = () => [...document.querySelectorAll<HTMLButtonElement>('[role="menuitemcheckbox"]')];
    await until(() => choices().length > 0, "No menu items");
    const target = choices().find(item => item.innerText.includes(label));
    if (!target || target.disabled) throw Error("Missing " + label);
    target.click();
    await until(() => !choices().length, "Menu did not close");
  }
  const row = () => find('[data-ext-event="activity"]');
  const panel = () => find('[data-ext-panel="example.economic-calendar:schedule"]');
  try {
    const end = fixture.clock.cursorMs;
    show("hidden");
    await until(() => !!find(".extension-history summary"), "No calendar metadata");
    find(".extension-history summary")!.click();
    const field = document.querySelector<HTMLInputElement>(".extension-history input")!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, fixture.digest);
    field.dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => !!find(".extension-history button:enabled"), "Review failed");
    find(".extension-history button")!.click();
    await until(() => !find(".extension-history input"), "Archive still locked");
    await toggle("Economic calendar");
    await toggle("Release flags");
    if (drawing().length || cells || replayReads || liveReads) throw Error("Read on hidden calendar");
    const start = performance.now();
    show(end);
    await until(() => !!row() && drawing().length === 1, "Missing event or marker");
    const firstEventMs = Math.round(performance.now() - start);
    if (row()?.dataset.revision !== "1" || !row()?.innerText.includes("60")
      || Number(drawing()[0]?.time) !== first / 1000 || find('[data-ext-event="prices"]')) throw Error("Wrong event cutoff");
    show(first + 59999);
    if (drawing().length || row()) throw Error("Future marker survived rewind");
    await until(() => replayReads === 2 && !!panel()?.querySelector("p:not([role])"), "Rewind not checked");
    show(end);
    await until(() => row()?.dataset.revision === "1" && drawing().length === 1, "No forward progress");
    show("hidden");
    if (drawing().length || row() || cells || liveReads) throw Error("Historical UI leaked live data");
    show("live");
    await toggle("Economic calendar");
    await until(() => row()?.dataset.revision === "2", "Latest release not shown");
    await toggle("Release flags");
    await until(() => drawing().length === 1, "Correction moved the historical anchor");
    if (find('[data-ext-event="claims"]')?.dataset.revision !== "2" || !row()?.innerText.includes("54"))
      throw Error("Missing withdrawal or correction");
    const marker = drawing()[0]!;
    for (const action of ["last-child", "first-child"]) {
      panel()!.querySelector<HTMLButtonElement>("header button:" + action)!.click();
      await until(() => !row()?.offsetHeight, "Calendar did not close or fold");
      if (!activate(marker.id)) throw Error("Marker did not open its calendar");
      await until(() => row()?.dataset.selected === "true" && !!row()?.offsetHeight, "Event was not revealed");
    }
    const heat = performance.now();
    await toggle("Market heatmap");
    await until(() => !!find('[data-ext-asset="ADA"][data-tone="flat"]')
      && !!find('[data-ext-asset="DOT"][data-tone="empty"]') && cells >= 12 && !active, "Heatmap unfinished");
    const fullHeatmapMs = Math.round(performance.now() - heat);
    if (!row() || !drawing().length) throw Error("Heatmap displaced another plugin");
    find('[data-ext-panel="example.market-heatmap:map"] header button:last-child')!.click();
    await until(() => !find(".ext-heat"), "Heatmap stayed open");
    if (!row() || !drawing().length) throw Error("Closing affected calendar");
    find(".extension-history button")!.click();
    await until(() => !row() && !drawing().length, "Revoked event still visible");
    await toggle("Economic calendar");
    await toggle("Release flags");
    await until(() => !find(".ext-panel-dock"), "Panel disposal failed");
    return { firstEventMs, fullHeatmapMs, cells, peak, liveReads, replayReads };
  } finally {
    root.unmount();
    window.fetch = original;
  }
}
