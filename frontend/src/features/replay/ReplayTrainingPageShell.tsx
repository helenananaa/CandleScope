import { hasScheduledMarketClosures } from "../market-data/klineSeriesIdentity.js";
import { MAX_PLUGIN_CHART_BARS, observePluginBar, pluginProjectionRevision, usePluginChartSource } from "../plugins/unifiedChartContext.js";
import { PanelToggle } from "../../app/PanelToggle.js";
import { OverlayLayer } from "../../components/ui/Overlays.js";
import { Button, IconButton } from "../../components/ui/index.js";
import PageSettingsDialog from "../../app/PageSettingsDialog.js";
import { useReplayOperations } from "./useReplayOperations.js";
import { useExportRuntime } from "../export/useExportRuntime.js";
import { REVIEW_PREFIX_MAX_BARS, replayReviewDataMeta } from "./replayReviewPrefix.js";
import { ReplayReviewHistory } from "./replayReviewHistory.js";
import type { ReplayCanonicalBinding } from "./replayCanonicalIndicators.js";
import { useReplayReviewIndicators } from "./useReplayReviewIndicators.js";
import { describeError } from "../../i18n/serverErrors.js";
import { lazy, Suspense, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { TickMarkType } from "../../chart-adapter/chartAdapterTypes.js";
import { seriesPricePrecision } from "../../chart-adapter/mainSeriesPriceFormat.js";
import MarketChartWorkspace from "../../app/MarketChartWorkspace.js";
import MarketPageFrame from "../../app/MarketPageFrame.js";
import MarketStatusBar from "../../app/MarketStatusBar.js";
import AppHeader from "../../app/AppHeader.js";
import { AlertRailIcon, ProfileRailIcon } from "../../app/marketRailIcons.js";
import type { ChartSurfaceActions, ChartSurfaceHandle, ChartSurfaceVisibleRange } from "../../chart-adapter/useChartSurfaceRuntime.js";
import type { RefObject, ComponentType, ReactNode } from "react";
import type { MarketPageFrameProps } from "../../app/MarketPageFrame.js";
import type { ReplayIntegrityRuntime } from "./useReplayIntegrityRuntime.js";
import type { MainSeriesCrosshairValue } from "../../chart-adapter/chartAdapterTypes.js";
import type { SurfaceViewportSnapshot } from "../chart-representation/chartRepresentationTypes.js";
import DrawingToolbar from "../../components/DrawingToolbar.js";
import IntervalSelector from "../../components/IntervalSelector.js";
import SingleChartPanes from "../../components/SingleChartPanes.js";
import IndicatorPanel from "../indicators/IndicatorPanel.js";
import { useExtensionCatalog } from "../plugins/extensionCatalog.js";
import { useChartPresentations } from "../plugins/useChartPresentations.js";
import { useReplayTradeFlow } from "./useReplayTradeFlow.js";
import type { IndicatorHLine, IndicatorMarker } from "../indicators/indicatorTypes.js";
import type { IndicatorSubPane } from "../indicators/indicatorPaneProjection.js";
import {
  replayIndicatorSupport,
} from "../indicators/useProvidedBarsIndicatorRuntime.js";
import { useCustomIntervals } from "../chart-session/customIntervalStore.js";
import { useIntervalNoticeRuntime } from "../chart-session/intervalNoticeRuntime.js";
import { loadUserPrefs, updateUserPref } from "../chart-session/chartSessionModel.js";
import type { CustomIntervalRecord } from "../chart-session/chartSessionTypes.js";
import { useDrawingRuntime } from "../drawings/useDrawingRuntime.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { providedChartCommands } from "../app-control/providedChartCommands.js";
import { drawingCommands } from "../app-control/drawingCommands.js";
import { command } from "../app-control/commandRegistry.js";
import { bool, choice, empty, number, object, text } from "../app-control/commandSchema.js";
import { REPLAY_RAIL_VIEW_IDS } from "./replayWorkspacePreferences.js";
import { drawingDocumentSessionRegistry } from "../drawings/core/drawingDocumentStore.js";
import type { ChartSettingsRuntime } from "../settings/chartAppearanceSettings.js";
import { SeriesWindowStore } from "../market-data/window/seriesWindowStore.js";
import {
  intervalsSemanticallyEquivalent,
  parseIntervalSeconds,
} from "../../utils/intervals.js";
import type { IntervalString } from "../../utils/intervals.js";
import ReplayStatePanel from "./components/ReplayStatePanel.js";
import type { ReplayPlayback } from "./components/ReplayControlBar.js";
import ReplayBottomControlDock from "./components/ReplayBottomControlDock.js";
import ReplayIntegrityReviewPanel from "./components/ReplayIntegrityReviewPanel.js";
import ReplayTrainingResultsPanel from "./components/ReplayTrainingResultsPanel.js";
import ReplayRightMarketRail from "./components/ReplayRightMarketRail.js";
import { buildReplayCapabilityModel } from "./replayCapabilityModel.js";
import {
  buildReplayIntervalCatalog,
  canProjectReplayDisplayInterval,
  replayIntervalUnavailableMessage,
} from "./replayIntervalPolicy.js";
import {
  type ReplayHistorySource,
} from "./replayHistoryProvider.js";
import { createReplayHistoryProvider } from "./replayTapeHistoryProvider.js";
import {
  replayPublicTimelineRows,
  replayUsesAuthoritativeSourceBucketProjection,
} from "./replayViewerProjection.js";
import { handleReplayShortcut } from "./replayShortcuts.js";
import { buildReplayPositionHlines } from "./replayPositionHlines.js";
import { replayChartEventBarTime, replayChartNotePoints, replayHeaderPrice, useReplayChartNoteVersions } from "./replayChartAnnotations.js";
import { replayChartTradeInputs, replayFillMarkerText } from "./replayChartTradeInputs.js";
import { currentProtectionQuantity } from "./positionProtection.js";
import type { ChartAccountOverlaySettings } from "../chart-workspace/chartAccountOverlaySettings.js";
import {
  formatReplayTimeAxisLabel,
  replayViewNavigationMode,
  replayPublicTimePolicy,
  replayTimeAxisMaxCharacterLength,
} from "./replayPublicTimeModel.js";
import { returnToTrainingHub } from "./trainingHubNavigation.js";
import { replayEffectiveTrainingState, replayOwnsController } from "./replayUiModel.js";
import { useReplayHistoryRuntime } from "./useReplayHistoryRuntime.js";
import { replayHistoryWarmupTarget } from "./replayHistoryWarmup.js";
import { useReplayIntegrityRuntime } from "./useReplayIntegrityRuntime.js";
import { useReplayPublicTimeRuntime } from "./useReplayPublicTimeRuntime.js";
import type {
  ReplaySharedIndicatorRuntime,
} from "./useReplaySharedIndicatorRuntime.js";
import { excludeIncompleteReplayHistory, selectRevealedIndicatorBars } from "./useReplaySharedIndicatorRuntime.js";
import type { ReplayRuntime } from "./useReplayRuntime.js";
import type { ReplayViewerRuntime } from "./useReplayViewerRuntime.js";
import { useReplayWorkspacePreferences } from "./replayWorkspacePreferences.js";
import {
  replayReviewDocumentHash,
  replayReviewPaneDocuments,
  replayReviewDrawingDocument,
  replayReviewDrawingRecord,
} from "./replayReviewDrawing.js";
import ReplayReviewRightRail from "./components/ReplayReviewRightRail.js";
import { captureReplayNoteChart } from "./replayNoteChartCapture.js";
import type { ReplayNoteContext } from "./replayNotes.js";
import ReplayNotesPanel from "./components/ReplayNotesPanel.js";
import { t } from "../../i18n/index.js";
import { replaySyntheticSource } from "./replaySyntheticSource.js";
import { replayCapabilityStateLabel, replayQualityLabel, replayStateLabel, trainingExchangeLabel, trainingMarketTypeLabel, trainingSourceKindLabel } from "./trainingHubLabels.js";
import { useLocale } from "../../i18n/useLocale.js";
import { Icon } from "../../components/icons/Icon.js";
import { useChartTimeNavigation } from "../market-data/useChartTimeNavigation.js";
import type { ChartLinkCoordinator } from "../chart-workspace/chartLinkCoordinator.js";


const ExportPanel = lazy(() => import("../export/ExportPanel.js"));
const ChartTimeNavigationDialog = lazy(() => import("../market-data/ChartTimeNavigationDialog.js"));

export interface ReplayTrainingPageShellProps {
  readonly runtime: ReplayRuntime;
  readonly indicators: ReplaySharedIndicatorRuntime;
  readonly chartSurfaceRef: RefObject<ChartSurfaceHandle | null>;
  readonly chartSurfaceActions: ChartSurfaceActions;
  readonly viewer: ReplayViewerRuntime;
  readonly chartSettingsRuntime: ChartSettingsRuntime;
  readonly pageExportRef?: RefObject<HTMLDivElement | null>;
  readonly preparePageDrawingExport?: import("../export/pageDrawingExport.js").PreparePageDrawingExport;
  readonly cell?: {
    readonly cellId: string;
    readonly workspaceId: string;
    readonly links: ChartLinkCoordinator;
    readonly scope: string;
    readonly drawingScope: string;
    readonly drawingsHidden: boolean;
    readonly onDrawingsHiddenChange: (hidden: boolean) => void;
    readonly active: boolean;
    readonly priceScale: { readonly invertScale: boolean; readonly priceScaleMode: number };
    readonly onPriceScaleChange: (value: { invertScale: boolean; priceScaleMode: number }) => void;
    readonly integrity: ReplayIntegrityRuntime;
    readonly projectionBoundaryMs?: number | null;
    readonly accountOverlay?: ChartAccountOverlaySettings;
    readonly noteRevision: number;
    readonly onNoteSaved: () => void;
    readonly frame: ComponentType<ReplayChartPageFrameProps>;
    readonly controls: ReactNode;
    readonly controlViewer: ReplayViewerRuntime;
    readonly preferences: ReturnType<typeof useReplayWorkspacePreferences>;
    readonly onCrosshairMove: (value: MainSeriesCrosshairValue | null) => void;
    readonly onVisibleRangeChange: (range: ChartSurfaceVisibleRange) => void;
    readonly onUserViewportRangeChange: (range: ChartSurfaceVisibleRange) => void;
    readonly subscribeIntervalChange: (prepare: (interval: IntervalString) => void) => () => void;
  };
}

export interface ReplayChartPageFrameProps extends MarketPageFrameProps {
  toolbar?: ReactNode;
  rightRail?: ReactNode;
}

interface ReplayIntervalViewportTransfer {
  readonly snapshot: SurfaceViewportSnapshot;
  readonly targetInterval: IntervalString;
}



export default function ReplayTrainingPageShell({
  runtime,
  indicators,
  chartSurfaceRef,
  chartSurfaceActions,
  viewer,
  chartSettingsRuntime,
  pageExportRef,
  preparePageDrawingExport,
  cell,
}: ReplayTrainingPageShellProps) {
  const { api, adapterApi, request: managedRequest } = useReplayOperations(viewer.viewerState?.run_id, "review");
  const PageFrame = cell?.frame ?? MarketPageFrame;
  const locale = useLocale();
  const [returningToHub, setReturningToHub] = useState(false);
  const [returnToHubError, setReturnToHubError] = useState<string | null>(null);
  const [integrityOpen, setIntegrityOpen] = useState(false);
  const [trainingResultsOpen, setTrainingResultsOpen] = useState(false);
  const [indicatorPanelOpen, setIndicatorPanelOpen] = useState(false);
  const extensionCatalog = useExtensionCatalog(indicatorPanelOpen);
  const [intervalViewportTransfer, setIntervalViewportTransfer] = useState<ReplayIntervalViewportTransfer | null>(null);
  const subscribeIntervalChange = cell?.subscribeIntervalChange;
  useEffect(() => subscribeIntervalChange?.((targetInterval) => {
    const snapshot = chartSurfaceActions.captureViewportTransfer();
    setIntervalViewportTransfer(snapshot ? { snapshot, targetInterval } : null);
  }), [chartSurfaceActions, subscribeIntervalChange]);
  const intervalCommandOwnerRef = useRef<object | null>(null);
  const {
    customIntervalRecords,
    savedCustomIntervals,
    addCustomInterval,
    markIntervalUsed,
    removeCustomInterval,
    restoreCustomInterval,
    togglePinCustomInterval,
    clearCustomIntervals,
  } = useCustomIntervals();
  const { intervalNotice, showIntervalNotice } = useIntervalNoticeRuntime();
  const lastRemovedIntervalRef = useRef<CustomIntervalRecord | null>(null);
  const integrityToggleRef = useRef<HTMLElement | null>(null);
  const integrityDrawerRef = useRef<HTMLElement | null>(null);
  const [priceScale] = useState(() => {
    const preferences = loadUserPrefs();
    return {
      invert: Boolean(preferences.invertScale),
      mode: typeof preferences.priceScaleMode === "number" ? preferences.priceScaleMode : 0,
    };
  });
  const { settings, setSettings, resolvedTheme } = chartSettingsRuntime;
  const [chartSettingsOpen, setChartSettingsOpen] = useState(false);
  const drawings = useDrawingRuntime({
    chartSurfaceActions,
    session: null,
    ...(cell ? { visibility: { hidden: cell.drawingsHidden, setHidden: cell.onDrawingsHiddenChange } } : {}),
  });
  const activeIntervalViewportTransfer = intervalViewportTransfer !== null
    && intervalsSemanticallyEquivalent(
      viewer.viewerState?.display_interval
        ?? runtime.store.sessionConfig?.base_interval
        ?? "1m",
      intervalViewportTransfer.targetInterval,
    )
    ? intervalViewportTransfer.snapshot
    : null;
  const ownIntegrity = useReplayIntegrityRuntime(runtime, viewer, integrityOpen, cell === undefined);
  const integrityRuntime = cell?.integrity ?? ownIntegrity;
  const history = useReplayHistoryRuntime(runtime, viewer, activeIntervalViewportTransfer,
    replayHistoryWarmupTarget(indicators.view.activeIndicators),
    integrityRuntime.integrity?.revealed === true && integrityRuntime.integrity.run_id === viewer.viewerState?.run_id);
  useEffect(() => {
    if (!history.viewportTransferUnavailable
      || activeIntervalViewportTransfer === null) return;
    setIntervalViewportTransfer((current) => (
      current?.snapshot === activeIntervalViewportTransfer ? null : current
    ));
  }, [activeIntervalViewportTransfer, history.viewportTransferUnavailable]);
  const review = integrityRuntime.review;
  const footprintEnabled=review===null&&indicators.view.studyOverlays?.some(item=>item.engineName==="FOOTPRINT");
  const footprintSequence=viewer.tapeObservation===undefined?runtime.store.sourceSequence:
    Math.min(runtime.store.sourceSequence,viewer.tapeObservation?.sourceSequence??0);
  const footprintCursor=viewer.tapeObservation===undefined?runtime.store.virtualTimeMs:viewer.tapeObservation?.virtualTimeMs;
  const footprintFlow=useReplayTradeFlow({
    runId:footprintEnabled?viewer.viewerState?.run_id??null:null,
    trackId:viewer.viewerState?.selected_track_id??null,
    sourceKind:runtime.store.sessionConfig?.source_kind??null,
    revealedSequence:footprintSequence,
    projectionKey:JSON.stringify([runtime.store.generation,runtime.store.dataEpoch,viewer.tapeObservation?.historyEpoch]),
  });
  const footprintFeed=useMemo(()=>footprintEnabled&&footprintCursor!=null?{
    read:()=>footprintFlow.tape.filter(item=>item.source_sequence<=footprintSequence&&item.trade_time_ms<=footprintCursor).map(item=>({
      tradeTimeMs:item.trade_time_ms,price:Number(item.price),quantity:Number(item.quantity),
      aggressorSide:item.aggressor_side==="BUY"?"buy" as const:"sell" as const,
    })),
  }:undefined,[footprintEnabled,footprintFlow.tape,footprintSequence,footprintCursor]);
  const [noteTimes, setNoteTimes] = useState<{ runId: string | null; epoch: string | null; values: readonly number[] } | null>(null);
  const reportNoteTimes = useCallback((values: readonly number[]) => setNoteTimes({
    runId: integrityRuntime.runId, epoch: runtime.store.dataEpoch, values,
  }), [integrityRuntime.runId, runtime.store.dataEpoch]);
  const controlCellId = cell?.scope ?? "replay-chart";
  useControlCommands(() => providedChartCommands(controlCellId, { runId: integrityRuntime.runId, viewRevision: viewer.viewerState?.semantic_view_revision }, indicators, chartSurfaceActions, drawings, review === null));
  useControlCommands(() => drawingCommands(controlCellId, { actions: chartSurfaceActions }, drawings, controlCellId, review === null));
  const reviewSessionId = review?.review_id ?? null;
  useEffect(() => {
    if (reviewSessionId !== null && !trainingResultsOpen) setIntegrityOpen(true);
  }, [reviewSessionId, trainingResultsOpen]);
  useEffect(() => {
    if (review !== null) setIndicatorPanelOpen(false);
  }, [review]);
  const liveDrawingScopeBase = cell?.drawingScope ?? (integrityRuntime.runId === null
    ? `replay-run:pending`
    : `replay-run:${integrityRuntime.runId}`);
  const reviewDrawingScopeBase = review === null
    ? null
    : `replay-review:${review.review_id}${cell ? `:${cell.scope}` : ""}`;
  const reviewDrawingDocument = review?.drawing_document ?? null;
  const reviewDrawingCursorRevision = review?.cursor_revision ?? null;
  const [reviewDrawingGeneration, setReviewDrawingGeneration] = useState(0);
  const reviewSelectedTrackId = review === null
    ? null
    : String(review.projection.viewer_state.selected_track_id ?? "");
  const reviewProjectedTrack = reviewSelectedTrackId === null
    ? undefined
    : review?.projection.tracks.find((item) => (
      item.track_id === reviewSelectedTrackId
    ));
  const reviewProjectedExchange = reviewProjectedTrack?.exchange;
  const reviewProjectedMarketType = reviewProjectedTrack?.market_type;
  const reviewProjectedSourceKind = reviewProjectedTrack?.source_kind;
  const reviewProjectedSymbol = reviewProjectedTrack?.symbol;
  const reviewProjectedInterval = review?.projection.viewer_state.display_interval;
  const reviewTrackCursor = reviewProjectedTrack?.cursor;
  const reviewSourceSequence = reviewTrackCursor && typeof reviewTrackCursor === "object" && !Array.isArray(reviewTrackCursor)
    && "source_sequence" in reviewTrackCursor && typeof reviewTrackCursor.source_sequence === "number"
    ? reviewTrackCursor.source_sequence : undefined;
  const reviewCursorVirtualTimeMs = review?.projection.cursor.virtual_time_ms ?? null;
  const reviewAdapterSessionId = viewer.marketTracks?.tracks.find(item => item.track_id === reviewSelectedTrackId)?.adapter_session_id;
  const drawingScopeBase = reviewDrawingScopeBase ?? liveDrawingScopeBase;
  const reviewSeriesStore = useMemo(() => new SeriesWindowStore({ maxBars: REVIEW_PREFIX_MAX_BARS }), []);
  const [reviewChartLoading, setReviewChartLoading] = useState(false);
  const [reviewChartError, setReviewChartError] = useState<string | null>(null);
  const [reviewChartBounded, setReviewChartBounded] = useState(false);
  const [reviewOlderLoading, setReviewOlderLoading] = useState(false);
  const [reviewOlderError, setReviewOlderError] = useState<string | null>(null);
  const [reviewHasMore, setReviewHasMore] = useState(false);
  const reviewHistoryRef = useRef<ReplayReviewHistory | null>(null);
  const loadReviewMoreLeft = useCallback(async () => { await reviewHistoryRef.current?.loadMoreLeft(); }, []);
  const reviewPrefixKey = review === null ? null : JSON.stringify([
    review.review_id, review.selected_timeline_sequence, reviewSelectedTrackId, reviewAdapterSessionId, reviewProjectedExchange, reviewProjectedMarketType,
    reviewProjectedSymbol, reviewProjectedSourceKind, reviewProjectedInterval, reviewCursorVirtualTimeMs,
  ]);
  const [reviewLoadedPrefixKey, setReviewLoadedPrefixKey] = useState<string | null>(null);
  const [reviewIndicatorBinding, setReviewIndicatorBinding] = useState<ReplayCanonicalBinding | null>(null);
  const reviewIndicators = useReplayReviewIndicators({ seriesStore: reviewSeriesStore,
    runId: viewer.viewerState?.run_id ?? null,
    hidden: !!runtime.store.sessionConfig?.blind_mode && !integrityRuntime.integrity?.revealed,
    sourceBinding: reviewIndicatorBinding, appearance: settings,
    requestedKey: reviewPrefixKey, loadedKey: reviewLoadedPrefixKey, cursorMs: reviewCursorVirtualTimeMs,
    definitions: indicators.view.activeIndicators,
    exchange: typeof reviewProjectedExchange === "string" ? reviewProjectedExchange : "",
    marketType: typeof reviewProjectedMarketType === "string" ? reviewProjectedMarketType : "",
    symbol: typeof reviewProjectedSymbol === "string" ? reviewProjectedSymbol : "",
    interval: typeof reviewProjectedInterval === "string" ? reviewProjectedInterval : "1m" });
  const [liveDrawingError, setLiveDrawingError] = useState<string | null>(null);
  const [reviewDrawingError, setReviewDrawingError] = useState<string | null>(null);
  const ownWorkspace = useReplayWorkspacePreferences(viewer.viewerState?.run_id ?? runtime.store.sessionId ?? "pending");
  const workspace = cell?.preferences ?? ownWorkspace;
  const config = runtime.store.sessionConfig;
  const active = runtime.phase === "ACTIVE" && config !== null && runtime.store.hasAuthoritativeSnapshot;
  const ownsController = replayOwnsController(runtime.store, runtime.clientInstanceId);
  const playbackRef = useRef<ReplayPlayback>(null);
  const globalClock = viewer.marketTracks?.global_clock ?? null;
  const effectiveState = replayEffectiveTrainingState(
    globalClock?.state,
    runtime.store.state,
    runtime.store.controllerClientId,
  );
  const capabilities = useMemo(() => buildReplayCapabilityModel(config?.source_kind ?? "BAR"), [config?.source_kind]);
  const publicTimeline = (() => {
    // A closed-bar tail target counts base bars; coarse charts read the server projection.
    const restoredBars = replayUsesAuthoritativeSourceBucketProjection(
      config?.source_kind, config?.base_interval, viewer.viewerState?.display_interval,
    ) ? 0 : runtime.store.historyTargetBars;
    const values = replayPublicTimelineRows(viewer.seriesStore, restoredBars)
      .map((bar) => Number(bar.time) * 1_000);
    if (runtime.store.virtualTimeMs !== null) values.push(runtime.store.virtualTimeMs);
    const noteCutoff = review?.projection.cursor.virtual_time_ms ?? runtime.store.virtualTimeMs ?? -1;
    if (noteTimes?.runId === integrityRuntime.runId && noteTimes?.epoch === runtime.store.dataEpoch)
      values.push(...noteTimes.values.filter(time => time <= noteCutoff));
    for (const order of runtime.store.orders) values.push(order.created_time_ms);
    for (const fill of runtime.store.fills) values.push(fill.event_time_ms);
    for (const entry of runtime.store.journal) values.push(entry.virtual_time_ms);
    for (const track of viewer.marketTracks?.tracks ?? []) {
      if (track.historical_book?.as_of_virtual_time_ms !== null
        && track.historical_book?.as_of_virtual_time_ms !== undefined) {
        values.push(track.historical_book.as_of_virtual_time_ms);
      }
    }
    return values;
  })();
  const publicTimePolicy = replayPublicTimePolicy(
    integrityRuntime.integrity?.effective_time_disclosure_policy,
    config?.blind_mode,
  );
  const dateNavigationSource = useMemo(() => ({ actions: { seekToTime: history.seekToTime } }), [history.seekToTime]);
  const viewNavigation = replayViewNavigationMode({
    active, reviewing: review !== null, publicTimePolicy, loading: viewer.loading,
  });
  const dateNavigation = useChartTimeNavigation({
    active: cell?.active ?? true,
    enabled: viewNavigation !== null,
    // Shortcuts stop at the revealed boundary, and Last viewed outlives clock moves.
    ceilingMs: runtime.store.virtualTimeMs,
    lastViewedKey: JSON.stringify([runtime.store.sessionId, runtime.store.generation, runtime.store.dataEpoch,
      viewer.viewerState?.selected_track_id, viewer.viewerState?.display_interval]),
    cellId: cell?.cellId ?? controlCellId, workspaceId: cell?.workspaceId ?? `replay:${integrityRuntime.runId}`,
    sessionKey: JSON.stringify([runtime.store.sessionId, runtime.store.generation, runtime.store.dataEpoch,
      viewer.viewerState?.selected_track_id, viewer.viewerState?.display_interval, runtime.store.virtualTimeMs]),
    marketData: dateNavigationSource, surface: chartSurfaceActions, links: cell?.links ?? null,
  });
  const publicTimeRuntime = useReplayPublicTimeRuntime({
    runId: integrityRuntime.runId,
    policy: publicTimePolicy,
    originMs: integrityRuntime.integrity?.start_selection.public_start.timeline_ms
      ?? runtime.store.replayStartMs,
    timelineOriginMs: runtime.store.replayStartMs,
    timelineMs: publicTimeline,
  });
  const publicTime = runtime.store.virtualTimeMs === null
    ? (integrityRuntime.integrity?.public_time.label ?? "--")
    : publicTimeRuntime.formatTime(runtime.store.virtualTimeMs);
  const formatPublicTime = publicTimeRuntime.formatTime;
  const formatChartTime = useCallback(
    (timeSeconds: number) => formatPublicTime(timeSeconds * 1_000),
    [formatPublicTime],
  );
  const formatChartTick = useCallback(
    (timeSeconds: number, tickMarkType: TickMarkType) => formatReplayTimeAxisLabel(
      publicTimePolicy,
      formatPublicTime(timeSeconds * 1_000),
      tickMarkType,
    ),
    [formatPublicTime, publicTimePolicy],
  );
  const returnToHub = useCallback(async () => {
    const runId = viewer.viewerState?.run_id ?? null;
    if (runId === null || returningToHub) return;
    setReturningToHub(true);
    setReturnToHubError(null);
    try {
      await returnToTrainingHub(runId, api);
    } catch (cause) {
      setReturnToHubError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.shell.returnFailed", {}, locale));
      setReturningToHub(false);
    }
  }, [api, locale, returningToHub, viewer.viewerState?.run_id]);

  useEffect(() => {
    setLiveDrawingError(null);
    if (cell !== undefined) return;
    const runId = integrityRuntime.runId;
    if (runId === null || !integrityRuntime.drawingLoaded) return;
    const current = integrityRuntime.currentDrawing;
    if (current === null) {
      setLiveDrawingError(t("replay.shell.drawingMissing", {}, locale));
      return;
    }
    const scopeKey = `replay-run:${runId}__main`;
    const store = drawingDocumentSessionRegistry.getStore(scopeKey);
    try {
      if (current.document !== null && !store.dirty) {
        const document = replayReviewDrawingDocument(current.document, scopeKey);
        const loaded = store.loadDocument(document);
        if (!loaded.ok) throw new Error(loaded.error);
      }
      drawingDocumentSessionRegistry.markLoaded(scopeKey, store);
    } catch (cause) {
      setLiveDrawingError(
        cause instanceof Error ? describeError(cause, cause.message) : t("replay.shell.drawingRestoreFailed", {}, locale),
      );
    }
  }, [
    integrityRuntime.currentDrawing,
    cell,
    integrityRuntime.drawingLoaded,
    integrityRuntime.runId,
    locale,
  ]);

  useEffect(() => {
    if (cell !== undefined) return;
    const runId = integrityRuntime.runId;
    const currentDrawing = integrityRuntime.currentDrawing;
    if (runId === null
      || !integrityRuntime.drawingLoaded
      || currentDrawing === null
      || liveDrawingError !== null) return;
    const scopeKey = `replay-run:${runId}__main`;
    const store = drawingDocumentSessionRegistry.getStore(scopeKey);
    const recordDrawing = integrityRuntime.actions.recordDrawing;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let disposed = false;
    const schedule = () => {
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        const snapshot = store.getSnapshot();
        const revision = snapshot.documentRevision;
        void (async () => {
          const document = replayReviewDrawingRecord(snapshot, runId);
          const hash = await replayReviewDocumentHash(document);
          if (disposed) return;
          if (store.getSnapshot().documentRevision !== revision) {
            schedule();
            return;
          }
          await recordDrawing(document, hash, snapshot.entities.size);
          if (!disposed) store.acknowledgePersisted(scopeKey, revision);
        })().catch((cause) => {
          if (disposed) return;
          setLiveDrawingError(
            cause instanceof Error
              ? t("replay.shell.drawingSubmitFailedWith", { message: cause.message }, locale)
              : t("replay.shell.drawingSubmitFailed", {}, locale),
          );
        });
      }, 500);
    };
    const unsubscribe = store.subscribe(() => schedule());
    if ((store.dirty || currentDrawing.document === null)
      && store.getSnapshot().documentRevision > 0) schedule();
    return () => {
      disposed = true;
      unsubscribe();
      if (timer !== null) clearTimeout(timer);
    };
  }, [
    integrityRuntime.actions.recordDrawing,
    cell,
    integrityRuntime.currentDrawing,
    integrityRuntime.drawingLoaded,
    integrityRuntime.runId,
    liveDrawingError,
    locale,
  ]);

  useEffect(() => {
    setReviewDrawingError(null);
    if (reviewDrawingCursorRevision === null || reviewDrawingScopeBase === null) return;
    try {
      const documents = replayReviewPaneDocuments(reviewDrawingDocument, liveDrawingScopeBase,
        reviewDrawingScopeBase, drawingDocumentSessionRegistry.loadedScopes());
      let changed = false;
      for (const document of documents) {
        const store = drawingDocumentSessionRegistry.getStore(document.scopeKey);
        const loaded = store.loadDocument(document);
        if (!loaded.ok) throw new Error(loaded.error);
        changed ||= loaded.changed;
        drawingDocumentSessionRegistry.markLoaded(document.scopeKey, store);
      }
      // Publish after all pane stores are ready; rewinding may lower document revisions.
      if (changed) setReviewDrawingGeneration(generation => generation + 1);
    } catch (cause) {
      setReviewDrawingError(
        cause instanceof Error ? describeError(cause, cause.message) : t("replay.shell.reviewRestoreFailed", {}, locale),
      );
    }
  }, [
    locale,
    reviewDrawingCursorRevision,
    reviewDrawingDocument,
    reviewDrawingScopeBase,
    liveDrawingScopeBase,
  ]);

  useEffect(() => {
    setReviewLoadedPrefixKey(null);
    setReviewIndicatorBinding(null);
    setReviewOlderLoading(false);
    setReviewOlderError(null);
    setReviewHasMore(false);
    if (reviewSelectedTrackId === null || reviewCursorVirtualTimeMs === null) {
      setReviewChartLoading(false);
      setReviewChartError(null);
      setReviewChartBounded(false);
      return;
    }
    if (typeof reviewProjectedExchange !== "string"
      || typeof reviewProjectedMarketType !== "string"
      || typeof reviewProjectedSymbol !== "string"
      || typeof reviewProjectedSourceKind !== "string"
      || typeof reviewProjectedInterval !== "string"
      || parseIntervalSeconds(reviewProjectedInterval) === null
      || reviewAdapterSessionId === null
      || reviewAdapterSessionId === undefined) {
      setReviewChartLoading(false);
      setReviewChartBounded(false);
      setReviewChartError(t("replay.shell.reviewIdentityMissing", {}, locale));
      reviewSeriesStore.replace([], { source: "replay-review-unavailable" });
      return;
    }
    const adapterSessionId = reviewAdapterSessionId;
    const abort = new AbortController();
    let provider: ReplayHistorySource | null = null;
    let reviewHistory: ReplayReviewHistory | null = null;
    setReviewChartLoading(true);
    setReviewChartError(null);
    setReviewChartBounded(false);
    void (async () => {
      const session = await adapterApi.getSession(
        adapterSessionId,
        abort.signal,
      );
      const config = session.snapshot.config;
      if (config.exchange !== reviewProjectedExchange
        || config.market_type !== reviewProjectedMarketType
        || config.symbol !== reviewProjectedSymbol
        || config.source_kind.toUpperCase() !== reviewProjectedSourceKind) {
        throw new Error(t("replay.shell.reviewIdentityMismatch", {}, locale));
      }
      provider = createReplayHistoryProvider({
        request: managedRequest,
        sessionId: adapterSessionId,
        trackId: reviewSelectedTrackId,
        sourceSequence: reviewSourceSequence,
        identity: {
          exchange: config.exchange,
          market_type: config.market_type,
          symbol: config.symbol,
          source_kind: config.source_kind === "agg_trade" ? "AGG_TRADE" : "BAR",
          base_interval: config.base_interval,
          display_interval: reviewProjectedInterval,
        },
      });
      const revealedBoundaryMs = reviewCursorVirtualTimeMs;
      if (abort.signal.aborted) return;
      reviewHistory = new ReplayReviewHistory(reviewSeriesStore, provider, session.snapshot.data_epoch, revealedBoundaryMs, state => {
        if (abort.signal.aborted) return;
        setReviewChartBounded(state.bounded);
        setReviewHasMore(state.hasMore);
        setReviewOlderLoading(state.loading);
        setReviewOlderError(state.error);
      }, api.displayProjectionBySession);
      reviewHistoryRef.current = reviewHistory;
      await reviewHistory.initialize(reviewPrefixKey!);
      if (abort.signal.aborted) return;
      setReviewIndicatorBinding({ sessionId: adapterSessionId, trackId: reviewSelectedTrackId,
        dataEpoch: session.snapshot.data_epoch, revealedBoundaryMs,
        ...(provider.historyEpoch === null ? {} : { historyEpoch: provider.historyEpoch }),
        ...(reviewSourceSequence === undefined ? {} : { sourceSequence: reviewSourceSequence }),
        identity: { exchange: config.exchange, market_type: config.market_type, symbol: config.symbol,
          source_kind: config.source_kind === "agg_trade" ? "AGG_TRADE" : "BAR",
          base_interval: config.base_interval, display_interval: reviewProjectedInterval },
      });
      setReviewLoadedPrefixKey(reviewPrefixKey);
    })().catch((cause: unknown) => {
      if (abort.signal.aborted) return;
      if (cause instanceof DOMException && cause.name === "AbortError") return;
      reviewSeriesStore.replace([], { source: "replay-review-fail-closed" });
      setReviewChartError(
        cause instanceof Error ? describeError(cause, cause.message) : t("replay.shell.reviewPrefixFailed", {}, locale),
      );
    }).finally(() => {
      if (!abort.signal.aborted) setReviewChartLoading(false);
    });
    return () => {
      abort.abort();
      reviewHistory?.cancel();
      if (reviewHistoryRef.current === reviewHistory) reviewHistoryRef.current = null;
      provider?.cancel();
    };
  }, [reviewCursorVirtualTimeMs, reviewPrefixKey, reviewProjectedInterval, reviewProjectedExchange, reviewProjectedMarketType, reviewProjectedSourceKind, reviewProjectedSymbol, locale, reviewSelectedTrackId, reviewSeriesStore, reviewAdapterSessionId, reviewSourceSequence, adapterApi, managedRequest, api.displayProjectionBySession]);

  const displayedSeriesStore = review === null ? viewer.seriesStore : reviewSeriesStore;
  const ensureIndicatorViewport = review === null
    ? indicators.actions.ensureVisibleIndicatorRange
    : reviewIndicators.actions.ensureVisibleIndicatorRange;
  const handleVisibleRangeChange = useCallback((range: ChartSurfaceVisibleRange) => {
    // Linked/restore ranges settle on the next draw. Also accept the persisted
    // range so display math follows programmatic navigation and review views.
    ensureIndicatorViewport(range);
    if (integrityRuntime.review !== null) return;
    runtime.marketData.actions.onVisibleRangeChange(range);
    cell?.onVisibleRangeChange(range);
    const value: Record<string, number> = {};
    if (range.logical !== undefined) {
      value.from_logical_ppm = Math.round(range.logical.from * 1_000_000);
      value.to_logical_ppm = Math.round(range.logical.to * 1_000_000);
    }
    if (range.barSpacing !== undefined) value.bar_spacing_ppm = Math.round(range.barSpacing * 1_000_000);
    if (range.rightOffset !== undefined) value.right_offset_ppm = Math.round(range.rightOffset * 1_000_000);
    integrityRuntime.actions.offerViewAction("VISIBLE_RANGE", "main-chart-range", value);
  }, [cell, ensureIndicatorViewport, integrityRuntime.actions, integrityRuntime.review, runtime.marketData.actions]);

  useEffect(() => {
    if (cell?.active === false) return;
    const listener = (event: KeyboardEvent) => {
      handleReplayShortcut(event, (action) => {
        if (integrityRuntime.review !== null
          || !ownsController || runtime.store.connectionState !== "connected"
          || runtime.pendingCommand !== null || viewer.controlPending !== null
          || viewer.viewerPending) return false;
        if (action === "toggle-play" && effectiveState === "PLAYING") {
          void viewer.actions.submitControl("pause", {}).catch(() => undefined);
          return true;
        }
        if (action === "toggle-play" && effectiveState === "PAUSED") {
          if (globalClock === null) return false;
          const playback = playbackRef.current ?? { basis: globalClock.basis, rate: globalClock.rate };
          if (!globalClock.playback_bases.includes(playback.basis)) return false;
          void viewer.actions.submitControl("play", { ...playback }).catch(() => undefined);
          return true;
        }
        if (action === "step" && effectiveState === "PAUSED") {
          if (globalClock === null || !globalClock.supported_bases.includes("DISPLAY_BAR")) {
            return false;
          }
          void viewer.actions.submitControl("advance", {
            basis: "DISPLAY_BAR",
            count: 1,
          }).catch(() => undefined);
          return true;
        }
        if (action === "advance-window" && effectiveState === "PAUSED") {
          if (globalClock === null || !globalClock.supported_bases.includes("BASE_BAR")) {
            return false;
          }
          void viewer.actions.submitControl("advance", {
            basis: "BASE_BAR",
            count: 5,
          }).catch(() => undefined);
          return true;
        }
        return false;
      });
    };
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, [cell?.active, effectiveState, globalClock, integrityRuntime.review, ownsController, runtime.pendingCommand, runtime.store.connectionState, viewer.actions, viewer.controlPending, viewer.viewerPending]);

  const interval = (viewer.viewerState?.display_interval ?? config?.base_interval ?? "1m") as IntervalString;
  const reviewSelectedTrack = review?.projection.tracks.find((track) => (
    track.track_id === review.projection.viewer_state.selected_track_id
  ));
  const activeSelectedTrack = viewer.marketTracks?.tracks.find((track) => (
    track.track_id === viewer.viewerState?.selected_track_id
  ));
  const projectedInterval = review?.projection.viewer_state.display_interval;
  const displayedInterval = (
    review !== null
      && typeof projectedInterval === "string"
      && parseIntervalSeconds(projectedInterval) !== null
      ? projectedInterval
      : interval
  ) as IntervalString;
  const displayedSymbol = review !== null && typeof reviewSelectedTrack?.symbol === "string"
    ? reviewSelectedTrack.symbol
    : activeSelectedTrack?.symbol ?? config?.symbol ?? "--";
  const displayedMarket = { symbol: displayedSymbol, interval: displayedInterval,
      exchange: typeof reviewSelectedTrack?.exchange === "string" ? reviewSelectedTrack.exchange
        : activeSelectedTrack?.exchange ?? config?.exchange ?? "",
      marketType: typeof reviewSelectedTrack?.market_type === "string" ? reviewSelectedTrack.market_type
        : activeSelectedTrack?.market_type ?? config?.market_type ?? "" };
  const displayedSyntheticSource = replaySyntheticSource({
    market: displayedMarket,
    seriesKey: displayedSeriesStore.seriesKey,
    sessionId: review === null ? runtime.store.sessionId : reviewIndicatorBinding?.sessionId ?? null,
    trackId: review === null ? viewer.viewerState?.selected_track_id ?? null : reviewIndicatorBinding?.trackId ?? null,
    dataEpoch: review === null ? runtime.store.dataEpoch : reviewIndicatorBinding?.dataEpoch ?? null,
    revealedBoundaryMs: review === null
      ? (viewer.tapeObservation === undefined ? runtime.store.virtualTimeMs : viewer.tapeObservation?.virtualTimeMs ?? null)
      : reviewIndicatorBinding?.revealedBoundaryMs ?? null,
    sourceSequence: review === null
      ? (viewer.tapeObservation === undefined ? runtime.store.sourceSequence : viewer.tapeObservation?.sourceSequence ?? null)
      : reviewIndicatorBinding?.sourceSequence ?? (reviewIndicatorBinding ? 0 : null),
    ...((review === null ? viewer.tapeObservation?.historyEpoch : reviewIndicatorBinding?.historyEpoch)
      ? { historyEpoch: review === null ? viewer.tapeObservation!.historyEpoch : reviewIndicatorBinding!.historyEpoch! } : {}),
  });
  const ownPageExportRef = useRef<HTMLDivElement | null>(null);
  const exportMetadata = useMemo(() => ({
    exchange: activeSelectedTrack?.exchange ?? config?.exchange ?? "",
    marketType: activeSelectedTrack?.market_type ?? config?.market_type ?? "",
    symbol: displayedSymbol,
    interval: displayedInterval,
  }), [activeSelectedTrack?.exchange, activeSelectedTrack?.market_type, config?.exchange,
    config?.market_type, displayedSymbol, displayedInterval]);
  const exportFlow = useExportRuntime({
    session: null,
    metadata: exportMetadata,
    indicators: indicators.view.activeIndicators,
    resolvedTheme,
    chartSurfaceActions,
    pageExportRef: pageExportRef ?? ownPageExportRef,
    preparePageDrawingExport,
    drawings,
    loadUserPrefs,
    updateUserPref,
  });
  const baseInterval = (config?.base_interval ?? "1m") as IntervalString;
  const replayIntervalCatalog = useMemo(() => buildReplayIntervalCatalog({
    exchange: config?.exchange ?? "binance",
    marketType: config?.market_type ?? "spot",
    savedCustomIntervals,
  }), [
    config?.exchange,
    config?.market_type,
    savedCustomIntervals,
  ]);
  const intervalAvailability = useCallback((next: IntervalString): boolean => (
    canProjectReplayDisplayInterval(baseInterval, next)
  ), [baseInterval]);
  const unavailableIntervalMessage = useCallback((next: IntervalString): string => (
    replayIntervalUnavailableMessage(baseInterval, next)
  ), [baseInterval]);
  const setReplayDisplayInterval = useCallback((next: IntervalString): void => {
    if (intervalCommandOwnerRef.current !== null
      || intervalsSemanticallyEquivalent(interval, next)) return;
    const owner = {};
    intervalCommandOwnerRef.current = owner;
    const snapshot = chartSurfaceActions.captureViewportTransfer();
    const transfer = snapshot === null
      ? null
      : { snapshot, targetInterval: next } satisfies ReplayIntervalViewportTransfer;
    setIntervalViewportTransfer(transfer);
    void viewer.actions.setDisplayInterval(next)
      .catch(() => {
        setIntervalViewportTransfer((current) => current === transfer ? null : current);
      })
      .finally(() => {
        if (intervalCommandOwnerRef.current === owner) {
          intervalCommandOwnerRef.current = null;
        }
      });
  }, [chartSurfaceActions, interval, viewer.actions]);
  const settleReplayIntervalViewportTransfer = useCallback((
    transfer: SurfaceViewportSnapshot,
  ): void => {
    setIntervalViewportTransfer((current) => current?.snapshot === transfer ? null : current);
  }, []);
  const selectReplayInterval = useCallback((next: IntervalString): void => {
    if (review !== null || !intervalAvailability(next)) return;
    markIntervalUsed(next);
    setReplayDisplayInterval(next);
  }, [intervalAvailability, markIntervalUsed, review, setReplayDisplayInterval]);
  const createReplayCustomInterval = useCallback((next: IntervalString) => {
    if (review !== null) return { ok: false as const, message: t("replay.shell.intervalReadonly", {}, locale) };
    if (!intervalAvailability(next)) {
      return { ok: false as const, message: unavailableIntervalMessage(next) };
    }
    const result = addCustomInterval(next, { markUsed: true });
    if (!result.ok) return { ok: false as const, message: t("replay.shell.intervalInvalid", {}, locale) };
    setReplayDisplayInterval(result.value);
    showIntervalNotice({
      type: "success",
      text: t("replay.shell.intervalSaved", { interval: result.value }, locale),
    });
    return { ok: true as const, added: result.added };
  }, [
    addCustomInterval,
    intervalAvailability,
    locale,
    review,
    showIntervalNotice,
    unavailableIntervalMessage,
    setReplayDisplayInterval,
  ]);
  const removeReplayCustomInterval = useCallback((removedInterval: IntervalString): void => {
    if (review !== null) return;
    const removed = removeCustomInterval(removedInterval);
    if (removed === null) return;
    lastRemovedIntervalRef.current = removed;
    if (intervalsSemanticallyEquivalent(interval, removed.value)) {
      setReplayDisplayInterval(baseInterval);
    }
    showIntervalNotice({
      type: "warning",
      text: t("replay.shell.intervalRemoved", { interval: removed.value }, locale),
      actionLabel: t("replay.shell.undo", {}, locale),
      duration: 6500,
    });
  }, [
    baseInterval,
    interval,
    locale,
    removeCustomInterval,
    review,
    showIntervalNotice,
    setReplayDisplayInterval,
  ]);
  const restoreReplayCustomInterval = useCallback((): void => {
    const restored = restoreCustomInterval(lastRemovedIntervalRef.current);
    if (restored === null) return;
    lastRemovedIntervalRef.current = null;
    showIntervalNotice({ type: "success", text: t("replay.shell.intervalRestored", { interval: restored.value }, locale) });
  }, [locale, restoreCustomInterval, showIntervalNotice]);
  const clearReplayCustomIntervals = useCallback((): void => {
    if (review !== null) return;
    const removed = clearCustomIntervals();
    if (removed.length === 0) return;
    lastRemovedIntervalRef.current = removed.at(-1) ?? null;
    if (removed.some((record) => (
      intervalsSemanticallyEquivalent(interval, record.value)
    ))) {
      setReplayDisplayInterval(baseInterval);
    }
    showIntervalNotice({
      type: "warning",
      text: t("replay.shell.intervalCleared", { count: removed.length }, locale),
      actionLabel: t("replay.shell.undoLast", {}, locale),
      duration: 6500,
    });
  }, [
    baseInterval,
    clearCustomIntervals,
    interval,
    locale,
    review,
    showIntervalNotice,
    setReplayDisplayInterval,
  ]);
  const viewerLast = displayedSeriesStore.last();
  const viewerFirst = displayedSeriesStore.first();
  const viewerBarCount = displayedSeriesStore.barCount;
  // Paging older bars must leave the existing chart interactive. An empty
  // projection still needs an initial loading state while history is seeded.
  const historyBootstrapLoading = viewerBarCount === 0 && history.loading;
  const viewerVersion = Number(displayedSeriesStore.version);
  const viewerSeriesKey = displayedSeriesStore.seriesKey;
  const isReview = review !== null;
  const noteTrackId = reviewSelectedTrackId ?? activeSelectedTrack?.track_id;
  const noteCutoff = review !== null
    ? (reviewProjectedTrack && reviewLoadedPrefixKey === reviewPrefixKey ? reviewCursorVirtualTimeMs : null)
    : (runtime.store.hasAuthoritativeSnapshot && runtime.store.virtualTimeMs !== null && cell?.projectionBoundaryMs != null
      ? Math.min(runtime.store.virtualTimeMs, cell.projectionBoundaryMs) : null);
  const chartMountId = useId();
  const pluginRunId = integrityRuntime.runId ?? viewer.viewerState?.run_id;
  const chartAvailable = active && !viewer.error && !viewer.viewerPending
    && (isReview ? !reviewChartLoading && !reviewChartError && !reviewDrawingError
      && reviewLoadedPrefixKey === reviewPrefixKey : !viewer.loading && !liveDrawingError);
  usePluginChartSource(
    cell ? `${cell.workspaceId}:${cell.cellId}` : `replay:${chartMountId}`,
    chartAvailable && pluginRunId && noteTrackId && noteCutoff !== null && viewerBarCount ? {
      observe: () => Number(displayedSeriesStore.version) === viewerVersion ? {
        mode: isReview ? "replay-review" : "replay", runId: pluginRunId, trackId: noteTrackId,
        seriesId: JSON.stringify([viewerSeriesKey, displayedSymbol, displayedInterval]), symbol: displayedSymbol, interval: displayedInterval,
        dataRevision: JSON.stringify([runtime.store.dataEpoch, runtime.store.generation, pluginProjectionRevision(displayedSeriesStore), viewerVersion,
          review?.review_id, review?.cursor_revision, review?.selected_timeline_sequence]),
        visibleThroughMs: noteCutoff,
      } : null,
      bars: ({ visibleThroughMs }) => {
        const tail = displayedSeriesStore.snapshot().slice(-MAX_PLUGIN_CHART_BARS);
        const revealed = selectRevealedIndicatorBars(excludeIncompleteReplayHistory(tail, visibleThroughMs), visibleThroughMs);
        return revealed.flatMap(bar => {
          const open = Number(bar.time) * 1000;
          const closed = (bar.replayClosed ?? bar.is_closed) === true;
          return observePluginBar(open, closed ? Number(bar.replayCloseTimeMs) : visibleThroughMs, closed, bar);
        });
      },
      subscribe: listener => displayedSeriesStore.subscribe(listener),
    } : null,
  );
  const noteBinding = cell?.accountOverlay?.notes && integrityRuntime.runId && noteTrackId && runtime.store.dataEpoch
    ? { runId: integrityRuntime.runId, trackId: noteTrackId, dataEpoch: runtime.store.dataEpoch,
      reviewId: review?.review_id ?? null, reviewRevision: review?.cursor_revision ?? null,
      timelineSequence: review?.selected_timeline_sequence ?? null } : null;
  const noteVersions = useReplayChartNoteVersions(api, noteBinding, noteCutoff, runtime.store.generation, cell?.noteRevision ?? 0);
  const closedBarClock = config?.source_kind === "bar";
  const notePoints = useMemo(() => replayChartNotePoints(noteVersions, displayedInterval, closedBarClock,
    time => displayedSeriesStore.hasTime(time),
    supplement => t(supplement ? "replay.notes.review" : "replay.notes.title", {}, locale), cell?.accountOverlay),
  // The store retains its identity across history and projection updates.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  [noteVersions, displayedInterval, closedBarClock, displayedSeriesStore, viewerVersion, locale, cell?.accountOverlay]);
  const noteMarkers = useMemo<IndicatorMarker[]>(() => notePoints.length
    ? [{ id: "replay-chart-notes", pane: "main", data: notePoints }] : [], [notePoints]);
  const captureIndicatorRuntime = review === null ? indicators : reviewIndicators;
  const captureIndicatorView = captureIndicatorRuntime.view;
  const captureState = useRef<{ ready: boolean; seriesKey: string; sourceVersion: number; interval: string; chartType: string;
    contextKey: string; presentation?: readonly unknown[]; runId: string | null; trackId: string | null; dataEpoch: string | null;
    time: number | null; reviewId: string | null; reviewRevision: number | null }>({ ready: false, seriesKey: "", sourceVersion: 0, interval: "", chartType: "", contextKey: "",
    runId: null as string | null, trackId: null as string | null, dataEpoch: null as string | null, time: null as number | null,
    reviewId: null as string | null, reviewRevision: null as number | null });
  captureState.current = {
    ready: active && cell?.active !== false && viewerBarCount > 0 && !captureIndicatorRuntime.status.computing && !viewer.loading && !viewer.error && !viewer.viewerPending && !viewer.controlPending
      && (review === null ? ["PAUSED", "ENDED"].includes(String(effectiveState)) && !runtime.marketData.view.loading
        && cell?.projectionBoundaryMs === runtime.store.virtualTimeMs
        : review.playback_state === "PAUSED" && !reviewChartLoading && reviewLoadedPrefixKey === reviewPrefixKey),
    presentation: [captureIndicatorView.activeIndicators, captureIndicatorView.mainOverlayLines, captureIndicatorView.markers,
      captureIndicatorView.fills, captureIndicatorView.hlines, captureIndicatorView.bgcolors, captureIndicatorView.barcolors,
      captureIndicatorView.drawings, captureIndicatorView.signals, noteMarkers, ...captureIndicatorView.subPanes.map(pane => pane.lines)],
    seriesKey: viewerSeriesKey ?? "", sourceVersion: viewerVersion, interval: displayedInterval, chartType: settings.chartType,
    contextKey: JSON.stringify([runtime.store.generation, runtime.store.revision, runtime.store.sourceSequence,
      runtime.store.virtualTimeMs, review?.review_id, review?.cursor_revision, review?.selected_timeline_sequence, viewerSeriesKey, viewerVersion,
      displayedInterval, settings.chartType, cell?.active, cell?.accountOverlay?.trades,
      cell?.accountOverlay?.positions, activeSelectedTrack?.cursor?.revision]),
    runId: integrityRuntime.runId, trackId: reviewSelectedTrackId ?? activeSelectedTrack?.track_id ?? null,
    dataEpoch: runtime.store.dataEpoch, time: review?.projection.cursor.virtual_time_ms ?? runtime.store.virtualTimeMs,
    reviewId: review?.review_id ?? null, reviewRevision: review?.cursor_revision ?? null,
  };
  const captureNoteChart = useCallback((context: ReplayNoteContext) => captureReplayNoteChart(chartSurfaceActions, context, () => {
    const current = captureState.current;
    return { ...current, ready: current.ready && current.runId === context.runId && current.trackId === context.trackId
      && current.dataEpoch === context.dataEpoch && current.time === context.virtualTimeMs
      && current.reviewId === context.reviewId && current.reviewRevision === context.reviewRevision };
  }), [chartSurfaceActions]);

  const viewerDataMeta = useMemo(() => isReview ? replayReviewDataMeta(displayedSeriesStore, reviewChartLoading) : ({
    ...runtime.marketData.view.meta,
    version: viewerVersion,
    status: !isReview
      ? (viewer.loading ? "loading" : "ready")
      : (reviewChartLoading ? "loading" : "ready"),
    source: !isReview ? "replay-viewer-rebuild" : "replay-review-closed-prefix",
    seriesKey: viewerSeriesKey,
    interval: displayedInterval,
    bars: viewerBarCount,
    firstTime: viewerFirst?.time ?? null,
    lastTime: viewerLast?.time ?? null,
  }), [runtime.marketData.view.meta, viewerVersion, isReview, viewer.loading, reviewChartLoading, displayedSeriesStore,
    viewerSeriesKey, displayedInterval, viewerBarCount, viewerFirst?.time, viewerLast?.time]);
  const tradeInputs = useMemo(() => replayChartTradeInputs(runtime.store,
    cell?.projectionBoundaryMs ?? null, activeSelectedTrack, viewer.marketTracks?.portfolio, cell?.accountOverlay),
  [runtime.store, cell?.projectionBoundaryMs, activeSelectedTrack, viewer.marketTracks?.portfolio, cell?.accountOverlay]);
  // The precision the chart's price scale shows, recomputed when bars are added
  // or the window moves rather than on every tick of the forming bar.
  const viewerAxisRevision = Number(displayedSeriesStore.axisRevision);
  const pricePrecision = useMemo(() => {
    void viewerAxisRevision;
    return viewerBarCount > 0 ? seriesPricePrecision(displayedSeriesStore.snapshot()) : undefined;
  }, [displayedSeriesStore, viewerAxisRevision, viewerBarCount]);
  const replayTradeMarkers = useMemo<IndicatorMarker[]>(() => {
    const labels = { buy: t("replay.shell.buy", {}, locale), sell: t("replay.shell.sell", {}, locale) };
    const data = tradeInputs.fills.flatMap(fill => {
      const time = replayChartEventBarTime(fill.event_time_ms, displayedInterval, closedBarClock, fill.reason, noteCutoff);
      if (time === null || !displayedSeriesStore.hasTime(time)) return [];
      return [{
        time,
        position: fill.side === "BUY" ? "below" : "above",
        shape: fill.side === "BUY" ? "arrow_up" : "arrow_down",
        color: fill.side === "BUY" ? "#16a34a" : "#e11d48",
        text: replayFillMarkerText(fill, labels, pricePrecision),
      }];
    });
    return data.length ? [{ id: "replay-trade-fills", pane: "main", data }] : [];
  // The store retains its identity across history and projection updates.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tradeInputs.fills, displayedInterval, closedBarClock, displayedSeriesStore, viewerVersion, locale, pricePrecision, noteCutoff]);
  const replayTradeHlines = useMemo<IndicatorHLine[]>(() => {
    const selectedTrackId = viewer.viewerState?.selected_track_id;
    const portfolio = tradeInputs.portfolio;
    const lines = buildReplayPositionHlines({
      selectedTrackId,
      positionMode: portfolio?.position_mode,
      positions: portfolio?.positions ?? [],
      instrumentRules: portfolio?.schema_version === "replay.training.portfolio.v2"
        ? portfolio.instrument_rules
        : [],
      pricePrecision,
    });
    for (const order of tradeInputs.orders) {
      if (order.status !== "OPEN" && order.status !== "PARTIALLY_FILLED") continue;
      const rawPrice = order.limit_price ?? order.stop_price;
      const orderPrice = Number(rawPrice ?? Number.NaN);
      if (!Number.isFinite(orderPrice) || orderPrice <= 0) continue;
      const protection = order.order_type === "STOP_MARKET"
        ? t("replay.shell.stopLoss", {}, locale)
        : order.order_type === "TAKE_PROFIT_MARKET"
          ? t("replay.shell.takeProfit", {}, locale)
          : t("replay.shell.order", {}, locale);
      const quantity = currentProtectionQuantity(portfolio?.positions ?? [], selectedTrackId, order)
        ?? order.remaining_quantity;
      lines.push({
        id: `replay-order-${order.order_id}`,
        pane: "main",
        price: orderPrice,
        title: `${protection} ${order.side === "BUY" ? t("replay.shell.buy", {}, locale) : t("replay.shell.sell", {}, locale)} ${quantity}`,
        color: order.order_type === "STOP_MARKET"
          ? "#e11d48"
          : order.order_type === "TAKE_PROFIT_MARKET"
            ? "#16a34a"
            : "#7c3aed",
        linestyle: "dashed",
        linewidth: 1,
      });
    }
    return lines;
  }, [locale, pricePrecision, tradeInputs.orders, tradeInputs.portfolio, viewer.viewerState?.selected_track_id]);
  const chartMarkers = useMemo(() => [
    ...indicators.view.markers,
    ...replayTradeMarkers,
    ...noteMarkers,
  ], [indicators.view.markers, replayTradeMarkers, noteMarkers]);
  const reviewChartMarkers = useMemo(() => [...reviewIndicators.view.markers, ...noteMarkers],
    [reviewIndicators.view.markers, noteMarkers]);
  const chartHlines = useMemo(() => [
    ...indicators.view.hlines,
    ...replayTradeHlines,
  ], [indicators.view.hlines, replayTradeHlines]);
  const last = replayHeaderPrice(viewerLast, runtime.store.lastPrice, reviewPrefixKey,
    reviewChartLoading || reviewChartError ? null : reviewLoadedPrefixKey);
  const removeIndicator = indicators.actions.removeIndicator;
  const removeMarketStudy = indicators.marketStudyActions.remove;
  const removeSubPane = useCallback((pane: IndicatorSubPane) => {
    const owner = pane.owner;
    if (owner?.kind === "indicator") removeIndicator(owner.id);
    else if (owner?.kind === "trade-flow") removeMarketStudy(owner.id);
  }, [removeIndicator, removeMarketStudy]);
  const isUp = Number(last?.close ?? 0) >= Number(last?.open ?? 0);
  const origin = displayedSyntheticSource.syntheticOrigin;
  const eventCutoff = review === null && !cell ? runtime.store.virtualTimeMs : noteCutoff;
  const presentations = useChartPresentations({
    scope: "replay:" + (cell ? cell.workspaceId + ":" + cell.cellId : "primary"),
    enabled: active, mode: "replay", interval: displayedInterval, market: displayedMarket,
    chartType: settings.chartType, series: chartAvailable ? displayedSeriesStore : null,
    clock: config?.blind_mode && !integrityRuntime.integrity?.revealed ? "hidden"
      : chartAvailable && viewerFirst && pluginRunId && eventCutoff !== null && origin?.kind === "REPLAY"
        && displayedSyntheticSource.syntheticSeriesKey !== "synthetic-replay-prefix-unavailable"
        && (review !== null || runtime.store.hasAuthoritativeSnapshot) ? {
          runId: pluginRunId, sessionId: origin.session_id, trackId: origin.track_id, dataEpoch: origin.data_epoch,
          cursorMs: Math.min(eventCutoff, origin.revealed_boundary_ms), sourceSequence: origin.source_sequence,
          firstOpenMs: Number(viewerFirst.time) * 1000,
        } : null,
  });
  const chart = active && review === null && liveDrawingError !== null ? (
    <div className="chart-area" data-replay-state="drawing-error">
      <div className="error-overlay">
        <div className="error-icon">!</div>
        <div className="error-message">
          <strong>{t("replay.shell.drawingFailClosed")}</strong><br />
          {liveDrawingError}
          <small>{t("replay.shell.drawingFailHint")}</small>
        </div>
      </div>
    </div>
  ) : active && review !== null && (reviewChartError !== null || reviewDrawingError !== null) ? (
    <div className="chart-area" data-replay-state="review-error">
      <div className="error-overlay">
        <div className="error-icon">!</div>
        <div className="error-message">
          <strong>{t("replay.shell.reviewFailClosed")}</strong><br />
          {reviewChartError ?? reviewDrawingError}
          <small>{t("replay.shell.reviewFailHint")}</small>
        </div>
      </div>
    </div>
  ) : active && review !== null && (reviewChartLoading || reviewLoadedPrefixKey !== reviewPrefixKey) ? (
    <div className="chart-area" data-replay-state="review-loading">
      <div className="error-overlay">
        <div className="replay-loading-spinner" />
        <div className="error-message">
          <strong>{t("replay.shell.rebuildingPrefix")}</strong><br />
          {t("replay.shell.rebuildingHint")}
        </div>
      </div>
    </div>
  ) : active && config !== null ? (
    <SingleChartPanes
      ref={chartSurfaceRef}
      seriesStore={displayedSeriesStore}
      backendSyntheticSource={displayedSyntheticSource}
      externalMarkerSource={presentations.markerSource}
      sessionBased={hasScheduledMarketClosures(displayedMarket)}
      symbol={displayedSymbol}
      drawingKeyBase={drawingScopeBase}
      {...(cell ? { drawingsHidden: cell.drawingsHidden } : {})}
      drawingReadOnly={review !== null}
      drawingDocumentGeneration={review === null ? 0 : reviewDrawingGeneration}
      paneLayoutScope={cell?.scope ?? null}
      interval={displayedInterval}
      loading={review === null
        && (runtime.marketData.view.loading || viewer.loading || historyBootstrapLoading)}
      onCrosshairMove={cell?.onCrosshairMove ?? runtime.marketData.actions.onCrosshairMove}
      onNeedMoreLeft={review === null ? history.loadMoreLeft : loadReviewMoreLeft}
      onNeedMoreRight={review === null ? history.restoreLatestWindow : null}
      canLoadMoreLeft={review === null ? history.hasMore : reviewHasMore && !reviewChartBounded}
      canRestoreLatestWindow={review === null && history.canRestoreLatestWindow}
      rightWindowTruncated={review === null
        ? viewer.seriesStore.rightTruncated
        : false}
      datasetKey={review === null
        ? String(displayedSeriesStore.seriesKey ?? "replay-viewer-uninitialized")
        : reviewPrefixKey!}
      datasetViewportTransfer={review === null ? activeIntervalViewportTransfer : null}
      onDatasetViewportTransferSettled={settleReplayIntervalViewportTransfer}
      followLatest={review === null}
      latestBarPosition={0.5}
      upColor={settings.upColor}
      downColor={settings.downColor}
      chartType={settings.chartType}
      renkoBoxSizeMode={settings.renkoBoxSizeMode}
      renkoAtrLength={settings.renkoAtrLength}
      renkoBoxSize={settings.renkoBoxSize}
      pointFigureBoxSizeMode={settings.pointFigureBoxSizeMode}
      pointFigureAtrLength={settings.pointFigureAtrLength}
      pointFigureBoxSize={settings.pointFigureBoxSize}
      pointFigureReversalAmount={settings.pointFigureReversalAmount}
      kagiReversalMode={settings.kagiReversalMode}
      kagiAtrLength={settings.kagiAtrLength}
      kagiReversalAmount={settings.kagiReversalAmount}
      lineBreakNumberOfLines={settings.lineBreakNumberOfLines}
      theme={resolvedTheme}
      inheritApplicationTheme={chartSettingsRuntime.inheritApplicationTheme ?? true}
      customBg={settings.customBg}
      timezone={settings.timezone ?? "UTC"}
      timeFormatter={formatChartTime}
      tickMarkFormatter={formatChartTick}
      tickMarkMaxCharacterLength={replayTimeAxisMaxCharacterLength(publicTimePolicy)}
      dataMeta={viewerDataMeta}
      onViewportRangeChange={ensureIndicatorViewport}
      onVisibleRangeChange={handleVisibleRangeChange}
      onUserViewportRangeChange={review === null ? cell?.onUserViewportRangeChange ?? null : null}
      drawingTool={review === null ? drawings.view.drawingTool : null}
      onDrawingToolChange={review === null ? drawings.actions.setDrawingTool : null}
      penColor={drawings.view.penColor}
      penSize={drawings.view.penSize}
      textFontSize={drawings.view.textFontSize}
      textBold={drawings.view.textBold}
      textItalic={drawings.view.textItalic}
      fibLevels={drawings.view.fibLevels}
      fibInverted={drawings.view.fibInverted}
      positionSize={drawings.view.positionSize}
      drawingSnapEnabled={drawings.view.drawingSnapEnabled}
      drawingContinuousEnabled={drawings.view.drawingContinuousEnabled}
      drawingAutoSelectEnabled={drawings.view.drawingAutoSelectEnabled}
      onSelectedDrawingChange={drawings.actions.handleSelectedDrawingChange}
      mainOverlayLines={review === null ? indicators.view.mainOverlayLines : reviewIndicators.view.mainOverlayLines}
      indicatorColorPreview={review === null ? indicators.view.colorPreview : reviewIndicators.view.colorPreview}
      indicatorLayout={review === null ? indicators.view.indicatorLayout : reviewIndicators.view.indicatorLayout}
      savedIndicatorLayout={review === null ? indicators.marketControl?.layout : undefined}
      onIndicatorLayoutChange={review === null ? indicators.marketControl?.edit : undefined}
      studyOverlays={review === null ? indicators.view.studyOverlays : reviewIndicators.view.studyOverlays}
      footprintFeed={footprintFeed}
      subPanes={review === null ? indicators.view.subPanes : reviewIndicators.view.subPanes}
      indicatorStatusText={review === null ? indicators.status.preparationText : reviewIndicators.status.preparationText}
      indicatorMarkers={review === null ? chartMarkers : reviewChartMarkers}
      indicatorFills={review === null ? indicators.view.fills : reviewIndicators.view.fills}
      indicatorHlines={review === null ? chartHlines : reviewIndicators.view.hlines}
      indicatorBgcolors={review === null ? indicators.view.bgcolors : reviewIndicators.view.bgcolors}
      indicatorDrawings={review === null ? indicators.view.drawings : reviewIndicators.view.drawings}
      indicatorBarcolors={review === null ? indicators.view.barcolors : reviewIndicators.view.barcolors}
      onRemoveSubPane={review === null ? removeSubPane : null}
      invertScale={cell?.priceScale.invertScale ?? priceScale.invert}
      priceScaleMode={cell?.priceScale.priceScaleMode ?? priceScale.mode}
      onInvertScaleChange={cell ? (invertScale) => cell.onPriceScaleChange({ ...cell.priceScale, invertScale }) : null}
      onPriceScaleModeChange={cell ? (priceScaleMode) => cell.onPriceScaleChange({ ...cell.priceScale, priceScaleMode }) : null}
    />
  ) : active ? (
    <div className="chart-area" data-replay-state={history.loading ? "history-loading" : "empty"}>
      <div className="error-overlay"><div className="error-message">
        {history.loading ? <span role="status">{t("replay.loadingOlder")}</span>
          : history.error ? <>
            <span role="alert">{history.error}</span>
            <div className="error-overlay-actions">
              <Button variant="primary" onClick={() => { void history.retryHistory(); }}>{t("replay.retry")}</Button>
            </div>
          </> : <><strong>{t("replay.shell.noBar")}</strong><br />{t("replay.shell.noBarHint")}</>}
      </div></div>
    </div>
  ) : <ReplayStatePanel runtime={runtime} />;

  const drawingToolbar = review !== null ? (
    <div className="drawing-toolbar replay-chart-toolbar" aria-label={t("replay.shell.reviewTools")}>
      <span>{t("replay.kicker.reviewReadOnly")}</span>
      <span>{t("replay.kicker.closedPrefix")}</span>
      <span>{t("replay.shell.drawingRevValue", { rev: review.projection.drawing_revision })}</span>
      {reviewChartBounded && <span role="status">{t("replay.shell.historyTruncated")}</span>}
      {reviewOlderLoading && <span role="status">{t("replay.loadingOlder")}</span>}
      {reviewOlderError && <><span role="alert">{reviewOlderError}</span>
        <Button size="sm" onClick={() => { void loadReviewMoreLeft(); }}>{t("replay.retry")}</Button></>}
    </div>
  ) : (
    <DrawingToolbar
      activeTool={drawings.view.drawingTool}
      onToolChange={drawings.actions.setDrawingTool}
      penColor={drawings.view.penColor}
      onPenColorChange={drawings.actions.setPenColor}
      penSize={drawings.view.penSize}
      onPenSizeChange={drawings.actions.setPenSize}
      onClearAll={drawings.actions.handleClearDrawing}
      drawingsHidden={drawings.view.drawingsHidden}
      onToggleDrawingsHidden={drawings.actions.handleToggleDrawingsHidden}
      drawingSnapEnabled={drawings.view.drawingSnapEnabled}
      drawingContinuousEnabled={drawings.view.drawingContinuousEnabled}
      drawingAutoSelectEnabled={drawings.view.drawingAutoSelectEnabled}
      onDrawingSnapEnabledChange={drawings.actions.handleDrawingSnapEnabledChange}
      onDrawingContinuousEnabledChange={drawings.actions.handleDrawingContinuousEnabledChange}
      onDrawingAutoSelectEnabledChange={drawings.actions.handleDrawingAutoSelectEnabledChange}
      textFontSize={drawings.view.textFontSize}
      onTextFontSizeChange={drawings.actions.setTextFontSize}
      textBold={drawings.view.textBold}
      onTextBoldChange={drawings.actions.setTextBold}
      textItalic={drawings.view.textItalic}
      onTextItalicChange={drawings.actions.setTextItalic}
      fibLevels={drawings.view.fibLevels}
      onFibLevelsChange={drawings.actions.handleFibLevelsChange}
      fibInverted={drawings.view.fibInverted}
      onFibInvertedChange={drawings.actions.handleFibInvertedChange}
      positionSize={drawings.view.positionSize}
      onPositionSizeChange={drawings.actions.handlePositionSizeChange}
      selectedDrawing={drawings.view.selectedDrawing}
      onSelectedDrawingStyleChange={drawings.actions.handleSelectedDrawingStyleChange}
      exportPanelOpen={exportFlow.view.isOpen}
      exportInProgress={exportFlow.status.inProgress}
      onToggleExportPanel={exportFlow.actions.togglePanel}
      chartType={settings.chartType}
      onChartTypeChange={(chartType) => setSettings((current) => ({ ...current, chartType }))}
    />
  );

  const noteGeneration = runtime.store.dataEpoch ?? "pending";
  const notes = integrityRuntime.runId && noteTrackId ? <ReplayNotesPanel key={`${integrityRuntime.runId}:${noteTrackId}:${noteGeneration}`}
      api={api} runId={integrityRuntime.runId} trackId={noteTrackId} generationKey={noteGeneration}
      reviewId={review?.review_id ?? null} reviewRevision={review?.cursor_revision ?? null}
      cursorMs={review?.projection.cursor.virtual_time_ms ?? runtime.store.virtualTimeMs}
      revisionKey={`${runtime.store.revision}:${viewer.viewerState?.semantic_view_revision ?? ""}:${review?.review_id ?? ""}:${review?.cursor_revision ?? ""}`}
      formatTime={publicTimeRuntime.formatTime} onTimes={reportNoteTimes} {...(cell ? { onSaved: cell.onNoteSaved } : {})} captureChart={captureNoteChart} embedded={review === null} /> : null;
  const rightRail = active ? (
    review !== null ? <ReplayReviewRightRail review={review} notes={notes} /> : <ReplayRightMarketRail
      runtime={runtime} viewer={viewer} indicators={indicators}
      preferences={workspace.preferences} actions={workspace.actions}
      upColor={settings.upColor} downColor={settings.downColor}
      formatTime={publicTimeRuntime.formatTime} notes={notes}
    />
  ) : null;
  const replayIntervalSelector = (
    <IntervalSelector
      interval={displayedInterval}
      capabilityReady={review === null
        && config !== null
        && viewer.viewerState !== null
        && !viewer.viewerPending
        && intervalViewportTransfer === null
        && replayIntervalCatalog.nativeIntervals.length > 0}
      capabilityLoading={config === null
        || viewer.loading
        || viewer.viewerPending
        || intervalViewportTransfer !== null}
      nativeIntervals={replayIntervalCatalog.nativeIntervals}
      intervalGroups={replayIntervalCatalog.intervalGroups}
      customIntervalRecords={customIntervalRecords}
      savedCustomIntervals={savedCustomIntervals}
      onSelectInterval={selectReplayInterval}
      onCreateCustomInterval={createReplayCustomInterval}
      onRemoveCustomInterval={removeReplayCustomInterval}
      onRestoreCustomInterval={restoreReplayCustomInterval}
      onTogglePinCustomInterval={togglePinCustomInterval}
      onClearCustomIntervals={clearReplayCustomIntervals}
      intervalAvailability={intervalAvailability}
      unavailableIntervalMessage={unavailableIntervalMessage}
      readOnlyReason={review === null ? null : t("replay.shell.intervalReadonly")}
      intervalNotice={intervalNotice ?? {
        type: viewer.error ? "error" : "info",
        text: review === null
          ? viewer.error ?? viewer.eventStopMessage ?? `ViewerState r${viewer.viewerState?.semantic_view_revision ?? "--"} · ${publicTime}`
          : `Review ViewerState r${String(review.projection.viewer_state.semantic_view_revision ?? "--")} · ${review.events.find((event) => event.event_id === review.selected_event_id)?.public_time.label ?? "--"}`,
      }}
      variant="compact"
    />
  );
  useControlCommands(() => ({ id: `replay-panels:${controlCellId}`, title: "Replay panels and interval preferences", context: () => ({ runId: integrityRuntime.runId, displayedInterval, preferences: workspace.preferences, indicatorPanelOpen, integrityOpen, trainingResultsOpen }),
    snapshot: () => ({ indicatorPanelOpen, integrityOpen, trainingResultsOpen, preferences: workspace.preferences, displayedInterval, customIntervalRecords, savedCustomIntervals, returningToHub, returnToHubError }), commands: [
      command("panel", "Open/close an existing replay panel.", object({ panel: choice(["indicators", "integrity", "results"]), open: bool }), ({ panel, open }) => { if (panel === "indicators") { if (review !== null) throw new Error("REVIEW_READ_ONLY"); setIndicatorPanelOpen(open); } else if (panel === "integrity") { setTrainingResultsOpen(false); setIntegrityOpen(open); } else { setIntegrityOpen(false); setTrainingResultsOpen(open); } }),
      command("interval", "Select a replay interval through the existing capability/viewport policy.", object({ interval: text(24) }), ({ interval }) => selectReplayInterval(interval as IntervalString), { available: () => review === null && !viewer.viewerPending && intervalViewportTransfer === null }),
      command("createInterval", "Create a custom replay interval through the existing policy.", object({ interval: text(24) }), ({ interval }) => createReplayCustomInterval(interval as IntervalString), { available: () => review === null }),
      command("removeInterval", "Remove a saved custom interval.", object({ interval: text(24) }), ({ interval }) => removeReplayCustomInterval(interval as IntervalString), { available: () => review === null }),
      command("restoreInterval", "Restore the last removed custom interval.", empty, restoreReplayCustomInterval, { available: () => review === null }),
      command("pinInterval", "Toggle a custom interval pin.", object({ interval: text(24) }), ({ interval }) => togglePinCustomInterval(interval as IntervalString), { available: () => review === null }),
      command("clearIntervals", "Clear saved custom intervals.", empty, clearReplayCustomIntervals, { available: () => review === null }),
      command("railWidth", "Resize the rail through persisted clamped preferences.", object({ width: number(0, 4096) }), ({ width }) => workspace.actions.setRailWidth(width)),
      command("railView", "Toggle/close a replay rail view.", object({ view: choice(Object.values(REPLAY_RAIL_VIEW_IDS)), action: choice(["toggle", "close"]) }), ({ view, action }) => action === "toggle" ? workspace.actions.toggleView(view) : workspace.actions.closeView(view)),
      command("railHeight", "Resize a rail view through clamped preferences.", object({ view: choice(Object.values(REPLAY_RAIL_VIEW_IDS)), height: number(0, 4096) }), ({ view, height }) => workspace.actions.setViewHeight(view, height)),
      command("collapseRail", "Collapse/restore the rail.", object({ collapsed: bool }), ({ collapsed }) => workspace.actions.setPanelCollapsed(collapsed)),
      command("returnToHub", "Pause/save through the return-to-hub workflow.", empty, returnToHub, { available: () => active && !returningToHub && review === null }),
    ] }));
  return (
    <PageFrame
      rootRef={ownPageExportRef}
      toolbar={drawingToolbar}
      rightRail={rightRail}
      topBar={(
        <AppHeader
          source="replay"
          className="replay-top-bar"
          badge={<span className="replay-mode-badge">{t("replay.kicker.training")}</span>}
          context={config && (
            <Button variant="ghost" className="replay-identity-readonly" title={t("replay.shell.identityImmutable")}><span>
              {review === null
                ? `${trainingExchangeLabel(activeSelectedTrack?.exchange ?? config.exchange)} · ${trainingMarketTypeLabel(activeSelectedTrack?.market_type ?? config.market_type)} · ${displayedSymbol} · ${t("replay.shell.accountTracks", { count: viewer.marketTracks?.tracks.length ?? 1 })} · ${t("replay.baseInterval", { interval: config.base_interval })}`
                : t("replay.reviewIdentity", {
                  symbol: String(review.projection.tracks.find((track) => (
                    track.track_id === review.projection.viewer_state.selected_track_id
                  ))?.symbol ?? config.symbol),
                  interval: String(review.projection.viewer_state.display_interval ?? interval),
                })}
            </span></Button>
          )}
          panels={<>
            {presentations.control}
            <PanelToggle
              className="indicator-toggle-btn"
              disabled={review !== null}
              open={indicatorPanelOpen}
              controls="replay-indicator-panel"
              label={`${t("shell.indicators")} ${review === null ? indicators.status.activeIndicatorCount : "R/O"}`}
              title={review === null ? t("replay.shell.manageIndicators") : t("replay.shell.reviewBlocksIndicators")}
              icon={<ProfileRailIcon />}
              badge={review === null ? indicators.status.activeIndicatorCount : "R/O"}
              onToggle={() => setIndicatorPanelOpen((open) => !open)}
            />
            <PanelToggle className="indicator-toggle-btn alert-toggle-btn" disabled open={false} onToggle={() => undefined}
              label={t("shell.alerts")} title={capabilities.ALERTS.detail} icon={<AlertRailIcon />} />
          </>}
          settings={{ onOpen: () => setChartSettingsOpen(true) }}
          extras={cell?.controls}
          tools={<>
            {replayIntervalSelector}
            {last && (
            <div className="price-info"><span className={`current-price ${isUp ? "price-up" : "price-down"}`}>{last.close}</span><span className="price-change">{isUp ? "▲" : "▼"} {t("replay.priceLabel")}</span></div>
          )}
            <div className="advanced-market-summary" aria-label={t("replay.derivativesAria")}>
              {(["MARK_PRICE", "INDEX_PRICE", "BASIS"] as const).map((id) => (
                <div className="advanced-market-chip" key={id} data-market-metric={id.toLowerCase()} data-capability-state={capabilities[id].state}>
                  <span className="advanced-market-chip-label">{capabilities[id].label}</span>
                  <span className="advanced-market-chip-value">--</span>
                  <span className="advanced-market-chip-suffix">{replayCapabilityStateLabel(capabilities[id].state)}</span>
                </div>
              ))}
            </div>
          </>}
          actions={[
            ...(dateNavigation.available ? [{ id: "view-date", label: t(viewNavigation === "relative" ? "chartTime.move" : "study.viewDate"), hasPopup: "dialog" as const, onSelect: () => dateNavigation.setOpen(true) }] : []),
            ...(active ? [{
              id: "integrity", label: review === null ? t("replay.shell.integrity") : t("replay.shell.reviewing"),
              expanded: integrityOpen, controls: "replay-integrity-drawer", anchorRef: integrityToggleRef,
              data: { "replay-action": "toggle-integrity", "review-active": review === null ? "false" : "true" },
              onSelect: () => { setTrainingResultsOpen(false); setIntegrityOpen((open) => !open); },
            }] : []),
            ...(active && integrityRuntime.runId !== null ? [{
              id: "results", label: t("replay.shell.results"), expanded: trainingResultsOpen, controls: "replay-training-results-drawer",
              data: { "replay-action": "toggle-training-results" },
              onSelect: () => { setIntegrityOpen(false); setTrainingResultsOpen((open) => !open); },
            }] : []),
            ...(active && viewer.viewerState?.run_id !== undefined ? [{
              id: "return-hub", label: returningToHub ? t("replay.shell.saving") : t("replay.shell.hub"),
              disabled: returningToHub || review !== null,
              title: review !== null ? t("replay.shell.exitReviewFirst") : returnToHubError ?? t("replay.shell.returnHubHint"),
              onSelect: () => void returnToHub(),
            }] : []),
            { id: "live", label: t("replay.shell.liveLink"), href: "/", onSelect: () => undefined },
          ]}
        />
      )}
      intervalSelector={null}
      workspace={cell ? <>
        <span hidden data-replay-chart-trade-markers={review === null ? (replayTradeMarkers[0]?.data.length ?? 0) : 0}
          data-replay-chart-note-versions={JSON.stringify(notePoints.map(point => [point.id, point.revision]))}
          data-replay-chart-position-lines={review === null ? replayTradeHlines.length : 0} />
        {chart}
        {presentations.panels}
      </> : (
        <MarketChartWorkspace
          toolbar={drawingToolbar}
          exportOverlay={null}
          chart={<>{chart}{presentations.panels}</>}
          rightRail={rightRail}
        />
      )}
      featureSurfaces={active ? <>
        {dateNavigation.open && <Suspense fallback={null}><ChartTimeNavigationDialog cellId={cell?.cellId ?? controlCellId}
          onClose={() => dateNavigation.setOpen(false)} onSubmit={dateNavigation.submit}
          shortcuts={dateNavigation.shortcuts} hideDates={viewNavigation === "relative"}
          {...(runtime.store.virtualTimeMs === null ? {} : { initialTimeMs: runtime.store.virtualTimeMs })}
          hint={t("study.viewDateHint")} /></Suspense>}
        {chartSettingsOpen && <PageSettingsDialog runtime={chartSettingsRuntime} onClose={() => setChartSettingsOpen(false)} />}
        {review === null && exportFlow.view.isOpen && <Suspense fallback={null}><ExportPanel
          {...exportFlow.view}
          onOptionsChange={exportFlow.actions.updateOptions}
          onExport={exportFlow.actions.exportChart}
          onClose={exportFlow.actions.closePanel}
          inProgress={exportFlow.status.inProgress}
          loading={viewer.loading || history.loading}
          indicatorComputing={indicators.status.computing}
        /></Suspense>}
        {review === null && history.notice !== null && (
          <div className="replay-history-boundary-notice" role="status">
            <span>{history.notice}</span>
            <IconButton size="sm" label={t("replay.shell.dismissHistory")} icon={<Icon name="close" size={14} />} onClick={history.dismissNotice} />
          </div>
        )}
        {review === null && <ReplayBottomControlDock playbackRef={playbackRef} runtime={runtime} viewer={cell?.controlViewer ?? viewer} publicTimeLabel={publicTime} independentCharts={cell !== undefined} />}
        {review === null && indicatorPanelOpen && (
          <div id="replay-indicator-panel">
            <IndicatorPanel
              allowedScriptLanguages={["pine", "frontend-js"]}
              isOpen
              onClose={() => setIndicatorPanelOpen(false)}
              activeIndicators={indicators.view.activeIndicators}
              paramSchemas={indicators.view.paramSchemas}
              onAddIndicator={indicators.actions.addIndicator}
              onReplaceIndicators={indicators.actions.replaceIndicators}
              studyDormancy={indicators.view.studyDormancy}
              onReplaceMarketStudies={indicators.marketControl
                ? (items) => indicators.marketControl?.edit({ kind: "replace", items })
                : undefined}
              indicatorLayout={indicators.view.indicatorLayout}
              onRemoveIndicator={indicators.actions.removeIndicator}
              onToggleVisibility={indicators.actions.toggleVisibility}
              onUpdateParams={indicators.actions.updateIndicatorParams}
              onPreviewColor={indicators.actions.previewIndicatorColor}
              onUpdateScript={indicators.actions.updateIndicatorScript}
              computing={indicators.status.showComputing ?? indicators.status.computing}
              realtimeMode={null}
              pineAlertsSupported={indicators.status.realtimeSupported}
              onRecompute={indicators.actions.recompute}
              marketStudies={indicators.marketStudies}
              onAddMarketStudy={indicators.marketStudyActions.add}
              onRemoveMarketStudy={indicators.marketStudyActions.remove}
              onToggleMarketStudyVisibility={
                indicators.marketStudyActions.toggleVisibility
              }
              modeNotice={{
                label: t("replay.indicators.revealedPrefix"),
                description: t("replay.indicators.revealedPrefixHint"),
              }}
              resolveIndicatorSupport={item => replayIndicatorSupport(item, extensionCatalog.items,
                activeSelectedTrack ? { exchange: activeSelectedTrack.exchange,
                  marketType: activeSelectedTrack.market_type, symbol: activeSelectedTrack.symbol } : null,
                integrityRuntime.integrity?.effective_time_disclosure_policy)}
            />
          </div>
        )}
        {/* Right-hand drawers on the overlay stack (with indicators): opening one closes the other. */}
        {integrityOpen && (
          <OverlayLayer kind="drawer" side="right" onClose={() => setIntegrityOpen(false)} initialFocusRef={integrityDrawerRef} returnFocusRef={integrityToggleRef}>
          <aside
            ref={integrityDrawerRef}
            id="replay-integrity-drawer"
            className="replay-integrity-drawer"
            aria-label={t("replay.shell.integrity")}
            tabIndex={-1}
          >
            <ReplayIntegrityReviewPanel
              runtime={runtime}
              integrityRuntime={integrityRuntime}
              trainingState={effectiveState}
              onClose={() => setIntegrityOpen(false)}
            />
          </aside>
          </OverlayLayer>
        )}
        {trainingResultsOpen && integrityRuntime.runId !== null && (
          <OverlayLayer kind="drawer" side="right" onClose={() => setTrainingResultsOpen(false)}>
          <aside
            id="replay-training-results-drawer"
            className="replay-integrity-drawer"
            aria-label={t("replay.shell.results")}
            tabIndex={-1}
          >
            <ReplayTrainingResultsPanel
              runId={integrityRuntime.runId}
              accountAsset={runtime.store.account?.quote_asset ?? activeSelectedTrack?.settlement_asset ?? ""}
              integrityRuntime={integrityRuntime}
              trainingState={effectiveState}
              liveTrackIds={viewer.marketTracks?.tracks.map((track) => track.track_id) ?? []}
              onClose={() => setTrainingResultsOpen(false)}
            />
          </aside>
          </OverlayLayer>
        )}
      </> : null}
      statusBar={(
        <MarketStatusBar
          source="replay"
          className="replay-status-bar"
          connectionStatus={runtime.store.connectionState}
          dataAttributes={{
            "data-replay-generation": runtime.store.generation,
            "data-replay-session-state": review === null ? effectiveState ?? "" : "REVIEW",
            "data-replay-adapter-state": review === null ? runtime.store.state ?? "" : review.playback_state,
            "data-replay-source-sequence": review?.projection.cursor.source_sequence ?? runtime.store.sourceSequence,
            "data-replay-revision": runtime.store.revision,
            "data-replay-state-hash": review?.selected_state_hash ?? runtime.store.stateHash ?? "",
            "data-replay-cursor-ms": review?.projection.cursor.virtual_time_ms ?? runtime.store.virtualTimeMs ?? "",
            "data-replay-max-bar-ms": viewerLast?.time === undefined ? "" : Number(viewerLast.time) * 1_000,
            "data-replay-source-bar-count": runtime.replayStore.seriesStore.barCount,
            "data-replay-source-series-version": runtime.replayStore.seriesStore.version,
            "data-replay-source-series-key": runtime.replayStore.seriesStore.seriesKey ?? "",
            "data-replay-viewer-bar-count": viewer.seriesStore.barCount,
            "data-replay-viewer-series-version": viewer.seriesStore.version,
            "data-replay-viewer-series-key": viewer.seriesStore.seriesKey ?? "",
            "data-replay-viewer-error": viewer.error ?? "",
            "data-replay-viewer-loading": String(viewer.loading),
            "data-replay-viewer-state-ready": String(viewer.viewerState !== null),
            "data-replay-base-interval": config?.base_interval ?? "",
            "data-replay-source-interval-seconds": runtime.replayStore.seriesStore.intervalSeconds ?? "",
            "data-replay-last-bar-closed": String(viewerLast?.replayClosed ?? ""),
            "data-replay-order-count": review?.projection.orders.length ?? runtime.store.orders.length,
            "data-replay-fill-count": review?.projection.fills.length ?? runtime.store.fills.length,
            "data-replay-revealed": String(runtime.store.revealed),
            "data-replay-history-epoch": history.historyEpoch ?? "",
            "data-replay-history-right-truncated": String(
              review === null
                ? viewer.seriesStore.rightTruncated
                : displayedSeriesStore.rightTruncated,
            ),
            "data-replay-history-can-restore-latest": String(history.canRestoreLatestWindow),
            "data-replay-view-interval": displayedInterval,
            "data-replay-view-revision": review === null
              ? viewer.viewerState?.semantic_view_revision ?? ""
              : String(review.projection.viewer_state.semantic_view_revision ?? ""),
            "data-replay-clock-basis": review === null ? globalClock?.basis ?? "" : "",
            "data-replay-clock-rate": review === null ? globalClock?.rate ?? "" : "",
            "data-replay-control-pending": review === null
              ? viewer.controlPending?.type ?? ""
              : "",
            "data-replay-integrity-operation": integrityRuntime.operation ?? "",
            "data-replay-time-disclosure-policy": integrityRuntime.integrity?.effective_time_disclosure_policy ?? "",
            "data-replay-result-label": integrityRuntime.integrity?.result_label ?? "",
            "data-replay-public-time-projections": publicTimeRuntime.projectedCount,
            "data-replay-public-time-state": publicTimeRuntime.error === null
              ? (publicTimeRuntime.loading ? "loading" : "ready")
              : "relative-fallback",
            "data-replay-review-read-only": integrityRuntime.review?.read_only === true ? "true" : "false",
            "data-replay-review-timeline-sequence": review?.selected_timeline_sequence ?? "",
            "data-replay-review-chart-fidelity": review === null ? "" : "CLOSED_PREFIX_ONLY",
            "data-replay-review-original-verified": review?.immutability_proof.verified === true ? "true" : "",
          }}
          left={<>
            <span><span className={`status-dot ${runtime.store.connectionState === "connected" ? "connected" : "loading"}`} />{t("replay.shell.status")}</span>
            <span>{review === null ? replayStateLabel(effectiveState ?? runtime.phase) : t("replay.shell.reviewState", { state: replayStateLabel(review.playback_state) })}</span>
            <span>{t("replay.displayBars", { count: viewerBarCount })}</span>
            {review === null && history.loading && <span>{t("replay.loadingOlder")}</span>}
            {review === null && history.historyEpoch !== null && !history.hasMore && !history.loading && !history.error && <span>{t("replay.shell.historyStart")}</span>}
            {review === null && history.error && <span className="replay-history-error-item">
              <span className="replay-history-error">{history.error}</span>
              <Button size="sm" variant="ghost" disabled={history.loading} onClick={() => { void history.retryHistory(); }}>{t("replay.retry")}</Button>
            </span>}
            {review !== null && <span>{t("replay.immutableEvent", { sequence: review.selected_timeline_sequence })}</span>}
            {review !== null && reviewChartBounded && <span>{t("replay.prefixBound")}</span>}
          </>}
          right={<>
            <span>{review === null ? t("replay.shell.controller", { who: ownsController ? t("replay.shell.controllerHere") : runtime.store.controllerClientId ? t("replay.shell.controllerOther") : t("replay.shell.controllerNone") }) : t("replay.originalControllerIsolated")}</span>
            <span>{config?.source_kind === "agg_trade" ? trainingSourceKindLabel("AGG_TRADE") : trainingSourceKindLabel("BAR")} · {replayQualityLabel(config?.quality_mode)}</span>
            <span>{t("replay.shell.isolated")}</span>
          </>}
        />
      )}
    />
  );
}
