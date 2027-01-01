import "../index.css";
import { StrategyReportFixture } from "./StrategyReportFixture.js";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { t } from "../i18n/index.js";
import ChartStrategyTesterCellBridge from "../features/backtest/chart-tester/ChartStrategyTesterCellBridge.js";
import { chartStrategyAutoRunCoordinator } from "../features/backtest/chart-tester/chartStrategyAutoRunCoordinator.js";
import { PYTHON_SMA_SOURCE, type ChartStrategyRunRequest } from "../features/backtest/chart-tester/chartStrategyTesterUiModel.js";
import { NativeReplayControls, type NativeReplayRecord } from "../features/backtest/native/NativeReplayControls.js";
import NativeStrategyPanel from "../features/backtest/native/NativeStrategyPanel.js";
import type { NativeRun } from "../features/backtest/native/nativeBacktestApi.js";
import type { RunResult, RunResultTrade } from "../features/backtest/runResult/runResult.js";
import { RunResultTradeList } from "../features/backtest/runResult/RunResultViews.js";
import PythonStudioPanel from "../features/backtest/PythonStudioPanel.js";
import { PYTHON_TEMPLATES, type PythonStudioApi } from "../features/backtest/pythonStudio.js";
import type { StrategyDataManager } from "../features/market-data/manager/strategyDataManager.js";
import { MarketDataWorkspaceContext, type MarketDataWorkspaceResources } from "../features/market-data/marketDataWorkspaceContext.js";
import type { SeriesWindowView } from "../features/market-data/window/seriesWindowView.js";
import type { KlineBar } from "../features/market-data/marketDataTypes.js";
import { epochSeconds, partialMock } from "./testHelpers.js";

const wait = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));
const settle = async () => { for (let i = 0; i < 4; i++) await new Promise(requestAnimationFrame); };
const noop = () => undefined;
const session = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "1m" };

