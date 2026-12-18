import type { ChartSettings } from "../../settings/chartAppearanceSettings.js";
import { chartStrategySignalInput, withChartSignalInput } from "./chartStrategySignalInput.js";
import { strategyResearchModeHref } from "../research/backtestResearchModes.js";
import type { SeriesWindowView } from "../../market-data/window/seriesWindowView.js";
import { describeError } from "../../../i18n/serverErrors.js";
import type { NativeStrategyCollection } from "../native/nativeStrategyCollection.js";
import type { StrategyTradeFocus } from "./strategyTradeReview.js";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";

import type { ChartSession } from "../../chart-session/chartSessionTypes.js";
import type { ChartStrategyAttachmentRecord } from "../../chart-workspace/chartWorkspaceTypes.js";
import { SeriesWindowStore } from "../../market-data/window/seriesWindowStore.js";
import type { ChartSurfaceVisibleRange } from "../../../chart-adapter/useChartSurfaceRuntime.js";
import { parseIntervalSeconds } from "../../../utils/intervals.js";
import type { ChartContextResolution } from "../backtestApi.js";
import { useMarketDataWorkspaceResources } from "../../market-data/marketDataWorkspaceContext.js";
import { ChartStrategyTesterRuntimeFactory } from "./ChartStrategyTesterRuntime.js";
import { ChartStrategyChartDataGate } from "./chartStrategyChartData.js";
import {
  getChartStrategyDraftStore,
  strategyDraftContentRevision,
} from "./chartStrategyTesterDrafts.js";
import type {
  ChartStrategyRunRequest,
  ChartStrategyTesterEntryState,
} from "./chartStrategyTesterUiModel.js";
import {
  chartStrategyQuickPresetIdForMarket,
  chartStrategyRunDiagnostics,
} from "./chartStrategyRunRequest.js";
import {
  createChartStrategyTesterState,
  currentChartStrategyTesterToken,
  type ResultProjectionIdentity,
} from "./chartStrategyTesterState.js";
import { loadChartStrategyPanelPreferences, resolveChartStrategyRunMode } from "./chartStrategyPanelPreferences.js";
import type { ContinuousMode } from "../continuous/continuousTypes.js";
import ChartStrategyTesterPanel, { type ChartStrategyEditorInput } from "./ChartStrategyTesterPanel.js";
import type { RetiredStrategyRecord } from "./retiredPyneStrategy.js";
import { resultMatchesChart, type ChartStrategyResultBundle } from "./chartStrategyResultCache.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import type { RecentRunCompareV1, TradeExplanationV1 } from "../backtestTypes.js";
import { useStrategyRunOverlay, type StrategyOverlayRun } from "../runResult/useStrategyRunOverlay.js";
import type { StrategyMarkerEvidence, StrategyOverlaySource } from "../runResult/strategyOverlay.js";
import type { ChartStrategyTesterMarkerSource } from "./ChartStrategyTesterRuntime.js";
import {
  CHART_RUN_COMPARE_ENABLED,
  CHART_STRATEGY_AUTO_RUN_ENABLED,
  CHART_STRATEGY_FOLLOW_ENABLED,
  CHART_TRADE_EXPLANATION_ENABLED,
} from "./chartStrategyTesterFeature.js";
import { fixedIntervalMs } from "../follow/scriptFollow.js";
import { chartFollowStatus } from "./chartStrategyFollowStatus.js";
import { resolveKlineSeriesIdentity } from "../../market-data/klineSeriesIdentity.js";
import type { TradeExplanationSelection } from "./ChartStrategyResultViews.js";
import type { StrategyDraftRecord } from "./StrategyDraftStore.js";
import {
  CHART_STRATEGY_AUTO_RUN_DEBOUNCE_MS,
  chartStrategyAutoRunCoordinator,
  shouldScheduleChartStrategyAutoRun,
  type ChartStrategyAutoRunContext,
  type ChartStrategyAutoRunPauseReason,
} from "./chartStrategyAutoRunCoordinator.js";
import "./chartStrategyTester.css";
import { saveResearchHandoff } from "../../strategy-research/strategyResearchHandoff.js";

const runtimeFactory = new ChartStrategyTesterRuntimeFactory(true);

export interface ChartStrategyTesterCellBridgeProps {
  workspaceId: string;
  cellId: string;
  session: ChartSession;
  appearance?: Partial<ChartSettings> | undefined;
  attachment: ChartStrategyAttachmentRecord | null;
  /** A retired Pyne attachment from a build before PR #105: listed, never run. */
  retiredAttachment?: RetiredStrategyRecord | undefined;
  onRemoveRetiredAttachment?(): void;
  nativeStrategies?: NativeStrategyCollection | undefined;
  strategyTesterMode?: "NATIVE" | "CANDLESCOPE" | undefined;
  onStrategyTesterModeChange?(value: "NATIVE" | "CANDLESCOPE"): void;
  onNativeStrategiesChange?(value: NativeStrategyCollection): void;
  active: boolean;
  panelOpen: boolean;
  /**
   * The chart has committed this session's first window (RC 34). Until then a run waits for it: right
   * after a switch the backend has no stored bars for the run's range. Defaults to ready.
   */
  chartDataReady?: boolean;
  continuousChartActive: boolean;
  /** The chart's market has live bars at its interval; a history-only source cannot run forward (ADR-DATA-002 D2c). */
  liveBarsAvailable?: boolean | undefined;
  bottomPanelHost: HTMLElement | null;
  seriesStore: SeriesWindowView | null;
  getCurrentVisibleRange(): ChartSurfaceVisibleRange | null;
  /** The run overlay this bridge draws on the chart: fixed-history and Pine runs (ADR-BACKTEST-015 P1c). */
  onOverlaySourceChange?(source: StrategyOverlaySource | null): void;
  onLocateTrade(timeMs: number): void;
  onReviewTrade?(trade: StrategyTradeFocus | null): void;
  onAttachmentChange(attachment: ChartStrategyAttachmentRecord | null): void;
  onEntryStateChange(state: ChartStrategyTesterEntryState): void;
  onOpenPanel(): void;
  onClosePanel(): void;
}

