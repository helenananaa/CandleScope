import { datasetIdentityChanged } from "../backtest/native/nativeExecutionSettings.js";
import type { NativeRun } from "../backtest/native/nativeBacktestApi.js";
import { overlayRunForNative } from "../backtest/runResult/useStrategyRunOverlay.js";
import { describeError } from "../../i18n/serverErrors.js";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import type { ChartSession } from "../chart-session/chartSessionTypes.js";
import { type ChartContextResolution } from "../backtest/backtestApi.js";
import {
  type ChartStrategyResultBundle,
} from "../backtest/chart-tester/chartStrategyResultCache.js";
import {
  ChartStrategyRunError,
  chartStrategyRunDiagnostics,
} from "../backtest/chart-tester/chartStrategyRunRequest.js";
import { ChartStrategyTesterRuntime } from "../backtest/chart-tester/ChartStrategyTesterRuntime.js";
import type {
  ChartStrategyTesterStaleReason,
  ChartStrategyTesterStatus,
} from "../backtest/chart-tester/chartStrategyTesterState.js";
import { currentChartStrategyTesterToken } from "../backtest/chart-tester/chartStrategyTesterState.js";
import type { ChartStrategyRunRequest } from "../backtest/chart-tester/chartStrategyTesterUiModel.js";
import type { LocalDatasetManifest } from "../local-data/localDataTypes.js";
import type { ResearchRuntimeMode, ResearchSourceRefV1 } from "../research-data/researchDataTypes.js";
import { getStrategyStorage } from "../../shared/strategyStorage.js";
import { importedResearchRunSource } from "./importedDatasetSource.js";
import type { PreparationJob } from "../data-preparation/api.js";
import { StrategyResearchBatch } from "./strategyResearchBatch.js";
import { ResearchExperiments } from "./researchExperiments.js";
import { StrategyResearchRunEffectGuard } from "./strategyResearchRunLifecycle.js";
import { MarketDataManagerCore } from "../market-data/manager/marketDataManagerCore.js";
import { DEFAULT_STRATEGY_RUN_SETTINGS, validStrategyRunSettings, type StrategyRunSettings } from "../../shared/strategyRunSettings.js";

export function sessionFromResearchSource(
  source: ResearchSourceRefV1 | null,
  imported: LocalDatasetManifest | null,
  interval: string | null,
): ChartSession | null {
  if (source?.kind === "CURRENT_CHART" || source?.kind === "EXCHANGE_SERIES") {
    return { exchange: source.exchange, marketType: source.marketType, symbol: source.symbol, interval: source.interval };
  }
  if (source?.kind === "IMPORTED_DATASET" && imported !== null) {
    return {
      exchange: "local",
      marketType: "spot",
      symbol: imported.symbol,
      interval: interval ?? imported.interval,
    };
  }
  return null;
}

export function researchResultMatchesSource(
  result: ChartStrategyResultBundle,
  source: ResearchSourceRefV1 | null,
  session: ChartSession | null,
): boolean {
  if (!session || result.chart.symbol !== session.symbol || result.chart.interval !== session.interval) return false;
  if (source?.kind === "IMPORTED_DATASET") {
    return result.run.dataset_id === source.datasetId && result.run.data_epoch === source.dataEpoch;
  }
  if (source?.kind === "EXCHANGE_SERIES") {
    // A run of this series inside the chosen range (warm-up and data availability may narrow it).
    return result.config.exchange === session.exchange && result.config.market_type === session.marketType
      && result.config.start_time_ms >= source.startMs && result.config.end_time_ms <= source.endMs;
  }
  return source?.kind === "CURRENT_CHART"
    && result.config.exchange === session.exchange && result.config.market_type === session.marketType;
}

export function researchNativeOverlayRun(run: NativeRun | null, source: ResearchSourceRefV1 | null, session: ChartSession | null) {
  if (!session || !run || run.config?.interval !== session.interval) return null;
  // The native panel's history key is shared by imports with the same
  // symbol and interval. Only the frozen run configuration proves ownership.
  if (source?.kind === "IMPORTED_DATASET") {
    if (datasetIdentityChanged(run.config, source)) return null;
  } else if (run.config.exchange !== session.exchange || run.config.market_type !== session.marketType) {
    return null;
  }
  return overlayRunForNative(run);
}