export async function checkStrategyTester() {
  const failures: string[] = [];
  const host = document.createElement("div");
  const portal = document.createElement("div");
  document.body.append(host, portal);
  const root = createRoot(host);
  const original = window.fetch;
  const replay: NativeReplayRecord = { replay_id: "replay", run_id: "view", revision: 1, cursor: 1,
    total: 3, state: "RUNNING", snapshots: [], result: null, error: null };
  let polls = 0;
  let completeDraft!: () => void;
  const draft = { draft_id: "draft-browser01", revision: 1, display_name: "fixture", language: "python",
    source: PYTHON_SMA_SOURCE, cursor: null, created_at_ms: 1, updated_at_ms: 1 };
  window.fetch = async (input, init) => {
    const url = String(input);
    if (url.includes("/native/replays/replay?")) {
      if (++polls === 1) throw new TypeError("temporary network error");
      return Response.json({ ...replay, state: "PAUSED", revision: 2, cursor: 2 });
    }
    if (url.endsWith("/native/replays")) return Response.json({ replays: [] });
    if (url.endsWith("/native/capabilities")) return Response.json({ engines: [{ language: "pine", available: true }] });
    if (url.endsWith("/chart-context/resolve")) return Response.json({ status: "READY", dataset_id: "bars",
      data_epoch: "rev", snapshot_hash: "new" });
    if (url.endsWith("/strategy-drafts/import")) return Response.json({ imported: [], kept: [] });
    if (url.includes("/strategy-drafts?")) return Response.json({ drafts: [] });
    if (url.includes("/strategy-drafts/")) {
      if (init?.method === "PUT") {
        const { draft: saved } = JSON.parse(String(init.body)) as { draft: typeof draft };
        if (saved.draft_id !== draft.draft_id) await new Promise<void>(resolve => { completeDraft = resolve; });
        else Object.assign(draft, saved);
        return Response.json(saved);
      }
      return url.endsWith(draft.draft_id) ? Response.json(draft) : new Response(null, { status: 404 });
    }
    return Response.json({ datasets: [] });
  };
  const calls: Array<{ request: ChartStrategyRunRequest; signal?: AbortSignal }> = [];
  let finishRun!: () => void;
  const manager = partialMock<StrategyDataManager>({
    runChartStrategy: async ({ request, signal }) => {
      calls.push({ request, ...(signal ? { signal } : {}) });
      await new Promise<void>(resolve => { finishRun = resolve; });
      throw new Error("fixture finished");
    },
  });
  const resources = partialMock<MarketDataWorkspaceResources>({
    dataManager: partialMock<MarketDataWorkspaceResources["dataManager"]>({ strategy: manager }),
  });
  let attached = 0;
  const render = (workspace: string, autoRun = false) => flushSync(() => root.render(
    <MarketDataWorkspaceContext.Provider value={resources}>
      <ChartStrategyTesterCellBridge key={workspace} workspaceId={workspace} cellId="cell-1" session={session}
        active panelOpen continuousChartActive={false} strategyTesterMode="CANDLESCOPE" bottomPanelHost={portal}
        seriesStore={null} getCurrentVisibleRange={() => null} onClosePanel={noop} onOpenPanel={noop}
        onLocateTrade={noop} onEntryStateChange={noop} onAttachmentChange={() => { attached++; }}
        attachment={workspace === "empty" ? null : { schemaVersion: 1, strategyDraftId: draft.draft_id,
          strategyRevisionId: null, displayName: "fixture", language: "python", parameters: {}, rangeMode: "ALL_AVAILABLE",
          customRange: null, fidelityPreference: "FAST", quickPresetId: "CRYPTO_SPOT_STANDARD_V1", autoRun }} />
    </MarketDataWorkspaceContext.Provider>));
  const approve = () => portal.querySelector<HTMLInputElement>('[data-testid="strategy-python-confirm"]')!.click();
  const edit = (value: string) => {
    const input = portal.querySelector<HTMLInputElement>(".strategy-parameters-editor input")!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  };
  try {
    render("empty"); await settle();
    portal.querySelector<HTMLButtonElement>(".chart-strategy-start-row")!.click(); await settle();
    render("manual"); await settle();
    completeDraft(); await settle();
    if (attached) failures.push("late draft attached to another workspace");

    edit("8"); await settle(); approve(); await settle();
    portal.querySelector<HTMLButtonElement>(".chart-strategy-run-button")!.click();
    await wait(750);
    if (!calls[0]?.request.source.includes("self.fast = 8") || calls[0].signal?.aborted) failures.push("autosave cancelled manual run");
    finishRun(); await settle();
    render("manual", true); await wait(800);
    if (!calls[1]?.request.pythonTrustedConfirmed || calls[1].request.source !== draft.source) failures.push("missing approval");
    finishRun(); await settle();
    edit("9"); await wait(1350);
    if (calls.length !== 2) failures.push("unapproved changed source ran");
    let release!: () => void;
    const blocked = new Promise<void>(resolve => { release = resolve; });
    const cellScope = "manual\u0000cell-1";
    chartStrategyAutoRunCoordinator.enqueue({ workspaceId: "manual", cellScope, generation: 0, execute: () => blocked });
    try {
      approve(); await wait(800);
      const waiting = chartStrategyAutoRunCoordinator.diagnostics().workspaces.find(item => item.workspaceId === "manual");
      if (!waiting?.pending.some(item => item.cellScope === cellScope)) failures.push("approved edit was not queued");
      approve(); await settle();
    } finally { release(); }
    await settle();
    if (calls.length !== 2) failures.push("revoked confirmation survived the queue");

    let paused = false;
    flushSync(() => root.render(<NativeReplayControls runId="view" replay={replay}
      onChange={value => { paused = value?.state === "PAUSED"; }} />));
    await wait(1850);
    if (!paused) failures.push("running replay failed to retry");

    let inspected!: () => void;
    const api = partialMock<PythonStudioApi>({ inspectPythonBundle: async () => {
      await new Promise<void>(resolve => { inspected = resolve; });
      return { bundle_hash: "old", source_hash: "old", manifest_hash: "old" };
    } });
    flushSync(() => root.render(<PythonStudioPanel api={api} loading={false} snapshot={null} datasetId=""
      startTimeMs={0} endTimeMs={0} schemaParameters={{}} selectedRevisionId="" onLoading={noop} onNotice={noop}
      onError={noop} onRevisionReady={noop} onGateChange={noop} />));
    const button = (label: string) => Array.from(host.querySelectorAll("button")).find(item => item.textContent === label)!;
    button(t("backtest.inspect")).click(); await settle();
    const transfer = new DataTransfer();
    for (const [name, text] of Object.entries(PYTHON_TEMPLATES[1]!.files)) transfer.items.add(new File([text], name));
    const input = host.querySelector<HTMLInputElement>('[data-testid="python-import-directory"]')!;
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await settle();
    inspected(); await settle();
    if (!button(t("backtest.freeze")).disabled) failures.push("inspection migrated across bundles");

    const key = JSON.stringify(["NATIVE", "binance", "spot", "BTCUSDT", "1m"]);
    const frozen = { source: 'strategy("original")', language: "pine", parameters: {}, exchange: "binance",
      market_type: "spot", interval: "1m", context: { symbol: "BINANCE:BTCUSDT", timeframe: "1" },
      start_time_ms: 0, end_time_ms: 119999, contexts: [], magnifier: null };
    const saved = partialMock<NativeRun>({ run_id: "shown", state: "COMPLETED", created_at_ms: 120000,
      runtime_identity: { engine: { package: "fixture", version: "1", code_sha256: "fake" } }, config: frozen as NonNullable<NativeRun["config"]> });
    const rebuilds: unknown[] = [];
    const native = partialMock<StrategyDataManager>({
      listNativeRuns: async () => [],
      loadNativeRun: async () => saved,
      createNativeRun: async (_mode, payload, _id, _signal, options) => {
        rebuilds.push([options?.followOf, payload.source, payload.end_time_ms]);
        return { ...saved, run_id: "next" };
      },
    });
    flushSync(() => root.render(<NativeStrategyPanel manager={native} docked externalReport session={session}
      cellScope="pine-test" onClose={noop} nativeStrategies={{ activeId: "pine", items: [{ id: "pine", name: "Test",
        language: "pine", drafts: {}, runs: { [key]: "shown" }, runHistory: { [key]: ["original"] } }] }}
      continuousMarketWindow={partialMock<SeriesWindowView>({ subscribe: () => () => true, intervalSeconds: 60,
        snapshot: () => [partialMock<KlineBar>({ time: epochSeconds(120), is_closed: true })],
        last: () => partialMock<KlineBar>({ time: epochSeconds(120), is_closed: true }) })} />));
    await settle(); await wait(150);
    if (JSON.stringify(rebuilds) !== JSON.stringify([["original", frozen.source, 179999]])) failures.push("Pine FOLLOW not restored");
    const trades = Array.from({ length: 236 }, (_, i) => partialMock<RunResultTrade>({
      id: `trade-${i + 1}`, side: "LONG", qty: "1", entry_time_ms: i * 60000, exit_time_ms: (i + 1) * 60000,
      entry_price: "100", exit_price: i % 2 ? "102" : "99", net_pnl: i % 2 ? "2" : "-1", fees: null,
    }));
    const result = partialMock<RunResult>({ authority: "SCRIPT", interval: "1m", trades });
    const showTrades = (height: number) => flushSync(() => root.render(
      <div className="native-strategy-panel native-strategy-docked" style={{ height, width: 900 }}>
        <div className="native-dock-scroll">
          <div className="native-dock-report" data-view="trades">
            <div className="chart-strategy-trade-report">
              <div style={{ height: 90 }} />
              <RunResultTradeList result={result} locale="en" onLocateTrade={noop} />
            </div>
          </div>
        </div>
      </div>));
    showTrades(219);
    await settle();
    const viewport = host.querySelector<HTMLElement>(".chart-strategy-trade-viewport")!;
    const report = host.querySelector<HTMLElement>(".chart-strategy-trade-report")!;
    if (viewport.clientHeight < 38 || viewport.clientHeight >= 219 || report.scrollHeight > report.clientHeight) {
      failures.push("trade grid escaped the dock");
    }
    const first = viewport.querySelector<HTMLElement>('[aria-rowindex="1"]');
    if (first?.querySelector(".trade-review-number")?.textContent !== "236") failures.push("latest exit missing");
    showTrades(286);
    await settle();
    first?.querySelector("button")?.click();
    await settle();
    if (first?.getAttribute("aria-expanded") !== "true" || !viewport.querySelector(".trade-legs")) failures.push("trade details unavailable");
    const legs = viewport.querySelector(".trade-legs[data-compact=true] .trade-leg:last-child");
    if (!legs || legs.getBoundingClientRect().bottom > viewport.getBoundingClientRect().bottom + 1) failures.push("compact trade exit is cut off");
    first?.querySelector("button")?.click();
    await settle();
    showTrades(1000);
    await settle();
    const rendered = viewport.querySelectorAll('[role="row"]');
    if (rendered.length * 38 < viewport.clientHeight || rendered.length >= trades.length) failures.push("trade grid did not resize");
    viewport.scrollTop = viewport.scrollHeight;
    await settle();
    const last = viewport.querySelector('[aria-rowindex="236"]');
    if (!last || Math.abs(last.getBoundingClientRect().bottom - viewport.getBoundingClientRect().bottom) > 3) {
      failures.push("last trade not visible at the bottom of the dock " +
        JSON.stringify({ width: viewport.clientWidth, height: viewport.clientHeight, scrollWidth: viewport.scrollWidth,
          scrollHeight: viewport.scrollHeight, scrollTop: viewport.scrollTop, bottom: viewport.getBoundingClientRect().bottom,
          last: last?.getBoundingClientRect().bottom, lastIndex: viewport.querySelector('[role="row"]:last-child')?.getAttribute("aria-rowindex") }));
    }
    if (last?.querySelector(".trade-review-number")?.textContent !== "1") failures.push("original trade number changed");
    last?.querySelector("button")?.click();
    await settle();
    const detail = viewport.querySelector(".trade-legs");
    if (!detail || detail.getBoundingClientRect().bottom > viewport.getBoundingClientRect().bottom + 1) failures.push("last trade details clipped");
    button(t("strategyPanel.win")).click();
    await settle();
    if (viewport.scrollTop > 1 || viewport.getAttribute("aria-rowcount") !== "118" || viewport.querySelector(".trade-legs")) failures.push("filter did not reset scroll and expansion");
    viewport.querySelector<HTMLButtonElement>('[aria-sort="descending"] button')?.click();
    await settle();
    if (viewport.querySelector(".trade-review-number")?.textContent !== "2") failures.push("ascending exit sort lost the trade number");
    viewport.querySelector<HTMLElement>('[aria-rowindex="1"]')?.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true }));
    await settle();
    if (viewport.querySelector('[aria-selected="true"]')?.getAttribute("aria-rowindex") !== "118") failures.push("End did not reveal filtered last trade");
    const jan = Date.UTC(2027, 0, 1);
    const example = partialMock<RunResult>({ ...result, fills: [], equity: [1000, 1100, 900, 990, 1100, 1080]
      .map((value, i) => ({ time_ms: jan + (i - 3) * 60000, bar_time_ms: null, equity: String(value) })),
      trades: [0, 1, 2, 3].map(i => ({ ...trades[i]!, entry_time_ms: jan + (i - 3) * 60000,
        exit_time_ms: jan + (i - 2) * 60000, side: i % 2 === 0 ? "SHORT" as const : "LONG" as const })) });
    const showAnalysis = (width: number, height: number, id = "run") => flushSync(() => root.render(
      <StrategyReportFixture id={id} result={example} width={width} height={height} />));
    const click = async (selector: string) => {
      const control = host.querySelector<HTMLButtonElement>(selector);
      if (!control || control.disabled) throw new Error("Report control missing or disabled " + selector);
      control.click();
      await settle();
    };
    showAnalysis(860, 347); await settle();
    await click(".performance-link");
    for (const selector of [".strategy-performance", ".performance-header", ".performance-comparison", ".performance-view"]) {
      const panel = host.querySelector<HTMLElement>(selector)!;
      if (!panel.clientHeight || panel.scrollWidth > panel.clientWidth + 1 || panel.scrollHeight > panel.clientHeight + 1) {
        failures.push(`Report exceeds normal dock ${selector} ${panel.clientWidth}×${panel.clientHeight} / ${panel.scrollWidth}×${panel.scrollHeight}`);
      }
    }
    showAnalysis(850, 214); await settle();
    if (host.querySelector<HTMLElement>(".performance-comparison")!.scrollHeight <= 214) failures.push("compact table did not scroll");
    const compactMonths = host.querySelector<HTMLElement>(".performance-view")!;
    if (compactMonths.scrollHeight > compactMonths.clientHeight + 1) failures.push("compact months clipped the inspection link");
    showAnalysis(625, 260); await settle();
    const stage = host.querySelector<HTMLElement>(".performance-stage")!;
    if (stage.scrollWidth > stage.clientWidth + 2 || stage.scrollHeight <= stage.clientHeight) failures.push("narrow report layout");
    showAnalysis(860, 347); await settle();
    await click(".performance-year .ui-icon-btn");
    await click(".performance-year .ui-segmented button:last-child");
    for (const refresh of ["pending", "ready"] as const) {
      flushSync(() => root.render(<StrategyReportFixture id="run" refresh={refresh} result={example} width={860} height={347} />));
      await settle();
    }
    if (host.querySelector(".performance-year strong")?.textContent !== "2026") failures.push("live handoff closed the analysis");
    await click(".performance-readout button");
    const subset = host.querySelector<HTMLElement>(".trade-review")!;
    if (subset.dataset.tradeCount !== "2" || !subset.querySelector(".performance-slice")?.textContent?.includes("UTC")
        || subset.querySelector(".trade-review-number")?.textContent !== "2") failures.push("monthly range changed exit times or IDs");
    await click(".performance-slice button");
    if (host.querySelector(".performance-year strong")?.textContent !== "2026"
        || host.querySelector(".performance-month[aria-pressed=true] b")?.textContent?.includes("%")) failures.push("lost month or unit");
    await click(".performance-comparison thead th:last-child button");
    await click(".performance-tabs [data-value=distribution]");
    await click(".performance-readout button");
    if (host.querySelector<HTMLElement>(".trade-review")?.dataset.tradeCount !== "2"
        || host.querySelector(".trade-review-number")?.textContent !== "3") failures.push("bin did not filter short trades");
    await click(".performance-slice button");
    await click(".performance-tabs [data-value=drawdowns]");
    if (!host.querySelector(".performance-risk svg")) failures.push("drawdown curve missing");
    await click(".performance-comparison tbody tr:nth-child(9) button");
    if (!host.querySelector(".trade-legs") || host.querySelector(".trade-review-number")?.textContent !== "2") failures.push("best trade was not expanded");
    await click(".performance-slice button:last-child");
    if (host.querySelector<HTMLElement>(".trade-review")?.dataset.tradeCount !== "4") failures.push("clear analysis filter");
    flushSync(() => root.render(null));
    showAnalysis(850, 214); await settle();
    await click(".performance-link");
    await click(".performance-comparison tbody tr:nth-child(5) button:last-child");
    if (!host.querySelector(".performance-slice")) failures.push("missing direction filter");
    showAnalysis(850, 214, "another"); await settle();
    if (host.querySelector(".performance-slice")) failures.push("filter leaked into another report");
    if (failures.length) throw new Error(failures.join(", "));
  } finally {
    flushSync(() => root.unmount());
    window.fetch = original;
    host.remove();
    portal.remove();
  }
}