export default function ChartStrategyTesterCellBridge({
  workspaceId,
  cellId,
  session,
  attachment: savedAttachment,
  retiredAttachment,
  onRemoveRetiredAttachment,
  appearance,
  nativeStrategies,
  strategyTesterMode,
  onStrategyTesterModeChange,
  onNativeStrategiesChange,
  active,
  panelOpen,
  chartDataReady = true,
  continuousChartActive,
  liveBarsAvailable,
  bottomPanelHost,
  seriesStore,
  getCurrentVisibleRange,
  onOverlaySourceChange,
  onLocateTrade,
  onReviewTrade,
  onAttachmentChange,
  onEntryStateChange,
  onOpenPanel,
  onClosePanel,
}: ChartStrategyTesterCellBridgeProps) {
  const attachment = useMemo(() => savedAttachment ? withChartSignalInput(savedAttachment, appearance ?? {}) : null, [savedAttachment, appearance]);
  useLocale();
  const draftStore = useMemo(() => getChartStrategyDraftStore(), []);
  const cellScope = `${workspaceId}\u0000${cellId}`;
  const [runMode, setRunMode] = useState<ContinuousMode>(() => resolveChartStrategyRunMode(loadChartStrategyPanelPreferences(cellScope), attachment));
  const [runtimeState, setRuntimeState] = useState(() => (
    createChartStrategyTesterState(null, cellScope)
  ));
  const [resolution, setResolution] = useState<ChartContextResolution | null>(null);
  const [sourceDiagnostics, setSourceDiagnostics] = useState<Array<Record<string, unknown>>>([]);
  const [result, setResult] = useState<ChartStrategyResultBundle | null>(null);
  const [resultLoading, setResultLoading] = useState(false);
  const [resultError, setResultError] = useState<string | null>(null);
  const [comparison, setComparison] = useState<RecentRunCompareV1 | null>(null);
  const [selectedExplanation, setSelectedExplanation] = useState<TradeExplanationSelection | null>(null);
  const [pendingDataDraftRevision, setPendingDataDraftRevision] = useState<number | null>(null);
  const inFlightRef = useRef<Promise<void> | null>(null);
  // Runs wait here while the chart is still loading the session's first window.
  const [chartDataGate] = useState(() => new ChartStrategyChartDataGate(chartDataReady));
  const [waitingForChartData, setWaitingForChartData] = useState(false);
  useLayoutEffect(() => { chartDataGate.set(chartDataReady); }, [chartDataGate, chartDataReady]);
  const waitForChartData = useCallback(async (signal: AbortSignal | undefined) => {
    if (chartDataGate.ready) return;
    setWaitingForChartData(true);
    try {
      await chartDataGate.wait(signal);
    } finally {
      setWaitingForChartData(false);
    }
  }, [chartDataGate]);
  const inFlightOriginRef = useRef<"MANUAL" | "AUTO" | null>(null);
  const inFlightSubmittedRef = useRef(false);
  const pendingDataRef = useRef<{
    request: ChartStrategyRunRequest;
    resolution: ChartContextResolution;
  } | null>(null);
  const activeIdentityRef = useRef<ResultProjectionIdentity | null>(null);
  const [loadedDraftSnapshot, setLoadedDraftSnapshot] = useState<{
    draftId: string;
    record: StrategyDraftRecord | null;
  } | null>(null);
  const activeDraftId = attachment?.strategyDraftId ?? null;
  const loadedDraft = activeDraftId !== null
    && loadedDraftSnapshot?.draftId === activeDraftId
    ? loadedDraftSnapshot.record
    : null;
  // Manual Run submits the editor buffer immediately. Its matching autosave
  // must not change the generation, even if the store still has the old text.
  const [editorInput, setEditorInput] = useState<ChartStrategyEditorInput | null>(null);
  const editor = editorInput?.cellScope === cellScope && editorInput.draftId === activeDraftId ? editorInput : null;
  const currentSource = editor?.source ?? loadedDraft?.source;
  const draftContentRevision = currentSource === undefined ? null : strategyDraftContentRevision(currentSource);
  const approved = editor?.language === "python" && editor.pythonTrustedConfirmed ? editor : null;
  const approvalRef = useRef<ChartStrategyEditorInput | null>(null);
  useLayoutEffect(() => {
    approvalRef.current = approved;
    return () => { approvalRef.current = null; };
  }, [approved]);
  const [autoRunPauseReason, setAutoRunPauseReason] = useState<ChartStrategyAutoRunPauseReason | null>(() => (
    !CHART_STRATEGY_AUTO_RUN_ENABLED
      ? "FLAG_DISABLED"
      : attachment?.autoRun === false
        ? "USER_DISABLED"
        : attachment?.fidelityPreference === "PRECISE"
          ? "PRECISE_REQUIRES_MANUAL"
          : null
  ));
  const previousAutoContextRef = useRef<ChartStrategyAutoRunContext | null>(null);
  const pendingAutoIntentRef = useRef<{ contextKey: string; generation: number } | null>(null);
  const cancelAutoDebounceRef = useRef<(() => void) | null>(null);
  const autoRunAttachmentKey = attachment?.strategyDraftId
    ? JSON.stringify({
      draftId: attachment.strategyDraftId,
      parameters: attachment.parameters,
      rangeMode: attachment.rangeMode,
      customRange: attachment.customRange,
      fidelityPreference: attachment.fidelityPreference,
      quickPresetId: attachment.quickPresetId,
      signalChart: attachment.signalChart,
      executionOverrides: attachment.executionOverrides,
    })
    : null;
  const autoRunContext = useMemo<ChartStrategyAutoRunContext>(() => ({
    sessionKey: `${session.exchange}\u0000${session.marketType}\u0000${session.symbol}\u0000${session.interval}`,
    attachmentKey: autoRunAttachmentKey,
    contentRevision: draftContentRevision,
    enabled: runMode === "HISTORY" && attachment?.autoRun === true,
  }), [attachment?.autoRun, autoRunAttachmentKey, draftContentRevision, runMode, session.exchange,
    session.interval, session.marketType, session.symbol]);
  const autoRunContextKey = `${autoRunContext.sessionKey}\u0000${autoRunContext.attachmentKey ?? ""}\u0000${autoRunContext.contentRevision ?? ""}\u0000${autoRunContext.enabled ? "1" : "0"}`;
  const projectionSeriesStore = useMemo(() => seriesStore ?? new SeriesWindowStore({
    intervalSeconds: parseIntervalSeconds(session.interval),
    seriesKey: `chart-strategy:${cellScope}`,
  }), [cellScope, seriesStore, session.interval]);
  const activateEvidence = useCallback((evidence: Pick<StrategyMarkerEvidence, "markerId" | "kind"> & {
    explanation: TradeExplanationV1 | Record<string, unknown>;
  }) => {
    if (!CHART_TRADE_EXPLANATION_ENABLED) return;
    setSelectedExplanation({
      id: evidence.markerId,
      title: evidence.kind === "REJECTION"
        ? t("chartTester.explain.rejectionTitle")
        : t("chartTester.explain.fillTitle"),
      items: [{
        label: evidence.kind === "REJECTION"
          ? t("chartTester.explain.rejection")
          : t("chartTester.explain.fill"),
        explanation: evidence.explanation as TradeExplanationV1,
      }],
    });
    onOpenPanel();
  }, [onOpenPanel]);
  // The run drawn by the overlay belongs to the chart session it was reported for.
  const overlaySessionKey = [session.exchange, session.marketType, session.symbol, session.interval].join("\u0000");
  const [overlayRun, setOverlayRun] = useState<{ run: StrategyOverlayRun; sessionKey: string } | null>(null);
  // A stable handler: a session switch must not make the panel re-report its previous run under the new session.
  const overlaySessionKeyRef = useRef(overlaySessionKey);
  useLayoutEffect(() => { overlaySessionKeyRef.current = overlaySessionKey; }, [overlaySessionKey]);
  const handleOverlayRunChange = useCallback((run: StrategyOverlayRun | null) => {
    setOverlayRun(run ? { run, sessionKey: overlaySessionKeyRef.current } : null);
  }, []);
  const strategyManager = useMarketDataWorkspaceResources()?.dataManager.strategy ?? null;
  const runOverlay = useStrategyRunOverlay({
    run: overlayRun?.sessionKey === overlaySessionKey ? overlayRun.run : null,
    interval: session.interval,
    series: projectionSeriesStore,
    onActivate: activateEvidence,
  });
  const runOverlaySource = runOverlay.source;
  useLayoutEffect(() => {
    runOverlaySource.setVisibleRange(getCurrentVisibleRange());
    onOverlaySourceChange?.(runOverlaySource);
    return () => onOverlaySourceChange?.(null);
  }, [getCurrentVisibleRange, onOverlaySourceChange, runOverlaySource]);
  // The tester runtime hides a result the moment it goes STALE; that must reach the overlay in the same frame.
  // Disposal stays with this bridge, so replacing the runtime's source never disposes the shared overlay source.
  const testerMarkerSource = useMemo<ChartStrategyTesterMarkerSource>(() => ({
    clear() {
      runOverlaySource.clearOwner("run:host:");
    },
  }), [runOverlaySource]);

  useLayoutEffect(() => {
    const runtime = runtimeFactory.get(workspaceId, cellId);
    if (!runtime) return;
    runtime.syncInputs(attachment ? {
      session,
      attachment,
      draftContentRevision,
    } : null);
  }, [attachment, cellId, draftContentRevision, session, workspaceId]);

  useEffect(() => {
    let cancelled = false;
    const runtime = runtimeFactory.activate({
      workspaceId,
      cellId,
      attachment,
      session,
      draftContentRevision,
      editorOpen: active && panelOpen,
    });
    runtime?.setMarkerSource(testerMarkerSource);
    const publish = (nextState: typeof runtimeState) => {
      if (!cancelled) setRuntimeState(nextState);
    };
    const unsubscribe = runtime?.subscribe(publish);
    queueMicrotask(() => publish(
      runtime?.snapshot() ?? createChartStrategyTesterState(null, cellScope),
    ));
    return () => {
      cancelled = true;
      unsubscribe?.();
    };
  }, [active, attachment, cellId, cellScope, draftContentRevision, panelOpen, session, testerMarkerSource, workspaceId]);

  useEffect(() => {
    const identity = runtimeState.resultIdentity;
    if (!identity || runtimeState.status !== "COMPLETED") return undefined;
    const controller = new AbortController();
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) return;
      setResultLoading(true);
      setResultError(null);
      setComparison(null);
      setSelectedExplanation(null);
    });
    if (!strategyManager) return undefined;
    void strategyManager.loadResult(identity.runId, controller.signal)
      .then((bundle) => {
        if (cancelled) return;
        const runtime = runtimeFactory.get(workspaceId, cellId);
        const current = runtime?.snapshot();
        if (!runtime || !current || current.resultIdentity?.runId !== identity.runId) return;
        setResult(bundle);
        runtime.setResultReference(bundle);
        if (CHART_RUN_COMPARE_ENABLED) {
          void strategyManager.compareRecentRun(identity.runId, controller.signal)
            .then((value) => {
              if (!cancelled) setComparison(value);
            })
            .catch(() => {
              if (!cancelled && !controller.signal.aborted) setComparison(null);
            });
        }
      })
      .catch((reason: unknown) => {
        if (cancelled || controller.signal.aborted) return;
        setResultError(reason instanceof Error ? describeError(reason, reason.message) : t("chartTester.result.unavailable"));
      })
      .finally(() => {
        if (!cancelled) setResultLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [cellId, runtimeState.resultIdentity, runtimeState.status, strategyManager, workspaceId]);

  // ADR-BACKTEST-015 P4b: a shown Python run keeps up with live bars. The backend continues the
  // fixed run (same revision, configuration and start) over each newly closed bar; this cell holds
  // that FOLLOW run while it shows the result and lets it go when the result is replaced or hidden.
  const shownFixedRunId = result && resultMatchesChart(result, session) && runtimeState.projectionVisible && runtimeState.resultIdentity?.runId === result.run.run_id
    ? result.run.run_id : null;
  // Only while the chart shows this result: a cell showing one of its Pine strategies lets the Python run go.
  const shownOverlay = overlayRun?.sessionKey === overlaySessionKey ? overlayRun.run : null;
  const chartShowsHostResult = shownOverlay?.family === "host" || shownOverlay?.family === "follow";
  const followableRunId = CHART_STRATEGY_FOLLOW_ENABLED && runMode === "HISTORY" && attachment?.language === "python"
    && chartShowsHostResult && fixedIntervalMs(session.interval) !== null ? shownFixedRunId : null;
  const followHolder = useMemo(() => `chart-cell:${crypto.randomUUID()}`, []);
  const [followed, setFollowed] = useState<{ fixedRunId: string; followId: string } | null>(null);
  // The fixed run whose hold the backend refused: its result stays fixed, and the panel says so.
  const [refusedRunId, setRefusedRunId] = useState<string | null>(null);
  useEffect(() => {
    if (!followableRunId || !strategyManager) return undefined;
    const identity = resolveKlineSeriesIdentity(session.exchange, session);
    const body = { run_id: followableRunId, series: {
      exchange: session.exchange, market_type: session.marketType, symbol: session.symbol, interval: session.interval,
      identity: { provider_id: identity.providerId, venue: identity.venue, asset_class: identity.assetClass,
        series_variant: identity.seriesVariant, price_adjustment: identity.priceAdjustment,
        session_variant: identity.sessionVariant, volume_semantics: identity.volumeSemantics } } };
    const controller = new AbortController();
    void strategyManager.holdFollowRun(body, followHolder, (held) => {
      if (!controller.signal.aborted) setFollowed({ fixedRunId: followableRunId, followId: held.followId });
    }, controller.signal).catch(() => {
      // Refused (a range beyond the FOLLOW budget, settings it cannot continue) or lost: the fixed result stays.
      if (!controller.signal.aborted) { setFollowed(null); setRefusedRunId(followableRunId); }
    });
    return () => controller.abort();
  }, [followHolder, followableRunId, session, strategyManager]);

  // In CandleScope mode the overlay draws a completed, visible fixed-history result (host family) in
  // history mode, and the continuous panel's forward run in the live modes (ADR-BACKTEST-015 P2d).
  const [continuousOverlayRun, setContinuousOverlayRun] = useState<StrategyOverlayRun | null>(null);
  const candleScopeOverlayRun = useMemo<StrategyOverlayRun | null>(() => {
    if (runMode !== "HISTORY") return continuousOverlayRun;
    if (!shownFixedRunId) return null;
    return followableRunId && followed?.fixedRunId === shownFixedRunId
      ? { family: "follow", runId: followed.followId, followsRunId: shownFixedRunId }
      : { family: "host", runId: shownFixedRunId };
  }, [continuousOverlayRun, followableRunId, followed, runMode, shownFixedRunId]);
  const followRunId = candleScopeOverlayRun?.family === "follow" ? candleScopeOverlayRun.runId : null;
  const followLive = runOverlay.live?.run.runId === followRunId ? runOverlay.live : null;
  const followStatus = useMemo(() => chartFollowStatus({
    following: followableRunId !== null,
    refused: followableRunId !== null && refusedRunId === followableRunId,
    shown: followRunId !== null && runOverlay.shown?.run.runId === followRunId,
    live: followLive,
    intervalMs: fixedIntervalMs(session.interval),
  }), [followLive, followRunId, followableRunId, refusedRunId, runOverlay.shown, session.interval]);

  useEffect(() => {
    const draftId = attachment?.strategyDraftId;
    if (!draftId) return undefined;
    let cancelled = false;
    void draftStore.load(draftId).then((view) => {
      if (cancelled) return;
      setLoadedDraftSnapshot({
        draftId,
        record: view.record,
      });
    });
    const unsubscribe = draftStore.subscribe((id, view) => {
      if (id === draftId) {
        setLoadedDraftSnapshot({
          draftId,
          record: view.record,
        });
      }
    });
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [attachment?.strategyDraftId, draftStore]);

  useEffect(() => () => {
    cancelAutoDebounceRef.current?.();
    chartStrategyAutoRunCoordinator.releaseScope(workspaceId, cellScope);
    runtimeFactory.release(workspaceId, cellId);
  }, [cellId, cellScope, workspaceId]);

  const startRun = useCallback((
    request: ChartStrategyRunRequest,
    materializeResolution: ChartContextResolution | null = null,
    origin: "MANUAL" | "AUTO" = "MANUAL",
  ): Promise<void> | null => {
    if (inFlightRef.current) return null;
    // Recheck after queue waits and data preparation. The revision hash is
    // only for change detection, never for granting permission to run code.
    if (request.language === "python") {
      const approval = approvalRef.current;
      if (!approval || !request.pythonTrustedConfirmed || approval.cellScope !== request.cellScope
        || approval.draftId !== request.draftId || approval.source !== request.source) return null;
    }
    const runtime = runtimeFactory.get(workspaceId, cellId);
    if (!runtime) return null;
    const token = runtime.beginRequest("RESOLVING");
    const controller = new AbortController();
    const untrack = runtime.trackAbortController(controller);
    setSourceDiagnostics([]);
    // Runs and their progress go through the workspace's strategy data manager (ADR-BACKTEST-015 P2c).
    if (!strategyManager) {
      untrack();
      runtime.dispatch({ type: "REQUEST_FAILED", token,
        error: { code: "STRATEGY_STREAM_UNAVAILABLE", message: t("chartTester.error.backend"), action: "retry" } });
      return null;
    }
    const task = strategyManager.runChartStrategy({
      request,
      signal: controller.signal,
      materializeResolution,
      waitForChartData,
      onStage(stage) {
        if (origin === "AUTO") setAutoRunPauseReason(null);
        const status = stage === "QUEUED"
          ? "QUEUED"
          : stage === "RUNNING"
            ? "RUNNING"
            : "RESOLVING";
        runtime.dispatch({ type: "REQUEST_STATUS", token, status });
      },
      onRevision(revision) {
        if (controller.signal.aborted) return;
        runtime.dispatch({
          type: "BIND_STRATEGY_REVISION",
          token,
          strategyRevisionId: revision.revision_id,
        });
        onAttachmentChange({
          ...request.attachment,
          strategyRevisionId: revision.revision_id,
        });
      },
      onResolution(next) {
        const current = currentChartStrategyTesterToken(runtime.snapshot());
        if (current.generation === token.generation) setResolution(next);
      },
      onRunCreated(run, identity) {
        inFlightSubmittedRef.current = true;
        activeIdentityRef.current = identity;
        runtime.dispatch({
          type: "REQUEST_STATUS",
          token,
          status: run.state === "QUEUED" ? "QUEUED" : "RUNNING",
          activeRunId: run.run_id,
        });
      },
      onRunUpdate(run) {
        runtime.dispatch({
          type: "REQUEST_STATUS",
          token,
          status: run.state === "QUEUED" ? "QUEUED" : "RUNNING",
          activeRunId: run.run_id,
        });
      },
    }).then((outcome) => {
      if (outcome.kind === "NEEDS_DATA") {
        pendingDataRef.current = { request, resolution: outcome.resolution };
        setPendingDataDraftRevision(request.draftContentRevision);
        runtime.dispatch({ type: "REQUEST_STATUS", token, status: "NEEDS_DATA" });
        if (origin === "AUTO") setAutoRunPauseReason("NEEDS_DATA_CONFIRMATION");
        return;
      }
      pendingDataRef.current = null;
      setPendingDataDraftRevision(null);
      if (outcome.kind === "UNSUPPORTED") {
        runtime.dispatch({ type: "REQUEST_STATUS", token, status: "UNSUPPORTED" });
        if (origin === "AUTO") setAutoRunPauseReason("UNSUPPORTED_CONTEXT");
        return;
      }
      if (outcome.run.state === "COMPLETED") {
        const previousRunId = runtime.snapshot().resultIdentity?.runId ?? null;
        runtime.dispatch({
          type: "REQUEST_COMPLETED",
          token,
          identity: outcome.identity,
          ...(previousRunId && previousRunId !== outcome.identity.runId
            ? { baselineRunId: previousRunId }
            : {}),
        });
        if (origin === "AUTO") setAutoRunPauseReason(null);
      } else {
        runtime.dispatch({
          type: "REQUEST_FAILED",
          token,
          error: {
            code: outcome.run.failure_code ?? outcome.run.state,
            message: outcome.run.state === "CANCELLED"
              ? "the backend Run was cancelled"
              : "the backend Run failed",
            action: "retry",
          },
        });
      }
    }).catch((reason: unknown) => {
      if (controller.signal.aborted) return;
      const diagnostics = chartStrategyRunDiagnostics(reason);
      if (origin === "AUTO" && diagnostics.code === "RUN_CAPACITY_EXCEEDED") {
        setAutoRunPauseReason("BACKEND_BUSY");
      }
      setSourceDiagnostics(diagnostics.sourceDiagnostics);
      runtime.dispatch({
        type: "REQUEST_FAILED",
        token,
        error: {
          code: diagnostics.code,
          message: diagnostics.message,
          action: diagnostics.action,
        },
      });
    }).finally(() => {
      untrack();
      if (inFlightRef.current === task) {
        inFlightRef.current = null;
        inFlightOriginRef.current = null;
        inFlightSubmittedRef.current = false;
      }
    });
    inFlightOriginRef.current = origin;
    inFlightSubmittedRef.current = false;
    inFlightRef.current = task;
    return task;
  }, [cellId, onAttachmentChange, strategyManager, waitForChartData, workspaceId]);

  const cancelPendingAutoRun = useCallback(() => {
    cancelAutoDebounceRef.current?.();
    cancelAutoDebounceRef.current = null;
    pendingAutoIntentRef.current = null;
    chartStrategyAutoRunCoordinator.cancelPending(workspaceId, cellScope);
  }, [cellScope, workspaceId]);

  const handleRunRequest = useCallback((request: ChartStrategyRunRequest) => {
    cancelPendingAutoRun();
    pendingDataRef.current = null;
    setPendingDataDraftRevision(null);
    setResolution(null);
    const existing = inFlightRef.current;
    if (existing && inFlightOriginRef.current === "AUTO" && !inFlightSubmittedRef.current) {
      runtimeFactory.get(workspaceId, cellId)?.abortRequests("manual Run preempted unsubmitted auto Run");
      void existing.then(
        () => { void startRun(request); },
        () => { void startRun(request); },
      );
      return;
    }
    void startRun(request);
  }, [cancelPendingAutoRun, cellId, startRun, workspaceId]);

  useEffect(() => {
    if (!attachment) return;
    const nextPreset = chartStrategyQuickPresetIdForMarket(session.marketType);
    if (attachment.quickPresetId === nextPreset) return;
    onAttachmentChange({ ...attachment, quickPresetId: nextPreset });
  }, [attachment, onAttachmentChange, session.marketType]);

  const handlePrepareData = useCallback(() => {
    const pending = pendingDataRef.current;
    if (!pending) return;
    cancelPendingAutoRun();
    void startRun(pending.request, pending.resolution);
  }, [cancelPendingAutoRun, startRun]);

  useEffect(() => {
    const previous = previousAutoContextRef.current;
    previousAutoContextRef.current = autoRunContext;
    const runtime = runtimeFactory.get(workspaceId, cellId);
    if (!runtime || !attachment) return undefined;
    if (!CHART_STRATEGY_AUTO_RUN_ENABLED) {
      cancelPendingAutoRun();
      queueMicrotask(() => setAutoRunPauseReason("FLAG_DISABLED"));
      return undefined;
    }
    if (!autoRunContext.enabled) {
      cancelPendingAutoRun();
      queueMicrotask(() => setAutoRunPauseReason("USER_DISABLED"));
      return undefined;
    }
    if (attachment.fidelityPreference !== "FAST") {
      cancelPendingAutoRun();
      queueMicrotask(() => setAutoRunPauseReason("PRECISE_REQUIRES_MANUAL"));
      return undefined;
    }
    if (shouldScheduleChartStrategyAutoRun(previous, autoRunContext)) {
      pendingAutoIntentRef.current = {
        contextKey: autoRunContextKey,
        generation: runtime.snapshot().generation,
      };
    }
    const pending = pendingAutoIntentRef.current;
    if (!pending || pending.contextKey !== autoRunContextKey) return undefined;
    const draftLoaded = loadedDraftSnapshot?.draftId === attachment.strategyDraftId;
    if (!draftLoaded) return undefined;
    if (!loadedDraft) {
      pendingAutoIntentRef.current = null;
      queueMicrotask(() => setAutoRunPauseReason("DRAFT_UNAVAILABLE"));
      return undefined;
    }
    if (loadedDraft.source !== currentSource) return undefined;
    if (loadedDraft.language === "python" && (!approved || approved.source !== loadedDraft.source)) {
      queueMicrotask(() => setAutoRunPauseReason("PYTHON_CONFIRMATION"));
      return undefined;
    }
    cancelAutoDebounceRef.current?.();
    pending.generation = runtime.snapshot().generation;
    const request: ChartStrategyRunRequest = {
      cellScope,
      session: { ...session },
      draftId: loadedDraft.id,
      draftContentRevision: strategyDraftContentRevision(loadedDraft.source),
      displayName: loadedDraft.displayName,
      language: loadedDraft.language,
      pythonTrustedConfirmed: loadedDraft.language === "python" && !!approved,
      source: loadedDraft.source,
      attachment: {
        ...attachment,
        parameters: { ...attachment.parameters },
        customRange: attachment.customRange ? { ...attachment.customRange } : null,
        quickPresetId: chartStrategyQuickPresetIdForMarket(session.marketType),
      },
    };
    queueMicrotask(() => setAutoRunPauseReason("WAITING_DEBOUNCE"));
    const timer = globalThis.setTimeout(() => {
      const releaseTimer = cancelAutoDebounceRef.current;
      cancelAutoDebounceRef.current = null;
      releaseTimer?.();
      const intent = pendingAutoIntentRef.current;
      pendingAutoIntentRef.current = null;
      const currentRuntime = runtimeFactory.get(workspaceId, cellId);
      const latestContext = previousAutoContextRef.current;
      if (!intent || intent.contextKey !== autoRunContextKey
        || !latestContext?.enabled
        || latestContext.sessionKey !== autoRunContext.sessionKey
        || latestContext.attachmentKey !== autoRunContext.attachmentKey
        || !currentRuntime
        || currentRuntime.snapshot().generation !== intent.generation) return;
      chartStrategyAutoRunCoordinator.enqueue({
        workspaceId,
        cellScope,
        generation: intent.generation,
        onQueueState(state) {
          setAutoRunPauseReason(state === "QUEUED" ? "WORKSPACE_QUEUE" : null);
        },
        async execute() {
          const activeRuntime = runtimeFactory.get(workspaceId, cellId);
          const latest = previousAutoContextRef.current;
          if (!activeRuntime || activeRuntime.snapshot().generation !== intent.generation
            || latest?.sessionKey !== autoRunContext.sessionKey
            || latest.attachmentKey !== autoRunContext.attachmentKey
            || !latest.enabled) return;
          const existing = inFlightRef.current;
          if (existing) await existing.catch(() => undefined);
          const refreshedRuntime = runtimeFactory.get(workspaceId, cellId);
          if (!refreshedRuntime || refreshedRuntime.snapshot().generation !== intent.generation) return;
          const task = startRun(request, null, "AUTO");
          if (task) await task;
        },
      });
    }, CHART_STRATEGY_AUTO_RUN_DEBOUNCE_MS);
    cancelAutoDebounceRef.current = runtime.trackTimer(timer);
    return () => {
      if (pendingAutoIntentRef.current?.contextKey !== autoRunContextKey) return;
      cancelAutoDebounceRef.current?.();
      cancelAutoDebounceRef.current = null;
    };
  }, [attachment, autoRunContext, autoRunContextKey, cancelPendingAutoRun, cellId, cellScope,
    approved, currentSource, loadedDraft, loadedDraftSnapshot?.draftId, session, startRun, workspaceId]);

  const handleStopObserving = useCallback(() => {
    cancelPendingAutoRun();
    const runtime = runtimeFactory.get(workspaceId, cellId);
    if (!runtime) return;
    runtime.abortRequests("user stopped observing the Run; backend Run was not cancelled");
    runtime.dispatch({ type: "STOP_OBSERVING" });
    inFlightRef.current = null;
  }, [cancelPendingAutoRun, cellId, workspaceId]);

  const handleResumeObserving = useCallback(() => {
    cancelPendingAutoRun();
    if (inFlightRef.current) return;
    const runtime = runtimeFactory.get(workspaceId, cellId);
    const runId = runtime?.snapshot().activeRunId;
    const identity = activeIdentityRef.current;
    if (!runtime || !runId || !identity) return;
    const token = runtime.beginRequest("RUNNING");
    runtime.dispatch({ type: "REQUEST_STATUS", token, status: "RUNNING", activeRunId: runId });
    const controller = new AbortController();
    const untrack = runtime.trackAbortController(controller);
    if (!strategyManager) {
      untrack();
      runtime.dispatch({ type: "REQUEST_FAILED", token,
        error: { code: "STRATEGY_STREAM_UNAVAILABLE", message: t("chartTester.error.backend"), action: "retry" } });
      return;
    }
    const task = strategyManager.followHostRun(runId, (run) => {
      runtime.dispatch({
        type: "REQUEST_STATUS",
        token,
        status: run.state === "QUEUED" ? "QUEUED" : "RUNNING",
        activeRunId: run.run_id,
      });
    }, controller.signal).then((run) => {
      if (run.state === "COMPLETED") {
        const previousRunId = runtime.snapshot().resultIdentity?.runId ?? null;
        runtime.dispatch({
          type: "REQUEST_COMPLETED",
          token,
          identity,
          ...(previousRunId && previousRunId !== identity.runId
            ? { baselineRunId: previousRunId }
            : {}),
        });
      } else {
        runtime.dispatch({
          type: "REQUEST_FAILED",
          token,
          error: {
            code: run.failure_code ?? run.state,
            message: run.state === "CANCELLED" ? "the backend Run was cancelled" : "the backend Run failed",
            action: "retry",
          },
        });
      }
    }).catch((reason: unknown) => {
      if (controller.signal.aborted) return;
      const diagnostics = chartStrategyRunDiagnostics(reason);
      runtime.dispatch({
        type: "REQUEST_FAILED",
        token,
        error: {
          code: diagnostics.code,
          message: diagnostics.message,
          action: diagnostics.action,
        },
      });
    }).finally(() => {
      untrack();
      if (inFlightRef.current === task) inFlightRef.current = null;
    });
    inFlightRef.current = task;
  }, [cancelPendingAutoRun, cellId, strategyManager, workspaceId]);

  // ADR-BACKTEST-015 P5d: research opens in the workspace. With a strategy, the panel hands it off
  // (onOpenWorkspace with a mode); without one, the workspace opens on the field the action names.
  const handleOpenAdvanced = useCallback(() => window.location.assign(strategyResearchModeHref("precise")), []);
  const handleOpenBatchStudy = useCallback(() => window.location.assign(strategyResearchModeHref("robust")), []);

  if (!bottomPanelHost) return null;
  return createPortal(
    <div className="strategy-panel-slot" hidden={!active || !panelOpen}>
    <ChartStrategyTesterPanel
      active={active && panelOpen}
      cellScope={`${workspaceId}\u0000${cellId}`}
      session={session}
      attachment={attachment}
      retiredAttachment={retiredAttachment}
      {...(onRemoveRetiredAttachment ? { onRemoveRetiredAttachment } : {})}
      nativeStrategies={nativeStrategies}
      signalChart={attachment?.signalChart ?? chartStrategySignalInput(appearance ?? {})}
      strategyTesterMode={strategyTesterMode}
      {...(onStrategyTesterModeChange ? { onStrategyTesterModeChange } : {})}
      {...(onNativeStrategiesChange ? { onNativeStrategiesChange } : {})}
      draftStore={draftStore}
      onAttachmentChange={onAttachmentChange}
      onEntryStateChange={onEntryStateChange}
      onEditorInput={setEditorInput}
      onRunRequest={handleRunRequest}
      runState={runtimeState}
      resolution={resolution}
      sourceDiagnostics={sourceDiagnostics}
      pendingDataDraftRevision={pendingDataDraftRevision}
      waitingForChartData={waitingForChartData}
      result={result}
      resultLoading={resultLoading}
      resultError={resultError}
      comparison={comparison}
      autoRunPauseReason={autoRunPauseReason}
      selectedExplanation={selectedExplanation}
      onSelectExplanation={(selection) => {
        if (CHART_TRADE_EXPLANATION_ENABLED) setSelectedExplanation(selection);
      }}
      onCloseExplanation={() => setSelectedExplanation(null)}
      onLocateTrade={onLocateTrade}
      continuousChartActive={continuousChartActive}
      liveBarsAvailable={liveBarsAvailable}
      continuousMarketWindow={seriesStore}
      onContinuousOverlayRunChange={setContinuousOverlayRun}
      candleScopeOverlayRun={candleScopeOverlayRun}
      onOverlayRunChange={handleOverlayRunChange}
      overlayResult={runOverlay.shown}
      followStatus={followStatus}
      onRunModeChange={setRunMode}
      {...(onReviewTrade ? { onReviewTrade } : {})}
      onPrepareData={handlePrepareData}
      onStopObserving={handleStopObserving}
      onResumeObserving={handleResumeObserving}
      onSourceDirty={() => setSourceDiagnostics([])}
      onOpenAdvanced={handleOpenAdvanced}
      onOpenWorkspace={async (draft, settings, mode) => {
        if (!attachment) return;
        if (!strategyManager) throw new Error(t("chartTester.error.backend"));
        try {
          const href = await saveResearchHandoff({ session, workspaceId, cellId,
            attachment: settings ? { ...attachment, ...settings } : attachment,
            draft, runId: !settings && result && resultMatchesChart(result, session) ? result.run.run_id : null }, strategyManager);
          window.location.assign(mode ? `${href}&mode=${mode}` : href);
        }
        catch (reason) { setResultError(reason instanceof Error ? describeError(reason, reason.message) : String(reason)); throw reason; }
      }}
      onOpenBatchStudy={handleOpenBatchStudy}
      onClose={onClosePanel}
    /></div>,
    bottomPanelHost,
  );
}
