/** A real signed package, management guard and training cursor supplied by the Windows host test. */
import { useLayoutEffect, useMemo } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import IndicatorPanel from "../../features/indicators/IndicatorPanel.js";
import { replayIndicatorSupport, useProvidedBarsIndicatorRuntime } from "../../features/indicators/useProvidedBarsIndicatorRuntime.js";
import type { ReplayStudyClock } from "../../features/indicators/replayExtensionStudies.js";
import type { IndicatorRuntime } from "../../features/indicators/indicatorRuntimeContract.js";
import { useExtensionCatalog } from "../../features/plugins/extensionCatalog.js";
import { ExtensionPreview } from "../../features/plugins/ExtensionPreview.js";
import { ResearchReleaseInput } from "../../features/strategy-research/ResearchReleaseInput.js";
import { epochSeconds } from "../testHelpers.js";

export type ReleaseFixture = { project?: string; clock: ReplayStudyClock; digest: string };
const market = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" };
const first = Date.UTC(2025, 0, 3, 8, 29);

async function until(check: () => boolean, message: string) {
  const deadline = performance.now() + 12000;
  while (!check()) {
    if (performance.now() > deadline) throw new Error(message + " · " + document.body.innerText.slice(0, 380));
    await new Promise(resolve => setTimeout(resolve, 30));
  }
}

