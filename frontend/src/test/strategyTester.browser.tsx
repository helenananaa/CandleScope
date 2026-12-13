import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { t } from "../i18n/index.js";
import ChartStrategyTesterCellBridge from "../features/backtest/chart-tester/ChartStrategyTesterCellBridge.js";
import { chartStrategyAutoRunCoordinator } from "../features/backtest/chart-tester/chartStrategyAutoRunCoordinator.js";
import { PYTHON_SMA_SOURCE, type ChartStrategyRunRequest } from "../features/backtest/chart-tester/chartStrategyTesterUiModel.js";
import { NativeReplayControls, type NativeReplayRecord } from "../features/backtest/native/NativeReplayControls.js";
import NativeStrategyPanel from "../features/backtest/native/NativeStrategyPanel.js";
import type { NativeRun } from "../features/backtest/native/nativeBacktestApi.js";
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
        last: () => partialMock<KlineBar>({ time: epochSeconds(120), is_closed: true }) })} />));
    await settle(); await wait(150);
    if (JSON.stringify(rebuilds) !== JSON.stringify([["original", frozen.source, 179999]])) failures.push("Pine FOLLOW not restored");
    if (failures.length) throw new Error(failures.join(", "));
  } finally {
    flushSync(() => root.unmount());
    window.fetch = original;
    host.remove();
    portal.remove();
  }
}