function isAbortError(reason: unknown): boolean {
  if (reason instanceof DOMException && reason.name === "AbortError") return true;
  return reason instanceof Error && reason.name === "AbortError";
}

export function useStrategyResearchRun(input: {
  source: ResearchSourceRefV1 | null;
  imported: LocalDatasetManifest | null;
  interval: string | null;
  runtimeMode: ResearchRuntimeMode;
  draftId: string | null;
  draftContentRevision: number;
  configuration?: StrategyRunSettings | undefined;
  restoreRunId?: string | null;
  onRunId(runId: string | null): void;
}) {
  const tester = useMemo(() => new ChartStrategyTesterRuntime("strategy-research", null), []);
  const dataManager = useMemo(() => new MarketDataManagerCore(), []);
  const managerLifecycle = useMemo(() => new StrategyResearchRunEffectGuard(), []);
  // Batch tasks this browser ran before experiments (kept readable and resumable); new batches are experiments (P5b).
  const batch = useMemo(() => new StrategyResearchBatch(dataManager.strategy, getStrategyStorage()), [dataManager]);
  const experiments = useMemo(() => new ResearchExperiments(dataManager.strategy), [dataManager]);
  useEffect(() => {
    batch.start();
    experiments.start();
    return managerLifecycle.mount({ dispose() { batch.dispose(); experiments.dispose(); dataManager.closeAll(); } });
  }, [batch, dataManager, experiments, managerLifecycle]);
  const [, setTesterVersion] = useState(0);
  const [result, setResult] = useState<ChartStrategyResultBundle | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [needsData, setNeedsData] = useState<ChartContextResolution | null>(null);
  // The data preparation of the current run, for exchange history the workspace prepares on demand (P5a).
  const [preparation, setPreparation] = useState<PreparationJob | null>(null);
  const [restoringRun, setRestoringRun] = useState(false);
  const pendingRequestRef = useRef<ChartStrategyRunRequest | null>(null);
  const lifecycle = useMemo(() => new StrategyResearchRunEffectGuard(), []);
  const session = useMemo(() => sessionFromResearchSource(input.source, input.imported, input.interval), [input.source, input.imported, input.interval]);
  const configuration = input.configuration ?? DEFAULT_STRATEGY_RUN_SETTINGS;

  const restoring = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    const runId = input.restoreRunId;
    if (!runId || tester.snapshot().activeRunId === runId) {
      setRestoringRun(false);
      return;
    }
    // A history selection owns the display from this commit onwards. Stop
    // observing the old request without cancelling the backend run itself.
    tester.dispatch({ type: "STOP_OBSERVING" });
    tester.abortRequests();
    tester.dispatch({ type: "CLEAR_RESULT" });
    pendingRequestRef.current = null;
    setNeedsData(null);
    setPreparation(null);
    const controller = new AbortController();
    restoring.current = controller;
    setRestoringRun(true);
    setError(null);
    void dataManager.strategy.restoreRun(runId, controller.signal).then((bundle) => {
      if (!controller.signal.aborted) setResult(bundle);
    }).catch((reason: unknown) => { if (!controller.signal.aborted) setError(reason instanceof Error ? describeError(reason, reason.message) : String(reason)); })
      .finally(() => { if (!controller.signal.aborted) setRestoringRun(false); });
    return () => {
      controller.abort();
      restoring.current = null;
    };
  }, [dataManager, input.restoreRunId, tester]);

  useEffect(() => tester.subscribe(() => setTesterVersion((value) => value + 1)), [tester]);
  // StrictMode replays this effect immediately; the guard ignores the
  // rehearsal cleanup but disposes after a real unmount.
  useEffect(() => lifecycle.mount(tester), [lifecycle, tester]);

  useEffect(() => {
    const source = input.source;
    const before = tester.snapshot().generation;
    tester.syncInputs(session && source ? {
      session,
      attachment: {
        schemaVersion: 1,
        strategyDraftId: input.draftId ?? "draft-placeholder",
        strategyRevisionId: null,
        displayName: "",
        language: "python",
        parameters: {},
        fidelityPreference: "FAST",
        quickPresetId: session.marketType === "spot" ? "CRYPTO_SPOT_STANDARD_V1" : "CRYPTO_PERP_STANDARD_V1",
        autoRun: false,
        ...configuration,
        // Exchange history fixes its own range.
        ...(source.kind === "EXCHANGE_SERIES" ? { rangeMode: "CUSTOM" as const, customRange: { startMs: source.startMs, endMs: source.endMs } } : {}),
      },
      draftContentRevision: input.draftContentRevision,
      sourceKind: source.kind === "EXCHANGE_SERIES" ? "CURRENT_CHART" : source.kind,
      ...(source.kind === "IMPORTED_DATASET"
        ? { datasetId: source.datasetId, dataEpoch: source.dataEpoch }
        : {}),
    } : null);
    if (tester.snapshot().generation !== before) {
      pendingRequestRef.current = null;
      setNeedsData(null);
    }
  }, [configuration, input.draftContentRevision, input.draftId, input.source, session, tester]);

  const snapshot = tester.snapshot();
  const barOnly = input.source?.kind === "IMPORTED_DATASET" && !input.imported?.market_trade_input;
  const sourceResult = result && researchResultMatchesSource(result, input.source, session) ? result : null;
  const externalResult = result?.report.strategy?.external_provider !== undefined;
  const inputStale = (snapshot.status === "STALE" && !externalResult) || (result !== null && sourceResult === null);
  const updatingResult = result !== null && (restoringRun || ["RESOLVING", "QUEUED", "RUNNING"].includes(snapshot.status));

  const execute = useCallback(async (request: ChartStrategyRunRequest, materialize?: ChartContextResolution | null) => {
    restoring.current?.abort();
    setRestoringRun(false);
    pendingRequestRef.current = request;
    setError(null);
    const token = tester.beginRequest("RESOLVING");
    const controller = new AbortController();
    const untrack = tester.trackAbortController(controller);
    const stillCurrent = () => (
      currentChartStrategyTesterToken(tester.snapshot()).generation === token.generation
      && !controller.signal.aborted
    );
    try {
      const source = input.source;
      const imported = input.imported;
      if (!validStrategyRunSettings(configuration)) throw new Error("Invalid backtest conditions");
      if (source === null) throw new Error("source required");
      if ((source.kind === "CURRENT_CHART" || source.kind === "EXCHANGE_SERIES") && input.runtimeMode === "LOCAL_OFFLINE") {
        throw new ChartStrategyRunError(
          "CURRENT_CHART_UNBOUND",
          "live chart backtesting is unavailable in the offline runtime",
          { next_step: "use the market-page strategy tester or imported library data" },
        );
      }
      if (configuration.pythonBarExecution && source.kind !== "CURRENT_CHART") {
        throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "The saved continuous profile requires its chart market source");
      }
      if (source.kind === "IMPORTED_DATASET" && imported === null) {
        throw new ChartStrategyRunError(
          "IMPORTED_DATASET_NOT_READY",
          "imported data is not ready for a Run",
          { next_step: "select the current library dataset and run again" },
        );
      }
      if (input.runtimeMode === "LOCAL_OFFLINE" && materialize) {
        throw new ChartStrategyRunError(
          "OFFLINE_LIVE_SOURCE_UNAVAILABLE",
          "live market data is unavailable in the offline runtime",
          { next_step: "use imported library data" },
        );
      }
      if (source.kind !== "CURRENT_CHART" && source.kind !== "EXCHANGE_SERIES" && (source.kind !== "IMPORTED_DATASET" || imported === null)) {
        throw new ChartStrategyRunError(
          "SOURCE_UNSUPPORTED",
          "this workspace can only run imported library data",
          { next_step: "select imported library data" },
        );
      }
      // Exchange history runs over its own range and prepares missing bars as it goes, like a batch input.
      const exchange = source.kind === "EXCHANGE_SERIES" ? source : null;
      const runRequest: ChartStrategyRunRequest = exchange ? {
        ...request,
        session: { exchange: exchange.exchange, marketType: exchange.marketType, symbol: exchange.symbol, interval: exchange.interval },
        attachment: { ...request.attachment, rangeMode: "CUSTOM", customRange: { startMs: exchange.startMs, endMs: exchange.endMs } },
      } : request;
      const researchSource = exchange && !materialize ? { kind: "MARKET_HISTORY" as const, endTimeMsExclusive: exchange.endMs }
        : source.kind === "CURRENT_CHART" || exchange ? {
          kind: "CURRENT_CHART" as const,
          materializeResolution: materialize ?? null,
        } : importedResearchRunSource(imported!, request.attachment, input.interval ?? source.interval);
      setPreparation(null);
      const outcome = await dataManager.strategy.runResearch({
        request: runRequest,
        source: researchSource,
        signal: controller.signal,
        ...(exchange ? { onPreparation(job: PreparationJob) { if (stillCurrent()) setPreparation(job); } } : {}),
        onResolution(resolution) {
          if (!stillCurrent()) return;
          tester.dispatch({
            type: "REQUEST_STATUS",
            token,
            status: resolution.status === "NEEDS_DATA" && !resolution.automatic_preparation_available
              ? "NEEDS_DATA" : "RESOLVING",
          });
        },
        onRunUpdate(run) {
          if (!stillCurrent()) return;
          tester.dispatch({ type: "REQUEST_STATUS", token, status: run.state === "QUEUED" ? "QUEUED" : "RUNNING", activeRunId: run.run_id });
        },
        onRunCreated(run, identity) {
          if (!stillCurrent()) return;
          tester.dispatch({
            type: "REQUEST_STATUS",
            token,
            status: run.state === "QUEUED" ? "QUEUED" : "RUNNING",
            activeRunId: run.run_id,
          });
          input.onRunId(run.run_id);
          void identity;
        },
      });
      if (!stillCurrent()) return;
      if (outcome.kind === "NEEDS_DATA") {
        setNeedsData(outcome.resolution);
        tester.dispatch({ type: "REQUEST_STATUS", token, status: "NEEDS_DATA" });
        return;
      }
      setNeedsData(null);
      if (outcome.kind !== "TERMINAL") {
        tester.dispatch({
          type: "REQUEST_FAILED",
          token,
          error: { code: outcome.resolution.status, message: outcome.resolution.status, action: null },
        });
        return;
      }
      tester.dispatch({ type: "REQUEST_COMPLETED", token, identity: outcome.identity });
      const bundle = await dataManager.strategy.loadResult(
        outcome.run.run_id,
        controller.signal,
      );
      if (!stillCurrent()) return;
      setResult(bundle);
      input.onRunId(outcome.run.run_id);
    } catch (reason) {
      if (!stillCurrent() || isAbortError(reason)) return;
      const diagnostics = chartStrategyRunDiagnostics(reason);
      setError(diagnostics.message);
      tester.dispatch({
        type: "REQUEST_FAILED",
        token,
        error: { code: diagnostics.code, message: diagnostics.message, action: diagnostics.action },
      });
    } finally {
      untrack();
    }
  }, [configuration, dataManager, input, tester]);

  const onRun = useCallback((request: ChartStrategyRunRequest) => {
    void execute(request, null);
  }, [execute]);

  const onConfirmNeedsData = useCallback(() => {
    const pending = pendingRequestRef.current;
    if (pending === null || needsData === null) return;
    void execute(pending, needsData);
  }, [execute, needsData]);

  return {
    session,
    batch,
    experiments,
    historyManager: dataManager.strategy,
    barOnly,
    runStatus: (restoringRun ? "RUNNING" : snapshot.status) as ChartStrategyTesterStatus,
    stale: inputStale || updatingResult,
    inputStale,
    staleReasons: snapshot.staleReasons as ChartStrategyTesterStaleReason[],
    result,
    sourceResult,
    error,
    needsData: needsData !== null,
    dataResolution: needsData,
    /** Shown while the run's exchange history is being prepared. */
    preparation: ["RESOLVING", "QUEUED"].includes(snapshot.status) ? preparation : null,
    onRun,
    onConfirmNeedsData,
    tester,
  };
}