function fill(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value")!.set!.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

export async function checkReleaseHistory(host: { sessionToken: string; csrfToken: string }, fixture: ReleaseFixture) {
  const root = createRoot(document.getElementById("checks")!);
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: location.origin + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const original = window.fetch;
  let reads = 0, live = 0, writes = 0;
  window.fetch = async (url, init) => {
    const path = new URL(String(url), location.href).pathname;
    if (path.endsWith("/presets") || path.endsWith("/custom")) return Response.json([]);
    if (path.endsWith("/extensions/replay")) reads++;
    if (path.endsWith("/extensions/history")) writes++;
    if (path.endsWith("/extensions/read")) live++;
    return original(url, init);
  };
  let runtime: IndicatorRuntime;
  let selected = "";
  const adaptive = fixture.project === "adaptive-study";
  const candle = fixture.project === "rolling-channel" || adaptive;
  const layered = fixture.project === "layered-releases";
  const shared = fixture.project === "shared-releases";
  const line = (index = 0) => runtime.view.subPanes[0]?.lines[index]?.data;
  function Cell({ end, picker }: { end: number; picker: boolean }) {
    const catalog = useExtensionCatalog(true);
    const bars = useMemo(() => candle
      ? [2, 4, 6, 18].map((close, i) => ({
        time: epochSeconds(first / 1000 + (i - 1) * 60), open: close, close, high: close, low: close, volume: 1,
        is_closed: i !== 3,
      })).filter(row => row.time * 1000 <= end)
      : [first, first + 60000].filter(t => t <= end).map(ms => ({
      time: epochSeconds(ms / 1000), open: 100, close: 100, high: 101, low: 99, volume: 1,
    })), [end]);
    const current = useProvidedBarsIndicatorRuntime({
      ...market, interval: "1m", bars, sourceOrdinal: end, sourceScopeKey: "training", datasetKey: String(end),
      replayClock: { ...fixture.clock, cursorMs: end }, seriesReady: 1, visibleThroughSeconds: end / 1000,
    });
    useLayoutEffect(() => { runtime = current; });
    const { view, actions } = current;
    return <>
      <div id="preview" className="extension-manager"><ExtensionPreview pluginId={"example." + (fixture.project ?? "public-releases")} /></div>
      {shared && <div id="shared"><ExtensionPreview pluginId="example.release-desk" /></div>}
      <section id="research">
        <ResearchReleaseInput symbol="BTCUSDT" busy={false} source={{
          kind: "IMPORTED_DATASET", datasetId: "sample", dataEpoch: "test", symbol: "BTCUSDT",
          interval: "1m", startTimeMs: first, endTimeMs: first + 120000,
          quality: { status: "ok", rows: 2, excludedRangeCount: 0, volumeAvailable: true },
        }} onRun={(pin, expression) => { selected = pin + "/" + expression; }} />
      </section>
      <IndicatorPanel isOpen={picker} onClose={() => {}} activeIndicators={view.activeIndicators}
        onAddIndicator={actions.addIndicator} onRemoveIndicator={actions.removeIndicator}
        onToggleVisibility={actions.toggleVisibility} onUpdateParams={actions.updateIndicatorParams}
        onUpdateScript={actions.updateIndicatorScript} computing={false}
        resolveIndicatorSupport={item => replayIndicatorSupport(item, catalog.items, market, "NONE")} />
    </>;
  }
  const show = (end: number, picker = false) => flushSync(() => root.render(<Cell end={end} picker={picker} />));
  const review = () => document.querySelector<HTMLButtonElement>("#preview .extension-history button")!;
  const add = () => document.querySelector<HTMLButtonElement>(shared
    ? '[data-indicator-id*="release-desk:activity"] .indicator-add-btn'
    : '[data-indicator-id$=":activity"] .indicator-add-btn');
  try {
    const end = fixture.clock.cursorMs;
    show(end);
    if (candle) {
      await until(() => !!document.querySelector("#research select"), "No recipe in research");
      const select = document.querySelector<HTMLSelectElement>("#research select")!;
      select.selectedIndex = adaptive ? 3 : 1;
      select.dispatchEvent(new Event("change", { bubbles: true }));
      fill(document.querySelector("#research textarea")!, "signal - 3");
      const run = document.querySelector<HTMLButtonElement>("#research button")!;
      await until(() => !run.disabled, "Recipe run still disabled");
      run.click();
      if (selected !== select.value + "/signal - 3" || !selected.startsWith("sha256:")) throw Error("Lost recipe pin");
      show(first + 120000, true);
      const expected = adaptive ? 2.7 + 0.35 * (6 - 2.7) : 4;
      const button = () => document.querySelector<HTMLButtonElement>(adaptive
        ? '[data-indicator-id$=":adaptive"] .indicator-add-btn'
        : '[data-indicator-id$=":average"] .indicator-add-btn');
      await until(() => !!button() && !button()!.disabled, "No candle preset");
      const start = performance.now();
      button()!.click();
      await until(() => line()?.[0]?.value === expected, "Unexpected average");
      const firstMs = Math.round(performance.now() - start);
      if (line()?.length !== 1 || line()?.[0]?.time !== (first + 60000) / 1000) throw Error("Used open candle");
      show(first);
      if (line()?.length) throw Error("Retained future average after rewind");
      show(first + 60000);
      await until(() => line()?.[0]?.value === expected, "Did not recover after rewind");
      if (live || reads || writes) throw Error("A host-only recipe requested plugin data");
      return { live, reads, writes, firstMs, checked: ["recipe", "research", "warm-up", "rewind"] };
    }
    await until(() => !!review(), "Archive review unavailable");
    if (shared) {
      const link = () => document.querySelector<HTMLElement>("#shared [data-series-link]");
      await until(() => !!link()?.querySelector("input"), "Missing cross-publisher review");
      if (!link()!.innerText.includes("activity")) throw Error("Shared field missing");
      link()!.querySelector<HTMLInputElement>("input")!.click();
      await until(() => !!link()?.querySelector("button:enabled"), "Missing explicit sharing decision");
      link()!.querySelector<HTMLButtonElement>("button:enabled")!.click();
      await until(() => link()?.dataset.serviceState === "approved", "Sharing failed");
      if (document.querySelector("#research select")) throw Error("Shared without historical consent");
    }
    document.querySelector<HTMLElement>("#preview summary")!.click();
    if (!review().disabled) throw new Error("Archive trusted without evidence");
    if (layered && (document.querySelectorAll('[data-history-approved="false"]').length !== 2
      || !document.querySelector('[data-numeric-output="mentions"]')?.textContent?.includes("posts")))
      throw new Error("Unapproved output or unit missing");
    fill(document.querySelector(".extension-history input")!, fixture.digest);
    await until(() => !review().disabled, "Matching archive digest rejected");
    review().click();
    await until(() => !!document.querySelector("#research select"), "Approval did not enable research");
    if (layered && document.querySelectorAll('[data-history-approved="true"]').length !== 2)
      throw new Error("Approved output modes not refreshed");
    const selector = document.querySelector<HTMLSelectElement>("#research select")!;
    selector.selectedIndex = shared ? Array.from(selector.options).findIndex(o => o.text.includes("example.release-desk")) : 1;
    if (selector.selectedIndex < 1) throw Error("Shared research source missing");
    selector.dispatchEvent(new Event("change", { bubbles: true }));
    fill(document.querySelector("#research textarea")!, "signal - 55");
    const runButton = document.querySelector<HTMLButtonElement>("#research button")!;
    await until(() => !runButton.disabled, "Research run still disabled");
    runButton.click();
    if (selected !== selector.value + "/signal - 55" || !selected.startsWith("sha256:")) throw new Error("Lost snapshot");
    show(end, true);
    await until(() => !!add() && !add()!.disabled, "Missing replay preset");
    const start = performance.now();
    add()!.click();
    await until(() => !!line()?.length, "No replay output");
    const firstMs = Math.round(performance.now() - start);
    if (line()!.length !== 1 || line()![0]!.time !== (first + 60000) / 1000 || line()![0]!.value !== 60)
      throw new Error("Unexpected publication time");
    if (layered && (line(1)?.length !== 1 || line(1)?.[0]?.value !== 180))
      throw new Error("Layered count differs from its approved publication");
    show(first);
    if (line()?.length || line(1)?.length) throw new Error("Future point survived rewind");
    await until(() => reads >= 2, "No rewind read");
    show(end);
    await until(() => line()?.[0]?.value === 60, "Could not restore released prefix");
    review().click();
    await until(() => !line()?.length && !!document.querySelector(".extension-history input"), "Revoked plot retained");
    if (live || writes !== 2 || reads > (layered ? 10 : 5)) throw new Error("Unexpected extension traffic " + JSON.stringify({ live, reads, writes }));
    return { live, reads, writes, firstMs, checked: ["digest", "research", "picker", "release", "rewind", "revocation"] };
  } finally {
    root.unmount();
    window.fetch = original;
  }
}
