import { PineObjectPrimitive } from "../chart-adapter/pineObjectPrimitive.js";
import type { IndicatorDrawing } from "../features/indicators/indicatorTypes.js";
import { useChartDisplaySubscription } from "../features/market-data/useChartDisplaySubscription.js";
import { useBackendSyntheticSeries } from "../features/market-data/synthetic/useBackendSyntheticSeries.js";
import { createProjectionCommitGate } from "../chart-adapter/projectionCommitGate.js";
import type { ChartDisplayScheduler } from "../features/market-data/chartDisplaySubscription.js";
import { drawingDocumentSessionRegistry } from "../features/drawings/core/drawingDocumentStore.js";
import { describeError } from "../i18n/serverErrors.js";
import PanePriceScaleMenu from "./PanePriceScaleMenu.js";
import { AxisPriceTag, type AxisQuote } from "./AxisPriceTag.js";
import { ChartLoadingStatus } from "./ChartLoadingStatus.js";
import { PineScenePrimitive } from "../chart-adapter/pineScenePrimitive.js";
import { usePanePriceScaleMenu } from "./usePanePriceScaleMenu.js";
import NativePaneDrawingHost from "./NativePaneDrawingHost.js";
import { buildPaneDescriptors, previewIndicatorSeriesColor, type PaneDescriptor } from "./singleChartIndicatorPanes.js";
import type { IndicatorColorPreviewSource } from "../features/indicators/indicatorAppearance.js";
import type { IndicatorLayoutPort, PaneArrangement } from "../features/indicators/indicatorLibrary.js";
import type { FootprintFeed } from "../features/indicators/studyVolume.js";
import { VolumeStudyPrimitive } from "../chart-adapter/volumeStudyPrimitive.js";
import type { IndicatorDefinition } from "../features/indicators/indicatorTypes.js";
import {
  ensurePanePlaceholderSeries,
  moveMainPane,
  orderedPaneHeights,
  capturePaneArrangement,
  preparePaneLayout,
  reindexPanePlaceholderSeries,
  resolveMainPaneIndex,
  resolvePaneHeightLayout,
  trimPanePlaceholderSeries,
  type PanePlaceholderState,
} from "./singleChartPaneLayout.js";
import { installPaneResize, manualPaneMinimum } from "./paneResize.js";
import { readablePaneMinimums, constrainReadablePaneHeights } from "./paneReadableHeight.js";
/**
 * SingleChartPanes — lightweight-charts v5 native panes path.
 *
 * Uses one chart instance for the selected main price series and all indicator panes so every
 * series shares the same time scale.
 */
import { forwardRef, memo, useCallback, useEffect, useEffectEvent, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { getExtensionState, subscribeExtensions } from "../features/extensions/state.js";
import type {
  ComponentType,
  MutableRefObject,
  PointerEvent as ReactPointerEvent,
} from "react";
import type { TickMarkType } from "../chart-adapter/chartAdapterTypes.js";
import { createLightweightChartAdapter } from "../chart-adapter/chartInstanceBridge";
import {
  createDrawingFrameSnapshotFactory,
  createDrawingViewportSignature,
} from "../chart-adapter/drawingFrameSnapshot";
import type { DrawingFrameSnapshot } from "../chart-adapter/drawingFrameSnapshot.js";
import { marketColorsForScheme } from "../chart-adapter/chartPalette.js";
import {
  applyChartPaneAppearance,
  buildChartPaneOptions,
  getPaneThemeColors,
  paneColorScheme,
  chartPaneCssVariables,
  buildCrosshairOptions,
} from "../chart-adapter/chartPaneLifecycle";
import {
  buildPaneLayoutOptions,
  createChartInstance,
} from "../chart-adapter/lightweightChartSurface";
import {
  applyIndicatorPaneSeriesOrder,
  buildIndicatorSeriesOptions,
  createFutureTimeAxisSeries,
  createIndicatorSeries,
  createMainSeries,
  removeSeriesEntries,
  replaceMainSeries,
  replaceFutureTimeAxisData,
  resyncSeriesTimeScaleIndexes,
  resyncSharedTimeScaleIndexes,
  selectIndicatorPaneAnnotationTarget,
  shouldPreferIndicatorSetData,
} from "../chart-adapter/seriesLifecycle";
import {
  materializePaneLayout,
  readPaneHeights,
  setPaneHeights,
  trimPanes,
} from "../chart-adapter/paneManager";
import { renderFillSeries, renderHlines } from "../chart-adapter/overlaySeriesRenderer";
import { renderMarkers } from "../chart-adapter/markerRenderer";
import { attachExternalMarkerSource } from "../chart-adapter/externalMarkerSource";
import type { ExternalMarkerSource } from "../chart-adapter/externalMarkerSource.js";
import { attachExternalPriceLineSource } from "../chart-adapter/externalPriceLineSource.js";
import type { ExternalPriceLineSource } from "../chart-adapter/externalPriceLineSource.js";
import { attachPluginChartLayerSource } from "../chart-adapter/pluginChartLayerRenderer.js";
import type { ChartLayerSource } from "../features/plugins/pluginChartLayerSource.js";
import { renderBgcolors } from "../chart-adapter/bgcolorPrimitiveRenderer";
import {
  buildMainSeriesProjectionPatch,
  materializeMainSeriesProjectionPatch,
  renderMainSeriesProjectionPatch,
} from "../chart-adapter/projectionSeriesRenderer";
import { createViewportController, logicalRangeForLatestBarPosition, resolveContentLogicalRange } from "../chart-adapter/viewportController";
import { ordinalSourceTimesChanged, refreshOrdinalTimeScale } from "../chart-adapter/ordinalTimeScaleRefresh";
import {
  buildMainSeriesCrosshairValue,
  buildMainSeriesReferenceOptions,
  buildMainSeriesStyleOptions,
  buildIndicatorBarColorMap,
  MainSeriesReferenceTracker,
} from "../chart-adapter/mainSeriesModel";
import type { MainSeriesReferenceDelta } from "../chart-adapter/mainSeriesModel";
import { MainSeriesPriceFormatTracker } from "../chart-adapter/mainSeriesPriceFormat.js";
import {
  canReuseFutureTimeAxisData,
  countFutureTimeAxisPointsAfter,
  FUTURE_TIME_AXIS_INITIAL_POINTS,
  futureTimeAxisRenderData,
  planFutureTimeAxis,
  resolveFutureTimeAxisPointCount,
} from "../chart-adapter/futureTimeAxis";
import {
  applyLineSeriesData,
  buildFillRenderEntries,
  canUseTrailingSeriesUpdate,
} from "../chart-adapter/chartSeriesData";
import { t, type LocaleId } from "../i18n/index.js";
import { useLocale } from "../i18n/useLocale.js";
import { normalizeMainChartType } from "../shared/mainChartTypes";
import { formatIntervalLabel, parseIntervalSeconds } from "../utils/intervals";
import {
  createCursorOverlayGeometryCache,
  resolveCursorOverlayPoint,
  resolvePaneCaptureSize,
  subscribeCursorOverlayGeometryRefresh,
} from "./singleChartPaneGeometry";
import { IndicatorPaneLabels, MainChartLegend } from "./ChartPaneLegends";
import { shouldUseLatestChartPaneLegend, resolveChartCrosshairSourceTime as resolveSourceTime } from "./chartPaneLegendModel";
import MarketPaneLabels from "./MarketPaneLabels";
import PaneControlBar from "./PaneControlBar";
import { createPaneCrosshairStoreLifecycle } from "./paneCrosshairStore";
import {
  buildPanePointerLayout,
  paneIdAtClientY,
  type PanePointerLayout,
} from "./panePointerModel";
import {
  composeDrawingPaneExportLeases,
  drawingPaneWarmMountKeys,
  drawingPaneIdAfterPointerLeave,
  drawingToolForPane,
  drawingPaneScopeKey,
  isDrawingInteractionReady,
  isDrawingEditorPointerBoundary,
  ownsDrawingApiRegistrationCleanup,
  receiveLinkedDrawingRevision,
  reconcileRegisteredDrawingPaneMountKeys,
  reconcileDrawingPaneHostMountKeys,
  resolveDrawingInteractionPaneId,
} from "./drawingPaneSurface";
import {
  buildPaneHeightPlan,
  movePaneInOrder,
  reconcilePaneOrder,
} from "./paneControlModel";
import { planVisibleRangeRestore } from "../features/chart-session/visibleRangeStorage";
import {
  buildPaneConfigKey,
  loadPaneHeights,
  loadPaneOrder,
  savePaneHeights,
  savePaneOrder,
} from "../features/chart-session/paneLayoutStorage";
import { createDrawingLineageIndex } from "../features/chart-representation/drawingLineageIndex";
import {
  buildVisibleRangeSnapshot,
  createChartPaneAnimationFrameLifecycle,
  disposeChartPaneSurface,
  hasCurrentDatasetOwnership,
  isIndicatorReconcileReady,
  isConfirmedMainPaneHorizontalPan,
  isMainPanePlotPointerStart,
  resolveIntervalTransitionReplayData,
  resolveDataTimeSet,
  restoreLinkedCrosshairAfterInternalRefresh,
  removedDrawingSubPaneScopeKeys,
  prepareDrawingSurfaceForSeriesReplacement,
  resolveLeftHistoryDemand,
  resolveDrawingSurfaceChartTypeBoundary,
  resolveStableOptionalChartCollection,
  needsIndicatorSeriesDataUpdate,
  shouldAdvanceDrawingCoordinateGeneration,
  shouldAdvanceIndicatorSeriesReady,
  shouldInvalidateDrawingFrameOnPointerRelease,
  shouldPublishUserViewportRange,
  shouldIssueHistoryTicketForWheel,
  shouldRequestRightWindowRestore,
  shouldReplayIntervalTransitionSeries,
  shouldRestoreChartViewport,
} from "./singleChartPaneLifecycle";
import {
  DRAWING_ENGINE_TOOL_IDS,
  loadDrawingEngineHost,
  preloadDrawingEngineHost,
  probeDrawingEnginePresence,
  shouldLoadDrawingEngine,
} from "../features/drawings/drawingEngineLoader";
import { prepareDrawingExportFailClosed } from "../features/drawings/export/drawingExportReadiness";
import {
  drawingToolForAnchorMode,
  supportsDrawingAnchorMode,
} from "../features/drawings/drawingCapabilities";
import {
  cursorOverlayClassForTool,
  cursorStyleForDrawingTool,
  shouldShowCrosshairDetails,
} from "../features/drawings/drawingModel";
import { clearDrawingScopeAuthoritatively } from "../features/drawings/drawingScopePersistence";
import { useDrawingFontMetricRevision } from "../features/drawings/text/drawingFontMetricRevision";
import {
  axisTimeKey,
  bindSurfaceViewportSourceAnchor,
  buildSurfaceViewportCacheKey,
  buildDisplaySourceTimeIndex,
  buildSurfaceViewportSnapshot,
  findDisplayIndexForAxisAnchor,
  findNumericDisplayIndexForTimeAnchor,
  getChartTypeDescriptor,
  isOrdinalAxisTime,
  isLastDisplayTargetForSourceTime,
  linkedTimeAnchorIndex,
  linkedTimeRangeOverlap,
  planSurfaceViewportRestore,
  preserveBoundSurfaceViewportSourceAnchor,
  ProjectionStore,
  projectPaneDescriptorsToDisplay,
  rememberSurfaceViewport,
  shouldFollowLiveTail,
  shouldPreserveProjectionViewport,
  selectSurfaceViewportSnapshot,
  selectPeriodViewportRestore,
  surfaceViewportOwnsRestore,
  sourceRangeFromLogicalRows,
  createViewportTimeScale,
  sourceTimeFromAxisTime,
  surfaceViewportHasAnchorCoverage,
  transferSurfaceViewportSnapshot,
} from "../features/chart-representation/index.js";
import { createConfiguredProjectionStore as createProjectionStore } from "../features/chart-representation/configuredProjectionStore.js";
import { recordPerfEvent } from "../runtime/performance/perfMarks";
import type {
  ChartSeriesInputRow,
  ChartTime,
  FutureTimeAxisPlan,
  IndicatorLine as AdapterIndicatorLine,
  IndicatorSeriesHandle,
  MainSeriesCrosshairValue,
  MainSeriesHandle,
  NormalizedIndicatorSeriesEntry,
} from "../chart-adapter/chartAdapterTypes.js";
import type {
  ChartSurfaceHandle,
  ChartSurfaceLinkedTimeRange,
  ChartSurfaceVisibleRange,
} from "../chart-adapter/useChartSurfaceRuntime.js";
import type { ViewportController, ViewportLiveTail } from "../chart-adapter/viewportController.js";
import type {
  AxisTime,
  DisplayRow,
  DisplaySourceTimeIndex,
  KagiProjectionOptions,
  LineBreakProjectionOptions,
  PointFigureProjectionOptions,
  RenkoProjectionOptions,
  SourceBar,
  SurfaceViewportSnapshot,
} from "../features/chart-representation/chartRepresentationTypes.js";
import type { VisibleRangeSnapshot as SavedVisibleRangeSnapshot } from "../features/chart-session/chartSessionTypes.js";
import DrawingObjectList from "../features/drawings/DrawingObjectList.js";
import type { DrawingEngineApi, DrawingEngineHostProps } from "../features/drawings/DrawingEngineHost.js";
import type {
  DrawingExportLease,
  DrawingExportPrepareOptions,
  DrawingStylePatch,
} from "../features/drawings/drawingInteractionController.js";
import type { SelectedDrawingMeta } from "../features/drawings/drawingSelectionController.js";
import { trackDrawingKeyboardOwner } from "../features/drawings/drawingKeyboardOwnership.js";
import type { DrawingToolId, FibonacciLevel } from "../features/drawings/drawingTypes.js";
import type { IndicatorSubPane } from "../features/indicators/indicatorPaneProjection.js";
import type {
  IndicatorBarColor,
  IndicatorBgColor,
  IndicatorFill,
  IndicatorHLine,
  IndicatorLine,
  IndicatorMarker,
} from "../features/indicators/indicatorTypes.js";
import type { ChartDataCommitMeta } from "../features/market-data/useChartDataRuntime.js";
import type { LoadMoreLeft } from "../features/market-data/useChartLoadMoreLeft.js";
import { TransferredViewportHistory } from "./transferredViewportHistory";
import type { KlineBar } from "../features/market-data/marketDataTypes.js";
import type { BackendSyntheticSource } from "../features/market-data/synthetic/syntheticSeries.js";
import type { SeriesWindowView } from "../features/market-data/window/seriesWindowView.js";
import type { PriceBoxSizeMode } from "../features/settings/chartAppearanceSettings.js";
import type { MainChartType } from "../shared/mainChartTypes.js";
import type { IntervalString } from "../utils/intervals.js";

export interface SingleChartPanesProps {
  /** A cell header can own drawing controls outside the plot. Standalone charts retain the overlay. */
  drawingControlsHost?: HTMLElement | null;
  suspended?: boolean;
  displayScheduler?: ChartDisplayScheduler;
  seriesStore?: SeriesWindowView | null;
  backendSyntheticSource?: BackendSyntheticSource | null;
  contractVolume?: boolean;
  sessionBased?: boolean;
  symbol: string;
  drawingKeyBase?: string;
  drawingsEnabled?: boolean;
  drawingsHidden?: boolean;
  drawingReadOnly?: boolean;
  drawingDocumentGeneration?: number;
  paneLayoutScope?: string | null;
  interval: IntervalString;
  loading?: boolean;
  indicatorStatusText?: string | null;
  onCrosshairMove?: ((value: MainSeriesCrosshairValue | null) => void) | null;
  /** A click on the main pane (not on a marker): the clicked bar's time and the price under the pointer. */
  onChartPointClick?: ((point: { time: ChartTime; price: number }) => void) | null;
  onNeedMoreLeft?: LoadMoreLeft | null;
  onNeedMoreRight?: (() => Promise<boolean>) | null;
  onRestoreLatestWindow?: (() => Promise<boolean>) | null;
  canLoadMoreLeft?: boolean;
  canLoadMoreRight?: boolean;
  canRestoreLatestWindow?: boolean;
  rightWindowTruncated?: boolean;
  axisQuote?: AxisQuote | null;
  datasetKey: string;
  upColor: string;
  downColor: string;
  chartType?: MainChartType;
  renkoBoxSizeMode?: PriceBoxSizeMode;
  renkoAtrLength?: number;
  renkoBoxSize?: number;
  pointFigureBoxSizeMode?: PriceBoxSizeMode;
  pointFigureAtrLength?: number;
  pointFigureBoxSize?: number;
  pointFigureReversalAmount?: number;
  kagiReversalMode?: PriceBoxSizeMode;
  kagiAtrLength?: number;
  kagiReversalAmount?: number;
  lineBreakNumberOfLines?: number;
  theme: string;
  inheritApplicationTheme?: boolean;
  customBg: string;
  timezone?: string;
  timeFormatter?: ((timeSeconds: number) => string) | undefined;
  tickMarkFormatter?: ((timeSeconds: number, tickMarkType: TickMarkType) => string) | undefined;
  tickMarkMaxCharacterLength?: number | undefined;
  savedVisibleRange?: SavedVisibleRangeSnapshot | null;
  datasetViewportTransfer?: SurfaceViewportSnapshot | null;
  onDatasetViewportTransferSettled?: ((
    transfer: SurfaceViewportSnapshot,
    outcome: "applied" | "interrupted" | "superseded",
  ) => void) | null;
  followLatest?: boolean;
  latestBarPosition?: number;
  dataMeta?: ChartDataCommitMeta | null;
  onViewportRangeChange?: ((range: ChartSurfaceVisibleRange) => void) | null;
  onUserViewportRangeChange?: ((range: ChartSurfaceVisibleRange) => void) | null;
  onVisibleRangeChange?: ((range: ChartSurfaceVisibleRange) => void) | null;
  drawingTool?: DrawingToolId | null;
  onDrawingToolChange?: ((tool: DrawingToolId | null) => void) | null;
  onDrawingInteractionReadyChange?: ((ready: boolean) => void) | null;
  penColor?: string;
  penSize?: number;
  textFontSize?: number;
  textBold?: boolean;
  textItalic?: boolean;
  fibLevels?: FibonacciLevel[] | null;
  fibInverted?: boolean;
  positionSize?: number;
  drawingSnapEnabled?: boolean;
  drawingContinuousEnabled?: boolean;
  drawingAutoSelectEnabled?: boolean;
  onSelectedDrawingChange?: ((drawing: SelectedDrawingMeta | null) => void) | null;
  mainOverlayLines?: IndicatorLine[];
  indicatorColorPreview?: IndicatorColorPreviewSource | undefined;
  indicatorLayout?: IndicatorLayoutPort | undefined;
  savedIndicatorLayout?: PaneArrangement | undefined;
  onIndicatorLayoutChange?: ((action: { kind: "layout"; layout: PaneArrangement }) => void) | undefined;
  studyOverlays?: IndicatorDefinition[] | undefined;
  footprintFeed?: FootprintFeed | undefined;
  subPanes?: IndicatorSubPane[];
  indicatorMarkers?: IndicatorMarker[];
  externalMarkerSource?: ExternalMarkerSource | null;
  externalPriceLineSource?: ExternalPriceLineSource | null;
  pluginChartLayerSource?: ChartLayerSource | null;
  indicatorFills?: IndicatorFill[];
  indicatorHlines?: IndicatorHLine[];
  indicatorBgcolors?: IndicatorBgColor[];
  indicatorDrawings?: IndicatorDrawing[] | undefined;
  indicatorBarcolors?: IndicatorBarColor[];
  onRemoveSubPane?: ((pane: IndicatorSubPane) => void) | null;
  invertScale?: boolean;
  onInvertScaleChange?: ((value: boolean) => void) | null;
  priceScaleMode?: number;
  onPriceScaleModeChange?: ((mode: number) => void) | null;
  /** Live pages only: offers "Add alert" at the pointed price. */
  onAddAlertAtPrice?: ((price: number) => void) | null;
}

type AdapterChart = Parameters<typeof createMainSeries>[0];
type ChartCrosshairParam = Parameters<Parameters<AdapterChart["subscribeCrosshairMove"]>[0]>[0];
type ChartClickParam = Parameters<Parameters<AdapterChart["subscribeClick"]>[0]>[0];

type LinkedCrosshairRenderState = {
  axisKey: string | null;
  axisTime: AxisTime | null;
  chart: AdapterChart;
  price: number | null;
  sourceTime: number | null;
};
type VisibleLogicalRange = Parameters<
  Parameters<ReturnType<AdapterChart["timeScale"]>["subscribeVisibleLogicalRangeChange"]>[0]
>[0];
type FutureTimeAxisSeries = ReturnType<typeof createFutureTimeAxisSeries>;
type ProjectionSettings = RenkoProjectionOptions
  & PointFigureProjectionOptions
  & KagiProjectionOptions
  & LineBreakProjectionOptions;
type DrawingEngineHostComponent = ComponentType<DrawingEngineHostProps>;
type TimerHandle = ReturnType<typeof setTimeout>;
type FutureAxisPlan = Omit<FutureTimeAxisPlan, "key"> & { key: string | null };

interface LookupMap<TKey, TValue> {
  get(key: TKey): TValue | null;
  has(key: TKey): boolean;
}

interface IndicatorSeriesEntry {
  nativePrimitive?: PineScenePrimitive;
  createdAtMs: number;
  drawingIdentity: number;
  key: string;
  paneId: string;
  paneIndex: number;
  series: IndicatorSeriesHandle;
  lineConfig: AdapterIndicatorLine;
  optionsKey: string;
  data: NormalizedIndicatorSeriesEntry[];
}

interface PaneRenderState {
  markerTargetRef: Parameters<typeof renderMarkers>[0]["markerTargetRef"];
  markerStateRef: Parameters<typeof renderMarkers>[0]["markerStateRef"];
  hlinesRef: Parameters<typeof renderHlines>[0]["hlinesRef"];
  hlinesStateRef: Parameters<typeof renderHlines>[0]["hlinesStateRef"];
  fillSeriesRef: Parameters<typeof renderFillSeries>[0]["fillSeriesRef"];
  fillSeriesStateRef: Parameters<typeof renderFillSeries>[0]["fillSeriesStateRef"];
  bgcolorPrimitiveRef: Parameters<typeof renderBgcolors>[0]["bgcolorPrimitiveRef"];
  bgcolorStateRef: Parameters<typeof renderBgcolors>[0]["bgcolorStateRef"];
}

// A workspace can retain its unsubscribe handle across a chart replacement.
// Keep that handle outside the component's closure and its old series/DOM refs.
function subscribeSurfaceListener<T>(listeners: Set<T>, listener: T): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

interface ProjectionStoreWithConfiguration extends ProjectionStore {
  configurationKey: string;
}

type ProjectionCoordinateSnapshot = ReturnType<ProjectionStore["drawingCoordinateSnapshot"]>;

interface ProjectionSnapshotOwner {
  coordinateKey: string;
  drawingProjectionConfig: string | null;
  rawSnapshot: ProjectionCoordinateSnapshot | null;
  snapshot: ProjectionCoordinateSnapshot | null;
  sourceInterval: IntervalString;
  sourceIntervalSeconds: number | null;
}

interface ProjectionRenderContext {
  downColor: string;
  indicatorBarColorMap: ReadonlyMap<ChartTime, string>;
  upColor: string;
}

interface ActiveSurfaceOwner {
  chart: AdapterChart | null;
  datasetKey: string | null;
  sourceInterval: IntervalString | null;
  paneHeightStorageKey: string | null;
  surfaceConfigKey: string | null;
}

interface ChartPointerGestureState {
  kind: "mouse" | "touch" | null;
  mainPanePlotStart: boolean;
  maxHorizontalMovementPx: number;
  maxVerticalMovementPx: number;
  startClientX: number;
  startClientY: number;
  touchIdentifier: number | null;
}

interface AuxiliaryDisplayState {
  datasetKey: string | null;
  rows: DisplayRow[];
  surfaceConfigKey: string | null;
}

const LEFT_EDGE_TRIGGER_BARS = 15;
const HISTORY_WHEEL_GESTURE_IDLE_MS = 160;
const VISIBLE_RANGE_SAVE_DEBOUNCE_MS = 500;
/** Frames to wait for the chart to draw a restored zoom at its final width. */
const SAVED_FIT_CHECK_FRAMES = 6;
// v1 layouts may contain 30px panes produced by sequential setHeight replay.
// Keep the corrected ratio-based layout isolated from those polluted values.
const SINGLE_PANE_HEIGHT_KEY_PREFIX = "single-v2:";
const EMPTY_DERIVED_AUXILIARY_INDEX = buildDisplaySourceTimeIndex([]);
const EMPTY_INDICATOR_BAR_COLOR_MAP = buildIndicatorBarColorMap([]);
interface DrawingPaneSurface {
  readonly paneId: string;
  readonly paneIndex: number;
  readonly drawingKey: string;
  readonly coordinateKey: string;
  readonly hasData: boolean;
  readonly interactionKey: string;
  readonly series: MainSeriesHandle;
  readonly seriesGeneration: number;
}

interface DrawingPresenceState {
  readonly error: Error | null;
  readonly present: boolean;
}

function rowsFromStore(store: SeriesWindowView | null | undefined): KlineBar[] {
  return store?.snapshot?.() || [];
}

function lastDisplayTime(rows: readonly DisplayRow[]): number | null {
  const time = rows[rows.length - 1]?.time;
  return typeof time === "number" && Number.isFinite(time) ? time : null;
}

interface CommitLiveTail {
  readonly tail: ViewportLiveTail;
  readonly lastTime: number | null;
}

/**
 * The session view is a fit to a window too short to fill the pane at the
 * chart's default spacing (#572: a fresh profile's first window can be the
 * five-bar latest request). Until the user moves the view, more rows refit
 * it, and its spacing is not saved.
 */
interface ProvisionalFit {
  readonly datasetKey: string | null;
  readonly bars: number;
}

/** A restored saved spacing that may be a 1.0.0 few-bar fit, checked once drawn. */
interface SavedFitCheck {
  readonly datasetKey: string | null;
  readonly barSpacing: number;
}

function latestFiniteSourceTime(rows: readonly SourceBar[] | null | undefined): number | null {
  if (!rows) return null;
  for (let index = rows.length - 1; index >= 0; index -= 1) {
    const time = rows[index]?.time;
    if (typeof time === "number" && Number.isFinite(time)) return time;
  }
  return null;
}

function buildSyntheticChartNotice(
  chartType: MainChartType,
  settings: ProjectionSettings = {},
  locale: LocaleId,
): { title: string; detail: string } {
  if (chartType === "point-and-figure") {
    const size = settings.mode === "traditional"
      ? t("chart.fixedBox", { size: String(settings.boxSize ?? "") }, locale)
      : t("chart.atrSize", { length: String(settings.atrLength ?? "") }, locale);
    return {
      title: "Point & Figure · Close",
      detail: t("chart.pnfDetail", {
        size,
        amount: String(settings.reversalAmount ?? ""),
      }, locale),
    };
  }
  if (chartType === "kagi") {
    const size = settings.mode === "traditional"
      ? t("chart.fixedReversal", { amount: String(settings.reversalAmount ?? "") }, locale)
      : t("chart.atrSize", { length: String(settings.atrLength ?? "") }, locale);
    return {
      title: "Kagi · Close",
      detail: t("chart.kagiDetail", { size }, locale),
    };
  }
  if (chartType === "line-break") {
    return {
      title: "Line Break · Close",
      detail: t("chart.lineBreakDetail", {
        count: String(settings.numberOfLines ?? ""),
      }, locale),
    };
  }
  const size = settings.mode === "traditional"
    ? t("chart.fixedBrick", { size: String(settings.boxSize ?? "") }, locale)
    : t("chart.atrSize", { length: String(settings.atrLength ?? "") }, locale);
  return { title: "Renko · Close", detail: size };
}

function syncSourceDataRefsFromStore({
  store,
  rowsRef,
  rowMapRef,
  rowIndexMapRef,
}: {
  store: SeriesWindowView | null;
  rowsRef: MutableRefObject<KlineBar[]>;
  rowMapRef: MutableRefObject<LookupMap<number, KlineBar>>;
  rowIndexMapRef: MutableRefObject<LookupMap<number, number>>;
}): void {
  const rows = rowsFromStore(store);
  rowsRef.current = rows;
  rowMapRef.current = {
    get: (time) => store?.getByTime?.(time) || null,
    has: (time) => Boolean(store?.hasTime?.(time)),
  };
  rowIndexMapRef.current = {
    get: (time) => store?.indexOfTime?.(time) ?? -1,
    has: (time) => (store?.indexOfTime?.(time) ?? -1) >= 0,
  };
}

function syncDisplayDataRefsFromProjection({
  store,
  rowsRef,
  rowMapRef,
  rowIndexMapRef,
}: {
  store: ProjectionStoreWithConfiguration;
  rowsRef: MutableRefObject<DisplayRow[]>;
  rowMapRef: MutableRefObject<LookupMap<AxisTime, DisplayRow>>;
  rowIndexMapRef: MutableRefObject<LookupMap<AxisTime, number>>;
}): void {
  const rows = store?.displaySnapshot?.() || [];
  rowsRef.current = rows;
  rowMapRef.current = {
    get: (time) => store?.getDisplayByTime?.(time) || null,
    has: (time) => Boolean(store?.getDisplayByTime?.(time)),
  };
  rowIndexMapRef.current = {
    get: (time) => store?.indexOfDisplayTime?.(time) ?? -1,
    has: (time) => (store?.indexOfDisplayTime?.(time) ?? -1) >= 0,
  };
}



function captureSurfaceViewport(chart: AdapterChart | null, {
  axisMode,
  datasetKey,
  displayRows,
  surfaceConfigKey,
  sourceInterval,
  axisCarrierRows,
}: {
  axisMode?: string | null;
  datasetKey?: string | null;
  displayRows?: readonly DisplayRow[];
  surfaceConfigKey?: string | null;
  sourceInterval?: unknown;
  axisCarrierRows?: readonly { time?: unknown }[] | undefined;
} = {}): SurfaceViewportSnapshot | null {
  try {
    const timeScale = chart?.timeScale?.();
    const time = timeScale?.getVisibleRange?.();
    const logical = timeScale?.getVisibleLogicalRange?.();
    const barSpacing = timeScale?.options?.().barSpacing;
    const from = sourceTimeFromAxisTime(time?.from);
    const to = sourceTimeFromAxisTime(time?.to);
    const axisSourceRange = from != null && to != null
      ? (from <= to ? { from, to } : { from: to, to: from })
      : null;
    const sourceRange = sourceRangeFromLogicalRows(displayRows ?? [], logical, sourceInterval, axisCarrierRows)
      ?? axisSourceRange;
    return buildSurfaceViewportSnapshot({
      sourceRange,
      ...(axisMode === undefined ? {} : { axisMode }),
      ...(barSpacing === undefined ? {} : { barSpacing }),
      ...(datasetKey === undefined ? {} : { datasetKey }),
      ...(displayRows === undefined ? {} : { displayRows }),
      ...(logical === undefined ? {} : { logicalRange: logical }),
      ...(surfaceConfigKey === undefined ? {} : { surfaceConfigKey }),
    });
  } catch {
    return null;
  }
}

function restoreSurfaceViewport(
  viewportController: ViewportController | null,
  displayRows: readonly DisplayRow[],
  transfer: SurfaceViewportSnapshot | null,
  {
  axisMode,
  datasetKey,
  sourceInterval,
  surfaceConfigKey,
  axisCarrierRows,
  }: {
    axisMode?: string | null;
    datasetKey?: string | null;
    sourceInterval?: IntervalString | null;
    surfaceConfigKey?: string | null;
    axisCarrierRows?: readonly { time?: unknown }[] | undefined;
  } = {},
): boolean {
  if (!viewportController || !transfer) return false;
  if (transfer.transferredFromDatasetKey !== undefined && axisMode === "time" && displayRows.length < 2) return false;
  const plan = planSurfaceViewportRestore(displayRows, transfer, {
    axisMode,
    datasetKey,
    sourceInterval,
    surfaceConfigKey,
    axisCarrierRows,
  });
  if (!plan) return false;
  recordPerfEvent("chart.viewport.restore", {
    transferred: transfer.transferredFromDatasetKey !== undefined,
    logicalSpan: plan.logicalRange ? plan.logicalRange.to - plan.logicalRange.from : null,
    sourceSpan: transfer.sourceRange ? transfer.sourceRange.to - transfer.sourceRange.from : null,
    sameSurface: plan.sameSurface,
  });
  return viewportController.restoreProjectionRange(plan.logicalRange, {
    barSpacing: plan.barSpacing,
    // A dataset transfer is an explicit ownership hand-off. Applying it
    // immediately avoids leaving the transfer pending behind the controller's
    // short post-drag interaction lock.
    immediate: true,
    freezeOnNewBars: transfer.transferredFromDatasetKey !== undefined,
  });
}

function getPaneRenderState(
  mapRef: MutableRefObject<Map<string, PaneRenderState>>,
  paneId: string,
): PaneRenderState {
  const current = mapRef.current.get(paneId);
  if (current) return current;
  const created: PaneRenderState = {
    markerTargetRef: { current: null },
    markerStateRef: { current: { target: null, state: "empty" } },
    hlinesRef: { current: [] },
    hlinesStateRef: { current: { target: null, signature: "unknown" } },
    fillSeriesRef: { current: [] },
    fillSeriesStateRef: {
      current: {
        chart: null,
        paneIndex: null,
        signature: "unknown",
        structureSignature: "unknown",
      },
    },
    bgcolorPrimitiveRef: { current: null },
    bgcolorStateRef: { current: { pane: null, signature: "unknown" } },
  };
  mapRef.current.set(paneId, created);
  return created;
}

const EMPTY_FILL_RENDER_PAYLOAD = {
  entries: [],
  matchedFillCount: 0,
  pointCount: 0,
  signature: "empty",
  structureSignature: "empty",
};

function clearPaneAuxiliaryRenderState(
  chart: AdapterChart,
  paneId: string,
  state: PaneRenderState,
): void {
  renderBgcolors({
    chart,
    pane: null,
    indicatorBgcolors: [],
    bgcolorPrimitiveRef: state.bgcolorPrimitiveRef,
    bgcolorStateRef: state.bgcolorStateRef,
    paneId,
    recordPerfEvent,
  });
  renderMarkers({
    targetSeries: null,
    indicatorMarkers: [],
    markerTargetRef: state.markerTargetRef,
    markerStateRef: state.markerStateRef,
    paneId,
    recordPerfEvent,
  });
  renderHlines({
    series: null,
    indicatorHlines: [],
    hlinesRef: state.hlinesRef,
    hlinesStateRef: state.hlinesStateRef,
    paneId,
    recordPerfEvent,
  });
  renderFillSeries({
    chart,
    fillPayload: EMPTY_FILL_RENDER_PAYLOAD,
    fillSeriesRef: state.fillSeriesRef,
    fillSeriesStateRef: state.fillSeriesStateRef,
    paneId,
    paneIndex: 0,
    definitionsCount: 0,
    recordPerfEvent,
  });
}

function clearAuxiliaryChartState({
  chart,
  indicatorSeriesRef,
  paneRenderStateRef,
  prevIndicatorKeyRef,
  reason,
  retainPaneCount = 1,
}: {
  chart: AdapterChart | null;
  indicatorSeriesRef: MutableRefObject<IndicatorSeriesEntry[]>;
  paneRenderStateRef: MutableRefObject<Map<string, PaneRenderState>>;
  prevIndicatorKeyRef: MutableRefObject<string>;
  reason: string;
  retainPaneCount?: number;
}): void {
  if (chart) {
    for (const [paneId, state] of paneRenderStateRef.current) {
      clearPaneAuxiliaryRenderState(chart, paneId, state);
    }
  }
  paneRenderStateRef.current = new Map();

  const removedSeriesCount = chart
    ? removeSeriesEntries(chart, indicatorSeriesRef.current)
    : 0;
  if (chart) trimPanes(chart, retainPaneCount);
  indicatorSeriesRef.current = [];
  prevIndicatorKeyRef.current = "";
  if (removedSeriesCount > 0) {
    recordPerfEvent("chart.indicatorSeries.remove", {
      paneId: "single-chart",
      reason,
      series: removedSeriesCount,
    });
  }
}

const SingleChartPanes = forwardRef<ChartSurfaceHandle, SingleChartPanesProps>(function SingleChartPanes({
  suspended = false,
  displayScheduler,
  seriesStore = null,
  backendSyntheticSource = null,
  contractVolume = false,
  sessionBased = false,
  symbol,
  drawingKeyBase = "",
  drawingsEnabled = true,
  drawingsHidden,
  drawingReadOnly = false,
  drawingControlsHost = null,
  drawingDocumentGeneration = 0,
  paneLayoutScope = null,
  interval,
  loading = false,
  indicatorStatusText = null,
  onCrosshairMove,
  onChartPointClick = null,
  onNeedMoreLeft,
  onNeedMoreRight = null,
  onRestoreLatestWindow = null,
  canLoadMoreLeft = true,
  canLoadMoreRight,
  canRestoreLatestWindow = true,
  rightWindowTruncated,
  axisQuote = null,
  datasetKey,
  upColor: savedUpColor,
  downColor: savedDownColor,
  chartType = "candlestick",
  renkoBoxSizeMode = "atr",
  renkoAtrLength = 14,
  renkoBoxSize = 1,
  pointFigureBoxSizeMode = "atr",
  pointFigureAtrLength = 14,
  pointFigureBoxSize = 1,
  pointFigureReversalAmount = 3,
  kagiReversalMode = "atr",
  kagiAtrLength = 14,
  kagiReversalAmount = 1,
  lineBreakNumberOfLines = 3,
  theme,
  inheritApplicationTheme = true,
  customBg,
  timezone = "Local",
  timeFormatter,
  tickMarkFormatter,
  tickMarkMaxCharacterLength,
  savedVisibleRange = null,
  datasetViewportTransfer = null,
  onDatasetViewportTransferSettled = null,
  followLatest = false,
  latestBarPosition = 0.5,
  dataMeta = null,
  onViewportRangeChange = null,
  onUserViewportRangeChange = null,
  onVisibleRangeChange = null,
  drawingTool = null,
  onDrawingToolChange,
  onDrawingInteractionReadyChange,
  penColor = "#f59e0b",
  penSize = 2,
  textFontSize = 14,
  textBold = false,
  textItalic = false,
  fibLevels = null,
  fibInverted = false,
  positionSize = 1000,
  drawingSnapEnabled = true,
  drawingContinuousEnabled = false,
  drawingAutoSelectEnabled = false,
  onSelectedDrawingChange,
  mainOverlayLines = resolveStableOptionalChartCollection<IndicatorLine>(),
  indicatorColorPreview,
  indicatorLayout,
  savedIndicatorLayout,
  onIndicatorLayoutChange,
  studyOverlays,
  footprintFeed,
  subPanes = resolveStableOptionalChartCollection<IndicatorSubPane>(),
  indicatorMarkers = resolveStableOptionalChartCollection<IndicatorMarker>(),
  externalMarkerSource = null,
  externalPriceLineSource = null,
  pluginChartLayerSource = null,
  indicatorFills = resolveStableOptionalChartCollection<IndicatorFill>(),
  indicatorHlines = resolveStableOptionalChartCollection<IndicatorHLine>(),
  indicatorBgcolors = resolveStableOptionalChartCollection<IndicatorBgColor>(),
  indicatorDrawings = resolveStableOptionalChartCollection<IndicatorDrawing>(),
  indicatorBarcolors = resolveStableOptionalChartCollection<IndicatorBarColor>(),
  onRemoveSubPane = null,
  invertScale = false,
  onInvertScaleChange,
  priceScaleMode = 0,
  onPriceScaleModeChange,
  onAddAlertAtPrice = null,
}: SingleChartPanesProps, ref) {
  // The default up/down pair is drawn one step deeper on a light background; chosen colours pass through.
  const { upColor, downColor } = marketColorsForScheme(
    { upColor: savedUpColor, downColor: savedDownColor },
    paneColorScheme({ theme, customBg, inheritApplicationTheme }),
  );
  const sourceDisplaySubscription = useChartDisplaySubscription(seriesStore, suspended, displayScheduler);
  const extensionTheme = useSyncExternalStore(subscribeExtensions, () => getExtensionState().theme, () => null);
  const locale = useLocale();
  const drawingFontMetricRevision = useDrawingFontMetricRevision();
  const wrapperRef = useRef<HTMLDivElement | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
  useLayoutEffect(() => {
    const container = containerRef.current;
    const surface = container?.closest<HTMLElement>("[data-chart-cell-id]") ?? wrapperRef.current;
    if (container && surface) return trackDrawingKeyboardOwner(container, surface);
  }, []);
  const cursorOverlayRef = useRef<HTMLDivElement | null>(null);
  const cursorOverlayGeometryCache = useMemo(
    () => createCursorOverlayGeometryCache(),
    [],
  );
  const chartRef = useRef<AdapterChart | null>(null);
  const viewportControllerRef = useRef<ViewportController | null>(null);
  const mainSeriesRef = useRef<MainSeriesHandle | null>(null);
  const futureTimeAxisSeriesRef = useRef<FutureTimeAxisSeries | null>(null);
  const futureTimeAxisDataRef = useRef<NonNullable<FutureTimeAxisPlan["data"]>>([]);
  const futureTimeAxisPlanKeyRef = useRef<string | null>(null);
  const futureTimeAxisPointCountRef = useRef(FUTURE_TIME_AXIS_INITIAL_POINTS);
  const futureTimeAxisCoverageFrameRef = useRef<number | null>(null);
  const futureTimeAxisCoveragePendingRef = useRef(false);
  const isChartPointerActiveRef = useRef(false);
  const chartPointerLogicalRangeChangedRef = useRef(false);
  const chartPointerGestureRef = useRef<ChartPointerGestureState>({
    kind: null,
    mainPanePlotStart: false,
    maxHorizontalMovementPx: 0,
    maxVerticalMovementPx: 0,
    startClientX: 0,
    startClientY: 0,
    touchIdentifier: null,
  });
  const indicatorSeriesRef = useRef<IndicatorSeriesEntry[]>([]);
  const nextDrawingPaneAnchorIdentityRef = useRef(1);
  const panePlaceholderSeriesRef = useRef<PanePlaceholderState>({ chart: null, seriesByPane: new Map() });
  const paneRenderStateRef = useRef<Map<string, PaneRenderState>>(new Map());
  const sourceRowsRef = useRef<KlineBar[]>([]);
  const sourceRowMapRef = useRef<LookupMap<number, KlineBar>>(new Map());
  const sourceRowIndexMapRef = useRef<LookupMap<number, number>>(new Map());
  const displayRowsRef = useRef<DisplayRow[]>([]);
  const displayRowMapRef = useRef<LookupMap<AxisTime, DisplayRow>>(new Map());
  const displayRowIndexMapRef = useRef<LookupMap<AxisTime, number>>(new Map());
  const renderedMainSeriesDataRef = useRef<ChartSeriesInputRow[] | null>([]);
  const renderedMainSeriesGenerationRef = useRef(0);
  const projectionStoreRef = useRef<ProjectionStoreWithConfiguration | null>(null);
  const drawingProjectionSnapshotOwnerRef = useRef<ProjectionSnapshotOwner>({
    coordinateKey: "",
    drawingProjectionConfig: null,
    rawSnapshot: null,
    snapshot: null,
    sourceInterval: interval,
    sourceIntervalSeconds: parseIntervalSeconds(interval),
  });
  const drawingFrameSnapshotFactoriesRef = useRef<Map<
    string,
    ReturnType<typeof createDrawingFrameSnapshotFactory>
  >>(new Map());
  const drawingCoordinateKeyRef = useRef("");
  const drawingThemeKeyRef = useRef("");
  const drawingThemePaletteRef = useRef({ upColor, downColor });
  const drawingPriceProjectionKeyRef = useRef("");
  const projectionGenerationRef = useRef(0);
  // Unlike renderedMainSeriesGenerationRef, this token advances only after a
  // projection write has actually succeeded. Interval-transition fencing must
  // never treat a failed setData recovery as ownership of the target dataset.
  const committedProjectionGenerationRef = useRef(0);
  const paintedSourceRef = useRef<{
    store: SeriesWindowView; version: number; datasetKey: string;
  } | null>(null);
  const projectionRenderContextRef = useRef<ProjectionRenderContext | null>(null);
  const mainSeriesTypeRef = useRef<MainChartType | null>(null);
  const mainSeriesReferenceRef = useRef<{ series: MainSeriesHandle | null; signature: string }>({ series: null, signature: "" });
  const mainSeriesReferenceTrackerRef = useRef<MainSeriesReferenceTracker | null>(null);
  const mainSeriesPriceFormatTrackerRef = useRef<MainSeriesPriceFormatTracker | null>(null);
  if (!mainSeriesPriceFormatTrackerRef.current) {
    mainSeriesPriceFormatTrackerRef.current = new MainSeriesPriceFormatTracker();
  }
  if (!mainSeriesReferenceTrackerRef.current) {
    mainSeriesReferenceTrackerRef.current = new MainSeriesReferenceTracker();
  }
  const requestedChartTypeRef = useRef(normalizeMainChartType(chartType));
  useSyncExternalStore(drawingDocumentSessionRegistry.subscribeScopeLoads,
    drawingDocumentSessionRegistry.getScopeRevision, drawingDocumentSessionRegistry.getScopeRevision);
  const requestedProjectionSettingsRef = useRef<ProjectionSettings | null>(null);
  const pendingSurfaceViewportRef = useRef<SurfaceViewportSnapshot | null>(null);
  const datasetViewportTransferRef = useRef<SurfaceViewportSnapshot | null>(datasetViewportTransfer);
  const pendingDatasetViewportTransferRequestRef = useRef<SurfaceViewportSnapshot | null>(null);
  const boundSurfaceViewportAnchorRef = useRef<SurfaceViewportSnapshot | null>(null);
  // Live startup owns a market-tail anchor until navigation takes over. An
  // ordinal indicator commit can rebase the shared axis after main setData.
  const liveSessionViewportRef = useRef<SavedVisibleRangeSnapshot | null>(null);
  const onDatasetViewportTransferSettledRef = useRef(onDatasetViewportTransferSettled);
  const followLatestRef = useRef(followLatest);
  const latestBarPositionRef = useRef(latestBarPosition);
  // Replay public labels settle asynchronously. Formatter identity belongs to
  // the in-place appearance update below, not to the chart surface lifetime.
  const timeFormatterRef = useRef(timeFormatter);
  const tickMarkFormatterRef = useRef(tickMarkFormatter);
  const tickMarkMaxCharacterLengthRef = useRef(tickMarkMaxCharacterLength);
  const surfaceViewportCacheRef = useRef<Map<string, SurfaceViewportSnapshot>>(new Map());
  const activeSurfaceOwnerRef = useRef<ActiveSurfaceOwner>({
    chart: null,
    datasetKey: null,
    sourceInterval: null,
    paneHeightStorageKey: null,
    surfaceConfigKey: null,
  });
  const surfaceAxisModeRef = useRef<string>("time");
  const drawingSourceTimeHorizonRef = useRef<number | null>(null);
  const drawingSourceIntervalRef = useRef(interval);
  const drawingSourceIntervalSecondsRef = useRef(parseIntervalSeconds(interval));
  const seriesStoreRef = useRef<SeriesWindowView | null>(seriesStore);
  const prevIndicatorKeyRef = useRef("");
  const intervalRef = useRef(interval);
  const appliedAppearanceIntervalRef = useRef(interval);
  const isSyncingRef = useRef(false);
  const linkedCrosshairRenderStateRef = useRef<LinkedCrosshairRenderState | null>(null);
  const isRestoringViewportRef = useRef(false);
  const userInteractedRef = useRef(false);
  const followLatestDisabledRef = useRef(false);
  const transferredHistoryRef = useRef<TransferredViewportHistory | null>(null);
  const transferredHistoryFrameRef = useRef<number | null>(null);
  const hasRestoredRangeRef = useRef(false);
  const lastViewportRestoreSourceRef = useRef<string | null>(null);
  const provisionalFitRef = useRef<ProvisionalFit | null>(null);
  const savedFitCheckRef = useRef<SavedFitCheck | null>(null);
  const visibleRangeSaveTimerRef = useRef<TimerHandle | null>(null);
  const activeSubPaneCountRef = useRef(0);
  const activeSubPanesRef = useRef<IndicatorSubPane[]>(subPanes);
  const activePaneIdsRef = useRef<string[]>(["main", ...subPanes.map((pane) => pane.id)]);
  const hoveredPaneIdRef = useRef<string | null>(null);
  const panePointerLayoutRef = useRef<PanePointerLayout | null>(null);
  const materializedMainPaneIndexRef = useRef(0);
  const paneHeightStorageKeyRef = useRef<string | null>(null);
  const expandedPaneHeightsRef = useRef<Map<string, number>>(new Map());
  const paneLayoutControlledRef = useRef(false);
  const explicitSubPaneRemovalRef = useRef<{
    base: string | null;
    ids: Set<string>;
  }>({ base: null, ids: new Set() });
  const onNeedMoreLeftRef = useRef(onNeedMoreLeft);
  const onNeedMoreRightRef = useRef(onNeedMoreRight);
  const onRestoreLatestWindowRef = useRef(onRestoreLatestWindow);
  const canLoadMoreLeftRef = useRef(canLoadMoreLeft);
  const canLoadMoreRightRef = useRef(canLoadMoreRight ?? canRestoreLatestWindow);
  const canRestoreLatestWindowRef = useRef(canRestoreLatestWindow);
  const rightWindowTruncatedRef = useRef(rightWindowTruncated);
  // The latest bar is loaded but scrolled out of view: offer a jump back to it.
  const scrolledAwayFromLatestRef = useRef(false);
  const [scrolledAwayFromLatest, setScrolledAwayFromLatest] = useState(false);
  const refreshScrolledAwayFromLatest = useCallback((range?: VisibleLogicalRange) => {
    const away = viewportControllerRef.current?.isScrolledAwayFromLatest(range) ?? false;
    if (away !== scrolledAwayFromLatestRef.current) {
      scrolledAwayFromLatestRef.current = away;
      setScrolledAwayFromLatest(away);
    }
  }, []);
  const loadingRef = useRef(loading);
  const leftHistoryDemandDatasetRef = useRef<string | null>(null);
  const leftHistoryInteractionGenerationRef = useRef(0);
  const leftHistoryConsumedGenerationRef = useRef(0);
  const leftHistoryFlushFrameRef = useRef<number | null>(null);
  const historyWheelGestureActiveRef = useRef(false);
  const historyWheelGestureTimerRef = useRef<TimerHandle | null>(null);
  const viewportLinkWheelGestureActiveRef = useRef(false);
  const viewportLinkWheelGestureTimerRef = useRef<TimerHandle | null>(null);
  const rightWindowRestoreRef = useRef<{
    datasetKey: string;
    promise: Promise<boolean>;
  } | null>(null);
  const latestWindowScrollGateRef = useRef(createProjectionCommitGate<SeriesWindowView>());
  const explicitLatestWindowRestoreRef = useRef<Promise<boolean> | null>(null);
  const datasetKeyRef = useRef(datasetKey);
  const surfaceConfigKeyRef = useRef<string | null>(null);
  const drawingProjectionConfigRef = useRef<string | null>(null);
  const onViewportRangeChangeRef = useRef(onViewportRangeChange);
  const onUserViewportRangeChangeRef = useRef(onUserViewportRangeChange);
  const onVisibleRangeChangeRef = useRef(onVisibleRangeChange);
  const drawingApiRef = useRef<DrawingEngineApi | null>(null);
  const [drawingObjectApis, setDrawingObjectApis] = useState<ReadonlyMap<string, DrawingEngineApi>>(new Map());
  const drawingApisByPaneRef = useRef<Map<string, DrawingEngineApi>>(new Map());
  const drawingPublicationUnsubscribesByPaneRef = useRef<Map<string, () => void>>(new Map());
  const drawingRevisionListenersRef = useRef<Set<(scopeKey: string, revision: number) => void>>(new Set());
  const receivedDrawingRevisionsRef = useRef(new Map<string, number>());
  const [drawingReloadRevisions, setDrawingReloadRevisions] = useState<Record<string, number>>({});
  const drawingApiMountKeysByPaneRef = useRef<Map<string, string>>(new Map());
  const drawingAdaptersByPaneRef = useRef<Map<
    string,
    ReturnType<typeof createLightweightChartAdapter>
  >>(new Map());
  const selectedDrawingPaneIdRef = useRef<string | null>(null);
  const selectedDrawingsByPaneRef = useRef<Map<string, SelectedDrawingMeta>>(new Map());
  const drawingsHiddenRef = useRef(drawingsHidden ?? false);
  const linkedViewportReadyListenersRef = useRef<Set<(generation: number) => void>>(new Set());
  const linkedViewportReadyGenerationRef = useRef(0);
  const linkedViewportReadyStateRef = useRef(false);
  const [seriesReady, setSeriesReady] = useState(0);
  const paneCrosshairStoreLifecycle = useMemo(
    () => createPaneCrosshairStoreLifecycle(),
    [],
  );
  const paneCrosshairStore = paneCrosshairStoreLifecycle.store;
  const [drawingSeriesGeneration, setDrawingSeriesGeneration] = useState(0);
  const [drawingCoordinateGeneration, setDrawingCoordinateGeneration] = useState(0);
  const drawingCoordinateGenerationRef = useRef(0);
  const [auxiliaryDisplayState, setAuxiliaryDisplayState] = useState<AuxiliaryDisplayState>({
    datasetKey: null,
    rows: [],
    surfaceConfigKey: null,
  });
  const [drawingSurfaceDataKey, setDrawingSurfaceDataKey] = useState<string | null>(null);
  const [drawingPaneDataAnchors, setDrawingPaneDataAnchors] = useState<
    ReadonlyMap<string, IndicatorSeriesEntry>
  >(() => new Map());
  const publishDrawingProjectionStore = useCallback((store: ProjectionStoreWithConfiguration | null) => {
    const drawingProjectionConfig = store
      ? `${datasetKeyRef.current || ""}:${store.configurationKey}`
      : null;
    const sourceInterval = intervalRef.current;
    const sourceIntervalSeconds = parseIntervalSeconds(intervalRef.current);
    projectionStoreRef.current = store;
    drawingProjectionConfigRef.current = drawingProjectionConfig;
    drawingSourceIntervalRef.current = sourceInterval;
    drawingSourceIntervalSecondsRef.current = sourceIntervalSeconds;
    const rawSnapshot = store?.drawingCoordinateSnapshot?.() || null;
    drawingProjectionSnapshotOwnerRef.current = {
      coordinateKey: `${datasetKeyRef.current || ""}:${surfaceConfigKeyRef.current || "time"}:${drawingCoordinateGenerationRef.current}`,
      drawingProjectionConfig,
      rawSnapshot,
      snapshot: rawSnapshot?.ordinalSeriesIndex
        ? null
        : rawSnapshot ? Object.freeze({ ...rawSnapshot }) : null,
      sourceInterval,
      sourceIntervalSeconds,
    };
  }, []);
  const clearFutureTimeAxis = useCallback(({ force = false, resetPointCount = false } = {}) => {
    const series = futureTimeAxisSeriesRef.current;
    let cleared = true;
    try {
      if (series && (force
        || futureTimeAxisDataRef.current.length > 0
        || futureTimeAxisPlanKeyRef.current)) {
        replaceFutureTimeAxisData(chartRef.current, series, []);
      }
    } catch (error) {
      cleared = false;
      recordPerfEvent("chart.futureTimeAxis.renderError", {
        message: error instanceof Error ? describeError(error, error.message) : String(error),
        phase: "clear",
      });
    } finally {
      // Never retain an owned snapshot after Lightweight Charts may have
      // partially mutated the carrier and thrown during setData().
      futureTimeAxisDataRef.current = [];
      futureTimeAxisPlanKeyRef.current = null;
      if (resetPointCount) {
        futureTimeAxisPointCountRef.current = FUTURE_TIME_AXIS_INITIAL_POINTS;
      }
    }
    return cleared;
  }, []);
  const refreshOrdinalSurfaceTimeScale = useCallback((main: MainSeriesHandle) => {
    const renderData = new Map<MainSeriesHandle, readonly ChartSeriesInputRow[]>();
    if (renderedMainSeriesDataRef.current) renderData.set(main, renderedMainSeriesDataRef.current);
    for (const entry of indicatorSeriesRef.current) renderData.set(entry.series, entry.data);
    if (futureTimeAxisSeriesRef.current) {
      renderData.set(futureTimeAxisSeriesRef.current, futureTimeAxisRenderData(futureTimeAxisDataRef.current));
    }
    refreshOrdinalTimeScale(chartRef.current, main, renderData);
  }, []);
  const createFutureTimeAxisPlan = useCallback((
    displayRows: DisplayRow[] = displayRowsRef.current,
    { force = false }: { force?: boolean } = {},
  ): FutureAxisPlan => {
    const axisMode = surfaceAxisModeRef.current;
    if (!force && canReuseFutureTimeAxisData({
      axisMode,
      currentData: futureTimeAxisDataRef.current,
      displayRows,
      sourceInterval: intervalRef.current,
      sourceIntervalSeconds: parseIntervalSeconds(intervalRef.current),
      sourceTimeHorizon: drawingSourceTimeHorizonRef.current,
    })) {
      return {
        changed: false,
        data: null,
        key: futureTimeAxisPlanKeyRef.current,
      };
    }
    return planFutureTimeAxis({
      axisMode,
      currentKey: futureTimeAxisPlanKeyRef.current,
      displayRows,
      pointCount: futureTimeAxisPointCountRef.current,
      sourceInterval: intervalRef.current,
      sourceIntervalSeconds: parseIntervalSeconds(intervalRef.current),
      sourceTimeHorizon: drawingSourceTimeHorizonRef.current,
    });
  }, []);
  const commitFutureTimeAxisPlan = useCallback((plan: FutureAxisPlan, reason: string) => {
    if (!plan?.changed) return false;
    const series = futureTimeAxisSeriesRef.current;
    if (!series || !Array.isArray(plan.data) || plan.key == null) return false;
    replaceFutureTimeAxisData(chartRef.current, series, plan.data);
    futureTimeAxisDataRef.current = plan.data;
    futureTimeAxisPlanKeyRef.current = plan.key;
    recordPerfEvent("chart.futureTimeAxis.setData", {
      axisMode: surfaceAxisModeRef.current,
      points: plan.data.length,
      reason,
    });
    return true;
  }, []);
  const scheduleFutureTimeAxisCoverage = useCallback(() => {
    futureTimeAxisCoveragePendingRef.current = true;
    if (isChartPointerActiveRef.current || futureTimeAxisCoverageFrameRef.current != null) return;
    futureTimeAxisCoverageFrameRef.current = requestAnimationFrame(() => {
      futureTimeAxisCoverageFrameRef.current = null;
      if (isChartPointerActiveRef.current) return;
      futureTimeAxisCoveragePendingRef.current = false;
      const chart = chartRef.current;
      const displayRows = displayRowsRef.current;
      const contentLastLogical = viewportControllerRef.current?.contentRange()?.to;
      if (!chart || contentLastLogical === undefined) return;
      const visibleLogicalRange = chart.timeScale?.().getVisibleLogicalRange?.();
      const axisMode = surfaceAxisModeRef.current;
      const availableCount = axisMode === "time"
        ? countFutureTimeAxisPointsAfter(
            futureTimeAxisDataRef.current,
            drawingSourceTimeHorizonRef.current,
          )
        : futureTimeAxisDataRef.current.length;
      const nextCount = resolveFutureTimeAxisPointCount({
        allocatedCount: futureTimeAxisPointCountRef.current,
        contentLastLogical,
        currentCount: availableCount,
        visibleLogicalRange,
      });
      const previousCount = futureTimeAxisPointCountRef.current;
      if (nextCount <= availableCount && nextCount >= previousCount) return;

      futureTimeAxisPointCountRef.current = nextCount;
      const plan = createFutureTimeAxisPlan(displayRows, { force: true });
      try {
        isSyncingRef.current = true;
        commitFutureTimeAxisPlan(plan, "viewport-extend");
      } catch (error) {
        futureTimeAxisPointCountRef.current = previousCount;
        try { clearFutureTimeAxis({ force: true }); } catch { /* best-effort carrier cleanup */ }
        recordPerfEvent("chart.futureTimeAxis.renderError", {
          message: error instanceof Error ? describeError(error, error.message) : String(error),
          phase: "viewport-extend",
        });
      } finally {
        isSyncingRef.current = false;
      }
    });
  }, [clearFutureTimeAxis, commitFutureTimeAxisPlan, createFutureTimeAxisPlan]);
  const [DrawingEngineHost, setDrawingEngineHost] = useState<DrawingEngineHostComponent | null>(null);
  const [drawingEngineLoadError, setDrawingEngineLoadError] = useState<Error | null>(null);
  const [drawingEngineLoadAttempt, setDrawingEngineLoadAttempt] = useState(0);
  const [probedDrawingPresence, setProbedDrawingPresence] = useState<ReadonlyMap<
    string,
    DrawingPresenceState
  >>(() => new Map());
  const [retainedDrawingPaneMountKeys, setRetainedDrawingPaneMountKeys] = useState<
    ReadonlySet<string>
  >(() => new Set());
  const [registeredDrawingPaneMountKeys, setRegisteredDrawingPaneMountKeys] = useState<
    ReadonlySet<string>
  >(() => new Set());
  const [paneOrder, setPaneOrder] = useState<string[]>(() => {
    if (savedIndicatorLayout) return [...savedIndicatorLayout.order];
    const stored = loadPaneOrder(paneLayoutScope);
    return stored.includes("main") ? stored : ["main", ...stored];
  });
  const layoutChangeRef = useRef(onIndicatorLayoutChange);
  const savedLayoutKey = JSON.stringify(savedIndicatorLayout ?? null);
  const savedLayout = useMemo(() => JSON.parse(savedLayoutKey) as PaneArrangement | null, [savedLayoutKey]);
  const [templateLayout, setTemplateLayout] = useState<PaneArrangement | null>(savedLayout);
  useLayoutEffect(() => { layoutChangeRef.current = onIndicatorLayoutChange; }, [onIndicatorLayoutChange]);
  useLayoutEffect(() => {
    if (!savedLayout) return;
    setPaneOrder([...savedLayout.order]);
    setTemplateLayout(savedLayout);
  }, [savedLayout]);
  const [collapsedPaneIds, setCollapsedPaneIds] = useState<string[]>([]);
  const [hoveredPaneId, setHoveredPaneId] = useState<string | null>(null);
  const [maximizedPaneId, setMaximizedPaneId] = useState<string | null>(null);
  const [latestWindowRestorePending, setLatestWindowRestorePending] = useState(false);

  const resolvedChartType = normalizeMainChartType(chartType);
  const resolvedDescriptor = getChartTypeDescriptor(resolvedChartType);
  const resolvedAxisMode = resolvedDescriptor.axisMode;
  const usesDerivedAxis = resolvedAxisMode === "derived-ordinal";
  const volumeLayer=useRef<VolumeStudyPrimitive|null>(null);
  const showVolumeLayer=Boolean(studyOverlays?.length);
  useEffect(()=>{
    const series=mainSeriesRef.current;
    if(!series||!showVolumeLayer)return;
    const layer=new VolumeStudyPrimitive(()=>displayRowsRef.current,parseIntervalSeconds(interval)??60);
    volumeLayer.current=layer;
    series.attachPrimitive(layer);
    const release=indicatorColorPreview?.subscribe((edit,restore)=>layer.recolor(edit,restore));
    return ()=>{
      release?.();
      volumeLayer.current=null;
      try{series.detachPrimitive(layer);}catch{layer.detached();}
    };
  },[showVolumeLayer,datasetKey,interval,drawingSeriesGeneration,indicatorColorPreview]);
  useEffect(()=>{
    volumeLayer.current?.update(studyOverlays??[],footprintFeed);
  },[studyOverlays,footprintFeed,datasetKey,interval,drawingSeriesGeneration,indicatorColorPreview]);
  useEffect(() => {
    const series = mainSeriesRef.current;
    if (!externalMarkerSource || !series || usesDerivedAxis) return undefined;
    try {
      return attachExternalMarkerSource({
        source: externalMarkerSource,
        targetSeries: series,
        recordPerfEvent,
      });
    } catch (error) {
      console.warn("SingleChartPanes: failed to attach external marker source:", error);
      return undefined;
    }
  }, [datasetKey, drawingSeriesGeneration, externalMarkerSource, usesDerivedAxis]);
  useEffect(() => {
    const series = mainSeriesRef.current;
    if (!externalPriceLineSource || !series) return undefined;
    try {
      return attachExternalPriceLineSource({
        source: externalPriceLineSource,
        targetSeries: series,
        recordPerfEvent,
      });
    } catch (error) {
      console.warn("SingleChartPanes: failed to attach external price line source:", error);
      return undefined;
    }
  }, [datasetKey, drawingSeriesGeneration, externalPriceLineSource]);
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !externalMarkerSource?.activate || usesDerivedAxis) return undefined;
    const handleMarkerClick = (param: ChartClickParam) => {
      if (typeof param.hoveredObjectId !== "string") return;
      externalMarkerSource.activate?.(param.hoveredObjectId);
    };
    chart.subscribeClick(handleMarkerClick);
    return () => {
      try { chart.unsubscribeClick(handleMarkerClick); } catch { /* chart may already be disposing */ }
    };
  }, [datasetKey, drawingSeriesGeneration, externalMarkerSource, usesDerivedAxis]);
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !onChartPointClick || usesDerivedAxis) return undefined;
    const handlePointClick = (param: ChartClickParam) => {
      if (typeof param.hoveredObjectId === "string" || (param.paneIndex ?? 0) !== 0) return;
      const price = param.point ? mainSeriesRef.current?.coordinateToPrice(param.point.y) : null;
      if (param.time === undefined || typeof price !== "number" || !Number.isFinite(price)) return;
      onChartPointClick({ time: param.time as ChartTime, price });
    };
    chart.subscribeClick(handlePointClick);
    return () => {
      try { chart.unsubscribeClick(handlePointClick); } catch { /* chart may already be disposing */ }
    };
  }, [datasetKey, drawingSeriesGeneration, onChartPointClick, usesDerivedAxis]);
  useEffect(() => {
    const series = mainSeriesRef.current;
    if (!pluginChartLayerSource || !series || usesDerivedAxis) return undefined;
    try {
      return attachPluginChartLayerSource({
        source: pluginChartLayerSource,
        targetSeries: series,
        recordPerfEvent,
      });
    } catch (error) {
      console.warn("SingleChartPanes: failed to attach plugin chart layer source:", error);
      return undefined;
    }
  }, [datasetKey, drawingSeriesGeneration, pluginChartLayerSource, usesDerivedAxis]);
  const drawingAnchorMode = resolvedDescriptor.drawingAnchorMode;
  const supportsDrawingFeatures = drawingsEnabled && supportsDrawingAnchorMode(drawingAnchorMode);
  const effectiveDrawingTool = drawingsEnabled ? drawingToolForAnchorMode(drawingAnchorMode, drawingTool) : null;
  const drawingEngineToolActive = effectiveDrawingTool != null
    && DRAWING_ENGINE_TOOL_IDS.has(effectiveDrawingTool);
  const cursorOverlayClass = cursorOverlayClassForTool(effectiveDrawingTool);
  const showCrosshairDetails = shouldShowCrosshairDetails(effectiveDrawingTool);
  const projectionSettings = useMemo(() => {
    if (resolvedChartType === "renko") {
      return {
        mode: renkoBoxSizeMode,
        atrLength: renkoAtrLength,
        boxSize: renkoBoxSize,
      };
    }
    if (resolvedChartType === "point-and-figure") {
      return {
        mode: pointFigureBoxSizeMode,
        atrLength: pointFigureAtrLength,
        boxSize: pointFigureBoxSize,
        reversalAmount: pointFigureReversalAmount,
      };
    }
    if (resolvedChartType === "kagi") {
      return {
        mode: kagiReversalMode,
        atrLength: kagiAtrLength,
        reversalAmount: kagiReversalAmount,
      };
    }
    if (resolvedChartType === "line-break") {
      return { numberOfLines: lineBreakNumberOfLines };
    }
    return {};
  }, [
    kagiAtrLength,
    kagiReversalAmount,
    kagiReversalMode,
    lineBreakNumberOfLines,
    pointFigureAtrLength,
    pointFigureBoxSize,
    pointFigureBoxSizeMode,
    pointFigureReversalAmount,
    renkoAtrLength,
    renkoBoxSize,
    renkoBoxSizeMode,
    resolvedChartType,
  ]);
  const syntheticChartNotice = buildSyntheticChartNotice(resolvedChartType, projectionSettings, locale);
  const backendSynthetic = useBackendSyntheticSeries({
    source: backendSyntheticSource, reader: seriesStore, chartType: resolvedChartType,
    settings: projectionSettings, display: sourceDisplaySubscription,
  });
  const displaySubscription = backendSynthetic.display;
  const backendBindingRef = useRef(backendSynthetic.binding);
  backendBindingRef.current = backendSynthetic.binding;
  const projectionSettingsKey = JSON.stringify(projectionSettings);
  const surfaceConfigKey = resolvedAxisMode === "derived-ordinal"
    ? `${resolvedAxisMode}:${resolvedChartType}:${projectionSettingsKey}`
    : resolvedAxisMode;
  const drawingCoordinateKey = `${datasetKey || ""}:${surfaceConfigKey}:${drawingCoordinateGeneration}`;
  drawingCoordinateKeyRef.current = drawingCoordinateKey;
  drawingThemeKeyRef.current = JSON.stringify([
    theme,
    customBg,
    upColor,
    downColor,
    drawingFontMetricRevision,
  ]);
  drawingThemePaletteRef.current = { upColor, downColor };
  drawingPriceProjectionKeyRef.current = JSON.stringify([invertScale, priceScaleMode]);
  requestedChartTypeRef.current = resolvedChartType;
  requestedProjectionSettingsRef.current = projectionSettings;
  seriesStoreRef.current = seriesStore;
  datasetKeyRef.current = datasetKey;
  datasetViewportTransferRef.current = datasetViewportTransfer;
  onDatasetViewportTransferSettledRef.current = onDatasetViewportTransferSettled;
  followLatestRef.current = followLatest;
  latestBarPositionRef.current = latestBarPosition;
  timeFormatterRef.current = timeFormatter;
  tickMarkFormatterRef.current = tickMarkFormatter;
  tickMarkMaxCharacterLengthRef.current = tickMarkMaxCharacterLength;
  surfaceConfigKeyRef.current = surfaceConfigKey;
  const indicatorBarColorMap = useMemo(
    () => indicatorBarcolors.length === 0
      ? EMPTY_INDICATOR_BAR_COLOR_MAP
      : buildIndicatorBarColorMap(indicatorBarcolors),
    [indicatorBarcolors],
  );
  const indicatorDatasetOwned = hasCurrentDatasetOwnership({
    dataMeta,
    datasetKey,
    seriesStore,
  });
  const [indicatorReadyDatasetKey, setIndicatorReadyDatasetKey] = useState<string | null>(null);
  useLayoutEffect(() => {
    if (!indicatorDatasetOwned) {
      setIndicatorReadyDatasetKey(null);
      return undefined;
    }
    const timer = setTimeout(() => {
      setIndicatorReadyDatasetKey(datasetKey || null);
    }, 0);
    return () => clearTimeout(timer);
  }, [datasetKey, indicatorDatasetOwned, seriesStore]);
  const indicatorReconcileReady = isIndicatorReconcileReady({
    datasetKey,
    datasetOwned: indicatorDatasetOwned,
    readyDatasetKey: indicatorReadyDatasetKey,
  });
  const mainSeriesRenderContext = useMemo(() => ({
    downColor,
    indicatorBarColorMap,
    upColor,
  }), [downColor, indicatorBarColorMap, upColor]);
  const drawingScopeBase = drawingKeyBase || symbol;
  const drawingKey = `${drawingScopeBase}__main`;
  const capturePaneDrawingFrame = useCallback((
    paneId: string,
    series: MainSeriesHandle,
    paneIndex: number,
  ): DrawingFrameSnapshot | null => {
    const owner = drawingProjectionSnapshotOwnerRef.current;
    let snapshot = owner.snapshot;
    if (!snapshot && owner.rawSnapshot) {
      const rawSnapshot = owner.rawSnapshot;
      const ownedLineage = rawSnapshot.ordinalSeriesIndex?.seriesData === rawSnapshot.seriesData
        ? rawSnapshot.ordinalSeriesIndex.stableSnapshot()
        : createDrawingLineageIndex(rawSnapshot.seriesData);
      snapshot = Object.freeze({
        ...rawSnapshot,
        indexRevision: ownedLineage.isOrdinal ? ownedLineage.revision : null,
        ordinalSeriesIndex: ownedLineage.isOrdinal ? ownedLineage : null,
      });
      owner.snapshot = snapshot;
    }
    if (!snapshot) return null;
    const chart = chartRef.current;
    const container = containerRef.current;
    if (!chart || !container) return null;
    const resolvedPaneIndex = resolveMainPaneIndex(chart, series, paneIndex);
    if (paneId === "main") materializedMainPaneIndexRef.current = resolvedPaneIndex;
    const paneSize = chart.paneSize?.(resolvedPaneIndex);
    const captureSize = resolvePaneCaptureSize(paneSize, container);
    if (!captureSize) return null;
    const { heightCssPx, widthCssPx } = captureSize;
    // Drawing primitives and worker bitmaps are pane-local even though input
    // overlays use chart-container coordinates.
    let viewportKey: string | null = null;
    let drawingViewport: {
      horizontalDomain: "logical" | "time";
      minHorizontal: number;
      maxHorizontal: number;
      minPrice: number;
      maxPrice: number;
      minLogical?: number;
      maxLogical?: number;
      priceProjectionSamples?: readonly Readonly<{
        price: number;
        coordinateCssPx: number;
      }>[];
    } | null = null;
    let barSpacing = 1;
    let paneCurrentPrice: number | null | undefined;
    try {
      if (paneId !== "main") {
        const last = series.lastValueData(true);
        paneCurrentPrice = !last.noData && Number.isFinite(last.price) ? last.price : null;
      }
      const timeScale = chart.timeScale();
      const logical = timeScale.getVisibleLogicalRange() || null;
      const visibleTime = timeScale.getVisibleRange() || null;
      const priceAtTop = series.coordinateToPrice(0);
      const priceAtMiddle = series.coordinateToPrice(heightCssPx / 2);
      const priceAtBottom = series.coordinateToPrice(heightCssPx);
      barSpacing = timeScale.options().barSpacing;
      viewportKey = createDrawingViewportSignature({
        barSpacing,
        heightCssPx,
        logicalRange: logical,
        priceAtBottom,
        priceAtMiddle,
        priceAtTop,
        priceProjectionKey: `${drawingPriceProjectionKeyRef.current}:${paneId}`,
        scrollPosition: timeScale.scrollPosition(),
      });
      const topPrice = typeof priceAtTop === "number" && Number.isFinite(priceAtTop)
        ? Number(priceAtTop)
        : null;
      const bottomPrice = typeof priceAtBottom === "number" && Number.isFinite(priceAtBottom)
        ? Number(priceAtBottom)
        : null;
      const middlePrice = typeof priceAtMiddle === "number" && Number.isFinite(priceAtMiddle)
        ? Number(priceAtMiddle)
        : null;
      const axisKind = surfaceAxisModeRef.current === "derived-ordinal"
        ? "derived-ordinal"
        : "time";
      const from = axisKind === "derived-ordinal"
        ? logical?.from ?? null
        : sourceTimeFromAxisTime(visibleTime?.from);
      const to = axisKind === "derived-ordinal"
        ? logical?.to ?? null
        : sourceTimeFromAxisTime(visibleTime?.to);
      if (topPrice !== null && bottomPrice !== null
        && typeof from === "number" && Number.isFinite(from)
        && typeof to === "number" && Number.isFinite(to)) {
        drawingViewport = {
          horizontalDomain: axisKind === "derived-ordinal" ? "logical" : "time",
          minHorizontal: Math.min(from, to),
          maxHorizontal: Math.max(from, to),
          minPrice: Math.min(topPrice, bottomPrice),
          maxPrice: Math.max(topPrice, bottomPrice),
          ...(logical && Number.isFinite(logical.from) && Number.isFinite(logical.to) ? {
            minLogical: Math.min(logical.from, logical.to),
            maxLogical: Math.max(logical.from, logical.to),
          } : {}),
          ...(middlePrice === null ? {} : {
            priceProjectionSamples: [
              { price: topPrice, coordinateCssPx: 0 },
              { price: middlePrice, coordinateCssPx: heightCssPx / 2 },
              { price: bottomPrice, coordinateCssPx: heightCssPx },
            ],
          }),
        };
      }
    } catch {
      return null;
    }
    if (!viewportKey) return null;
    let factory = drawingFrameSnapshotFactoriesRef.current.get(paneId);
    if (!factory) {
      factory = createDrawingFrameSnapshotFactory();
      drawingFrameSnapshotFactoriesRef.current.set(paneId, factory);
    }
    const baseCoordinateKey = owner.coordinateKey || drawingCoordinateKeyRef.current;
    return factory.capture({
      axisKind: surfaceAxisModeRef.current === "derived-ordinal"
        ? "derived-ordinal"
        : "time",
      barSpacing,
      coordinateKey: paneId === "main" ? baseCoordinateKey : `${baseCoordinateKey}:${paneId}`,
      dpr: typeof window === "undefined" ? 1 : window.devicePixelRatio,
      drawingProjectionConfig: owner.drawingProjectionConfig,
      drawingViewport,
      heightCssPx,
      ordinalSeriesIndex: snapshot.ordinalSeriesIndex,
      paneCurrentPrice,
      projectionKey: owner.drawingProjectionConfig ?? surfaceAxisModeRef.current,
      seriesData: snapshot.seriesData,
      sourceInterval: owner.sourceInterval,
      sourceIntervalSeconds: owner.sourceIntervalSeconds,
      sourceTimeHorizon: snapshot.sourceTimeHorizon,
      surfaceToken: series,
      themePalette: drawingThemePaletteRef.current,
      themeKey: drawingThemeKeyRef.current,
      viewportKey,
      widthCssPx,
    });
  }, []);
  const chartAdapter = useMemo(
    () => createLightweightChartAdapter({
      chartRef,
      seriesRef: mainSeriesRef,
      containerRef,
      drawingPaneIndexRef: materializedMainPaneIndexRef,
      seriesDataRef: displayRowsRef,
      seriesDataMapRef: displayRowMapRef,
      seriesDataIndexRef: displayRowIndexMapRef,
      sourceTimeHorizonRef: drawingSourceTimeHorizonRef,
      sourceIntervalRef: drawingSourceIntervalRef,
      sourceIntervalSecondsRef: drawingSourceIntervalSecondsRef,
      projectionConfigRef: drawingProjectionConfigRef,
      drawingCoordinateSnapshotProvider: () => {
        const series = mainSeriesRef.current;
        return series
          ? capturePaneDrawingFrame("main", series, materializedMainPaneIndexRef.current)
          : null;
      },
    }),
    [capturePaneDrawingFrame],
  );
  const notifyDrawingFrameInvalidation = useCallback(() => {
    chartAdapter.notifyDrawingFrameInvalidation();
    for (const adapter of drawingAdaptersByPaneRef.current.values()) {
      if (adapter !== chartAdapter) adapter.notifyDrawingFrameInvalidation();
    }
  }, [chartAdapter]);
  const priceAtPaneY = useCallback((_paneIndex: number, y: number): number | null => {
    const price = mainSeriesRef.current?.coordinateToPrice(y);
    return typeof price === "number" && Number.isFinite(price) ? price : null;
  }, []);
  const priceScaleMenu = usePanePriceScaleMenu({
    chartRef,
    containerRef,
    activePaneIdsRef,
    panePointerLayoutRef,
    onScaleChanged: notifyDrawingFrameInvalidation,
    priceAtPaneY,
  });

  const reportCrosshairMove = useEffectEvent((value: MainSeriesCrosshairValue | null) => {
    onCrosshairMove?.(value);
  });

  useEffect(() => {
    if (drawingFontMetricRevision <= 0) return;
    notifyDrawingFrameInvalidation();
  }, [drawingFontMetricRevision, notifyDrawingFrameInvalidation]);

  useEffect(
    () => paneCrosshairStoreLifecycle.activate(),
    [paneCrosshairStoreLifecycle],
  );

  useEffect(() => {
    reportCrosshairMove(null);
    paneCrosshairStore.clear();
  }, [datasetKey, interval, paneCrosshairStore, symbol]);

  const dataTimeSet = resolveDataTimeSet(indicatorReconcileReady ? seriesStore : null);
  const derivedAuxiliaryIndex = useMemo(() => {
    if (!usesDerivedAxis) return EMPTY_DERIVED_AUXILIARY_INDEX;
    if (auxiliaryDisplayState.datasetKey !== datasetKey
      || auxiliaryDisplayState.surfaceConfigKey !== surfaceConfigKey) {
      return EMPTY_DERIVED_AUXILIARY_INDEX;
    }

    return buildDisplaySourceTimeIndex(auxiliaryDisplayState.rows);
  }, [auxiliaryDisplayState, datasetKey, surfaceConfigKey, usesDerivedAxis]);
  useEffect(() => {
    savePaneOrder(paneOrder, paneLayoutScope);
  }, [paneLayoutScope, paneOrder]);
  // Live updates replace pane data during separator drags. Keep the resize
  // observer and its in-flight gesture alive until the actual pane set changes.
  const activePaneIdsKey = useMemo(
    () => reconcilePaneOrder(paneOrder, ["main", ...subPanes.map((pane) => pane.id)]).join("\u0000"),
    [paneOrder, subPanes],
  );
  const activePaneIds = useMemo(() => activePaneIdsKey.split("\u0000"), [activePaneIdsKey]);
  const activeSubPanes = useMemo(() => {
    const paneById = new Map(subPanes.map((pane) => [pane.id, pane]));
    return activePaneIds
      .flatMap((paneId) => {
        const pane = paneById.get(paneId);
        return pane ? [pane] : [];
      });
  }, [activePaneIds, subPanes]);
  const sourcePaneDescriptors = useMemo(() => {
    if (!indicatorReconcileReady) return [];
    return buildPaneDescriptors({
      dataTimeSet,
      // A closure is not missing data: a gap point there would add a column without a candle.
      intervalSeconds: sessionBased ? null : parseIntervalSeconds(interval),
      mainOverlayLines,
      paneOrder: activePaneIds,
      subPanes: activeSubPanes,
      indicatorMarkers,
      indicatorFills,
      indicatorHlines,
      indicatorBgcolors,
    });
  }, [
    dataTimeSet,
    indicatorReconcileReady,
    interval,
    sessionBased,
    mainOverlayLines,
    activePaneIds,
    activeSubPanes,
    indicatorMarkers,
    indicatorFills,
    indicatorHlines,
    indicatorBgcolors,
  ]);
  const paneDescriptors = useMemo(
    () => {
      if (!usesDerivedAxis) return sourcePaneDescriptors;
      return projectPaneDescriptorsToDisplay(sourcePaneDescriptors, derivedAuxiliaryIndex);
    },
    [derivedAuxiliaryIndex, sourcePaneDescriptors, usesDerivedAxis],
  );
  const mainLegendLines = useMemo(
    () => sourcePaneDescriptors.find((pane) => pane.id === "main")?.lines || [],
    [sourcePaneDescriptors],
  );
  const paneLegendLinesById = useMemo<ReadonlyMap<string, readonly AdapterIndicatorLine[]>>(
    () => new Map(sourcePaneDescriptors.map((pane) => [pane.id, pane.lines])),
    [sourcePaneDescriptors],
  );
  const activeSubPaneCount = activeSubPanes.length;
  activeSubPaneCountRef.current = activeSubPanes.length;
  activeSubPanesRef.current = activeSubPanes;
  activePaneIdsRef.current = activePaneIds;
  const desiredMainPaneIndex = Math.max(0, activePaneIds.indexOf("main"));
  useEffect(() => {
    const activeIds = new Set(activePaneIds);
    setCollapsedPaneIds((previous) => {
      const next = previous.filter((paneId) => activeIds.has(paneId));
      return next.length === previous.length ? previous : next;
    });
    setMaximizedPaneId((previous) => previous && !activeIds.has(previous) ? null : previous);
    if (hoveredPaneIdRef.current && !activeIds.has(hoveredPaneIdRef.current)) {
      hoveredPaneIdRef.current = null;
      setHoveredPaneId(null);
    }
  }, [activePaneIds, activePaneIdsKey]);
  useLayoutEffect(() => {
    const chart = chartRef.current;
    const series = mainSeriesRef.current;
    if (!chart || !series || (chart.panes?.()?.length ?? 0) < activePaneIds.length) return;
    const previousIndex = resolveMainPaneIndex(chart, series, materializedMainPaneIndexRef.current);
    const materializedIndex = moveMainPane(chart, series, desiredMainPaneIndex);
    if (materializedIndex === null) return;
    materializedMainPaneIndexRef.current = materializedIndex;
    reindexPanePlaceholderSeries(panePlaceholderSeriesRef);
    if (previousIndex !== materializedIndex) {
      materializePaneLayout(chart, containerRef.current, { nudgeAxis: "height" });
      notifyDrawingFrameInvalidation();
    }
  }, [activePaneIds.length, activePaneIdsKey, desiredMainPaneIndex, notifyDrawingFrameInvalidation, seriesReady]);
  const defaultMinimums = useMemo(() => readablePaneMinimums(activePaneIds, collapsedPaneIds, maximizedPaneId), [activePaneIds, collapsedPaneIds, maximizedPaneId]);
  const paneHeightStorageKey = useMemo(
    () => `${paneLayoutScope ? `${paneLayoutScope}:` : ""}${SINGLE_PANE_HEIGHT_KEY_PREFIX}${buildPaneConfigKey(activeSubPanes.map((pane) => pane.id))}`,
    [activeSubPanes, paneLayoutScope],
  );
  paneHeightStorageKeyRef.current = paneHeightStorageKey;
  const storedMinimum = useMemo(() => loadPaneHeights()[`manual-min:${paneHeightStorageKey}`]?.[0] ?? null, [paneHeightStorageKey]);
  const [manualLayout, setManualLayout] = useState({ key: paneHeightStorageKey, height: storedMinimum });
  if (manualLayout.key !== paneHeightStorageKey) {
    setManualLayout({ key: paneHeightStorageKey, height: storedMinimum });
  }
  const controlledLayout = collapsedPaneIds.length > 0 || maximizedPaneId !== null;
  const manualHeight = controlledLayout ? null : manualLayout.height;
  const readableMinimums = useMemo(() => manualHeight === null ? defaultMinimums
    : activePaneIds.map(manualPaneMinimum), [activePaneIds, defaultMinimums, manualHeight]);
  const defaultHeight = defaultMinimums.reduce((sum, height) => sum + height, 0) + 32 + activePaneIds.length;
  const minimumHeight = manualHeight === null ? defaultHeight : Math.min(defaultHeight,
    Math.max(manualHeight, readableMinimums.reduce((sum, height) => sum + height, 0) + 32 + activePaneIds.length));
  const saveCurrentPaneHeights = useCallback((
    chart = chartRef.current,
    storageKey = paneHeightStorageKeyRef.current,
    heights = readPaneHeights(chart),
    manualHeight?: number | null,
  ) => {
    if (paneLayoutControlledRef.current) return false;
    if (!storageKey || heights.length <= 1) return false;
    const paneIds = activePaneIdsRef.current;
    if (paneIds.length === heights.length) {
      expandedPaneHeightsRef.current = new Map(
        paneIds.map((paneId, index) => [paneId, heights[index] || 0]),
      );
    }
    try {
      const saved = loadPaneHeights();
      const canonical = orderedPaneHeights(heights, paneIds, [...paneIds].sort());
      if (!canonical) return false;
      saved[`by-id:${storageKey}`] = canonical;
      if (manualHeight === null) delete saved[`manual-min:${storageKey}`];
      else if (manualHeight !== undefined) saved[`manual-min:${storageKey}`] = [manualHeight];
      savePaneHeights(saved);
      return true;
    } catch {
      return false;
    }
  }, []);

  useLayoutEffect(() => {
    const wrapper = wrapperRef.current;
    const chart = chartRef.current;
    if (!wrapper || !chart || activePaneIds.length === 0) return undefined;
    const frameLifecycle = createChartPaneAnimationFrameLifecycle({
      cancelFrame: (handle) => cancelAnimationFrame(handle),
      requestFrame: (callback) => requestAnimationFrame(callback),
    });

    const syncOverlays = () => {
      if (frameLifecycle.isDisposed()) return;
      const heights = readPaneHeights(chart);
      if (heights.length !== activePaneIds.length) {
        panePointerLayoutRef.current = null;
        return;
      }
      const readableHeights = resize.active() ? null : constrainReadablePaneHeights(heights, readableMinimums);
      if (readableHeights) {
        setPaneHeights(chart, readableHeights);
        frameLifecycle.schedule(syncOverlays);
      }
      panePointerLayoutRef.current = buildPanePointerLayout(
        activePaneIds,
        heights,
        wrapper.getBoundingClientRect().top,
      );
      const overlaysById = new Map<string, HTMLElement[]>();
      for (const element of wrapper.querySelectorAll<HTMLElement>(".pane-overlay-anchor[data-pane-id]")) {
        const paneId = element.dataset.paneId || "";
        const elements = overlaysById.get(paneId) || [];
        elements.push(element);
        overlaysById.set(paneId, elements);
      }
      const handles = wrapper.querySelectorAll<HTMLElement>(".chart-pane-separator");
      const width = wrapper.clientWidth;
      const paneWidth = width < 600 ? "narrow" : width < 900 ? "medium" : "wide";
      let paneTop = 0;
      for (const [index, paneId] of activePaneIds.entries()) {
        for (const element of overlaysById.get(paneId) || []) {
          element.style.top = `${paneTop + 6}px`;
          element.style.setProperty("--pane-label-max-height", `${Math.max(0, (heights[index] || 0) - 12)}px`);
          element.dataset.paneCompact = (heights[index] || 0) < 100 ? "true" : "false";
          element.dataset.paneWidth = paneWidth;
        }
        paneTop += heights[index] || 0;
        const handle = handles[index];
        if (handle) {
          handle.style.top = `${paneTop + index}px`;
          handle.setAttribute("aria-valuenow", String(Math.round(heights[index]!)));
          handle.setAttribute("aria-valuemin", String(controlledLayout ? defaultMinimums[index] : manualPaneMinimum(paneId)));
          const lowerLimit = controlledLayout ? defaultMinimums[index + 1]! : manualPaneMinimum(activePaneIds[index + 1]!);
          handle.setAttribute("aria-valuemax", String(Math.round(heights[index]! + heights[index + 1]! - lowerLimit)));
        }
      }
    };

    const resize = installPaneResize({
      wrapper, chart, ids: activePaneIds, defaultMinimums, defaultHeight, controlled: controlledLayout,
      commit(heights, height) {
        if (controlledLayout) return;
        setManualLayout({ key: paneHeightStorageKey, height });
        saveCurrentPaneHeights(chart, paneHeightStorageKey, heights, height);
        layoutChangeRef.current?.({ kind: "layout", layout: { order: [...activePaneIds], heights } });
        frameLifecycle.schedule(syncSize);
      },
    });
    let followLatestResizeFrame: number | null = null;
    let observedWidth = wrapper.getBoundingClientRect().width;
    // The bar at a view's center, by source time. Ticks append bars without
    // emitting a range change, so a store version is no proof that a remembered
    // logical view moved; a prepend or recalibration moves this bar's index.
    const resizeViewAnchor = (logical: VisibleLogicalRange | null) => {
      const rows = displayRowsRef.current;
      if (!logical || rows.length === 0) return null;
      const index = Math.min(rows.length - 1, Math.max(0, Math.round((logical.from + logical.to) / 2)));
      return { index, time: sourceTimeFromAxisTime(rows[index]?.time) };
    };
    const resizeViewAnchored = (anchor: ReturnType<typeof resizeViewAnchor>) => anchor !== null
      && anchor.time !== null && sourceTimeFromAxisTime(displayRowsRef.current[anchor.index]?.time) === anchor.time;
    const initialResizeLogical = chart.timeScale().getVisibleLogicalRange();
    let stableResizeView = {
      logical: initialResizeLogical,
      anchor: resizeViewAnchor(initialResizeLogical),
      scaleWidth: chart.timeScale().width(),
      store: seriesStoreRef.current,
      datasetKey: datasetKeyRef.current,
    };
    const rememberResizeView = (logical: VisibleLogicalRange | null) => {
      // LWC updates the time axis width before emitting a resized range.
      // At the same plot width a pan/zoom is still a valid pre-resize view.
      // Only consult DOM layout to distinguish a split from a price-axis
      // width change. A split must preserve the old view until our observer.
      const scaleWidth = chart.timeScale().width();
      if (!(scaleWidth > 0 && scaleWidth === stableResizeView.scaleWidth)
        && Math.abs(wrapper.getBoundingClientRect().width - observedWidth) >= 0.5) return;
      stableResizeView = { logical, anchor: resizeViewAnchor(logical), scaleWidth,
        store: seriesStoreRef.current, datasetKey: datasetKeyRef.current };
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(rememberResizeView);
    const syncSize = () => {
      if (frameLifecycle.isDisposed()) return;
      syncOverlays();
      // Pane offsets also change on height-only resizes. The chart's time
      // scale can keep its size and emit no size event in that case.
      notifyDrawingFrameInvalidation();
      const nextWidth = wrapper.getBoundingClientRect().width;
      if (!Number.isFinite(nextWidth)
        || nextWidth <= 0
        || Math.abs(nextWidth - observedWidth) < 0.5) return;
      const previousView = stableResizeView;
      observedWidth = nextWidth;
      if (pendingSurfaceViewportRef.current === null) {
        // A layout resize exposes a new elapsed range at the existing zoom.
        // Subsequent period changes must capture that visible range, not an
        // earlier transfer bound from the smaller/larger chart container.
        boundSurfaceViewportAnchorRef.current = null;
        transferredHistoryRef.current = null;
      }
      frameLifecycle.cancel(followLatestResizeFrame);
      let widthFrames = 0;
      const resizeFrame = () => {
        followLatestResizeFrame = null;
        const displayRows = displayRowsRef.current;
        if (!followLatestRef.current
          || pendingSurfaceViewportRef.current !== null
          || displayRows.length === 0) return;
        if (followLatestDisabledRef.current) {
          // A restored or panned replay remains fixed in time. Resize around
          // its previous center at the same zoom, without resuming following.
          const logical = previousView.logical;
          if (!logical || previousView.store !== seriesStoreRef.current
            || !resizeViewAnchored(previousView.anchor)
            || previousView.datasetKey !== datasetKeyRef.current) return;
          // LWC applies its own observed size in its next paint, which can come
          // after this frame. A range sized for the old width would change zoom.
          if (chart.timeScale().width() === previousView.scaleWidth && widthFrames < 3) {
            widthFrames += 1;
            followLatestResizeFrame = frameLifecycle.schedule(resizeFrame);
            return;
          }
          const range = logicalRangeForLatestBarPosition({
            barSpacing: chart.timeScale().options().barSpacing,
            contentLastLogical: (logical.from + logical.to) / 2,
            width: chart.timeScale().width(), position: 0.5,
          });
          if (range) viewportControllerRef.current?.restoreProjectionRange(range);
          return;
        }
        const rawPosition = Number(latestBarPositionRef.current);
        const position = Number.isFinite(rawPosition)
          ? Math.min(1, Math.max(0, rawPosition))
          : 0.5;
        if (viewportControllerRef.current?.followLatest(
          undefined,
          { position },
        )) {
          boundSurfaceViewportAnchorRef.current = null;
        }
      };
      followLatestResizeFrame = frameLifecycle.schedule(resizeFrame);
    };
    syncOverlays();
    frameLifecycle.schedule(syncOverlays);
    const resizeObserver = typeof ResizeObserver === "function"
      ? new ResizeObserver(syncSize)
      : null;
    resizeObserver?.observe(wrapper);
    for (const pane of chart.panes?.() || []) {
      const element = pane.getHTMLElement?.();
      if (element) resizeObserver?.observe(element);
    }
    const scrollViewport = wrapper.parentElement;
    scrollViewport?.addEventListener("scroll", syncOverlays);
    window.addEventListener("resize", syncSize);
    return () => {
      panePointerLayoutRef.current = null;
      // Dispose before disconnecting observers/listeners. A callback which was
      // already queued may still run, but it can no longer submit a frame that
      // captures this chart surface.
      frameLifecycle.dispose();
      resize.dispose();
      followLatestResizeFrame = null;
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(rememberResizeView);
      resizeObserver?.disconnect();
      scrollViewport?.removeEventListener("scroll", syncOverlays);
      window.removeEventListener("resize", syncSize);
    };
  }, [activePaneIds, controlledLayout, defaultHeight, defaultMinimums, notifyDrawingFrameInvalidation, paneHeightStorageKey,
    readableMinimums, saveCurrentPaneHeights, seriesReady]);

  const materializeRuntimePaneLayout = useCallback((
    chart: AdapterChart | null,
    container: HTMLElement | null,
    options: Parameters<typeof materializePaneLayout>[2] = undefined,
  ) => {
    const previousSyncing = isSyncingRef.current;
    isSyncingRef.current = true;
    try {
      return materializePaneLayout(chart, container, options);
    } finally {
      isSyncingRef.current = previousSyncing;
    }
  }, []);

  useEffect(() => { intervalRef.current = interval; }, [interval]);
  useEffect(() => { onNeedMoreLeftRef.current = onNeedMoreLeft; }, [onNeedMoreLeft]);
  useEffect(() => { onNeedMoreRightRef.current = onNeedMoreRight; }, [onNeedMoreRight]);
  useEffect(() => {
    onRestoreLatestWindowRef.current = onRestoreLatestWindow;
  }, [onRestoreLatestWindow]);
  useEffect(() => { loadingRef.current = loading; }, [loading]);
  useEffect(() => { onViewportRangeChangeRef.current = onViewportRangeChange; }, [onViewportRangeChange]);
  useEffect(() => {
    onUserViewportRangeChangeRef.current = onUserViewportRangeChange;
  }, [onUserViewportRangeChange]);
  useEffect(() => { onVisibleRangeChangeRef.current = onVisibleRangeChange; }, [onVisibleRangeChange]);

  const settleDatasetViewportTransfer = useCallback((
    outcome: "applied" | "interrupted" | "superseded",
  ) => {
    const transfer = pendingDatasetViewportTransferRequestRef.current
      ?? datasetViewportTransferRef.current;
    if (transfer === null) return;
    recordPerfEvent("chart.viewport.settled", { outcome });
    pendingDatasetViewportTransferRequestRef.current = null;
    if (datasetViewportTransferRef.current === transfer) {
      datasetViewportTransferRef.current = null;
    }
    onDatasetViewportTransferSettledRef.current?.(transfer, outcome);
  }, []);

  const markViewportRangeChanged = useCallback((userDriven: boolean) => {
    liveSessionViewportRef.current = null;
    provisionalFitRef.current = null;
    savedFitCheckRef.current = null;
    transferredHistoryRef.current = null;
    pendingSurfaceViewportRef.current = null;
    boundSurfaceViewportAnchorRef.current = null;
    settleDatasetViewportTransfer("interrupted");
    followLatestDisabledRef.current = true;
    if (userDriven) {
      userInteractedRef.current = true;
      viewportControllerRef.current?.markUserInteracting();
    }
  }, [settleDatasetViewportTransfer]);

  const markViewportRangeInteracted = useCallback(() => {
    markViewportRangeChanged(true);
  }, [markViewportRangeChanged]);

  const markLinkedViewportApplied = useCallback(() => {
    markViewportRangeChanged(false);
  }, [markViewportRangeChanged]);

  const scheduleTransferredHistoryFill = useCallback(() => {
    function schedule() {
      if (transferredHistoryFrameRef.current !== null || transferredHistoryRef.current === null) return;
      transferredHistoryFrameRef.current = requestAnimationFrame(() => {
        transferredHistoryFrameRef.current = null;
        const fill = transferredHistoryRef.current;
        const chart = chartRef.current;
        const owner = activeSurfaceOwnerRef.current;
        if (fill === null || chart === null || owner.chart !== chart) return;
        const store = seriesStoreRef.current;
        if (!store || store.seriesKey !== fill.datasetKey) return;
        const load = onNeedMoreLeftRef.current;
        if (!load) return;
        void fill.loadPage({
          datasetKey: owner.datasetKey,
          firstTime: rowsFromStore(store)[0]?.time,
          loading: loadingRef.current,
          canLoad: canLoadMoreLeftRef.current,
          hasHandler: Boolean(onNeedMoreLeftRef.current),
        }, load).then((requested) => {
          recordPerfEvent("chart.viewport.historyFill", { requested,
            sourceSpan: Number(rowsFromStore(store)[0]?.time) - fill.targetFrom });
          // The request belongs to its old dataset even if it finishes after
          // another switch or user gesture. Never continue into the new view.
          if (requested && transferredHistoryRef.current === fill && chartRef.current === chart) schedule();
        });
      });
    }
    schedule();
  }, []);

  const ensureTransferredHistoryFill = useCallback((snapshot: SurfaceViewportSnapshot | null) => {
    // The captured range uses public axis identity, not a synthetic leg's
    // cumulative lineage. Both numeric and ordinal views need this history.
    if (!snapshot || snapshot.datasetKey !== datasetKeyRef.current
      || !surfaceViewportOwnsRestore(snapshot)
      || !snapshot.sourceRange || !Number.isFinite(snapshot.sourceRange.from)) return;
    const current = transferredHistoryRef.current;
    if (current?.datasetKey === snapshot.datasetKey) return;
    transferredHistoryRef.current = new TransferredViewportHistory(snapshot.datasetKey, snapshot.sourceRange.from);
    recordPerfEvent("chart.viewport.historyFill", { transferred: true });
    scheduleTransferredHistoryFill();
  }, [scheduleTransferredHistoryFill]);

  const ensureLinkedHistoryFill = useCallback((
    range: ChartSurfaceLinkedTimeRange,
    viewport: ChartSurfaceVisibleRange | null,
  ) => {
    // Linked ranges use elapsed axis time, including synthetic charts.
    if (!Number.isFinite(range.from)
      || !Number.isFinite(range.to) || range.to <= range.from) return;
    const captured = buildSurfaceViewportSnapshot({
      axisMode: surfaceAxisModeRef.current,
      datasetKey: datasetKeyRef.current,
      displayRows: displayRowsRef.current,
      surfaceConfigKey: surfaceConfigKeyRef.current,
      logicalRange: viewport?.logical,
      barSpacing: viewport?.barSpacing,
      sourceRange: range,
    });
    if (captured) boundSurfaceViewportAnchorRef.current = { ...captured, preserveSourceRange: true };
    // Keep the bound dates through later projection changes, but don't start a
    // paging lifecycle on every drag frame when the source is already loaded.
    const store = seriesStoreRef.current;
    if (store?.seriesKey === datasetKeyRef.current) {
      const first = store.first()?.time;
      if (first !== undefined && first <= range.from) return;
    }
    transferredHistoryRef.current = new TransferredViewportHistory(datasetKeyRef.current, range.from);
    recordPerfEvent("chart.viewport.historyFill", { transferred: false });
    scheduleTransferredHistoryFill();
  }, [scheduleTransferredHistoryFill]);

  useEffect(() => {
    scheduleTransferredHistoryFill();
  }, [canLoadMoreLeft, dataMeta, loading, onNeedMoreLeft, scheduleTransferredHistoryFill, seriesReady]);

  useEffect(() => {
    if (datasetViewportTransfer !== null) {
      // Explicitly retaining a source-time view also takes ownership away
      // from replay's follow-latest updates, including after settlement.
      followLatestDisabledRef.current = true;
      return;
    }
    if (pendingDatasetViewportTransferRequestRef.current === null) return;
    pendingSurfaceViewportRef.current = null;
    boundSurfaceViewportAnchorRef.current = null;
    settleDatasetViewportTransfer("superseded");
  }, [datasetViewportTransfer, settleDatasetViewportTransfer]);

  const issueHistoryInteractionTicket = useCallback(() => {
    latestWindowScrollGateRef.current.cancel();
    markViewportRangeInteracted();
    leftHistoryInteractionGenerationRef.current += 1;
  }, [markViewportRangeInteracted]);

  const evaluateLeftHistoryDemand = useCallback((range: VisibleLogicalRange) => {
    const currentData = sourceRowsRef.current;
    const interactionGeneration = leftHistoryInteractionGenerationRef.current;
    if (rightWindowRestoreRef.current != null) {
      // A fresh latest-window replacement owns the series until it settles.
      // Discard, rather than queue, a competing left gesture during restore.
      leftHistoryConsumedGenerationRef.current = interactionGeneration;
      leftHistoryDemandDatasetRef.current = null;
      return { demanded: false, shouldRequest: false };
    }
    // A synthetic chart first pages older outputs of its current definition
    // (#381); only once they are all loaded does the left edge ask for older
    // source bars, which starts a new definition.
    const synthetic = backendBindingRef.current;
    const pagesOutputs = synthetic?.hasOlderOutputs() === true;
    const decision = resolveLeftHistoryDemand({
      canLoad: pagesOutputs || canLoadMoreLeftRef.current,
      consumedInteractionGeneration: leftHistoryConsumedGenerationRef.current,
      hasData: currentData.length > 0,
      hasHandler: pagesOutputs || Boolean(onNeedMoreLeftRef.current),
      interactionGeneration,
      ...(range?.from === undefined ? {} : { rangeFrom: range.from }),
      triggerBars: LEFT_EDGE_TRIGGER_BARS,
      userInteracted: userInteractedRef.current,
    });
    if (!decision.demanded) {
      leftHistoryDemandDatasetRef.current = null;
      return decision;
    }
    leftHistoryDemandDatasetRef.current = datasetKeyRef.current;
    if (!decision.shouldRequest) return decision;
    // A visible-range commit or canLoad false -> true transition may re-run
    // this evaluator many times while the viewport remains at the left edge.
    // Consume the user gesture before starting work so those re-entries cannot
    // turn one drag into an unbounded sequence of continuation pages.
    leftHistoryConsumedGenerationRef.current = interactionGeneration;
    leftHistoryDemandDatasetRef.current = null;
    if (pagesOutputs) {
      synthetic.loadOlder();
      return decision;
    }
    const loadMoreLeft = onNeedMoreLeftRef.current;
    const firstRow = currentData[0];
    if (loadMoreLeft && firstRow) void loadMoreLeft(firstRow.time);
    return decision;
  }, []);

  const flushLeftHistoryDemand = useCallback(() => {
    if (leftHistoryDemandDatasetRef.current !== datasetKeyRef.current) return;
    const chart = chartRef.current;
    if (!chart) return;
    evaluateLeftHistoryDemand(chart.timeScale().getVisibleLogicalRange());
  }, [evaluateLeftHistoryDemand]);

  const scheduleLeftHistoryDemandFlush = useCallback(() => {
    if (leftHistoryFlushFrameRef.current != null) return;
    leftHistoryFlushFrameRef.current = requestAnimationFrame(() => {
      leftHistoryFlushFrameRef.current = null;
      flushLeftHistoryDemand();
    });
  }, [flushLeftHistoryDemand]);

  const jumpToLatest = useCallback(() => {
    const lastIndex = viewportControllerRef.current?.contentRange()?.to;
    if (lastIndex === undefined) return;
    // Explicit follow-latest retires the remembered historical intent too;
    // revisiting this dataset must not resurrect it after late history arrives.
    const rememberedKey = buildSurfaceViewportCacheKey(datasetKeyRef.current, surfaceConfigKeyRef.current);
    if (rememberedKey) surfaceViewportCacheRef.current.delete(rememberedKey);
    transferredHistoryRef.current = null;
    pendingSurfaceViewportRef.current = null;
    boundSurfaceViewportAnchorRef.current = null;
    liveSessionViewportRef.current = null;
    provisionalFitRef.current = null;
    savedFitCheckRef.current = null;
    settleDatasetViewportTransfer("interrupted");
    followLatestDisabledRef.current = false;
    const rawPosition = Number(latestBarPositionRef.current);
    const position = Number.isFinite(rawPosition) ? Math.min(1, Math.max(0, rawPosition)) : 0.5;
    viewportControllerRef.current?.followLatest(undefined, { position });
    // Keep the requested anchor even when the controller queues this command
    // behind the tail of a pointer gesture. A new navigation clears it.
    if (!followLatestRef.current && surfaceAxisModeRef.current === "derived-ordinal") {
      const scale = chartRef.current?.timeScale();
      const barSpacing = scale?.options().barSpacing;
      const range = logicalRangeForLatestBarPosition({
        barSpacing, contentLastLogical: lastIndex, position, width: scale?.width(),
      });
      if (range && barSpacing !== undefined) {
        liveSessionViewportRef.current = { barSpacing, rightOffset: range.to - lastIndex };
      }
    }
  }, [settleDatasetViewportTransfer]);

  const scheduleLatestWindowScroll = useCallback((requestedDatasetKey: string, store: SeriesWindowView) => {
    const interactionGeneration = leftHistoryInteractionGenerationRef.current;
    latestWindowScrollGateRef.current.request(store, store.version, () => {
      if (datasetKeyRef.current !== requestedDatasetKey || seriesStoreRef.current !== store
        || leftHistoryInteractionGenerationRef.current !== interactionGeneration) return;
      jumpToLatest();
    });
  }, [jumpToLatest]);

  const requestRightWindowRestore = useCallback((range: VisibleLogicalRange): boolean => {
    const store = seriesStoreRef.current;
    const restore = onNeedMoreRightRef.current;
    const edgeRequestRestoresLatest = onRestoreLatestWindowRef.current == null;
    // Visible logical ranges are indexed by the active display axis. In a
    // derived representation one source K-line can produce several display
    // points, so comparing this range to sourceRows would restore the latest
    // window before the user actually reaches the display-axis right edge.
    const logicalBarCount = displayRowsRef.current.length;
    const interactionGeneration = leftHistoryInteractionGenerationRef.current;
    if (!shouldRequestRightWindowRestore({
      logicalBarCount,
      canLoad: canLoadMoreRightRef.current
        && !loadingRef.current
        && explicitLatestWindowRestoreRef.current == null
        && rightWindowRestoreRef.current == null,
      consumedInteractionGeneration: leftHistoryConsumedGenerationRef.current,
      hasHandler: Boolean(restore),
      interactionGeneration,
      ...(range?.to === undefined ? {} : { rangeTo: range.to }),
      rightTruncated: rightWindowTruncatedRef.current ?? Boolean(store?.rightTruncated),
      triggerBars: LEFT_EDGE_TRIGGER_BARS,
      userInteracted: userInteractedRef.current,
    }) || !restore) return false;

    const requestedDatasetKey = datasetKeyRef.current;
    const owner = {
      datasetKey: requestedDatasetKey,
      promise: Promise.resolve(false),
    };
    // Mutually exclude any queued left-edge continuation before handing
    // ownership to the runtime, which aborts/invalidate-epochs active work.
    leftHistoryConsumedGenerationRef.current = interactionGeneration;
    leftHistoryDemandDatasetRef.current = null;
    if (leftHistoryFlushFrameRef.current != null) {
      cancelAnimationFrame(leftHistoryFlushFrameRef.current);
      leftHistoryFlushFrameRef.current = null;
    }
    rightWindowRestoreRef.current = owner;
    const promise = Promise.resolve()
      .then(() => restore())
      .then((restored) => {
        if (!restored || datasetKeyRef.current !== requestedDatasetKey
          || rightWindowRestoreRef.current !== owner || seriesStoreRef.current !== store
          || leftHistoryInteractionGenerationRef.current !== interactionGeneration) return false;
        if (edgeRequestRestoresLatest && store) scheduleLatestWindowScroll(requestedDatasetKey, store);
        return true;
      })
      .catch((error) => {
        console.warn("SingleChartPanes: failed to restore the latest K-line window", error);
        return false;
      })
      .finally(() => {
        if (rightWindowRestoreRef.current === owner) rightWindowRestoreRef.current = null;
      });
    owner.promise = promise;
    return true;
  }, [scheduleLatestWindowScroll]);

  // The promise settles true once the view has scrolled to the restored edge;
  // null means the restore could not start (nothing to call, or loading).
  const handleRestoreLatestWindow = useCallback((): Promise<boolean> | null => {
    const restore = onRestoreLatestWindowRef.current ?? onNeedMoreRightRef.current;
    if (
      !restore
      || !canRestoreLatestWindowRef.current
      || explicitLatestWindowRestoreRef.current != null
      || rightWindowRestoreRef.current != null
    ) return null;

    const requestedDatasetKey = datasetKeyRef.current;
    const store = seriesStoreRef.current;
    const interactionGeneration = leftHistoryInteractionGenerationRef.current;
    setLatestWindowRestorePending(true);
    const promise = Promise.resolve()
      .then(() => restore())
      .then((restored) => {
        if (!restored || !store || datasetKeyRef.current !== requestedDatasetKey
          || explicitLatestWindowRestoreRef.current !== promise || seriesStoreRef.current !== store
          || leftHistoryInteractionGenerationRef.current !== interactionGeneration) return false;
        scheduleLatestWindowScroll(requestedDatasetKey, store);
        return true;
      })
      .catch((error) => {
        console.warn("SingleChartPanes: failed to explicitly restore the latest K-line window", error);
        return false;
      })
      .finally(() => {
        if (explicitLatestWindowRestoreRef.current !== promise) return;
        explicitLatestWindowRestoreRef.current = null;
        setLatestWindowRestorePending(false);
      });
    explicitLatestWindowRestoreRef.current = promise;
    return promise;
  }, [scheduleLatestWindowScroll]);

  const returnToLatest = useCallback(() => {
    if (rightWindowTruncatedRef.current ?? Boolean(seriesStoreRef.current?.rightTruncated)) {
      void handleRestoreLatestWindow();
    } else {
      jumpToLatest();
    }
  }, [handleRestoreLatestWindow, jumpToLatest]);

  const evaluateHistoryEdgeGesture = useCallback((
    range: VisibleLogicalRange,
    { retireIfIdle = true }: { retireIfIdle?: boolean } = {},
  ) => {
    const interactionGeneration = leftHistoryInteractionGenerationRef.current;
    if (interactionGeneration <= leftHistoryConsumedGenerationRef.current) return;
    const leftDecision = evaluateLeftHistoryDemand(range);
    if (leftDecision.demanded) return;
    if (requestRightWindowRestore(range)) return;
    if (retireIfIdle) {
      leftHistoryConsumedGenerationRef.current = interactionGeneration;
      leftHistoryDemandDatasetRef.current = null;
    }
  }, [evaluateLeftHistoryDemand, requestRightWindowRestore]);

  useEffect(() => {
    canLoadMoreLeftRef.current = canLoadMoreLeft;
    if (canLoadMoreLeft) scheduleLeftHistoryDemandFlush();
  }, [canLoadMoreLeft, scheduleLeftHistoryDemandFlush]);
  useEffect(() => {
    canLoadMoreRightRef.current = canLoadMoreRight ?? canRestoreLatestWindow;
  }, [canLoadMoreRight, canRestoreLatestWindow]);
  useEffect(() => {
    canRestoreLatestWindowRef.current = canRestoreLatestWindow;
  }, [canRestoreLatestWindow]);
  useEffect(() => {
    rightWindowTruncatedRef.current = rightWindowTruncated;
  }, [rightWindowTruncated]);

  const captureVisibleRange = useCallback(() => {
    const visibleRange = chartAdapter.getVisibleRange();
    if (!visibleRange) return null;
    const sourceFrom = sourceTimeFromAxisTime(visibleRange.time?.from);
    const sourceTo = sourceTimeFromAxisTime(visibleRange.time?.to);
    const sourceTimeRange = sourceRangeFromLogicalRows(displayRowsRef.current, visibleRange.logical,
      intervalRef.current, futureTimeAxisDataRef.current) ?? (sourceFrom != null && sourceTo != null
      ? { from: Math.min(sourceFrom, sourceTo), to: Math.max(sourceFrom, sourceTo) }
      : null);
    const snapshot = buildVisibleRangeSnapshot({
      barSpacing: visibleRange.barSpacing,
      logicalRange: visibleRange.logical,
      rightOffset: viewportControllerRef.current?.captureRightOffset(visibleRange.logical) ?? visibleRange.scrollPosition,
      timeRange: sourceTimeRange,
    });
    const provisional = provisionalFitRef.current;
    // Persistence skips a few-bar fit; every other consumer reads it as usual.
    return snapshot && provisional !== null && provisional.datasetKey === (datasetKeyRef.current ?? null)
      && !userInteractedRef.current ? { ...snapshot, provisionalFit: true } : snapshot;
  }, [chartAdapter]);

  const captureViewportTransfer = useCallback(() => {
    const pendingViewport = pendingSurfaceViewportRef.current;
    if (pendingViewport !== null) return pendingViewport;
    const chart = chartRef.current;
    const committedOwner = activeSurfaceOwnerRef.current?.chart === chart
      ? activeSurfaceOwnerRef.current
      : null;
    const captured = captureSurfaceViewport(chart, {
      axisMode: surfaceAxisModeRef.current,
      datasetKey: committedOwner?.datasetKey ?? datasetKeyRef.current,
      displayRows: displayRowsRef.current,
      surfaceConfigKey: committedOwner?.surfaceConfigKey ?? surfaceConfigKeyRef.current,
      sourceInterval: committedOwner?.sourceInterval ?? intervalRef.current,
      axisCarrierRows: futureTimeAxisDataRef.current,
    });
    const snapshot = preserveBoundSurfaceViewportSourceAnchor(
      captured,
      boundSurfaceViewportAnchorRef.current,
    );
    recordPerfEvent("chart.viewport.capture", {
      captured: snapshot !== null,
      bars: displayRowsRef.current.length,
      logicalSpan: snapshot?.logicalSpan ?? null,
      sourceSpan: snapshot?.sourceRange ? snapshot.sourceRange.to - snapshot.sourceRange.from : null,
      transferred: snapshot?.transferredFromDatasetKey !== undefined,
      rawSourceSpan: captured?.sourceRange ? captured.sourceRange.to - captured.sourceRange.from : null,
      sourceIntervalSeconds: parseIntervalSeconds(committedOwner?.sourceInterval ?? intervalRef.current),
      liveIntervalSeconds: parseIntervalSeconds(intervalRef.current),
      carrierCount: futureTimeAxisDataRef.current.length,
      carrierStepSeconds: futureTimeAxisDataRef.current.length > 1
        ? Number(sourceTimeFromAxisTime(futureTimeAxisDataRef.current[1]?.time))
          - Number(sourceTimeFromAxisTime(futureTimeAxisDataRef.current[0]?.time)) : null,
      sourceMatches: committedOwner?.datasetKey === datasetKeyRef.current,
    });
    if (snapshot !== null) {
      rememberSurfaceViewport(surfaceViewportCacheRef.current, snapshot);
    }
    return snapshot;
  }, []);

  const followLatestViewport = useCallback((
    displayRows: readonly DisplayRow[] = displayRowsRef.current,
  ): boolean => {
    if (!followLatestRef.current
      || followLatestDisabledRef.current
      || pendingSurfaceViewportRef.current !== null
      || displayRows.length === 0) return false;
    const rawPosition = Number(latestBarPositionRef.current);
    const position = Number.isFinite(rawPosition)
      ? Math.min(1, Math.max(0, rawPosition))
      : 0.5;
    const followed = viewportControllerRef.current?.followLatest(
      undefined,
      { position },
    ) ?? false;
    if (followed) boundSurfaceViewportAnchorRef.current = null;
    return followed;
  }, []);

  // Before a commit renders: where the view sits relative to the latest bar,
  // if that bar is on screen. Time axes only; ordinal projections and views
  // bound to a source range or follow-latest keep their own rules.
  const captureCommitLiveTail = useCallback((
    previousDisplayRows: readonly DisplayRow[],
    axisMode: string,
  ): CommitLiveTail | null => {
    if (axisMode === "derived-ordinal" || previousDisplayRows.length === 0
      || (followLatestRef.current && !followLatestDisabledRef.current)
      || boundSurfaceViewportAnchorRef.current !== null) return null;
    const tail = viewportControllerRef.current?.captureLiveTail() ?? null;
    return tail ? { tail, lastTime: lastDisplayTime(previousDisplayRows) } : null;
  }, []);

  // After it rendered: rows added after that bar keep the newest bar on screen.
  const followCommitLiveTail = useCallback((
    captured: CommitLiveTail | null,
    displayRows: readonly DisplayRow[],
    store: SeriesWindowView,
  ): boolean => {
    if (!captured || pendingSurfaceViewportRef.current !== null
      || boundSurfaceViewportAnchorRef.current !== null
      || !shouldFollowLiveTail({
        latestBarVisible: true,
        nextLastTime: lastDisplayTime(displayRows),
        previousLastTime: captured.lastTime,
        rightEdgeCurrent: !store.rightTruncated,
        sessionViewportPlaced: hasRestoredRangeRef.current,
        userInteracted: userInteractedRef.current,
      })) return false;
    const followed = viewportControllerRef.current?.followLiveTail(captured.tail) ?? false;
    recordPerfEvent("chart.viewport.followLiveTail", {
      applied: followed, bars: displayRows.length, datasetKey: datasetKeyRef.current,
      rightOffset: captured.tail.rightOffset,
    });
    return followed;
  }, []);

  const publishViewportRangeChange = useCallback((visibleRange: ChartSurfaceVisibleRange | null = null) => {
    const range = visibleRange || captureVisibleRange();
    if (!range) return;
    backendBindingRef.current?.noteVisibleSourceTime(range.time?.from);
    onViewportRangeChangeRef.current?.(range);
  }, [captureVisibleRange]);

  const scheduleVisibleRangeSave = useCallback(() => {
    const chart = chartRef.current;
    if (!chart) return;
    if (visibleRangeSaveTimerRef.current !== null) clearTimeout(visibleRangeSaveTimerRef.current);
    const key = datasetKeyRef.current;
    visibleRangeSaveTimerRef.current = setTimeout(() => {
      visibleRangeSaveTimerRef.current = null;
      // LWC applies a requested logical range during its next draw. Capturing
      // immediately after restore can therefore persist the old window even
      // though the next painted frame shows the requested source-time range.
      if (chartRef.current !== chart || datasetKeyRef.current !== key) return;
      const settled = captureVisibleRange();
      if (settled) {
        backendBindingRef.current?.noteVisibleSourceTime(settled.time?.from);
        // Programmatic navigation publishes before LWC's next draw. Notify
        // data consumers again with the painted range: persistence alone does
        // not hydrate indicators at the newly selected historical viewport.
        onViewportRangeChangeRef.current?.(settled);
        onVisibleRangeChangeRef.current?.(settled);
      }
    }, VISIBLE_RANGE_SAVE_DEBOUNCE_MS);
  }, [captureVisibleRange]);

  const setLinkedCrosshairTime = useCallback((time: number | null, refresh = false): boolean => {
    const chart = chartRef.current;
    const series = mainSeriesRef.current;
    if (!chart || !series) return false;
    const clearLinkedCrosshair = () => {
      const previous = linkedCrosshairRenderStateRef.current;
      if (previous?.chart !== chart || previous.axisKey !== null) {
        chart.clearCrosshairPosition();
        paneCrosshairStore.publish(null);
      }
      linkedCrosshairRenderStateRef.current = {
        axisKey: null,
        axisTime: null,
        chart,
        price: null,
        sourceTime: null,
      };
    };
    const previousSyncing = isSyncingRef.current;
    isSyncingRef.current = true;
    try {
      if (time === null || !Number.isFinite(time)) {
        clearLinkedCrosshair();
        return true;
      }
      const numericTimeIndex = surfaceAxisModeRef.current === "time"
        ? findNumericDisplayIndexForTimeAnchor(displayRowsRef.current, time)
        : -1;
      const displayIndex = numericTimeIndex >= 0
        ? numericTimeIndex
        : findDisplayIndexForAxisAnchor(displayRowsRef.current, time);
      const displayRow = displayRowsRef.current[displayIndex] ?? null;
      if (!displayRow) {
        clearLinkedCrosshair();
        return false;
      }
      const sourceTime = resolveSourceTime(displayRow.time, displayRow);
      const sourceRow = sourceTime == null ? null : sourceRowMapRef.current.get(sourceTime);
      const price = Number(displayRow.close ?? displayRow.value ?? sourceRow?.close);
      if (!Number.isFinite(price)) {
        clearLinkedCrosshair();
        return false;
      }
      const displayAxisKey = axisTimeKey(displayRow.time);
      const previous = linkedCrosshairRenderStateRef.current;
      const samePosition = displayAxisKey !== null
        && previous?.chart === chart
        && previous.axisKey === displayAxisKey
        && previous.price === price
        && previous.sourceTime === sourceTime;
      if (samePosition && !refresh) return true;
      if (!samePosition) {
        chart.setCrosshairPosition(price, displayRow.time, series);
      }
      const includeVolume = !isOrdinalAxisTime(displayRow.time)
        || isLastDisplayTargetForSourceTime(displayRowsRef.current, displayIndex);
      paneCrosshairStore.publish(displayRow.time, buildMainSeriesCrosshairValue(
        sourceTime,
        displayRow || sourceRow,
        { includeVolume, volumeRow: sourceRow },
      ));
      linkedCrosshairRenderStateRef.current = displayAxisKey === null
        ? null
        : {
            axisKey: displayAxisKey,
            axisTime: displayRow.time,
            chart,
            price,
            sourceTime,
          };
      return true;
    } catch {
      return false;
    } finally {
      isSyncingRef.current = previousSyncing;
    }
  }, [paneCrosshairStore]);

  // Projection commits suppress native crosshair events. Re-resolve the
  // linked bar even when its close is unchanged (e.g. a volume correction).
  const refreshLinkedCrosshair = useCallback(() => {
    const linked = linkedCrosshairRenderStateRef.current;
    if (linked && linked.chart === chartRef.current && linked.sourceTime !== null) {
      setLinkedCrosshairTime(linked.sourceTime, true);
    }
  }, [setLinkedCrosshairTime]);

  const positionVisibleTime = useCallback((time: number, center: boolean, savedViewport?: ChartSurfaceVisibleRange): boolean => {
    if (!Number.isFinite(time)) return false;
    const painted = paintedSourceRef.current;
    if (center && (!seriesStore || painted?.store !== seriesStore
      || painted.version !== seriesStore.version || painted.datasetKey !== datasetKeyRef.current
      || !seriesStore.hasTime(time))) return false;
    const currentRange = savedViewport ?? captureVisibleRange();
    const logical = currentRange?.logical;
    if (!logical) return false;
    const synthetic = backendBindingRef.current;
    if (synthetic && !synthetic.coversSourceTime(time)) {
      // Older synthetic outputs page in by cursor; callers retry once they paint.
      synthetic.cover(time);
      return false;
    }
    const span = logical.to - logical.from;
    const targetIndex = linkedTimeAnchorIndex(displayRowsRef.current, time);
    if (!Number.isFinite(span) || span <= 0 || targetIndex < 0) return false;
    const targetLogical = {
      from: targetIndex - (center ? span / 2 : span),
      to: targetIndex + (center ? span / 2 : 0),
    };
    // LWC applies a logical-range write on its next draw. Reading it back
    // synchronously would retain the previous viewport on the new rows, then
    // restore that stale position after a history page or live amendment.
    const targetSourceRange = sourceRangeFromLogicalRows(displayRowsRef.current, targetLogical,
      intervalRef.current, futureTimeAxisDataRef.current);
    if (!targetSourceRange) return false;
    const previousSyncing = isSyncingRef.current;
    isSyncingRef.current = true;
    try {
      if (!viewportControllerRef.current?.restoreProjectionRange(targetLogical, {
        // An anchor drag keeps the target's current logical span. Reapplying
        // its own spacing would invalidate tick labels and formatters on each
        // frame. A date seek can still carry an explicit saved zoom.
        ...(!center || currentRange?.barSpacing === undefined
          ? {}
          : { barSpacing: currentRange.barSpacing }),
        immediate: true,
      })) return false;
    } catch {
      return false;
    } finally {
      isSyncingRef.current = previousSyncing;
    }
    markLinkedViewportApplied();
    hasRestoredRangeRef.current = true;
    lastViewportRestoreSourceRef.current = center ? "date-seek" : "linked-time-anchor";
    const visibleRange = buildVisibleRangeSnapshot({
      ...(currentRange?.barSpacing === undefined ? {} : { barSpacing: currentRange.barSpacing }),
      logicalRange: targetLogical,
      timeRange: targetSourceRange,
    });
    if (visibleRange?.time) ensureLinkedHistoryFill(visibleRange.time, visibleRange);
    publishViewportRangeChange(visibleRange);
    scheduleVisibleRangeSave();
    return true;
  }, [captureVisibleRange, ensureLinkedHistoryFill, markLinkedViewportApplied, publishViewportRangeChange, scheduleVisibleRangeSave, seriesStore]);

  const setLinkedVisibleTimeAnchor = useCallback((time: number) => positionVisibleTime(time, false), [positionVisibleTime]);
  const centerVisibleTime = useCallback((time: number, viewport?: ChartSurfaceVisibleRange) => (
    positionVisibleTime(time, true, viewport)
  ), [positionVisibleTime]);

  const setLinkedVisibleTimeRange = useCallback((
    range: ChartSurfaceLinkedTimeRange,
  ): boolean => {
    const chart = chartRef.current;
    if (!chart) return false;
    const synthetic = backendBindingRef.current;
    if (synthetic && !synthetic.coversSourceTime(range.from)) {
      synthetic.cover(range.from);
      return false;
    }
    const rows = displayRowsRef.current;
    const carriers = futureTimeAxisDataRef.current;
    // Keep the existing overlap while older history is still being fetched.
    // Once covered, keep partial bars on the first linked paint just as the
    // subsequent live-data restore does.
    const timeAxis = surfaceAxisModeRef.current !== "derived-ordinal";
    const overlap = timeAxis ? linkedTimeRangeOverlap(rows, range, carriers) : null;
    if (timeAxis && !overlap) return false;
    const first = rows[0]?.time;
    const logicalRange = timeAxis && typeof first === "number" && range.from < first
      ? overlap
      : createViewportTimeScale(rows, intervalRef.current, carriers)?.logicalRange(range) ?? overlap;
    if (!logicalRange) return false;
    const previousSyncing = isSyncingRef.current;
    isSyncingRef.current = true;
    try {
      if (!viewportControllerRef.current?.restoreProjectionRange(
        logicalRange,
        { immediate: true },
      )) return false;
    } catch {
      return false;
    } finally {
      isSyncingRef.current = previousSyncing;
    }
    markLinkedViewportApplied();
    const visibleRange = captureVisibleRange();
    ensureLinkedHistoryFill(range, visibleRange);
    hasRestoredRangeRef.current = true;
    lastViewportRestoreSourceRef.current = "linked-date-range";
    publishViewportRangeChange(visibleRange);
    scheduleVisibleRangeSave();
    return true;
  }, [captureVisibleRange, ensureLinkedHistoryFill, markLinkedViewportApplied, publishViewportRangeChange, scheduleVisibleRangeSave]);

  const linkedViewportIsReady = useCallback((): boolean => (
    hasRestoredRangeRef.current
    && pendingSurfaceViewportRef.current === null
    && displayRowsRef.current.length > 0
    && captureVisibleRange()?.logical !== undefined
  ), [captureVisibleRange]);

  const subscribeLinkedViewportReady = useCallback((listener: (generation: number) => void) => {
    const unsubscribe = subscribeSurfaceListener(linkedViewportReadyListenersRef.current, listener);
    if (linkedViewportReadyStateRef.current) {
      listener(linkedViewportReadyGenerationRef.current);
    }
    return unsubscribe;
  }, []);

  const notifyLinkedViewportReady = useCallback(() => {
    if (!linkedViewportIsReady()) {
      linkedViewportReadyStateRef.current = false;
      return;
    }
    if (!linkedViewportReadyStateRef.current) {
      linkedViewportReadyStateRef.current = true;
      linkedViewportReadyGenerationRef.current += 1;
    }
    const generation = linkedViewportReadyGenerationRef.current;
    for (const listener of [...linkedViewportReadyListenersRef.current]) listener(generation);
  }, [linkedViewportIsReady]);

  const updateMainSeriesReference = useCallback((
    series: MainSeriesHandle | null,
    rows: ChartSeriesInputRow[],
    nextChartType: MainChartType | null = mainSeriesTypeRef.current,
    delta: MainSeriesReferenceDelta | null = null,
  ) => {
    if (!series || !nextChartType) return;
    const options = {
      ...(mainSeriesReferenceTrackerRef.current?.resolve(nextChartType, rows, delta)
        ?? buildMainSeriesReferenceOptions(nextChartType, rows)),
      priceFormat: mainSeriesPriceFormatTrackerRef.current!.resolve(rows, delta),
    };
    const signature = JSON.stringify(options);
    const previous = mainSeriesReferenceRef.current;
    if (previous.series === series && previous.signature === signature) return;
    if (Object.keys(options).length > 0) series.applyOptions(options);
    mainSeriesReferenceRef.current = { series, signature };
  }, []);

  const readSurfaceAppearance = useEffectEvent(() => ({ theme, inheritApplicationTheme, customBg, timezone, upColor, downColor }));
  useEffect(() => {
    const { theme, inheritApplicationTheme, customBg, timezone, upColor, downColor } = readSurfaceAppearance();
    const container = containerRef.current;
    if (!container) return undefined;
    linkedViewportReadyStateRef.current = false;
    const drawingApisForSurface = drawingApisByPaneRef.current;
    const latestWindowScrollGate = latestWindowScrollGateRef.current;
    const surfaceViewportCache = surfaceViewportCacheRef.current;
    const initialSubPaneCount = activeSubPaneCountRef.current;
    const initialPaneHeightStorageKey = paneHeightStorageKeyRef.current;
    const initialTimeFormatter = timeFormatterRef.current;
    const initialTickMarkFormatter = tickMarkFormatterRef.current;
    const initialTickMarkMaxCharacterLength = tickMarkMaxCharacterLengthRef.current;

    const options = buildChartPaneOptions({
      container,
      theme,
      inheritApplicationTheme,
      customBg,
      timezone,
      interval: intervalRef.current,
      showTimeScale: true,
      ...(initialTimeFormatter ? { timeFormatter: initialTimeFormatter } : {}),
      ...(initialTickMarkFormatter ? { tickMarkFormatter: initialTickMarkFormatter } : {}),
      ...(initialTickMarkMaxCharacterLength !== undefined
        ? { tickMarkMaxCharacterLength: initialTickMarkMaxCharacterLength }
        : {}),
    });
    options.layout = {
      ...options.layout,
      ...buildPaneLayoutOptions({ enableResize: false }),
    };

    const initialChartType = requestedChartTypeRef.current;
    const initialDescriptor = getChartTypeDescriptor(initialChartType);
    const initialSourceInterval = intervalRef.current;
    const initialDatasetKey = datasetKeyRef.current;
    const initialSurfaceConfigKey = surfaceConfigKey;
    const selectedViewport = selectSurfaceViewportSnapshot(
      surfaceViewportCache,
      {
        datasetKey: initialDatasetKey,
        outgoingSnapshot: pendingSurfaceViewportRef.current,
        surfaceConfigKey: initialSurfaceConfigKey,
      },
    );
    pendingSurfaceViewportRef.current = selectedViewport.snapshot;
    const chart = createChartInstance(container, options, {
      axisMode: initialDescriptor.axisMode,
    });
    const wrapper = wrapperRef.current;
    const totalHeight = wrapper?.getBoundingClientRect?.().height || wrapper?.clientHeight || 0;
    appliedAppearanceIntervalRef.current = intervalRef.current;
    const initialRows = rowsFromStore(seriesStoreRef.current);
    drawingSourceTimeHorizonRef.current = latestFiniteSourceTime(initialRows);
    syncSourceDataRefsFromStore({
      store: seriesStoreRef.current,
      rowsRef: sourceRowsRef,
      rowMapRef: sourceRowMapRef,
      rowIndexMapRef: sourceRowIndexMapRef,
    });
    const initialProjectionStore = createProjectionStore(
      initialChartType,
      initialRows,
      requestedProjectionSettingsRef.current || {},
      backendBindingRef.current,
    );
    initialProjectionStore.reset(initialRows);
    publishDrawingProjectionStore(initialProjectionStore);
    projectionGenerationRef.current += 1;
    syncDisplayDataRefsFromProjection({
      store: initialProjectionStore,
      rowsRef: displayRowsRef,
      rowMapRef: displayRowMapRef,
      rowIndexMapRef: displayRowIndexMapRef,
    });
    const placeholderAnchorTime = displayRowsRef.current.at(-1)?.time ?? null;
    ensurePanePlaceholderSeries(
      chart,
      panePlaceholderSeriesRef,
      initialSubPaneCount,
      placeholderAnchorTime,
    );
    setAuxiliaryDisplayState(initialDescriptor.axisMode === "derived-ordinal"
      ? {
          datasetKey: datasetKeyRef.current,
          rows: displayRowsRef.current,
          surfaceConfigKey: surfaceConfigKeyRef.current,
        }
      : { datasetKey: null, rows: [], surfaceConfigKey: null });
    const mainSeries = createMainSeries(chart, {
      chartType: initialChartType,
      data: initialRows,
      upColor,
      downColor,
      paneIndex: 0,
    });
    const futureTimeAxisSeries = createFutureTimeAxisSeries(chart, { paneIndex: 0 });
    // This surface resets around market rows; LWC's shared-axis reset also
    // includes the hidden future drawing carriers.
    chart.applyOptions({ handleScale: { axisDoubleClickReset: { time: false } } });
    chartRef.current = chart;
    activeSurfaceOwnerRef.current = {
      chart,
      datasetKey: initialDatasetKey,
      sourceInterval: intervalRef.current,
      paneHeightStorageKey: initialPaneHeightStorageKey,
      surfaceConfigKey: initialSurfaceConfigKey,
    };
    viewportControllerRef.current = createViewportController({
      chartProvider: () => chartRef.current,
      contentLogicalRangeProvider: () => resolveContentLogicalRange(chart.timeScale(), displayRowsRef.current),
    });
    mainSeriesRef.current = mainSeries;
    futureTimeAxisSeriesRef.current = futureTimeAxisSeries;
    futureTimeAxisDataRef.current = [];
    futureTimeAxisPlanKeyRef.current = null;
    futureTimeAxisPointCountRef.current = FUTURE_TIME_AXIS_INITIAL_POINTS;
    mainSeriesTypeRef.current = initialChartType;
    surfaceAxisModeRef.current = initialDescriptor.axisMode;
    mainSeriesReferenceRef.current = {
      series: mainSeries,
      signature: JSON.stringify(mainSeriesReferenceTrackerRef.current?.resolve(
        initialChartType,
        initialRows,
      ) ?? buildMainSeriesReferenceOptions(initialChartType, initialRows)),
    };
    const initialTargetMainPaneIndex = Math.max(0, activePaneIdsRef.current.indexOf("main"));
    materializedMainPaneIndexRef.current = moveMainPane(
      chart,
      mainSeries,
      initialTargetMainPaneIndex,
    ) ?? 0;
    reindexPanePlaceholderSeries(panePlaceholderSeriesRef);
    preparePaneLayout(chart, {
      storageKey: initialPaneHeightStorageKey,
      paneIds: activePaneIdsRef.current,
      subPaneCount: initialSubPaneCount,
      totalHeight,
      mainPaneIndex: materializedMainPaneIndexRef.current,
    });
    if (initialSubPaneCount > 0 || materializedMainPaneIndexRef.current !== 0) {
      materializePaneLayout(chart, container, { nudgeAxis: "height" });
    }
    if (pendingSurfaceViewportRef.current && displayRowsRef.current.length > 0) {
      isRestoringViewportRef.current = true;
      try {
        // Apply the remembered target surface before the first painted frame.
        // The later projection-sync restore remains as a fallback in case LWC
        // remaps logical indexes while committing the first complete dataset.
        const restored = restoreSurfaceViewport(
          viewportControllerRef.current,
          displayRowsRef.current,
          pendingSurfaceViewportRef.current,
          {
            axisMode: initialDescriptor.axisMode,
            datasetKey: initialDatasetKey,
            sourceInterval: initialSourceInterval,
            axisCarrierRows: futureTimeAxisDataRef.current,
            surfaceConfigKey: initialSurfaceConfigKey,
          },
        );
        if (restored) {
          materializePaneLayout(chart, container, { nudgeAxis: "height" });
        }
      } finally {
        isRestoringViewportRef.current = false;
      }
    }
    setSeriesReady((prev) => prev + 1);
    setDrawingSeriesGeneration((prev) => prev + 1);

    const handleCrosshairMove = (param: ChartCrosshairParam) => {
      if (isSyncingRef.current) return;
      const linkedState = linkedCrosshairRenderStateRef.current;
      if (linkedState?.chart === chart && param.sourceEvent === undefined) {
        const previousSyncing = isSyncingRef.current;
        isSyncingRef.current = true;
        try {
          restoreLinkedCrosshairAfterInternalRefresh(
            chart,
            mainSeriesRef.current,
            linkedState,
            param.sourceEvent,
          );
        } finally {
          isSyncingRef.current = previousSyncing;
        }
        return;
      }
      linkedCrosshairRenderStateRef.current = null;
      if (param.time == null) {
        paneCrosshairStore.publish(null);
        reportCrosshairMove(null);
        return;
      }
      const axisTime = typeof param.time === "number" || isOrdinalAxisTime(param.time)
        ? param.time
        : null;
      if (axisTime == null) {
        paneCrosshairStore.publish(null);
        reportCrosshairMove(null);
        return;
      }
      const displayRow = displayRowMapRef.current.get(axisTime);
      const displayIndex = displayRowIndexMapRef.current.get(axisTime);
      const sourceTime = resolveSourceTime(axisTime, displayRow);
      const sourceRow = sourceTime == null ? null : sourceRowMapRef.current.get(sourceTime);
      if (shouldUseLatestChartPaneLegend(sourceTime, displayRow, sourceRow)) {
        paneCrosshairStore.publish(null);
        reportCrosshairMove(null);
        return;
      }
      const includeVolume = initialDescriptor.axisMode === "time"
        || isLastDisplayTargetForSourceTime(displayRowsRef.current, displayIndex);
      const crosshairValue = buildMainSeriesCrosshairValue(
        sourceTime,
        displayRow || sourceRow,
        { includeVolume, volumeRow: sourceRow },
      );
      paneCrosshairStore.publish(axisTime, crosshairValue);
      reportCrosshairMove(crosshairValue);
    };

    const handleVisibleLogicalRangeChange = (range: VisibleLogicalRange) => {
      scheduleFutureTimeAxisCoverage();
      // Prepend changes the chart's logical indices synchronously, before
      // displayRowsRef is committed. Reconcile that state after the commit.
      if (!isSyncingRef.current) refreshScrolledAwayFromLatest(range);
      if (isChartPointerActiveRef.current && range) {
        chartPointerLogicalRangeChangedRef.current = true;
        markViewportRangeInteracted();
      }
      // Programmatic follow/resize also changes the view a reopened replay
      // must restore. Persist it without reporting it as a user/link gesture.
      if (range && !isSyncingRef.current && !isRestoringViewportRef.current) {
        scheduleVisibleRangeSave();
      }
      if (!shouldPublishUserViewportRange({
        isProgrammatic: isRestoringViewportRef.current,
        isSyncing: isSyncingRef.current,
        range,
        userGestureActive: isChartPointerActiveRef.current
          || viewportLinkWheelGestureActiveRef.current,
        userInteracted: userInteractedRef.current,
      }) || !range) return;
      const visibleRange = captureVisibleRange();
      publishViewportRangeChange(visibleRange);
      if (visibleRange) onUserViewportRangeChangeRef.current?.(visibleRange);
      if (!isChartPointerActiveRef.current && historyWheelGestureActiveRef.current) {
        evaluateHistoryEdgeGesture(range, { retireIfIdle: false });
      }
    };

    chart.subscribeCrosshairMove(handleCrosshairMove);
    chart.timeScale().subscribeVisibleLogicalRangeChange(handleVisibleLogicalRangeChange);

    return () => {
      linkedViewportReadyStateRef.current = false;
      const owner = activeSurfaceOwnerRef.current?.chart === chart
        ? activeSurfaceOwnerRef.current
        : {
            chart,
            datasetKey: initialDatasetKey,
            sourceInterval: initialSourceInterval,
            paneHeightStorageKey: initialPaneHeightStorageKey,
            surfaceConfigKey: initialSurfaceConfigKey,
          };
      const outgoingViewport = captureSurfaceViewport(chart, {
        axisMode: initialDescriptor.axisMode,
        datasetKey: owner.datasetKey,
        displayRows: displayRowsRef.current,
        surfaceConfigKey: owner.surfaceConfigKey,
        sourceInterval: owner.sourceInterval,
        axisCarrierRows: futureTimeAxisDataRef.current,
      });
      if (outgoingViewport) {
        rememberSurfaceViewport(surfaceViewportCache, outgoingViewport);
      }
      pendingSurfaceViewportRef.current = outgoingViewport;
      saveCurrentPaneHeights(chart, owner.paneHeightStorageKey);
      if (visibleRangeSaveTimerRef.current !== null) {
        clearTimeout(visibleRangeSaveTimerRef.current);
        visibleRangeSaveTimerRef.current = null;
      }
      if (leftHistoryFlushFrameRef.current != null) {
        cancelAnimationFrame(leftHistoryFlushFrameRef.current);
        leftHistoryFlushFrameRef.current = null;
      }
      transferredHistoryRef.current = null;
      if (transferredHistoryFrameRef.current !== null) {
        cancelAnimationFrame(transferredHistoryFrameRef.current);
        transferredHistoryFrameRef.current = null;
      }
      latestWindowScrollGate.reset();
      explicitLatestWindowRestoreRef.current = null;
      setLatestWindowRestorePending(false);
      rightWindowRestoreRef.current = null;
      // Stop exposing the old chart before touching the underlying LWC
      // instance.  During interval/session transitions its API object can
      // remain reachable briefly even though its internal time points have
      // already been cleared.
      chartRef.current = null;
      if (panePlaceholderSeriesRef.current.chart === chart) {
        panePlaceholderSeriesRef.current = { chart: null, seriesByPane: new Map() };
      }
      activeSurfaceOwnerRef.current = {
        chart: null,
        datasetKey: null,
        sourceInterval: null,
        paneHeightStorageKey: null,
        surfaceConfigKey: null,
      };
      mainSeriesRef.current = null;
      materializedMainPaneIndexRef.current = 0;
      futureTimeAxisSeriesRef.current = null;
      futureTimeAxisDataRef.current = [];
      futureTimeAxisPlanKeyRef.current = null;
      if (futureTimeAxisCoverageFrameRef.current != null) {
        cancelAnimationFrame(futureTimeAxisCoverageFrameRef.current);
        futureTimeAxisCoverageFrameRef.current = null;
      }
      futureTimeAxisCoveragePendingRef.current = false;
      isChartPointerActiveRef.current = false;
      chartPointerLogicalRangeChangedRef.current = false;
      mainSeriesTypeRef.current = null;
      mainSeriesReferenceRef.current = { series: null, signature: "" };
      mainSeriesReferenceTrackerRef.current?.reset();
      mainSeriesPriceFormatTrackerRef.current?.reset();
      sourceRowsRef.current = [];
      sourceRowMapRef.current = new Map();
      sourceRowIndexMapRef.current = new Map();
      displayRowsRef.current = [];
      displayRowMapRef.current = new Map();
      displayRowIndexMapRef.current = new Map();
      renderedMainSeriesDataRef.current = [];
      publishDrawingProjectionStore(null);
      projectionGenerationRef.current += 1;
      projectionRenderContextRef.current = null;
      indicatorSeriesRef.current = [];
      paneRenderStateRef.current = new Map();
      prevIndicatorKeyRef.current = "";
      const viewportController = viewportControllerRef.current;
      viewportControllerRef.current = null;
      viewportController?.dispose();
      try {
        chart.unsubscribeCrosshairMove(handleCrosshairMove);
        chart.timeScale().unsubscribeVisibleLogicalRangeChange(handleVisibleLogicalRangeChange);
      } catch { /* chart may already be disposing */ }
      paneCrosshairStore.clear();
      if (linkedCrosshairRenderStateRef.current?.chart === chart) {
        linkedCrosshairRenderStateRef.current = null;
      }
      reportCrosshairMove(null);
      const drawingBoundary = resolveDrawingSurfaceChartTypeBoundary(
        initialChartType,
        requestedChartTypeRef.current,
      );
      const drawingsPrepared = disposeChartPaneSurface(chart, {
        // Drawing primitives keep a requestUpdate callback supplied by their
        // owning series. Detach them before remove() so a later re-attach
        // cannot enqueue work on this disposed surface.
        beforeRemove: () => {
          let prepared = true;
          for (const api of drawingApisForSurface.values()) {
            try {
              prepared = api.prepareSurfaceDispose(drawingBoundary) !== false && prepared;
            } catch {
              prepared = false;
            }
          }
          return prepared;
        },
        afterRemove: () => {
          for (const api of drawingApisForSurface.values()) {
            try { api.completeSurfaceDispose(); } catch { /* best-effort terminal cleanup */ }
          }
          return true;
        },
      });
      if (!drawingsPrepared) {
        console.warn("[drawing-engine] surface disposal continued after drawing teardown failed closed");
      }
    };
  // Appearance has its own in-place update effects below. Replacing the surface
  // for a color edit also resets viewport/series ownership and can supersede an
  // appearance update made immediately before that edit.
  }, [captureVisibleRange, evaluateHistoryEdgeGesture, markViewportRangeInteracted, paneCrosshairStore, publishDrawingProjectionStore, publishViewportRangeChange, refreshScrolledAwayFromLatest, saveCurrentPaneHeights, scheduleFutureTimeAxisCoverage, scheduleVisibleRangeSave, surfaceConfigKey]);

  useEffect(() => {
    const wrapper = wrapperRef.current;
    if (!wrapper) return undefined;
    const resetPointerGesture = () => {
      const gesture = chartPointerGestureRef.current;
      gesture.kind = null;
      gesture.mainPanePlotStart = false;
      gesture.maxHorizontalMovementPx = 0;
      gesture.maxVerticalMovementPx = 0;
      gesture.startClientX = 0;
      gesture.startClientY = 0;
      gesture.touchIdentifier = null;
    };
    // Top-layer drawing editors still dispatch native events through this
    // wrapper. Check ownership before interpreting coordinates over the axis.
    const isControlGesture = (event: Event) => {
      const target = event.target instanceof Element ? event.target : null;
      return !!target?.closest(".pane-control-bar, .chart-axis-price, .chart-pane-separator") || isDrawingEditorPointerBoundary(wrapper, target);
    };
    const isTimeAxisPoint = (clientX: number, clientY: number) => {
      const chart = chartRef.current;
      const rect = containerRef.current?.getBoundingClientRect();
      if (!chart || !rect) return false;
      const scale = chart.timeScale();
      const x = clientX - rect.left;
      const y = clientY - rect.top;
      return x >= 0 && x <= scale.width() && y >= rect.height - scale.height() && y <= rect.height;
    };
    const resetTimeAxisAt = (clientX: number, clientY: number) => {
      if (!isTimeAxisPoint(clientX, clientY)) return;
      markViewportRangeInteracted();
      viewportControllerRef.current?.resetToDefault();
    };
    const resetTimeAxis = (event: MouseEvent) => {
      if (!isControlGesture(event)) resetTimeAxisAt(event.clientX, event.clientY);
    };
    let lastTimeAxisTap: { x: number; y: number; time: number } | null = null;
    const resetTimeAxisTap = (event: TouchEvent) => {
      const touch = event.changedTouches[0];
      if (isControlGesture(event) || !touch || event.touches.length || !isTimeAxisPoint(touch.clientX, touch.clientY)) {
        lastTimeAxisTap = null;
        return;
      }
      const prior = lastTimeAxisTap;
      lastTimeAxisTap = { x: touch.clientX, y: touch.clientY, time: event.timeStamp };
      if (prior && event.timeStamp - prior.time < 500
        && Math.hypot(touch.clientX - prior.x, touch.clientY - prior.y) < 30) {
        lastTimeAxisTap = null;
        resetTimeAxisAt(touch.clientX, touch.clientY);
      }
    };
    const beginPointerGesture = (
      kind: ChartPointerGestureState["kind"],
      clientX: number,
      clientY: number,
      touchIdentifier: number | null,
      eligiblePointer: boolean,
    ) => {
      const containerRect = containerRef.current?.getBoundingClientRect?.() ?? null;
      const plotRect = chartAdapter.getMainPanePlotRect?.() ?? null;
      const gesture = chartPointerGestureRef.current;
      gesture.kind = kind;
      gesture.mainPanePlotStart = eligiblePointer
        && !drawingEngineToolActive
        && isMainPanePlotPointerStart({
          clientX,
          clientY,
          containerRect,
          plotRect,
        });
      gesture.maxHorizontalMovementPx = 0;
      gesture.maxVerticalMovementPx = 0;
      gesture.startClientX = clientX;
      gesture.startClientY = clientY;
      gesture.touchIdentifier = touchIdentifier;
      chartPointerLogicalRangeChangedRef.current = false;
      isChartPointerActiveRef.current = true;
    };
    const markMousePointerActive = (event: MouseEvent) => {
      if (isControlGesture(event)) return;
      beginPointerGesture("mouse", event.clientX, event.clientY, null, event.button === 0);
    };
    const markTouchPointerActive = (event: TouchEvent) => {
      if (isControlGesture(event)) return;
      const touch = event.touches.length === 1 ? event.touches[0] : null;
      beginPointerGesture(
        "touch",
        touch?.clientX ?? Number.NaN,
        touch?.clientY ?? Number.NaN,
        touch?.identifier ?? null,
        touch !== null,
      );
    };
    const trackPointerMovement = (clientX: number, clientY: number) => {
      if (!isChartPointerActiveRef.current) return;
      const gesture = chartPointerGestureRef.current;
      gesture.maxHorizontalMovementPx = Math.max(
        gesture.maxHorizontalMovementPx,
        Math.abs(clientX - gesture.startClientX),
      );
      gesture.maxVerticalMovementPx = Math.max(
        gesture.maxVerticalMovementPx,
        Math.abs(clientY - gesture.startClientY),
      );
    };
    const trackMouseMovement = (event: MouseEvent) => {
      if (chartPointerGestureRef.current.kind !== "mouse") return;
      trackPointerMovement(event.clientX, event.clientY);
    };
    const trackTouchMovement = (event: TouchEvent) => {
      const gesture = chartPointerGestureRef.current;
      if (gesture.kind !== "touch" || event.touches.length !== 1) {
        gesture.mainPanePlotStart = false;
        return;
      }
      const touch = event.touches[0];
      if (!touch || touch.identifier !== gesture.touchIdentifier) {
        gesture.mainPanePlotStart = false;
        return;
      }
      trackPointerMovement(touch.clientX, touch.clientY);
    };
    const saveNativePaneHeights = () => {
      if (activeSubPanes.length > 0) saveCurrentPaneHeights();
    };
    const releasePointer = () => {
      const pointerActive = isChartPointerActiveRef.current;
      const logicalRangeChanged = chartPointerLogicalRangeChangedRef.current;
      const gesture = chartPointerGestureRef.current;
      const mainPanePlotStart = gesture.mainPanePlotStart;
      const maxHorizontalMovementPx = gesture.maxHorizontalMovementPx;
      const maxVerticalMovementPx = gesture.maxVerticalMovementPx;
      isChartPointerActiveRef.current = false;
      chartPointerLogicalRangeChangedRef.current = false;
      resetPointerGesture();
      if (!pointerActive) return;
      saveNativePaneHeights();
      const confirmedHorizontalPan = isConfirmedMainPaneHorizontalPan({
        drawingToolActive: drawingEngineToolActive,
        logicalRangeChanged,
        mainPanePlotStart,
        maxHorizontalMovementPx,
        maxVerticalMovementPx,
        pointerActive,
      });
      if (confirmedHorizontalPan) {
        issueHistoryInteractionTicket();
        const range = chartRef.current?.timeScale().getVisibleLogicalRange() ?? null;
        if (range) evaluateHistoryEdgeGesture(range);
      }
      if (shouldInvalidateDrawingFrameOnPointerRelease({
        drawingToolActive: drawingEngineToolActive,
        logicalRangeChanged,
        mainPanePlotStart,
        maxHorizontalMovementPx,
        maxVerticalMovementPx,
        pointerActive,
      })) {
        notifyDrawingFrameInvalidation();
      }
      if (futureTimeAxisCoveragePendingRef.current) scheduleFutureTimeAxisCoverage();
    };
    const handleWheel = (event: WheelEvent) => {
      if (isControlGesture(event)) return;
      if (event.deltaX !== 0 || event.deltaY !== 0) {
        viewportLinkWheelGestureActiveRef.current = true;
        if (viewportLinkWheelGestureTimerRef.current != null) {
          clearTimeout(viewportLinkWheelGestureTimerRef.current);
        }
        viewportLinkWheelGestureTimerRef.current = setTimeout(() => {
          viewportLinkWheelGestureTimerRef.current = null;
          viewportLinkWheelGestureActiveRef.current = false;
        }, HISTORY_WHEEL_GESTURE_IDLE_MS);
        markViewportRangeInteracted();
      }
      const containerRect = containerRef.current?.getBoundingClientRect?.() ?? null;
      const plotRect = chartAdapter.getMainPanePlotRect?.() ?? null;
      const validWheel = shouldIssueHistoryTicketForWheel({
        deltaX: event.deltaX,
        deltaY: event.deltaY,
        drawingToolActive: drawingEngineToolActive,
        mainPanePlotStart: isMainPanePlotPointerStart({
          clientX: event.clientX,
          clientY: event.clientY,
          containerRect,
          plotRect,
        }),
      });
      if (!validWheel) return;
      if (!historyWheelGestureActiveRef.current) {
        historyWheelGestureActiveRef.current = true;
        issueHistoryInteractionTicket();
      }
      if (historyWheelGestureTimerRef.current != null) {
        clearTimeout(historyWheelGestureTimerRef.current);
      }
      historyWheelGestureTimerRef.current = setTimeout(() => {
        historyWheelGestureTimerRef.current = null;
        historyWheelGestureActiveRef.current = false;
        const range = chartRef.current?.timeScale().getVisibleLogicalRange() ?? null;
        if (range) evaluateHistoryEdgeGesture(range);
      }, HISTORY_WHEEL_GESTURE_IDLE_MS);
    };
    wrapper.addEventListener("wheel", handleWheel, { capture: true, passive: true });
    wrapper.addEventListener("dblclick", resetTimeAxis);
    wrapper.addEventListener("touchend", resetTimeAxisTap, { passive: true });
    wrapper.addEventListener("mousedown", markMousePointerActive);
    wrapper.addEventListener("touchstart", markTouchPointerActive, { passive: true });
    window.addEventListener("mousemove", trackMouseMovement);
    window.addEventListener("touchmove", trackTouchMovement, { passive: true });
    window.addEventListener("mouseup", releasePointer);
    window.addEventListener("touchend", releasePointer, { passive: true });
    window.addEventListener("touchcancel", releasePointer, { passive: true });
    window.addEventListener("blur", releasePointer);
    return () => {
      wrapper.removeEventListener("wheel", handleWheel, true);
      wrapper.removeEventListener("dblclick", resetTimeAxis);
      wrapper.removeEventListener("touchend", resetTimeAxisTap);
      wrapper.removeEventListener("mousedown", markMousePointerActive);
      wrapper.removeEventListener("touchstart", markTouchPointerActive);
      window.removeEventListener("mousemove", trackMouseMovement);
      window.removeEventListener("touchmove", trackTouchMovement);
      window.removeEventListener("mouseup", releasePointer);
      window.removeEventListener("touchend", releasePointer);
      window.removeEventListener("touchcancel", releasePointer);
      window.removeEventListener("blur", releasePointer);
      isChartPointerActiveRef.current = false;
      chartPointerLogicalRangeChangedRef.current = false;
      historyWheelGestureActiveRef.current = false;
      viewportLinkWheelGestureActiveRef.current = false;
      if (historyWheelGestureTimerRef.current != null) {
        clearTimeout(historyWheelGestureTimerRef.current);
        historyWheelGestureTimerRef.current = null;
      }
      if (viewportLinkWheelGestureTimerRef.current != null) {
        clearTimeout(viewportLinkWheelGestureTimerRef.current);
        viewportLinkWheelGestureTimerRef.current = null;
      }
      resetPointerGesture();
    };
  }, [
    activeSubPanes.length,
    chartAdapter,
    drawingEngineToolActive,
    evaluateHistoryEdgeGesture,
    issueHistoryInteractionTicket,
    markViewportRangeInteracted,
    notifyDrawingFrameInvalidation,
    saveCurrentPaneHeights,
    scheduleFutureTimeAxisCoverage,
    settleDatasetViewportTransfer,
  ]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const applyAppearance = () => {
      applyChartPaneAppearance(chart, {
        theme,
        inheritApplicationTheme,
        customBg,
        timezone,
        interval,
        ...(timeFormatter ? { timeFormatter } : {}),
        ...(tickMarkFormatter ? { tickMarkFormatter } : {}),
        ...(tickMarkMaxCharacterLength !== undefined
          ? { tickMarkMaxCharacterLength }
          : {}),
      });
      chart.applyOptions({ layout: buildPaneLayoutOptions({ enableResize: false }) });
      appliedAppearanceIntervalRef.current = interval;
      notifyDrawingFrameInvalidation();
    };
    if (appliedAppearanceIntervalRef.current === interval) {
      applyAppearance();
      return undefined;
    }

    const scheduledMainSeries = mainSeriesRef.current;
    const fallbackMainData = renderedMainSeriesDataRef.current;
    const scheduledMainGeneration = renderedMainSeriesGenerationRef.current;
    const scheduledProjectionGeneration = projectionGenerationRef.current;
    const scheduledDatasetKey = datasetKeyRef.current;
    const scheduledTargetPublicationPending = Boolean(
      dataMeta?.optimistic === true
      && dataMeta.targetSeriesKey === scheduledDatasetKey
    );
    const frameId = requestAnimationFrame(() => {
      if (chartRef.current !== chart) return;
      try {
        if (!shouldReplayIntervalTransitionSeries({
          currentCommittedProjectionGeneration: committedProjectionGenerationRef.current,
          currentProjectionGeneration: projectionGenerationRef.current,
          currentSeries: mainSeriesRef.current,
          currentSeriesKey: seriesStoreRef.current?.seriesKey ?? null,
          scheduledDatasetKey,
          scheduledProjectionGeneration,
          scheduledSeries: scheduledMainSeries,
          targetPublicationPending: scheduledTargetPublicationPending,
        })) {
          recordPerfEvent("chart.intervalTransition.reindexSkipped", {
            datasetKey: scheduledDatasetKey,
            paneId: "single-chart",
            reason: "target-projection-committed",
          });
          return;
        }
        const futureTimeAxisPoints = replaceFutureTimeAxisData(
          chartRef.current,
          futureTimeAxisSeriesRef.current,
          futureTimeAxisDataRef.current,
        );
        const currentMainSeries = mainSeriesRef.current;
        const currentMainData = renderedMainSeriesDataRef.current;
        const replayMainData = resolveIntervalTransitionReplayData({
          currentData: currentMainData,
          currentGeneration: renderedMainSeriesGenerationRef.current,
          currentSeries: currentMainSeries,
          fallbackData: fallbackMainData,
          scheduledGeneration: scheduledMainGeneration,
          scheduledSeries: scheduledMainSeries,
        });
        const mainPoints = resyncSeriesTimeScaleIndexes(currentMainSeries, replayMainData);
        let indicatorPoints = 0;
        let indicatorSeries = 0;
        for (const entry of indicatorSeriesRef.current) {
          const points = resyncSeriesTimeScaleIndexes(entry.series, entry.data);
          if (points <= 0) continue;
          indicatorPoints += points;
          indicatorSeries += 1;
        }
        if (mainPoints > 0) {
          recordPerfEvent("chart.candleSeries.setData", {
            paneId: "main",
            points: mainPoints,
            reason: "interval-transition-reindex",
          });
        }
        if (futureTimeAxisPoints > 0) {
          recordPerfEvent("chart.futureTimeAxis.setData", {
            paneId: "main",
            points: futureTimeAxisPoints,
            reason: "interval-transition-reindex",
          });
        }
        if (indicatorSeries > 0) {
          recordPerfEvent("chart.indicatorSeries.setData", {
            paneId: "single-chart",
            path: "interval-transition-reindex",
            points: indicatorPoints,
            series: indicatorSeries,
          });
        }
      } catch (error) {
        recordPerfEvent("chart.intervalTransition.reindexError", {
          message: error instanceof Error ? describeError(error, error.message) : String(error),
          paneId: "single-chart",
        });
      } finally {
        applyAppearance();
      }
    });
    return () => cancelAnimationFrame(frameId);
  }, [chartAdapter, customBg, dataMeta?.optimistic, dataMeta?.targetSeriesKey, extensionTheme, interval, locale, notifyDrawingFrameInvalidation, theme, inheritApplicationTheme, tickMarkFormatter, tickMarkMaxCharacterLength, timeFormatter, timezone]);

  const latestWindowMissing = rightWindowTruncated ?? Boolean(seriesStore?.rightTruncated);
  const showReturnToLatest = scrolledAwayFromLatest
    || (latestWindowMissing && Boolean(onRestoreLatestWindow || onNeedMoreRight));
  // The built-in axis tag follows the last visible bar. A live quote or a
  // return action owns both the tag and its line, including after a series swap.
  const customPriceTag = axisQuote !== null || showReturnToLatest;
  const nativePriceVisible = !latestWindowMissing && !customPriceTag;
  useEffect(() => {
    const activeType = mainSeriesTypeRef.current || resolvedChartType;
    mainSeriesRef.current?.applyOptions({
      ...buildMainSeriesStyleOptions(activeType, { upColor, downColor }),
      crosshairMarkerVisible: showCrosshairDetails && !drawingEngineToolActive,
      lastValueVisible: nativePriceVisible,
      priceLineVisible: nativePriceVisible,
    });
    notifyDrawingFrameInvalidation();
  }, [downColor, drawingEngineToolActive, drawingSeriesGeneration, nativePriceVisible, notifyDrawingFrameInvalidation, resolvedChartType, seriesReady, showCrosshairDetails, upColor]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.applyOptions({
      crosshair: buildCrosshairOptions(showCrosshairDetails),
    });
  }, [seriesReady, showCrosshairDetails]);

  useEffect(() => {
    const container = containerRef.current;
    const overlay = cursorOverlayRef.current;
    if (!container || !overlay || !cursorOverlayClass) {
      if (overlay) overlay.style.display = "none";
      return undefined;
    }

    const point = { x: 0, y: 0 };
    const updateCursor = (event: PointerEvent) => {
      if (event.pointerType === "touch") {
        overlay.style.display = "none";
        return;
      }
      const plotRect = chartAdapter.getMainPanePlotRect?.() ?? null;
      const isVisible = resolveCursorOverlayPoint(
        cursorOverlayGeometryCache,
        event.clientX,
        event.clientY,
        plotRect,
        point,
      );
      if (!isVisible) {
        overlay.style.display = "none";
        return;
      }
      overlay.style.display = "block";
      overlay.style.transform = `translate3d(${point.x}px, ${point.y}px, 0) translate(-50%, -50%)`;
    };
    const enterCursor = (event: PointerEvent) => {
      cursorOverlayGeometryCache.invalidate();
      cursorOverlayGeometryCache.capture(container);
      updateCursor(event);
    };
    const hideCursor = () => {
      overlay.style.display = "none";
    };
    const unsubscribeGeometryRefresh = subscribeCursorOverlayGeometryRefresh({
      cache: cursorOverlayGeometryCache,
      container,
    });

    container.addEventListener("pointermove", updateCursor);
    container.addEventListener("pointerenter", enterCursor);
    container.addEventListener("pointerleave", hideCursor);
    return () => {
      hideCursor();
      unsubscribeGeometryRefresh();
      container.removeEventListener("pointermove", updateCursor);
      container.removeEventListener("pointerenter", enterCursor);
      container.removeEventListener("pointerleave", hideCursor);
    };
  }, [
    activePaneIdsKey,
    chartAdapter,
    collapsedPaneIds,
    cursorOverlayClass,
    cursorOverlayGeometryCache,
    maximizedPaneId,
    paneHeightStorageKey,
    seriesReady,
  ]);

  useEffect(() => {
    const chart = chartRef.current;
    const previousSeries = mainSeriesRef.current;
    if (!chart
      || !previousSeries
      || !mainSeriesTypeRef.current
      || mainSeriesTypeRef.current === resolvedChartType) return;

    const rows = rowsFromStore(seriesStore);
    const visibleRange = captureVisibleRange();
    const drawingApi = drawingApiRef.current;
    let drawingPreparationAttempted = false;
    let drawingSurfacePrepared = false;
    let mainSeriesReplaced = false;
    try {
      isSyncingRef.current = true;
      const previousType = mainSeriesTypeRef.current;
      const previousDescriptor = getChartTypeDescriptor(previousType);
      const nextDescriptor = getChartTypeDescriptor(resolvedChartType);
      if (previousDescriptor.axisMode !== nextDescriptor.axisMode) {
        throw new Error("switching horizontal-axis modes requires recreating the chart surface");
      }
      const nextProjectionStore = createProjectionStore(
        resolvedChartType,
        rows,
        projectionSettings,
        backendBindingRef.current,
      );
      const projectionPatch = nextProjectionStore.reset(rows);
      const displayRows = nextProjectionStore.displaySnapshot();
      const renderedPatch = buildMainSeriesProjectionPatch({
        displayRows,
        previousSeriesData: [],
        projectionPatch,
        renderOptions: {
          ...mainSeriesRenderContext,
          chartType: resolvedChartType,
        },
      });
      const nextSeriesData = materializeMainSeriesProjectionPatch(renderedPatch);
      if (drawingApi) {
        drawingPreparationAttempted = true;
        drawingSurfacePrepared = prepareDrawingSurfaceForSeriesReplacement(
          () => drawingApi.prepareSurfaceDispose({
            kind: "chart-type",
            beforeValue: previousType,
            afterValue: resolvedChartType,
          }),
          () => setDrawingSeriesGeneration((prev) => prev + 1),
        );
        if (!drawingSurfacePrepared) {
          console.warn("SingleChartPanes: drawing surface blocked the main-series replacement");
          return;
        }
      }
      const result = replaceMainSeries(chart, previousSeries, {
        chartType: resolvedChartType,
        data: rows,
        downColor,
        indicatorBarColorMap,
        paneIndex: resolveMainPaneIndex(
          chart,
          previousSeries,
          materializedMainPaneIndexRef.current,
        ),
        previousSeriesData: renderedMainSeriesDataRef.current,
        seriesData: nextSeriesData,
        upColor,
      });

      mainSeriesRef.current = result.series;
      materializedMainPaneIndexRef.current = resolveMainPaneIndex(
        chart,
        result.series,
        materializedMainPaneIndexRef.current,
      );
      mainSeriesTypeRef.current = result.chartType;
      mainSeriesReplaced = true;
      notifyDrawingFrameInvalidation();
      // Publish drawing invalidation immediately after the irreversible series
      // replacement. Later projection/layout work may throw, but the drawing
      // lifecycle must still receive a generation and rebind every entity.
      drawingApi?.invalidateSurfaceCredentialsForSeriesReplacement();
      setDrawingSeriesGeneration((prev) => prev + 1);
      renderedMainSeriesDataRef.current = result.data;
      renderedMainSeriesGenerationRef.current += 1;
      publishDrawingProjectionStore(nextProjectionStore);
      projectionGenerationRef.current += 1;
      committedProjectionGenerationRef.current = projectionGenerationRef.current;
      projectionRenderContextRef.current = mainSeriesRenderContext;
      syncSourceDataRefsFromStore({
        store: seriesStore,
        rowsRef: sourceRowsRef,
        rowMapRef: sourceRowMapRef,
        rowIndexMapRef: sourceRowIndexMapRef,
      });
      syncDisplayDataRefsFromProjection({
        store: nextProjectionStore,
        rowsRef: displayRowsRef,
        rowMapRef: displayRowMapRef,
        rowIndexMapRef: displayRowIndexMapRef,
      });
      if (activeSurfaceOwnerRef.current?.chart === chart) {
        activeSurfaceOwnerRef.current = {
          ...activeSurfaceOwnerRef.current,
          datasetKey: datasetKeyRef.current,
          sourceInterval: intervalRef.current,
          surfaceConfigKey: surfaceConfigKeyRef.current,
        };
      }
      ensurePanePlaceholderSeries(
        chart,
        panePlaceholderSeriesRef,
        activeSubPaneCountRef.current,
        displayRowsRef.current.at(-1)?.time ?? null,
        { mainPaneIndex: materializedMainPaneIndexRef.current },
      );
      setAuxiliaryDisplayState(nextDescriptor.axisMode === "derived-ordinal"
        ? {
            datasetKey: datasetKeyRef.current,
            rows: displayRowsRef.current,
            surfaceConfigKey: surfaceConfigKeyRef.current,
          }
        : { datasetKey: null, rows: [], surfaceConfigKey: null });
      mainSeriesReferenceRef.current = {
        series: result.series,
        signature: JSON.stringify(mainSeriesReferenceTrackerRef.current?.resolve(
          resolvedChartType,
          rows,
        ) ?? buildMainSeriesReferenceOptions(resolvedChartType, rows)),
      };

      if (visibleRange) chartAdapter.restoreVisibleRange(visibleRange);
      recordPerfEvent("chart.mainSeries.switch", {
        bars: result.data.length,
        from: previousType,
        to: resolvedChartType,
      });
      setSeriesReady((prev) => prev + 1);
    } catch (error) {
      if (drawingPreparationAttempted && !mainSeriesReplaced) {
        // replaceMainSeries retained/rolled back the old series after drawings
        // began preparing. Re-enter same-symbol binding after complete,
        // partial, or throwing preparation to restore the retained surface.
        setDrawingSeriesGeneration((prev) => prev + 1);
      }
      console.warn("SingleChartPanes: failed to switch main chart type:", error);
    } finally {
      isSyncingRef.current = false;
    }
  }, [
    captureVisibleRange,
    chartAdapter,
    downColor,
    indicatorBarColorMap,
    mainSeriesRenderContext,
    notifyDrawingFrameInvalidation,
    projectionSettings,
    publishDrawingProjectionStore,
    resolvedChartType,
    seriesStore,
    upColor,
  ]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const mainPaneIndex = resolveMainPaneIndex(
      chart,
      mainSeriesRef.current,
      materializedMainPaneIndexRef.current,
    );
    materializedMainPaneIndexRef.current = mainPaneIndex;
    chart.priceScale("right", mainPaneIndex).applyOptions({
      invertScale: !!invertScale,
      mode: priceScaleMode ?? 0,
    });
    notifyDrawingFrameInvalidation();
  }, [invertScale, notifyDrawingFrameInvalidation, priceScaleMode, seriesReady]);

  const resetAutoScale = useCallback(() => {
    try {
      const chart = chartRef.current;
      const mainPaneIndex = resolveMainPaneIndex(
        chart,
        mainSeriesRef.current,
        materializedMainPaneIndexRef.current,
      );
      materializedMainPaneIndexRef.current = mainPaneIndex;
      chart?.priceScale("right", mainPaneIndex).applyOptions({ autoScale: true });
      notifyDrawingFrameInvalidation();
    } catch { /* */ }
  }, [notifyDrawingFrameInvalidation]);

  useEffect(() => {
    const chart = chartRef.current;
    const activeOwner = activeSurfaceOwnerRef.current;
    linkedViewportReadyStateRef.current = false;
    const outgoingDatasetKey = activeOwner?.chart === chart
      ? activeOwner.datasetKey
      : null;
    const rememberedViewport = selectSurfaceViewportSnapshot(
      surfaceViewportCacheRef.current,
      {
        datasetKey,
        surfaceConfigKey: surfaceConfigKeyRef.current,
      },
    ).snapshot;
    const transferredViewport = transferSurfaceViewportSnapshot(
      datasetViewportTransferRef.current,
      {
        fromDatasetKey: outgoingDatasetKey,
        toDatasetKey: datasetKey,
      },
    );
    const pendingViewport = selectPeriodViewportRestore(transferredViewport, rememberedViewport);
    const transferredFrom = transferredViewport?.sourceRange?.from;
    // Axis source-time bounds retain the requested interval even if an ordinal
    // projection first publishes only a sparse tail before its history arrives.
    transferredHistoryRef.current = transferredFrom !== undefined && Number.isFinite(transferredFrom)
      ? new TransferredViewportHistory(datasetKey, transferredFrom)
      : null;
    scheduleTransferredHistoryFill();
    recordPerfEvent("chart.viewport.handoff", {
      captured: datasetViewportTransferRef.current !== null,
      sourceMatches: datasetViewportTransferRef.current?.datasetKey === outgoingDatasetKey,
      transferred: transferredViewport !== null,
      remembered: rememberedViewport !== null,
    });
    boundSurfaceViewportAnchorRef.current = null;
    pendingDatasetViewportTransferRequestRef.current = transferredViewport !== null
      ? datasetViewportTransferRef.current
      : null;
    liveSessionViewportRef.current = null;
    if (rememberedViewport === null
      && transferredViewport === null
      && datasetViewportTransferRef.current !== null
      && datasetViewportTransferRef.current.datasetKey !== datasetKey) {
      settleDatasetViewportTransfer("superseded");
    }
    if (pendingViewport !== null) {
      pendingSurfaceViewportRef.current = pendingViewport;
    } else if (pendingSurfaceViewportRef.current?.datasetKey !== datasetKey) {
      pendingSurfaceViewportRef.current = null;
    }
    if (futureTimeAxisCoverageFrameRef.current != null) {
      cancelAnimationFrame(futureTimeAxisCoverageFrameRef.current);
      futureTimeAxisCoverageFrameRef.current = null;
    }
    futureTimeAxisCoveragePendingRef.current = false;
    clearFutureTimeAxis({ force: true, resetPointCount: true });
    const subPaneCount = activeSubPaneCountRef.current;
    trimPanePlaceholderSeries(chart, panePlaceholderSeriesRef, subPaneCount + 1);
    clearAuxiliaryChartState({
      chart,
      indicatorSeriesRef,
      paneRenderStateRef,
      prevIndicatorKeyRef,
      reason: "dataset-change",
      retainPaneCount: subPaneCount + 1,
    });
    const wrapper = wrapperRef.current;
    const totalHeight = wrapper?.getBoundingClientRect?.().height || wrapper?.clientHeight || 0;
    const mainPaneIndex = resolveMainPaneIndex(
      chart,
      mainSeriesRef.current,
      materializedMainPaneIndexRef.current,
    );
    materializedMainPaneIndexRef.current = mainPaneIndex;
    ensurePanePlaceholderSeries(
      chart,
      panePlaceholderSeriesRef,
      subPaneCount,
      null,
      { mainPaneIndex },
    );
    preparePaneLayout(chart, {
      storageKey: paneHeightStorageKeyRef.current,
      paneIds: activePaneIdsRef.current,
      subPaneCount,
      totalHeight,
      mainPaneIndex,
    });
    if (subPaneCount > 0) {
      materializeRuntimePaneLayout(chart, containerRef.current);
    }
    leftHistoryDemandDatasetRef.current = null;
    leftHistoryInteractionGenerationRef.current = 0;
    leftHistoryConsumedGenerationRef.current = 0;
    historyWheelGestureActiveRef.current = false;
    if (historyWheelGestureTimerRef.current != null) {
      clearTimeout(historyWheelGestureTimerRef.current);
      historyWheelGestureTimerRef.current = null;
    }
    rightWindowRestoreRef.current = null;
    if (leftHistoryFlushFrameRef.current != null) {
      cancelAnimationFrame(leftHistoryFlushFrameRef.current);
      leftHistoryFlushFrameRef.current = null;
    }
    latestWindowScrollGateRef.current.reset();
    explicitLatestWindowRestoreRef.current = null;
    setLatestWindowRestorePending(false);
    if (pendingViewport !== null) {
      // displayRowsRef still belongs to the outgoing dataset in this effect.
      // Keep the transfer pending until the target store has committed; an
      // early restore here consumed the snapshot against the wrong interval.
      hasRestoredRangeRef.current = false;
      lastViewportRestoreSourceRef.current = null;
      provisionalFitRef.current = null;
      savedFitCheckRef.current = null;
      // The main LWC series stays mounted, but drawing/auxiliary consumers must
      // not observe the outgoing projection under the incoming dataset key.
      setDrawingSurfaceDataKey(null);
      setDrawingPaneDataAnchors(new Map());
      setAuxiliaryDisplayState({ datasetKey: null, rows: [], surfaceConfigKey: null });
      publishDrawingProjectionStore(null);
      recordPerfEvent("chart.viewport.datasetTransfer", {
        applied: false,
        bars: 0,
        datasetKey,
        outgoingDatasetKey,
        pending: true,
        source: rememberedViewport !== null ? "remembered" : "transfer",
      });
      return;
    }
    userInteractedRef.current = false;
    followLatestDisabledRef.current = false;
    hasRestoredRangeRef.current = false;
    lastViewportRestoreSourceRef.current = null;
    provisionalFitRef.current = null;
    savedFitCheckRef.current = null;
    // The mounted series still contains the outgoing dataset. An empty cache
    // would turn an empty incoming synthetic projection into a no-op, leaving
    // old bricks visible beneath the new interval label until history arrives.
    // Unknown contents force the next projection to commit a full setData,
    // including setData([]), while keeping the chart/viewport object alive.
    renderedMainSeriesDataRef.current = null;
    drawingSourceTimeHorizonRef.current = null;
    displayRowsRef.current = [];
    displayRowMapRef.current = new Map();
    displayRowIndexMapRef.current = new Map();
    publishDrawingProjectionStore(null);
    setDrawingSurfaceDataKey(null);
    setDrawingPaneDataAnchors(new Map());
    setAuxiliaryDisplayState({ datasetKey: null, rows: [], surfaceConfigKey: null });
    projectionGenerationRef.current += 1;
    projectionRenderContextRef.current = null;
    viewportControllerRef.current?.resetSession();
  }, [
    clearFutureTimeAxis,
    datasetKey,
    materializeRuntimePaneLayout,
    publishDrawingProjectionStore,
    scheduleTransferredHistoryFill,
    settleDatasetViewportTransfer,
  ]);

  // #572: a fit to a window too short to fill the pane stays provisional
  // until the user or a placement moves the view.
  const markSessionFit = useCallback((sessionKey: string | null) => {
    provisionalFitRef.current = surfaceAxisModeRef.current !== "derived-ordinal"
      && viewportControllerRef.current?.contentFitIsFewBar()
      ? { datasetKey: sessionKey, bars: displayRowsRef.current.length } : null;
  }, []);

  // After a commit rendered: rows added to a provisional fit refit the view,
  // so history that arrives after a few-bar first window is shown whole.
  const refitProvisionalFit = useCallback((displayRows: readonly DisplayRow[]): boolean => {
    const fit = provisionalFitRef.current;
    if (!fit) return false;
    if (fit.datasetKey !== (datasetKeyRef.current ?? null) || userInteractedRef.current
      || pendingSurfaceViewportRef.current !== null || boundSurfaceViewportAnchorRef.current !== null
      || (followLatestRef.current && !followLatestDisabledRef.current)
      || surfaceAxisModeRef.current === "derived-ordinal") {
      provisionalFitRef.current = null;
      return false;
    }
    if (displayRows.length <= fit.bars || !viewportControllerRef.current?.refitContent()) return false;
    markSessionFit(fit.datasetKey);
    recordPerfEvent("chart.viewport.provisionalRefit", {
      bars: displayRows.length, datasetKey: fit.datasetKey, previousBars: fit.bars,
      provisional: provisionalFitRef.current !== null,
    });
    return true;
  }, [markSessionFit]);

  // 1.0.0 saved the spacing of a fit to a few-bar first window, and every
  // reopen restored it (#572). A saved spacing that is exactly a fit of the
  // drawn pane width and wider than the default is that fit, not a zoom the
  // user made, so fit the window instead. The chart settles its plot width
  // (the price axis depends on what is visible) only when it draws the
  // restored zoom, so the check runs over the next frames.
  const savedFitCheckFrameRef = useRef<number | null>(null);
  const scheduleSavedFitCheck = useCallback((check: SavedFitCheck) => {
    savedFitCheckRef.current = check;
    if (savedFitCheckFrameRef.current !== null) cancelAnimationFrame(savedFitCheckFrameRef.current);
    let frames = 0;
    const step = () => {
      savedFitCheckFrameRef.current = null;
      const controller = viewportControllerRef.current;
      if (savedFitCheckRef.current !== check) return;
      if (!controller || check.datasetKey !== (datasetKeyRef.current ?? null) || userInteractedRef.current
        || pendingSurfaceViewportRef.current !== null || boundSurfaceViewportAnchorRef.current !== null) {
        savedFitCheckRef.current = null;
        return;
      }
      if (!controller.spacingIsFewBarFit(check.barSpacing)) {
        frames += 1;
        if (frames < SAVED_FIT_CHECK_FRAMES) savedFitCheckFrameRef.current = requestAnimationFrame(step);
        else savedFitCheckRef.current = null;
        return;
      }
      savedFitCheckRef.current = null;
      let refit = false;
      isRestoringViewportRef.current = true;
      try {
        refit = controller.refitContent();
      } finally {
        isRestoringViewportRef.current = false;
      }
      if (refit) markSessionFit(check.datasetKey);
      recordPerfEvent("chart.viewport.savedFewBarFit", {
        applied: refit, barSpacing: check.barSpacing, bars: displayRowsRef.current.length,
        datasetKey: check.datasetKey, provisional: provisionalFitRef.current !== null,
      });
      if (!refit) return;
      publishViewportRangeChange();
      scheduleVisibleRangeSave();
    };
    savedFitCheckFrameRef.current = requestAnimationFrame(step);
  }, [markSessionFit, publishViewportRangeChange, scheduleVisibleRangeSave]);
  useEffect(() => () => {
    if (savedFitCheckFrameRef.current !== null) cancelAnimationFrame(savedFitCheckFrameRef.current);
    savedFitCheckFrameRef.current = null;
  }, []);

  const sessionViewportInputsRef = useRef({ dataMeta, datasetKey, savedVisibleRange, seriesStore });
  useLayoutEffect(() => {
    sessionViewportInputsRef.current = { dataMeta, datasetKey, savedVisibleRange, seriesStore };
  }, [dataMeta, datasetKey, savedVisibleRange, seriesStore]);
  const restorePaintedSessionViewport = useCallback(() => {
    const { dataMeta, datasetKey, savedVisibleRange, seriesStore } = sessionViewportInputsRef.current;
    const painted = paintedSourceRef.current;
    // Admission is synchronous; a shared scheduler can defer its LWC write.
    // Never consume a session restore against empty/outgoing display rows.
    if (!seriesStore || painted?.store !== seriesStore
      || painted.version !== seriesStore.version || painted.datasetKey !== datasetKey
      || displayRowsRef.current.length === 0) return;
    const rows = rowsFromStore(seriesStore);
    if (pendingSurfaceViewportRef.current !== null) return;
    if (!shouldRestoreChartViewport({
      dataMeta,
      datasetKey,
      hasRestored: hasRestoredRangeRef.current,
      hasRows: rows.length > 0,
      lastRestoreSource: lastViewportRestoreSourceRef.current,
      userInteracted: userInteractedRef.current,
    })) {
      notifyLinkedViewportReady();
      return;
    }

    if (followLatestViewport(displayRowsRef.current)) {
      hasRestoredRangeRef.current = true;
      lastViewportRestoreSourceRef.current = "follow-latest";
      provisionalFitRef.current = null;
      savedFitCheckRef.current = null;
      publishViewportRangeChange();
      notifyLinkedViewportReady();
      return;
    }

    const restorePlan = planVisibleRangeRestore(savedVisibleRange, rows, dataMeta);
    let restored = false;
    isRestoringViewportRef.current = true;
    try {
      restored = viewportControllerRef.current?.applySessionRestore(
        restorePlan,
        { sessionKey: datasetKey },
      ) ?? false;
      if (restored && !followLatestRef.current && surfaceAxisModeRef.current === "derived-ordinal") {
        liveSessionViewportRef.current = {
          ...(restorePlan.barSpacing == null ? {} : { barSpacing: restorePlan.barSpacing }),
          rightOffset: restorePlan.rightOffset
            ?? Math.max(0, chartRef.current?.timeScale().options().rightOffset ?? 0),
        };
      }
    } finally {
      isRestoringViewportRef.current = false;
    }
    if (restored) {
      savedFitCheckRef.current = null;
      if (restorePlan.mode === "fit") markSessionFit(datasetKey ?? null);
      else provisionalFitRef.current = null;
    }
    recordPerfEvent("chart.viewport.restore", {
      applied: Boolean(restored),
      bars: rows.length,
      datasetKey,
      mode: restorePlan?.mode || "fit",
      provisional: provisionalFitRef.current !== null,
      visibleLogicalRange: captureVisibleRange()?.logical || null,
    });
    if (restored) {
      hasRestoredRangeRef.current = true;
      lastViewportRestoreSourceRef.current = dataMeta?.source || null;
      if (restorePlan.mode === "anchor" && restorePlan.barSpacing != null
        && surfaceAxisModeRef.current !== "derived-ordinal") {
        scheduleSavedFitCheck({ datasetKey: datasetKey ?? null, barSpacing: restorePlan.barSpacing });
      }
      publishViewportRangeChange();
    }
    notifyLinkedViewportReady();
  }, [captureVisibleRange, followLatestViewport, markSessionFit, notifyLinkedViewportReady, publishViewportRangeChange, scheduleSavedFitCheck]);

  const sessionViewportRestoreFrameRef = useRef<number | null>(null);
  const schedulePaintedSessionViewportRestore = useCallback(() => {
    const { dataMeta, datasetKey, seriesStore } = sessionViewportInputsRef.current;
    if (sessionViewportRestoreFrameRef.current !== null
      || !shouldRestoreChartViewport({ dataMeta, datasetKey,
        hasRestored: hasRestoredRangeRef.current,
        hasRows: Boolean(seriesStore?.barCount),
        lastRestoreSource: lastViewportRestoreSourceRef.current,
        userInteracted: userInteractedRef.current,
      })) return;
    // LWC queues its logical-range writes until drawing. Let projection and
    // carrier updates finish before restoring; their retained outgoing range
    // must not overwrite the target session's initial range in the same draw.
    sessionViewportRestoreFrameRef.current = requestAnimationFrame(() => {
      sessionViewportRestoreFrameRef.current = null;
      restorePaintedSessionViewport();
    });
  }, [restorePaintedSessionViewport]);
  useEffect(() => () => {
    if (sessionViewportRestoreFrameRef.current !== null) cancelAnimationFrame(sessionViewportRestoreFrameRef.current);
    sessionViewportRestoreFrameRef.current = null;
  }, []);

  useEffect(() => {
    const series = mainSeriesRef.current;
    const store = seriesStore;
    if (!series || !store) return undefined;
    const activeChartType = mainSeriesTypeRef.current;
    if (!activeChartType) return undefined;
    const activeRenderOptions = {
      ...mainSeriesRenderContext,
      chartType: activeChartType,
    };
    const rows = rowsFromStore(store);
    drawingSourceTimeHorizonRef.current = latestFiniteSourceTime(rows);
    const desiredProjectionStore = createProjectionStore(
      activeChartType,
      rows,
      projectionSettings,
      backendBindingRef.current,
    );
    const existingProjectionStore = projectionStoreRef.current;
    const canReuseProjection = existingProjectionStore?.configurationKey
      === desiredProjectionStore.configurationKey;
    const projectionStore = canReuseProjection
      ? existingProjectionStore
      : desiredProjectionStore;
    const generation = projectionGenerationRef.current + 1;
    projectionGenerationRef.current = generation;
    if (shouldAdvanceDrawingCoordinateGeneration({
      axisMode: getChartTypeDescriptor(activeChartType).axisMode,
      canReuseProjection,
    })) {
      // Resolved ATR/minTick values can change while the requested settings
      // key stays the same. Cancel transient drawing state across that
      // structural coordinate reprojection even though the series survives.
      drawingCoordinateGenerationRef.current += 1;
      setDrawingCoordinateGeneration(drawingCoordinateGenerationRef.current);
    }
    // Own the mutable store immediately, but keep drawings on the last
    // committed immutable snapshot until the corresponding LWC render wins.
    projectionStoreRef.current = projectionStore;

    try {
      isSyncingRef.current = true;
      syncSourceDataRefsFromStore({
        store,
        rowsRef: sourceRowsRef,
        rowMapRef: sourceRowMapRef,
        rowIndexMapRef: sourceRowIndexMapRef,
      });
      const previousDisplayRows = displayRowsRef.current;
      const liveTail = captureCommitLiveTail(
        previousDisplayRows,
        getChartTypeDescriptor(activeChartType).axisMode,
      );
      const projectionPatch = canReuseProjection
        ? projectionStore.applySourceDelta({ type: "replace" }, rows)
        : projectionStore.reset(rows);
      const effectiveProjectionPatch = projectionRenderContextRef.current === mainSeriesRenderContext
        ? projectionPatch
        : { ...projectionPatch, fromOutputIndex: 0 };
      const displayRows = projectionStore.displaySnapshot();
      const axisMode = getChartTypeDescriptor(activeChartType).axisMode;
      const futureTimeAxisPlan = createFutureTimeAxisPlan(displayRows);
      const futureTimeAxisCanCommit = axisMode !== "derived-ordinal"
        || !futureTimeAxisPlan.changed
        || clearFutureTimeAxis({ force: true });
      const renderedPatch = buildMainSeriesProjectionPatch({
        displayRows,
        projectionPatch: effectiveProjectionPatch,
        renderOptions: activeRenderOptions,
        ...(renderedMainSeriesDataRef.current === null
          ? {}
          : { previousSeriesData: renderedMainSeriesDataRef.current }),
      });
      let projectionRendered = false;
      try {
        const renderResult = renderMainSeriesProjectionPatch({
          previousDisplayRows,
          patch: renderedPatch,
          preserveViewport: shouldPreserveProjectionViewport(
            { type: "replace" },
            {
              hasDisplay: previousDisplayRows.length > 0,
              userInteracted: userInteractedRef.current,
            },
          ),
          recordPerfEvent,
          resolveDisplayAnchorIndex: (time) => (
            projectionStore.resolveDisplayAnchorIndex(time)
          ),
          series,
          viewportController: viewportControllerRef.current,
        });
        renderedMainSeriesDataRef.current = renderResult.nextData;
        if (axisMode === "derived-ordinal" && ordinalSourceTimesChanged(
          previousDisplayRows, displayRows, effectiveProjectionPatch.fromOutputIndex,
        )) refreshOrdinalSurfaceTimeScale(series);
        renderedMainSeriesGenerationRef.current += 1;
        committedProjectionGenerationRef.current = generation;
        projectionRendered = true;
      } catch (error) {
        // The chart may be partially mutated when both an incremental write
        // and its setData recovery fail. A null cache forces the next delta to
        // rebuild from output index zero instead of compounding that state.
        renderedMainSeriesDataRef.current = null;
        renderedMainSeriesGenerationRef.current += 1;
        committedProjectionGenerationRef.current = -1;
        recordPerfEvent("chart.candleSeries.renderError", {
          message: error instanceof Error ? describeError(error, error.message) : String(error),
          paneId: "main",
          phase: "sync",
        });
      }
      if (projectionRendered && futureTimeAxisCanCommit) {
        try {
          commitFutureTimeAxisPlan(futureTimeAxisPlan, "projection-sync");
        } catch (error) {
          try { clearFutureTimeAxis({ force: true }); } catch { /* best-effort carrier cleanup */ }
          recordPerfEvent("chart.futureTimeAxis.renderError", {
            message: error instanceof Error ? describeError(error, error.message) : String(error),
            phase: "projection-sync",
          });
        }
      }
      syncDisplayDataRefsFromProjection({
        store: projectionStore,
        rowsRef: displayRowsRef,
        rowMapRef: displayRowMapRef,
        rowIndexMapRef: displayRowIndexMapRef,
      });
      if (projectionRendered && activeSurfaceOwnerRef.current?.chart === chartRef.current) {
        activeSurfaceOwnerRef.current = {
          ...activeSurfaceOwnerRef.current,
          datasetKey: datasetKeyRef.current,
          sourceInterval: intervalRef.current,
          surfaceConfigKey: surfaceConfigKeyRef.current,
        };
      }
      ensurePanePlaceholderSeries(
        chartRef.current,
        panePlaceholderSeriesRef,
        activeSubPaneCountRef.current,
        displayRows.at(-1)?.time ?? null,
        { mainPaneIndex: materializedMainPaneIndexRef.current },
      );
      if (getChartTypeDescriptor(activeChartType).axisMode === "derived-ordinal"
        && previousDisplayRows !== displayRows) {
        setAuxiliaryDisplayState({
          datasetKey: datasetKeyRef.current,
          rows: displayRows,
          surfaceConfigKey: surfaceConfigKeyRef.current,
        });
      }
      updateMainSeriesReference(series, rows);
      projectionRenderContextRef.current = mainSeriesRenderContext;
      if (projectionRendered) {
        setDrawingSurfaceDataKey(displayRows.length > 0 ? datasetKeyRef.current : null);
        publishDrawingProjectionStore(projectionStore);
        chartAdapter.requestSeriesUpdate();
      }
      if (projectionRendered) ensureTransferredHistoryFill(pendingSurfaceViewportRef.current);
      if (projectionRendered
        && pendingSurfaceViewportRef.current
        && surfaceViewportHasAnchorCoverage(
          sourceRowsRef.current,
          pendingSurfaceViewportRef.current,
          { sourceInterval: intervalRef.current },
        )) {
        isRestoringViewportRef.current = true;
        try {
          const restored = restoreSurfaceViewport(
            viewportControllerRef.current,
            displayRows,
            pendingSurfaceViewportRef.current,
            {
              axisMode: surfaceAxisModeRef.current,
              datasetKey: datasetKeyRef.current,
              sourceInterval: intervalRef.current,
              axisCarrierRows: futureTimeAxisDataRef.current,
              surfaceConfigKey: surfaceConfigKeyRef.current,
            },
          );
          if (restored) {
            hasRestoredRangeRef.current = true;
            lastViewportRestoreSourceRef.current = "surface-viewport-transfer";
            provisionalFitRef.current = null;
            savedFitCheckRef.current = null;
            materializeRuntimePaneLayout(
              chartRef.current,
              containerRef.current,
              { nudgeAxis: "height" },
            );
          }
          if (restored) {
            const restoredTransfer = pendingSurfaceViewportRef.current;
            pendingSurfaceViewportRef.current = null;
            const targetSnapshot = bindSurfaceViewportSourceAnchor(
              captureSurfaceViewport(chartRef.current, {
                axisMode: surfaceAxisModeRef.current,
                datasetKey: datasetKeyRef.current,
                displayRows,
                surfaceConfigKey: surfaceConfigKeyRef.current,
                sourceInterval: intervalRef.current,
                axisCarrierRows: futureTimeAxisDataRef.current,
              }),
              restoredTransfer,
            );
            if (targetSnapshot !== null) {
              boundSurfaceViewportAnchorRef.current = targetSnapshot;
              rememberSurfaceViewport(surfaceViewportCacheRef.current, targetSnapshot);
            }
            settleDatasetViewportTransfer("applied");
          }
        } finally {
          isRestoringViewportRef.current = false;
        }
      }
      if (projectionRendered && !refitProvisionalFit(displayRows)) followCommitLiveTail(liveTail, displayRows, store);
      if (projectionRendered && followLatestViewport(displayRows)) {
        hasRestoredRangeRef.current = true;
        lastViewportRestoreSourceRef.current = "follow-latest";
      }
      if (projectionRendered && !backendBindingRef.current?.retainingHistory) {
        paintedSourceRef.current = { store, version: store.version, datasetKey: datasetKeyRef.current };
        schedulePaintedSessionViewportRestore();
        latestWindowScrollGateRef.current.didCommit(store, store.version);
        refreshLinkedCrosshair();
      }
    } finally {
      isSyncingRef.current = false;
    }
    refreshScrolledAwayFromLatest();
    notifyLinkedViewportReady();
    scheduleVisibleRangeSave();

    const unsubscribe = (displaySubscription ?? store).subscribe((delta, currentStore) => {
      if (projectionGenerationRef.current !== generation
        || seriesStoreRef.current !== currentStore
        || delta?.type === "noop" || backendBindingRef.current?.retainingHistory) return;
      const currentSeries = mainSeriesRef.current;
      if (!currentSeries) return;
      try {
        isSyncingRef.current = true;
        const currentChartType = mainSeriesTypeRef.current || activeChartType;
        const currentRenderOptions = {
          ...mainSeriesRenderContext,
          chartType: currentChartType,
        };
        const rows = rowsFromStore(currentStore);
        const previousSourceTimeHorizon = drawingSourceTimeHorizonRef.current;
        const nextSourceTimeHorizon = latestFiniteSourceTime(rows);
        drawingSourceTimeHorizonRef.current = nextSourceTimeHorizon;
        const sourceTimeHorizonChanged = nextSourceTimeHorizon !== previousSourceTimeHorizon;
        const previousDisplayRows = projectionStore.displaySnapshot();
        const liveTail = captureCommitLiveTail(
          previousDisplayRows,
          getChartTypeDescriptor(currentChartType).axisMode,
        );
        // A user-owned historical view must keep elapsed source coordinates
        // through ATR recalibration, even when a normal tick rebuilds the
        // complete ordinal grid. Capture before mutating that projection.
        if (getChartTypeDescriptor(currentChartType).axisMode === "derived-ordinal"
          && followLatestDisabledRef.current
          && pendingSurfaceViewportRef.current === null
          && boundSurfaceViewportAnchorRef.current === null
          && activeSurfaceOwnerRef.current?.datasetKey === currentStore.seriesKey) {
          const owned = captureSurfaceViewport(chartRef.current, {
            axisMode: surfaceAxisModeRef.current,
            datasetKey: datasetKeyRef.current,
            displayRows: previousDisplayRows,
            surfaceConfigKey: surfaceConfigKeyRef.current,
            sourceInterval: intervalRef.current,
            axisCarrierRows: futureTimeAxisDataRef.current,
          });
          if (owned) boundSurfaceViewportAnchorRef.current = { ...owned, preserveSourceRange: true };
        }
        const previousConfigurationKey = projectionStore.configurationKey;
        const projectionPatch = projectionStore.applySourceDelta(delta, rows);
        if (shouldAdvanceDrawingCoordinateGeneration({
          axisMode: getChartTypeDescriptor(currentChartType).axisMode,
          canReuseProjection: previousConfigurationKey === projectionStore.configurationKey,
        })) {
          drawingCoordinateGenerationRef.current += 1;
          setDrawingCoordinateGeneration((previous) => previous + 1);
        }
        const displayRows = projectionStore.displaySnapshot();
        const axisMode = getChartTypeDescriptor(currentChartType).axisMode;
        const futureTimeAxisPlan = createFutureTimeAxisPlan(displayRows);
        const futureTimeAxisCanCommit = axisMode !== "derived-ordinal"
          || !futureTimeAxisPlan.changed
          || clearFutureTimeAxis({ force: true });
        const renderedPatch = buildMainSeriesProjectionPatch({
          displayRows,
          projectionPatch,
          renderOptions: currentRenderOptions,
          ...(renderedMainSeriesDataRef.current === null
            ? {}
            : { previousSeriesData: renderedMainSeriesDataRef.current }),
        });
        let projectionRendered = false;
        let replacedSameCandle = false;
        try {
          const renderResult = renderMainSeriesProjectionPatch({
            previousDisplayRows,
            patch: renderedPatch,
            preserveViewport: shouldPreserveProjectionViewport(delta, {
              hasDisplay: previousDisplayRows.length > 0,
              userInteracted: userInteractedRef.current,
            }),
            recordPerfEvent,
            resolveDisplayAnchorIndex: (time) => (
              projectionStore.resolveDisplayAnchorIndex(time)
            ),
            series: currentSeries,
            viewportController: viewportControllerRef.current,
          });
          renderedMainSeriesDataRef.current = renderResult.nextData;
          replacedSameCandle = currentChartType === "candlestick" && axisMode === "time"
            && delta.type === "tick" && delta.replaced === true && !delta.appended
            && !delta.trimmedLeft && !delta.trimmedRight && !sourceTimeHorizonChanged
            && !futureTimeAxisPlan.changed && renderResult.mode === "update";
          if (axisMode === "derived-ordinal" && ordinalSourceTimesChanged(
            previousDisplayRows, displayRows, projectionPatch.fromOutputIndex,
          )) refreshOrdinalSurfaceTimeScale(currentSeries);
          renderedMainSeriesGenerationRef.current += 1;
          committedProjectionGenerationRef.current = generation;
          projectionRendered = true;
        } catch (error) {
          renderedMainSeriesDataRef.current = null;
          renderedMainSeriesGenerationRef.current += 1;
          committedProjectionGenerationRef.current = -1;
          recordPerfEvent("chart.candleSeries.renderError", {
            message: error instanceof Error ? describeError(error, error.message) : String(error),
            paneId: "main",
            phase: "delta",
          });
        }
        if (projectionRendered && futureTimeAxisCanCommit) {
          try {
            commitFutureTimeAxisPlan(futureTimeAxisPlan, "projection-delta");
          } catch (error) {
            try { clearFutureTimeAxis({ force: true }); } catch { /* best-effort carrier cleanup */ }
            recordPerfEvent("chart.futureTimeAxis.renderError", {
              message: error instanceof Error ? describeError(error, error.message) : String(error),
              phase: "projection-delta",
            });
          }
        }
        syncSourceDataRefsFromStore({
          store: currentStore,
          rowsRef: sourceRowsRef,
          rowMapRef: sourceRowMapRef,
          rowIndexMapRef: sourceRowIndexMapRef,
        });
        scheduleLeftHistoryDemandFlush();
        scheduleTransferredHistoryFill();
        syncDisplayDataRefsFromProjection({
          store: projectionStore,
          rowsRef: displayRowsRef,
          rowMapRef: displayRowMapRef,
          rowIndexMapRef: displayRowIndexMapRef,
        });
        ensurePanePlaceholderSeries(
          chartRef.current,
          panePlaceholderSeriesRef,
          activeSubPaneCountRef.current,
          displayRows.at(-1)?.time ?? null,
          { mainPaneIndex: materializedMainPaneIndexRef.current },
        );
        if (getChartTypeDescriptor(currentChartType).axisMode === "derived-ordinal"
          && previousDisplayRows !== displayRows) {
          setAuxiliaryDisplayState({
            datasetKey: datasetKeyRef.current,
            rows: displayRows,
            surfaceConfigKey: surfaceConfigKeyRef.current,
          });
        }
        updateMainSeriesReference(currentSeries, rows, currentChartType, delta);
        if (projectionRendered) {
          setDrawingSurfaceDataKey(displayRows.length > 0 ? datasetKeyRef.current : null);
          publishDrawingProjectionStore(projectionStore);
          // Native series.update already scheduled the candle paint. Keep
          // the drawing invalidation without reapplying all series options.
          if (replacedSameCandle) chartAdapter.notifyDrawingFrameInvalidation();
          else chartAdapter.requestSeriesUpdate();
        } else if (sourceTimeHorizonChanged
          && getChartTypeDescriptor(currentChartType).axisMode === "derived-ordinal") {
          chartAdapter.requestSeriesUpdate();
        }
        const nextDatasetKey = currentStore.seriesKey ?? datasetKeyRef.current;
        const directViewportTransfer = transferSurfaceViewportSnapshot(
          datasetViewportTransferRef.current,
          {
            fromDatasetKey: datasetKeyRef.current,
            toDatasetKey: nextDatasetKey,
          },
        );
        if (directViewportTransfer !== null) {
          pendingSurfaceViewportRef.current = directViewportTransfer;
        }
        // Any recalibration can rebuild the ordinal projection with a different
        // density. Keep the owned elapsed range through ordinary source ticks
        // as well as prepends; a new gesture clears/replaces this bound.
        const bound = boundSurfaceViewportAnchorRef.current;
        const retainedTransfer = bound?.datasetKey === nextDatasetKey
          && surfaceViewportOwnsRestore(bound)
          ? bound : null;
        const pendingViewportTransfer = directViewportTransfer
          ?? (pendingSurfaceViewportRef.current?.datasetKey === nextDatasetKey
            ? pendingSurfaceViewportRef.current
            : retainedTransfer);
        if (projectionRendered) ensureTransferredHistoryFill(pendingViewportTransfer);
        if (projectionRendered
          && pendingViewportTransfer
          && surfaceViewportHasAnchorCoverage(sourceRowsRef.current, pendingViewportTransfer, {
            sourceInterval: intervalRef.current,
          })) {
          isRestoringViewportRef.current = true;
          try {
            const restored = restoreSurfaceViewport(
              viewportControllerRef.current,
              displayRows,
              pendingViewportTransfer,
              {
                axisMode: surfaceAxisModeRef.current,
                datasetKey: nextDatasetKey,
                sourceInterval: intervalRef.current,
                axisCarrierRows: futureTimeAxisDataRef.current,
                surfaceConfigKey: surfaceConfigKeyRef.current,
              },
            );
            if (restored) {
              hasRestoredRangeRef.current = true;
              lastViewportRestoreSourceRef.current = "dataset-viewport-transfer";
              provisionalFitRef.current = null;
              savedFitCheckRef.current = null;
              // Keep the range restore above: indicator series can rebase the
              // shared time axis. An already bound, unchanged candle doesn't
              // create pane widgets or need two forced synchronous resizes.
              const continuingLink = !directViewportTransfer && pendingSurfaceViewportRef.current === null
                && pendingViewportTransfer === retainedTransfer && retainedTransfer.preserveSourceRange
                && retainedTransfer.transferredFromDatasetKey === undefined && !retainedTransfer.preserveGeometry
                && retainedTransfer.surfaceConfigKey === surfaceConfigKeyRef.current;
              if (!replacedSameCandle || !continuingLink) {
                materializeRuntimePaneLayout(chartRef.current, containerRef.current, { nudgeAxis: "height" });
              }
              const restoredTransfer = pendingViewportTransfer;
              pendingSurfaceViewportRef.current = null;
              const targetSnapshot = bindSurfaceViewportSourceAnchor(
                captureSurfaceViewport(chartRef.current, {
                  axisMode: surfaceAxisModeRef.current,
                  datasetKey: nextDatasetKey,
                  displayRows,
                  surfaceConfigKey: surfaceConfigKeyRef.current,
                  sourceInterval: intervalRef.current,
                  axisCarrierRows: futureTimeAxisDataRef.current,
                }),
                restoredTransfer,
              );
              if (targetSnapshot !== null) {
                boundSurfaceViewportAnchorRef.current = targetSnapshot;
                rememberSurfaceViewport(surfaceViewportCacheRef.current, targetSnapshot);
              }
              settleDatasetViewportTransfer("applied");
            }
          } finally {
            isRestoringViewportRef.current = false;
          }
        }
        // Synthetic recalibration can remap the axis while retaining the same
        // output count. Following depends on the committed projection, not on
        // whether this tick happened to create an additional brick/column.
        if (projectionRendered && !refitProvisionalFit(displayRows)) followCommitLiveTail(liveTail, displayRows, currentStore);
        if (projectionRendered && followLatestViewport(displayRows)) {
          hasRestoredRangeRef.current = true;
          lastViewportRestoreSourceRef.current = "follow-latest";
        }
        if (projectionRendered) {
          paintedSourceRef.current = { store: currentStore, version: currentStore.version, datasetKey: datasetKeyRef.current };
          schedulePaintedSessionViewportRestore();
          latestWindowScrollGateRef.current.didCommit(currentStore, currentStore.version);
          refreshLinkedCrosshair();
        }
      } finally {
        isSyncingRef.current = false;
      }
      refreshScrolledAwayFromLatest();
      notifyLinkedViewportReady();
      scheduleVisibleRangeSave();
    });
    return () => { unsubscribe(); };
  }, [captureCommitLiveTail, chartAdapter, clearFutureTimeAxis, commitFutureTimeAxisPlan, createFutureTimeAxisPlan, displaySubscription, ensureTransferredHistoryFill, followCommitLiveTail, followLatestViewport, mainSeriesRenderContext, materializeRuntimePaneLayout, notifyLinkedViewportReady, projectionSettings, publishDrawingProjectionStore, refitProvisionalFit, refreshLinkedCrosshair, refreshOrdinalSurfaceTimeScale, refreshScrolledAwayFromLatest, schedulePaintedSessionViewportRestore, scheduleLeftHistoryDemandFlush, scheduleTransferredHistoryFill, scheduleVisibleRangeSave, seriesReady, seriesStore, settleDatasetViewportTransfer, updateMainSeriesReference]);

  useEffect(() => {
    schedulePaintedSessionViewportRestore();
  }, [dataMeta, datasetKey, schedulePaintedSessionViewportRestore, savedVisibleRange, seriesStore]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !indicatorDatasetOwned || !indicatorReconcileReady) return;
    const expectedPaneCount = Math.max(1, paneDescriptors.length);
    const paneCountBefore = chart.panes?.()?.length ?? 1;
    const paneStructureChanged = paneCountBefore !== expectedPaneCount;

    const currentMainPaneIndex = resolveMainPaneIndex(
      chart,
      mainSeriesRef.current,
      materializedMainPaneIndexRef.current,
    );
    ensurePanePlaceholderSeries(
      chart,
      panePlaceholderSeriesRef,
      expectedPaneCount - 1,
      displayRowsRef.current.at(-1)?.time ?? null,
      { mainPaneIndex: currentMainPaneIndex },
    );
    const nextMainPaneIndex = moveMainPane(
      chart,
      mainSeriesRef.current,
      desiredMainPaneIndex,
    );
    materializedMainPaneIndexRef.current = nextMainPaneIndex ?? currentMainPaneIndex;
    reindexPanePlaceholderSeries(panePlaceholderSeriesRef);

    const structuralKey = paneDescriptors
      .flatMap((pane) => (pane.lines || []).map((line) => [
        pane.id,
        pane.paneIndex,
        line.name || "",
        line.id || "",
        line.type || "line",
        line.lineWidth || "",
        line.lineStyle || "",
        line.scale || "",
        line.valueFormat || "",
      ].join(":")))
      .join("|");
    const structureChanged = structuralKey !== prevIndicatorKeyRef.current;
    prevIndicatorKeyRef.current = structuralKey;

    const entryKey = (pane: PaneDescriptor, line: AdapterIndicatorLine) => JSON.stringify([
      pane.id,
      pane.paneIndex,
      line.indicatorId || "",
      line.id || line.name || "",
      line.type || "line",
    ]);
    const existingByKey = new Map<string, IndicatorSeriesEntry[]>();
    for (const entry of indicatorSeriesRef.current) {
      const key = entry.key || JSON.stringify([
        entry.paneId,
        entry.paneIndex,
        entry.lineConfig?.indicatorId || "",
        entry.lineConfig?.id || entry.lineConfig?.name || "",
        entry.lineConfig?.type || "line",
      ]);
      const matches = existingByKey.get(key) || [];
      matches.push(entry);
      existingByKey.set(key, matches);
    }

    const nextEntries: IndicatorSeriesEntry[] = [];
    const retainedEntries = new Set<IndicatorSeriesEntry>();
    const prepareTimeScaleChange = () => {
      // LWC 5.1 reindexes shared time points before it invalidates the other
      // series' pane views. Its synchronous offset compensation can hit-test
      // those old views while the pointer is over a historical viewport.
      // Invalidate them using their exact committed render snapshots first;
      // do not clear the crosshair or rewrite source/indicator facts.
      resyncSharedTimeScaleIndexes([
        { series: mainSeriesRef.current, data: renderedMainSeriesDataRef.current },
        ...indicatorSeriesRef.current,
        ...nextEntries,
      ]);
    };
    let createdSeriesCount = 0;
    for (const pane of paneDescriptors) {
      for (const line of pane.lines || []) {
        const key = entryKey(pane, line);
        const matches = existingByKey.get(key) || [];
        const existing = matches.shift() || null;
        // Pane descriptors already own clipped, normalized data. Re-filtering
        // every line here doubled the O(lines * bars) work on each realtime
        // indicator/market-data publication.
        const validData = line.data as NormalizedIndicatorSeriesEntry[];
        const seriesOptions = buildIndicatorSeriesOptions(line, {
          crosshairMarkerVisible: showCrosshairDetails && !drawingEngineToolActive,
        });
        const optionsKey = JSON.stringify(seriesOptions);
        const detail = {
          datasetKey,
          indicatorId: line.indicatorId,
          interval,
          paneId: pane.id,
          line: line.name || line.id,
          type: line.type || "line",
        };

        if (existing) {
          if (line.nativeScene) {
            if (!existing.nativePrimitive) {
              existing.nativePrimitive = new PineScenePrimitive(line.nativeScene);
              existing.series.attachPrimitive(existing.nativePrimitive);
            } else existing.nativePrimitive.setScene(line.nativeScene);
          } else if (existing.nativePrimitive) {
            existing.series.detachPrimitive(existing.nativePrimitive);
            delete existing.nativePrimitive;
          }
          // A palette change (including returning to defaults) can recolor
          // history without changing the last point's value or color.
          const declaredTailUpdate = !usesDerivedAxis && line.renderUpdate === "tail"
            && existing.lineConfig.histogramPalette === line.histogramPalette;
          if (needsIndicatorSeriesDataUpdate(existing.data, validData, declaredTailUpdate)) {
            const trustedTrailingUpdate = !usesDerivedAxis && (
              declaredTailUpdate
              || (
                line.indicatorId === "advanced-market-data"
                && canUseTrailingSeriesUpdate(existing.data, validData)
              )
            );
            applyLineSeriesData(existing.series, validData, existing.data, {
              ...detail,
              path: "single-fast",
            }, recordPerfEvent, {
              preferSetData: shouldPreferIndicatorSetData({
                createdAtMs: existing.createdAtMs,
                usesDerivedAxis,
              }),
              trustedTrailingUpdate,
              beforeTimeScaleChange: prepareTimeScaleChange,
            });
          }
          // Data replacement can reindex the chart while LWC synchronously
          // refreshes the crosshair. Do not invalidate cached line styles before
          // that replacement, or on every unchanged indicator publication.
          if (existing.optionsKey !== optionsKey || existing.lineConfig.nativeScene !== line.nativeScene) {
            existing.series.applyOptions?.(seriesOptions);
          }
          existing.optionsKey = optionsKey;
          existing.key = key;
          existing.paneId = pane.id;
          existing.paneIndex = pane.paneIndex;
          existing.lineConfig = line;
          existing.data = validData;
          retainedEntries.add(existing);
          nextEntries.push(existing);
          continue;
        }

        if (validData.length === 0) continue;
        try {
          const series = createIndicatorSeries(chart, line, {
            paneIndex: pane.paneIndex,
            crosshairMarkerVisible: showCrosshairDetails && !drawingEngineToolActive,
          });
          prepareTimeScaleChange();
          series.setData(validData);
          const nativePrimitive = line.nativeScene ? new PineScenePrimitive(line.nativeScene) : undefined;
          if (nativePrimitive) series.attachPrimitive(nativePrimitive);
          recordPerfEvent("chart.indicatorSeries.setData", {
            ...detail,
            path: "single-reconcile",
            points: validData.length,
          });
          recordPerfEvent("chart.indicatorSeries.create", {
            paneId: pane.id,
            line: line.name || line.id || nextEntries.length,
            type: line.type || "line",
            path: "single-reconcile",
          });
          nextEntries.push({
            ...(nativePrimitive ? { nativePrimitive } : {}),
            createdAtMs: Date.now(),
            drawingIdentity: nextDrawingPaneAnchorIdentityRef.current++,
            key,
            paneId: pane.id,
            paneIndex: pane.paneIndex,
            series,
            lineConfig: line,
            optionsKey,
            data: validData,
          });
          createdSeriesCount += 1;
        } catch (err) {
          console.warn("SingleChartPanes: failed to add indicator series:", err);
        }
      }
    }

    const staleEntries = indicatorSeriesRef.current.filter((entry) => !retainedEntries.has(entry));
    const drawingPanesWithReplacingAnchors = new Set(staleEntries
      // Main-pane drawings belong to the price series, never an overlay.
      // Replacing a computed overlay must not retire that unchanged surface.
      .filter((entry) => entry.paneId !== "main")
      .filter((entry) => indicatorSeriesRef.current.find((candidate) => (
        candidate.paneId === entry.paneId
      ))?.series === entry.series)
      .map((entry) => entry.paneId));
    for (const paneId of drawingPanesWithReplacingAnchors) {
      try {
        if (drawingApisByPaneRef.current.get(paneId)?.prepareSurfaceDispose() === false) {
          console.warn(`SingleChartPanes: drawing pane ${paneId} did not fully prepare before anchor replacement`);
        }
      } catch (error) {
        console.warn(`SingleChartPanes: drawing pane ${paneId} preparation threw before anchor replacement`, error);
      }
    }
    const removedSeriesCount = removeSeriesEntries(chart, staleEntries);
    for (const paneId of drawingPanesWithReplacingAnchors) {
      drawingApisByPaneRef.current.get(paneId)?.invalidateSurfaceCredentialsForSeriesReplacement();
    }
    if (removedSeriesCount > 0) {
      recordPerfEvent("chart.indicatorSeries.remove", {
        paneId: "single-chart",
        reason: "reconcile",
        series: removedSeriesCount,
      });
    }
    refreshScrolledAwayFromLatest();
    applyIndicatorPaneSeriesOrder(nextEntries);
    indicatorSeriesRef.current = nextEntries;
    const nextDrawingPaneDataAnchors = new Map<string, IndicatorSeriesEntry>();
    for (const entry of nextEntries) {
      if (entry.data.length > 0 && !nextDrawingPaneDataAnchors.has(entry.paneId)) {
        nextDrawingPaneDataAnchors.set(entry.paneId, entry);
      }
    }
    setDrawingPaneDataAnchors((previous) => {
      if (previous.size === nextDrawingPaneDataAnchors.size
        && [...nextDrawingPaneDataAnchors].every(
          ([paneId, entry]) => previous.get(paneId) === entry,
        )) {
        return previous;
      }
      return nextDrawingPaneDataAnchors;
    });

    trimPanePlaceholderSeries(chart, panePlaceholderSeriesRef, expectedPaneCount);
    trimPanes(chart, expectedPaneCount);
    if (paneStructureChanged) {
      const wrapper = wrapperRef.current;
      const totalHeight = wrapper?.getBoundingClientRect?.().height || wrapper?.clientHeight || 0;
      preparePaneLayout(chart, {
        storageKey: paneHeightStorageKeyRef.current,
        paneIds: activePaneIdsRef.current,
        subPaneCount: expectedPaneCount - 1,
        totalHeight,
        mainPaneIndex: materializedMainPaneIndexRef.current,
      });
      materializeRuntimePaneLayout(chart, containerRef.current);
    }
    if (shouldAdvanceIndicatorSeriesReady({
      createdSeriesCount,
      paneStructureChanged,
      removedSeriesCount,
      structureChanged,
    })) {
      setSeriesReady((prev) => prev + 1);
    }
  }, [datasetKey, desiredMainPaneIndex, drawingEngineToolActive, indicatorDatasetOwned, indicatorReconcileReady, interval, materializeRuntimePaneLayout, paneDescriptors, refreshScrolledAwayFromLatest, seriesReady, showCrosshairDetails, usesDerivedAxis]);

  useEffect(() => {
    if (!indicatorDatasetOwned || !indicatorReconcileReady) return;
    return indicatorColorPreview?.subscribe((preview, restore) => {
      previewIndicatorSeriesColor(indicatorSeriesRef.current, preview, restore);
    });
  }, [indicatorColorPreview, indicatorDatasetOwned, indicatorReconcileReady, paneDescriptors, seriesReady]);

  useEffect(() => {
    const chart = chartRef.current;
    const wrapper = wrapperRef.current;
    if (!chart || !wrapper || activeSubPaneCount === 0) return;
    const expectedPaneCount = activeSubPaneCount + 1;
    if (paneDescriptors.length !== expectedPaneCount
      || chart.panes?.()?.length !== expectedPaneCount) {
      return;
    }

    const totalHeight = wrapper.getBoundingClientRect?.().height || wrapper.clientHeight || 0;
    const paneHeights = resolvePaneHeightLayout(
      paneHeightStorageKey,
      activeSubPaneCount,
      totalHeight,
      materializedMainPaneIndexRef.current,
      activePaneIdsRef.current,
    );
    if (paneHeights) setPaneHeights(chart, paneHeights);
  }, [activePaneIdsKey, activeSubPaneCount, paneDescriptors.length, paneHeightStorageKey, seriesReady]);

  useEffect(() => {
    const chart = chartRef.current;
    const expectedPaneCount = activeSubPanes.length + 1;
    if (!chart
      || paneDescriptors.length !== expectedPaneCount
      || chart.panes?.()?.length !== expectedPaneCount
      || activeSurfaceOwnerRef.current?.chart !== chart) {
      return;
    }
    activeSurfaceOwnerRef.current = {
      ...activeSurfaceOwnerRef.current,
      paneHeightStorageKey,
    };
  }, [activeSubPanes.length, paneDescriptors.length, paneHeightStorageKey, seriesReady]);

  useLayoutEffect(() => {
    if (!indicatorLayout) return;
    indicatorLayout.current = {
      capture() {
        const order = [...activePaneIdsRef.current];
        const heights = readPaneHeights(chartRef.current);
        return order.length === heights.length && heights.every((h) => h > 0)
          ? capturePaneArrangement({ order, heights }, templateLayout)
          : templateLayout;
      },
      restore(layout) {
        setPaneOrder([...layout.order]);
        setMaximizedPaneId(null);
        setCollapsedPaneIds([]);
        setTemplateLayout(layout);
        layoutChangeRef.current?.({ kind: "layout", layout });
      },
    };
    return () => { indicatorLayout.current = null; };
  }, [indicatorLayout, templateLayout]);
  useEffect(() => {
    if (!templateLayout || paneLayoutControlledRef.current) return;
    const chart = chartRef.current;
    const ids = activePaneIdsRef.current;
    if (!chart || ids.length < 2 || chart.panes().length !== ids.length || paneDescriptors.length !== ids.length) return;
    // Missing panes may be dormant or still awaiting a first market sample.
    // Apply the available subset now and reproject when membership changes.
    if (!ids.some((id) => id !== "main" && templateLayout.order.includes(id))) return;
    const existing = readPaneHeights(chart);
    const next = ids.map((id, index) =>
      templateLayout.heights[templateLayout.order.indexOf(id)] ?? existing[index] ?? 80);
    setPaneHeights(chart, next);
    materializeRuntimePaneLayout(chart, containerRef.current);
    saveCurrentPaneHeights();
  }, [templateLayout, activePaneIdsKey, paneDescriptors.length, seriesReady, materializeRuntimePaneLayout, saveCurrentPaneHeights]);
  const captureExpandedPaneHeights = useCallback(() => {
    const heights = readPaneHeights(chartRef.current);
    if (heights.length !== activePaneIds.length) return false;
    expandedPaneHeightsRef.current = new Map(
      activePaneIds.map((paneId, index) => [paneId, heights[index] || 0]),
    );
    return true;
  }, [activePaneIds]);

  const handleMovePane = useCallback((paneId: string, direction: "up" | "down") => {
    saveCurrentPaneHeights();
    const current = activePaneIdsRef.current;
    const order = movePaneInOrder(current, paneId, direction);
    setPaneOrder(order);
    const heights = orderedPaneHeights(readPaneHeights(chartRef.current), current, order);
    if (heights && heights.every((h) => h > 0)) {
      layoutChangeRef.current?.({ kind: "layout", layout: { order, heights } });
    }
  }, [saveCurrentPaneHeights]);

  const handleTogglePaneCollapse = useCallback((paneId: string) => {
    const alreadyCollapsed = collapsedPaneIds.includes(paneId);
    if (!alreadyCollapsed && activePaneIds.length - collapsedPaneIds.length <= 1) return;
    if (!paneLayoutControlledRef.current) captureExpandedPaneHeights();
    setMaximizedPaneId(null);
    setCollapsedPaneIds((previous) => alreadyCollapsed
      ? previous.filter((candidate) => candidate !== paneId)
      : [...previous, paneId]);
  }, [activePaneIds.length, captureExpandedPaneHeights, collapsedPaneIds]);

  const handleTogglePaneMaximize = useCallback((paneId: string) => {
    if (activePaneIds.length <= 1) return;
    if (maximizedPaneId !== paneId && !paneLayoutControlledRef.current) {
      captureExpandedPaneHeights();
    }
    setMaximizedPaneId((previous) => previous === paneId ? null : paneId);
  }, [activePaneIds.length, captureExpandedPaneHeights, maximizedPaneId]);

  const handleDeletePane = useCallback((pane: IndicatorSubPane) => {
    if (!pane.owner || !onRemoveSubPane) return;
    const removals = explicitSubPaneRemovalRef.current;
    if (removals.base !== drawingScopeBase) {
      removals.base = drawingScopeBase;
      removals.ids.clear();
    }
    removals.ids.add(pane.id);
    setPaneOrder((previous) => previous.filter((paneId) => paneId !== pane.id));
    setCollapsedPaneIds((previous) => previous.filter((paneId) => paneId !== pane.id));
    setMaximizedPaneId((previous) => previous === pane.id ? null : previous);
    onRemoveSubPane(pane);
  }, [drawingScopeBase, onRemoveSubPane]);

  const publishHoveredPaneId = useCallback((paneId: string | null) => {
    if (hoveredPaneIdRef.current === paneId) return;
    hoveredPaneIdRef.current = paneId;
    setHoveredPaneId(paneId);
  }, []);

  const handleChartPanePointerMove = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    const paneId = event.pointerType === "touch" ? null
      : paneIdAtClientY(panePointerLayoutRef.current, event.clientY);
    // Only a pane transition needs to query the DOM for editor ownership.
    if (paneId === hoveredPaneIdRef.current) return;
    // Modal backdrops and editor popovers can cover other panes. Their pointer
    // coordinates must not transfer the active tool and clear its selection.
    if (isDrawingEditorPointerBoundary(
      event.currentTarget,
      event.target instanceof Element ? event.target : null,
    )) return;
    publishHoveredPaneId(paneId);
  }, [publishHoveredPaneId]);

  const handleChartPanePointerLeave = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    if (isDrawingEditorPointerBoundary(event.currentTarget, null)) return;
    publishHoveredPaneId(drawingPaneIdAfterPointerLeave(
      hoveredPaneIdRef.current,
      drawingEngineToolActive,
    ));
  }, [drawingEngineToolActive, publishHoveredPaneId]);

  useEffect(() => {
    const chart = chartRef.current;
    const panes = chart?.panes?.() || [];
    if (!chart
      || panes.length !== activePaneIds.length
      || paneDescriptors.length !== activePaneIds.length) {
      return;
    }
    const currentHeights = readPaneHeights(chart);
    if (currentHeights.length !== activePaneIds.length) return;
    const controlled = collapsedPaneIds.length > 0 || maximizedPaneId !== null;

    if (!controlled) {
      if (!paneLayoutControlledRef.current) return;
      const restoredHeights = activePaneIds.map((paneId, index) => (
        expandedPaneHeightsRef.current.get(paneId) ?? currentHeights[index] ?? 0
      ));
      setPaneHeights(chart, restoredHeights);
      paneLayoutControlledRef.current = false;
      notifyDrawingFrameInvalidation();
      return;
    }

    if (!paneLayoutControlledRef.current) captureExpandedPaneHeights();
    const heightPlan = buildPaneHeightPlan({
      paneIds: activePaneIds,
      currentHeights,
      expandedHeights: expandedPaneHeightsRef.current,
      collapsedPaneIds,
      maximizedPaneId,
    });
    if (!heightPlan) return;
    setPaneHeights(chart, heightPlan);
    paneLayoutControlledRef.current = true;
    notifyDrawingFrameInvalidation();
    recordPerfEvent("chart.paneControls.layout", {
      collapsedPaneIds,
      maximizedPaneId,
      paneIds: activePaneIds,
    });
  }, [
    activePaneIds,
    activePaneIdsKey,
    captureExpandedPaneHeights,
    chartAdapter,
    collapsedPaneIds,
    maximizedPaneId,
    notifyDrawingFrameInvalidation,
    paneDescriptors.length,
    seriesReady,
  ]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !indicatorDatasetOwned) return;
    const bgColor = getPaneThemeColors({ theme, customBg, inheritApplicationTheme }).bgColor;
    const activePaneIds = new Set(paneDescriptors.map((pane) => pane.id));

    for (const pane of paneDescriptors) {
      const state = getPaneRenderState(paneRenderStateRef, pane.id);
      const paneApi = chart.panes?.()?.[pane.paneIndex] || null;
      const targetSeries = pane.id === "main"
        ? mainSeriesRef.current
        : selectIndicatorPaneAnnotationTarget(
          indicatorSeriesRef.current,
          pane.id,
          panePlaceholderSeriesRef.current.seriesByPane.get(pane.paneIndex)?.series
            ?? null,
        );

      renderBgcolors({
        chart,
        pane: paneApi,
        indicatorBgcolors: pane.bgcolors,
        bgcolorPrimitiveRef: state.bgcolorPrimitiveRef,
        bgcolorStateRef: state.bgcolorStateRef,
        paneId: pane.id,
        recordPerfEvent,
        onError: (err) => console.warn("SingleChartPanes: failed to render bgcolors:", err),
      });
      renderMarkers({
        targetSeries,
        indicatorMarkers: pane.markers,
        markerTargetRef: state.markerTargetRef,
        markerStateRef: state.markerStateRef,
        paneId: pane.id,
        recordPerfEvent,
        onError: (err) => console.warn("SingleChartPanes: failed to set markers:", err),
      });
      renderHlines({
        series: targetSeries,
        indicatorHlines: pane.hlines,
        hlinesRef: state.hlinesRef,
        hlinesStateRef: state.hlinesStateRef,
        paneId: pane.id,
        recordPerfEvent,
        onError: (err) => console.warn("SingleChartPanes: failed to create hline:", err),
      });
      renderFillSeries({
        chart,
        fillPayload: buildFillRenderEntries(pane.fills, pane.lines, bgColor),
        fillSeriesRef: state.fillSeriesRef,
        fillSeriesStateRef: state.fillSeriesStateRef,
        paneId: pane.id,
        paneIndex: pane.paneIndex,
        definitionsCount: pane.fills?.length || 0,
        recordPerfEvent,
        onError: (err) => console.warn("SingleChartPanes: failed to create fill area:", err),
      });
    }

    for (const [paneId, state] of paneRenderStateRef.current) {
      if (activePaneIds.has(paneId)) continue;
      clearPaneAuxiliaryRenderState(chart, paneId, state);
      paneRenderStateRef.current.delete(paneId);
    }
  }, [customBg, extensionTheme, indicatorDatasetOwned, paneDescriptors, seriesReady, theme, inheritApplicationTheme]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !indicatorDatasetOwned) return;
    const attached: Array<{ series: NonNullable<typeof mainSeriesRef.current>; primitive: PineObjectPrimitive }> = [];
    for (const pane of paneDescriptors) {
      const scenes = indicatorDrawings.filter((scene) => (scene.pane === "main" ? "main" : `${scene.pane}-${scene.indicatorId}`) === pane.id);
      if (!scenes.length) continue;
      const series = pane.id === "main" ? mainSeriesRef.current : selectIndicatorPaneAnnotationTarget(indicatorSeriesRef.current, pane.id,
        panePlaceholderSeriesRef.current.seriesByPane.get(pane.paneIndex)?.series ?? null);
      if (!series) continue;
      const sourceCoordinate = (time: number) => {
        const display = displayRowsRef.current;
        if (!display.length) return null;
        const sourceTime = (index: number) => { const row = display[index]!; return typeof row.time === "number" ? row.time : row.time.sourceTime; };
        let lo = 0, hi = display.length;
        while (lo < hi) { const mid = (lo + hi) >>> 1; if (sourceTime(mid) < time) lo = mid + 1; else hi = mid; }
        if (lo < display.length && sourceTime(lo) === time) return chart.timeScale().timeToCoordinate(display[lo]!.time);
        if (lo === 0 || lo === display.length) {
          const anchor = lo === 0 ? 0 : display.length - 1, x = chart.timeScale().timeToCoordinate(display[anchor]!.time);
          if (x === null) return null;
          return x + (time - sourceTime(anchor)) / (parseIntervalSeconds(interval) || 60) * chart.timeScale().options().barSpacing;
        }
        const left = Math.max(0, Math.min(display.length - 2, lo - 1)), a = chart.timeScale().timeToCoordinate(display[left]!.time);
        const b = display[left + 1] ? chart.timeScale().timeToCoordinate(display[left + 1]!.time) : null;
        if (a === null) return null;
        const step = display[left + 1] ? sourceTime(left + 1) - sourceTime(left) : (parseIntervalSeconds(interval) || 60);
        return a + (time - sourceTime(left)) / Math.max(1, step) * (b === null ? chart.timeScale().options().barSpacing : b - a);
      };
      for (const ordinal of [false, true]) {
        const group = scenes.filter(scene => (scene.inputAxis === "display-ordinal") === ordinal);
        if (!group.length) continue;
        const primitive = new PineObjectPrimitive();
        const bars = ordinal ? displayRowsRef.current.map(row => ({ ...row,
          time: typeof row.time === "object" ? row.time.order + 1 : row.time })) : sourceRowsRef.current;
        const coordinate = ordinal ? (key: number) => {
          const rows = displayRowsRef.current;
          const index = key - 1, anchor = Math.max(0, Math.min(rows.length - 1, Math.floor(index)));
          const row = rows[anchor]; if (!row) return null;
          const x = chart.timeScale().timeToCoordinate(row.time);
          return x === null ? null : x + (index - anchor) * chart.timeScale().options().barSpacing;
        } : sourceCoordinate;
        primitive.update(group, bars, coordinate, sourceCoordinate);
        series.attachPrimitive(primitive);
        attached.push({ series, primitive });
      }
    }
    return () => { for (const { series, primitive } of attached) series.detachPrimitive(primitive); };
  }, [dataMeta, indicatorDatasetOwned, indicatorDrawings, interval, paneDescriptors, seriesReady]);

  useEffect(() => {
    // Main data and indicators commit in separate React effects. Removing old
    // ordinal indicator/fill points rebases LWC's shared axis even with
    // shiftVisibleRangeOnNewBar=false. Restore live startup's market-tail
    // anchor or the owned elapsed-time window after all auxiliary series have
    // reconciled, not only after main setData.
    const bound = boundSurfaceViewportAnchorRef.current;
    const live = liveSessionViewportRef.current;
    if (usesDerivedAxis && indicatorDatasetOwned && indicatorReconcileReady
      && pendingSurfaceViewportRef.current === null && !bound && live
      && !followLatestRef.current && !followLatestDisabledRef.current) {
      isRestoringViewportRef.current = true;
      try {
        viewportControllerRef.current?.applySessionRestore({ mode: "anchor", ...live });
      } finally {
        isRestoringViewportRef.current = false;
      }
      return;
    }
    if (!usesDerivedAxis || !indicatorDatasetOwned || !indicatorReconcileReady
      || pendingSurfaceViewportRef.current !== null || !bound
      || bound.datasetKey !== datasetKeyRef.current
      || !surfaceViewportOwnsRestore(bound)) return;
    isRestoringViewportRef.current = true;
    try {
      restoreSurfaceViewport(viewportControllerRef.current, displayRowsRef.current, bound, {
        axisMode: surfaceAxisModeRef.current,
        datasetKey: datasetKeyRef.current,
        sourceInterval: intervalRef.current,
        axisCarrierRows: futureTimeAxisDataRef.current,
        surfaceConfigKey: surfaceConfigKeyRef.current,
      });
    } finally {
      isRestoringViewportRef.current = false;
    }
  }, [indicatorDatasetOwned, indicatorReconcileReady, paneDescriptors, seriesReady, usesDerivedAxis]);

  useEffect(() => {
    const currentBase = drawingKeyBase || symbol;
    const removals = explicitSubPaneRemovalRef.current;
    // Projection loading and hidden output can remove render panes without
    // removing indicator definitions. Only an explicit pane deletion permits
    // erasing the user's persisted drawing document.
    for (const scopeKey of removedDrawingSubPaneScopeKeys({
      currentBase,
      currentIds: new Set(subPanes.map(pane => pane.id)),
      previousBase: removals.base,
      previousIds: removals.ids,
      explicitlyRemovedIds: removals.ids,
    })) {
      clearDrawingScopeAuthoritatively(scopeKey);
      removals.ids.delete(scopeKey.slice(currentBase.length + 2));
    }
    if (removals.base !== currentBase) { removals.base = currentBase; removals.ids.clear(); }
  }, [drawingKeyBase, subPanes, symbol]);

  const drawingPaneSurfaces = useMemo((): DrawingPaneSurface[] => {
    const surfaces: DrawingPaneSurface[] = [];
    if (mainSeriesRef.current) {
      surfaces.push({
        paneId: "main",
        paneIndex: materializedMainPaneIndexRef.current,
        drawingKey,
        coordinateKey: drawingCoordinateKey,
        hasData: drawingSurfaceDataKey === datasetKey,
        interactionKey: `${drawingKey}\u0000${drawingCoordinateKey}\u0000${drawingSeriesGeneration}`,
        series: mainSeriesRef.current,
        seriesGeneration: drawingSeriesGeneration,
      });
    }
    for (const pane of paneDescriptors) {
      if (pane.id === "main") continue;
      const dataAnchor = drawingPaneDataAnchors.get(pane.id) ?? null;
      const anchor = indicatorSeriesRef.current.find(
        (entry) => entry === dataAnchor,
      ) ?? indicatorSeriesRef.current.find((entry) => entry.paneId === pane.id);
      if (!anchor) continue;
      const paneDrawingKey = drawingPaneScopeKey(drawingScopeBase, pane.id);
      const paneCoordinateKey = `${drawingCoordinateKey}:${pane.id}`;
      surfaces.push({
        paneId: pane.id,
        paneIndex: pane.paneIndex,
        drawingKey: paneDrawingKey,
        coordinateKey: paneCoordinateKey,
        hasData: dataAnchor !== null,
        interactionKey: `${paneDrawingKey}\u0000${paneCoordinateKey}\u0000pane:${pane.paneIndex}\u0000anchor:${dataAnchor?.drawingIdentity ?? "none"}`,
        series: dataAnchor?.series ?? anchor.series,
        seriesGeneration: seriesReady,
      });
    }
    return surfaces;
  }, [
    drawingCoordinateKey,
    drawingKey,
    drawingPaneDataAnchors,
    drawingScopeBase,
    drawingSurfaceDataKey,
    drawingSeriesGeneration,
    datasetKey,
    paneDescriptors,
    seriesReady,
  ]);
  const drawingPaneScopeSignature = drawingPaneSurfaces
    .map((surface) => `${surface.paneId}\u0000${surface.drawingKey}`)
    .join("\u0001");
  const drawingInteractionPaneId = resolveDrawingInteractionPaneId({
    drawingToolActive: drawingEngineToolActive,
    hoveredPaneId,
    paneIds: drawingPaneSurfaces.map((surface) => surface.paneId),
  });
  const drawingCursorOwnerPaneId = resolveDrawingInteractionPaneId({
    drawingToolActive: true,
    hoveredPaneId,
    paneIds: drawingPaneSurfaces.map((surface) => surface.paneId),
  });
  const drawingPaneAvailableMountKeys = useMemo(() => new Set(supportsDrawingFeatures
    ? drawingPaneSurfaces.map((surface) => surface.drawingKey)
    : []), [drawingPaneSurfaces, supportsDrawingFeatures]);
  const drawingInteractionSurface = drawingPaneSurfaces.find(
    (surface) => surface.paneId === drawingCursorOwnerPaneId,
  ) ?? null;
  // Keep only the pointer-owned pane warm. Hovering a different pane moves the
  // readiness barrier before that pane can receive an engine tool, without
  // starting one worker for every indicator pane at boot.
  const warmDrawingPaneMountKeys = drawingPaneWarmMountKeys({
    dataReady: drawingInteractionSurface?.hasData === true,
    interactionDrawingKey: drawingInteractionSurface?.drawingKey ?? null,
    loading,
  });
  const drawingPaneAdmittedMountKeys = new Set(drawingPaneSurfaces
    .filter((surface) => supportsDrawingFeatures && (
      warmDrawingPaneMountKeys.has(surface.drawingKey)
      || shouldLoadDrawingEngine({
        activeTool: surface.paneId === drawingInteractionPaneId
          ? effectiveDrawingTool
          : null,
        drawingKey: surface.drawingKey,
      })
      || probedDrawingPresence.get(surface.drawingKey)?.present === true
    ))
    .map((surface) => surface.drawingKey));
  const drawingPaneMountKeys = reconcileDrawingPaneHostMountKeys({
    admittedKeys: drawingPaneAdmittedMountKeys,
    availableKeys: drawingPaneAvailableMountKeys,
    retainedKeys: retainedDrawingPaneMountKeys,
  });
  const shouldMountDrawingEngine = drawingPaneMountKeys.size > 0;
  const drawingAnchorReady = drawingPaneSurfaces.length > 0;
  const drawingInteractionReady = isDrawingInteractionReady({
    interactionDrawingKey: drawingInteractionSurface?.interactionKey ?? null,
    registeredKeys: registeredDrawingPaneMountKeys,
    surfaceDataReady: drawingInteractionSurface?.hasData === true,
    supportsDrawingFeatures,
  });
  const reportDrawingInteractionReady = useEffectEvent((ready: boolean) => {
    onDrawingInteractionReadyChange?.(ready);
  });

  useLayoutEffect(() => {
    reportDrawingInteractionReady(drawingInteractionReady);
  }, [drawingInteractionReady]);

  useLayoutEffect(() => () => {
    reportDrawingInteractionReady(false);
  }, []);

  useEffect(() => {
    setRetainedDrawingPaneMountKeys((previous) => reconcileDrawingPaneHostMountKeys({
      admittedKeys: new Set(),
      availableKeys: drawingPaneAvailableMountKeys,
      retainedKeys: previous,
    }));
  }, [drawingPaneAvailableMountKeys]);

  useEffect(() => {
    if (!supportsDrawingFeatures || !drawingPaneScopeSignature) return undefined;
    // An active tool already mounts the engine, whose repository restore is
    // authoritative for every drawable pane. Avoid decoding missing manifests
    // in parallel with those document restores.
    if (drawingEngineToolActive) return undefined;
    let active = true;
    const scopes = drawingPaneSurfaces.map(({ drawingKey: scopeKey }) => scopeKey);
    void Promise.all(scopes.map(async (scopeKey) => {
      if (shouldLoadDrawingEngine({ activeTool: null, drawingKey: scopeKey })) {
        const result: DrawingPresenceState = Object.freeze({ error: null, present: true });
        return [scopeKey, result] as const;
      }
      try {
        const present = await probeDrawingEnginePresence(scopeKey);
        const result: DrawingPresenceState = Object.freeze({ error: null, present });
        return [scopeKey, result] as const;
      } catch (error) {
        const failure = error instanceof Error
          ? error
          : new Error("Drawing presence probe failed", { cause: error });
        const result: DrawingPresenceState = Object.freeze({ error: failure, present: false });
        return [scopeKey, result] as const;
      }
    })).then((entries) => {
      if (!active) return;
      const next = new Map(entries);
      setProbedDrawingPresence(next);
      for (const [scopeKey, result] of entries) {
        if (result.error) {
          console.warn(`SingleChartPanes: drawing presence probe failed closed for ${scopeKey}`, result.error);
        }
      }
    });
    return () => { active = false; };
  }, [drawingEngineToolActive, drawingPaneScopeSignature, drawingPaneSurfaces, supportsDrawingFeatures]);

  useEffect(() => {
    if (!supportsDrawingFeatures
      || DrawingEngineHost
      || !drawingAnchorReady) return undefined;
    if (!shouldMountDrawingEngine && !drawingEngineToolActive) return undefined;
    let cancelled = false;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    preloadDrawingEngineHost();
    void loadDrawingEngineHost().then((module) => {
      if (!cancelled) {
        setDrawingEngineLoadError(null);
        setDrawingEngineHost(() => module.default);
      }
    }).catch((error) => {
      if (!cancelled) {
        setDrawingEngineLoadError(error instanceof Error
          ? error
          : new Error("Drawing engine module failed to load", { cause: error }));
        const retryDelayMs = Math.min(5_000, 250 * (2 ** Math.min(drawingEngineLoadAttempt, 4)));
        retryTimer = setTimeout(() => {
          if (!cancelled) setDrawingEngineLoadAttempt((attempt) => attempt + 1);
        }, retryDelayMs);
      }
    });
    return () => {
      cancelled = true;
      if (retryTimer !== null) clearTimeout(retryTimer);
    };
  }, [
    DrawingEngineHost,
    drawingAnchorReady,
    drawingEngineLoadAttempt,
    drawingEngineToolActive,
    effectiveDrawingTool,
    shouldMountDrawingEngine,
    supportsDrawingFeatures,
  ]);

  const clearAllDrawings = useCallback(() => {
    for (const surface of drawingPaneSurfaces) {
      const api = drawingApisByPaneRef.current.get(surface.paneId);
      if (api) api.clearAll();
      else clearDrawingScopeAuthoritatively(surface.drawingKey);
    }
    selectedDrawingPaneIdRef.current = null;
    selectedDrawingsByPaneRef.current.clear();
    onSelectedDrawingChange?.(null);
  }, [drawingPaneSurfaces, onSelectedDrawingChange]);
  const setDrawingsHidden = useCallback((hidden: boolean) => {
    drawingsHiddenRef.current = !!hidden;
    for (const api of drawingApisByPaneRef.current.values()) api.setHidden(hidden);
  }, []);
  useLayoutEffect(() => {
    if (drawingsHidden !== undefined && drawingsHidden !== drawingsHiddenRef.current) setDrawingsHidden(drawingsHidden);
  }, [drawingsHidden, setDrawingsHidden]);
  const updateSelectedDrawingStyle = useCallback((patch: DrawingStylePatch) => {
    const paneId = selectedDrawingPaneIdRef.current;
    const api = paneId ? drawingApisByPaneRef.current.get(paneId) : null;
    (api ?? drawingApiRef.current)?.updateSelectedDrawingStyle(patch);
  }, []);
  const prepareDrawingExport = useCallback(async (
    options?: DrawingExportPrepareOptions,
  ): Promise<DrawingExportLease | null> => {
    const leases: DrawingExportLease[] = [];
    try {
      for (const surface of drawingPaneSurfaces) {
        const lease = await prepareDrawingExportFailClosed({
          drawingKey: surface.drawingKey,
          drawingToolActive: drawingEngineToolActive,
          engineLoadError: drawingEngineLoadError,
          getApi: () => drawingApisByPaneRef.current.get(surface.paneId) ?? null,
          hasPresenceHint: () => shouldLoadDrawingEngine({
            activeTool: null,
            drawingKey: surface.drawingKey,
          }),
          probePresence: () => probeDrawingEnginePresence(surface.drawingKey),
          supportsDrawingFeatures,
        }, options);
        if (lease) leases.push(lease);
      }
      return composeDrawingPaneExportLeases(leases);
    } catch (error) {
      const restored = await Promise.allSettled(leases.map((lease) => lease.restore()));
      const restoreFailures: unknown[] = [];
      for (const result of restored) {
        if (result.status === "rejected") restoreFailures.push(result.reason as unknown);
      }
      if (restoreFailures.length > 0) {
        throw new AggregateError(
          [error, ...restoreFailures],
          "Drawing pane export preparation failed and could not fully restore",
        );
      }
      throw error;
    }
  }, [
    drawingEngineLoadError,
    drawingEngineToolActive,
    drawingPaneSurfaces,
    supportsDrawingFeatures,
  ]);
  const subscribeDrawingRevision = useCallback((
    listener: (scopeKey: string, revision: number) => void,
  ) => subscribeSurfaceListener(drawingRevisionListenersRef.current, listener), []);
  const setLinkedDrawingRevision = useCallback((scopeKey: string, revision: number) => {
    const action = receiveLinkedDrawingRevision(
      receivedDrawingRevisionsRef.current, drawingApisByPaneRef.current.values(), scopeKey, revision,
    );
    if (action === "reload") {
      // Never copy acknowledged revisions from other panes into their React keys.
      setDrawingReloadRevisions(previous => ({ ...previous, [scopeKey]: revision }));
    }
    return action !== "invalid";
  }, []);
  const handleDrawingApiChange = useCallback((
    paneId: string,
    paneDrawingKey: string,
    paneInteractionKey: string,
    api: DrawingEngineApi | null,
    previousApi: DrawingEngineApi | null,
  ) => {
    if (api) {
      drawingPublicationUnsubscribesByPaneRef.current.get(paneId)?.();
      drawingPublicationUnsubscribesByPaneRef.current.set(paneId, api.subscribePublication((stamp) => {
        if (stamp.documentRevision <= (receivedDrawingRevisionsRef.current.get(stamp.scopeKey) ?? -1)) return;
        for (const listener of [...drawingRevisionListenersRef.current]) {
          listener(stamp.scopeKey, stamp.documentRevision);
        }
      }));
      drawingApisByPaneRef.current.set(paneId, api);
      setDrawingObjectApis(new Map(drawingApisByPaneRef.current));
      // The host consumes `initialHidden` when it mounts, while later user
      // changes flow through the chart-surface API. Replaying visibility here
      // would turn API registration during an asynchronous document restore
      // into a mutation request against a deliberately not-yet-ready scope.
      drawingApiMountKeysByPaneRef.current.set(paneId, paneInteractionKey);
      setRegisteredDrawingPaneMountKeys((previous) => (
        reconcileRegisteredDrawingPaneMountKeys(
          previous,
          drawingApiMountKeysByPaneRef.current.values(),
        )
      ));
      setRetainedDrawingPaneMountKeys((previous) => {
        if (previous.has(paneDrawingKey)) return previous;
        const next = new Set(previous);
        next.add(paneDrawingKey);
        return next;
      });
      if (paneId === "main") drawingApiRef.current = api;
      return;
    }

    const currentApi = drawingApisByPaneRef.current.get(paneId) ?? null;
    const ownsRegistration = ownsDrawingApiRegistrationCleanup({
      cleanupApi: previousApi,
      cleanupKey: paneInteractionKey,
      currentApi,
      currentKey: drawingApiMountKeysByPaneRef.current.get(paneId) ?? null,
    });
    if (ownsRegistration) {
      drawingPublicationUnsubscribesByPaneRef.current.get(paneId)?.();
      drawingPublicationUnsubscribesByPaneRef.current.delete(paneId);
      drawingApisByPaneRef.current.delete(paneId);
      setDrawingObjectApis(new Map(drawingApisByPaneRef.current));
      drawingApiMountKeysByPaneRef.current.delete(paneId);
    }
    setRegisteredDrawingPaneMountKeys((previous) => (
      reconcileRegisteredDrawingPaneMountKeys(
        previous,
        drawingApiMountKeysByPaneRef.current.values(),
      )
    ));
    if (!ownsRegistration) return;
    if (paneId === "main" && drawingApiRef.current === currentApi) {
      drawingApiRef.current = null;
    }
  }, []);
  const handleDrawingAdapterChange = useCallback((
    paneId: string,
    adapter: ReturnType<typeof createLightweightChartAdapter> | null,
  ) => {
    if (adapter) drawingAdaptersByPaneRef.current.set(paneId, adapter);
    else drawingAdaptersByPaneRef.current.delete(paneId);
  }, []);
  const handleSelectedDrawingChange = useCallback((
    paneId: string,
    drawing: SelectedDrawingMeta | null,
  ) => {
    if (drawing) {
      for (const [otherPaneId, api] of drawingApisByPaneRef.current) {
        if (otherPaneId !== paneId) api.deselectAll();
      }
      selectedDrawingsByPaneRef.current.set(paneId, drawing);
      selectedDrawingPaneIdRef.current = paneId;
      onSelectedDrawingChange?.(drawing);
      return;
    }
    selectedDrawingsByPaneRef.current.delete(paneId);
    if (selectedDrawingPaneIdRef.current !== paneId) return;
    const fallback = [...selectedDrawingsByPaneRef.current.entries()].at(-1) ?? null;
    selectedDrawingPaneIdRef.current = fallback?.[0] ?? null;
    onSelectedDrawingChange?.(fallback?.[1] ?? null);
  }, [onSelectedDrawingChange]);

  useImperativeHandle(ref, () => ({
    getDrawingPaneApis: () => new Map(drawingApisByPaneRef.current),
    getVisibleRange: captureVisibleRange,
    // Same as the chart's button, but says whether the view got there.
    returnToLatest: () => {
      if (rightWindowTruncatedRef.current ?? Boolean(seriesStoreRef.current?.rightTruncated)) {
        return handleRestoreLatestWindow() ?? Promise.resolve(false);
      }
      if (displayRowsRef.current.length === 0) return Promise.resolve(false);
      jumpToLatest();
      return Promise.resolve(true);
    },
    // Centres the bar half a view in, so the oldest loaded bar sits at the left edge.
    showFirstLoadedBar: () => {
      const rows = seriesStoreRef.current?.snapshot() ?? [];
      const first = Number(rows[0]?.time);
      const logical = captureVisibleRange()?.logical;
      if (!Number.isFinite(first) || !logical) return null;
      const half = Math.max(0, Math.floor((logical.to - logical.from) / 2));
      const anchor = Number(rows[Math.min(rows.length - 1, half)]?.time);
      return Number.isFinite(anchor) && centerVisibleTime(anchor) ? first : null;
    },
    setLinkedCrosshairTime,
    setLinkedVisibleTimeAnchor,
    centerVisibleTime,
    setLinkedVisibleTimeRange,
    subscribeLinkedViewportReady,
    subscribeDrawingRevision,
    setLinkedDrawingRevision,
    captureViewportTransfer,
    clearAllDrawings,
    setDrawingsHidden,
    updateSelectedDrawingStyle,
    resetAutoScale,
    prepareExport: prepareDrawingExport,
    getExportSnapshot: () => {
      const rootElement = wrapperRef.current;
      const rootRect = rootElement?.getBoundingClientRect?.() || null;
      const chart = chartRef.current;
      const panes = chart?.panes?.() || [];
      const mainPaneIndex = resolveMainPaneIndex(
        chart,
        mainSeriesRef.current,
        materializedMainPaneIndexRef.current,
      );
      materializedMainPaneIndexRef.current = mainPaneIndex;
      const mainPaneHeight = panes[mainPaneIndex]?.getHeight?.();
      const containerRect = containerRef.current?.getBoundingClientRect?.() || null;
      const mainPlotRect = chartAdapter.getMainPanePlotRect?.() ?? null;
      const fallbackPaneY = panes
        .slice(0, mainPaneIndex)
        .reduce((total, pane) => total + (pane.getHeight?.() || 0), 0);
      const mainPaneY = rootRect && containerRect && mainPlotRect
        ? containerRect.top - rootRect.top + mainPlotRect.y
        : fallbackPaneY;
      const captureRect = panes.length > 1
        && rootRect
        && typeof mainPaneHeight === "number"
        && Number.isFinite(mainPaneHeight)
        && mainPaneHeight > 0
        && Number.isFinite(mainPaneY)
        && mainPaneY >= 0
        ? {
            x: 0,
            y: mainPaneY,
            width: rootRect.width,
            height: Math.min(rootRect.height - mainPaneY, mainPaneHeight),
          }
        : null;
      const painted = paintedSourceRef.current, source = seriesStoreRef.current;
      return {
        sourceWindow: {
          seriesKey: painted?.store.seriesKey ?? null,
          version: painted?.version ?? null,
          current: Boolean(source && painted?.store === source && painted.version === source.version
            && painted.datasetKey === datasetKeyRef.current),
        },
        rootElement,
        mainPane: {
          paneId: "main",
          paneType: "main",
          rootElement,
          chartElement: containerRef.current,
          rect: rootRect,
          captureRect,
        },
        subPanes: paneDescriptors.filter((pane) => pane.id !== "main").map((pane) => ({ id: pane.id, paneType: "sub" })),
        visibleRange: captureVisibleRange(),
        loading,
      };
    },
    seriesReady,
  }), [
    captureVisibleRange,
    captureViewportTransfer,
    chartAdapter,
    clearAllDrawings,
    loading,
    paneDescriptors,
    prepareDrawingExport,
    resetAutoScale,
    seriesReady,
    setLinkedCrosshairTime,
    setLinkedVisibleTimeAnchor,
    centerVisibleTime,
    setLinkedVisibleTimeRange,
    subscribeLinkedViewportReady,
    subscribeDrawingRevision,
    setLinkedDrawingRevision,
    setDrawingsHidden,
    updateSelectedDrawingStyle,
    handleRestoreLatestWindow,
    jumpToLatest,
  ]);

  const returnToLatestDisabled = latestWindowRestorePending
    || (latestWindowMissing && (!(onRestoreLatestWindow || onNeedMoreRight) || !canRestoreLatestWindow));

  return (
    <div className="chart-area chart-pane-scroll-viewport">
      {usesDerivedAxis && (
        <details className="synthetic-chart-notice" key={resolvedChartType}>
          <summary title={syntheticChartNotice.title}>{syntheticChartNotice.title}</summary>
          <p>{`${syntheticChartNotice.detail} · ${t("workspace.chartNotice")}`}</p>
        </details>
      )}
    <div
      style={{
        ...chartPaneCssVariables({ theme, customBg, inheritApplicationTheme, upColor, downColor }),
        minHeight: minimumHeight,
      }}
      className="chart-area multi-pane-chart"
      data-rendering-suspended={suspended ? "true" : "false"}
      ref={wrapperRef}
      onPointerMove={handleChartPanePointerMove}
      onPointerLeave={handleChartPanePointerLeave}
    >
      <div
        ref={containerRef}
        className="chart-pane"
        data-chart-type={resolvedChartType}
        data-pane-id="single-chart"
        data-pane-type="native-panes"
        onContextMenu={priceScaleMenu.handleContextMenu}
        style={{ cursor: cursorStyleForDrawingTool(effectiveDrawingTool) }}
      />

      {activePaneIds.slice(0, -1).map((id, index) => (
        <div
          key={id}
          className="chart-pane-separator"
          hidden={maximizedPaneId !== null || collapsedPaneIds.includes(id) || collapsedPaneIds.includes(activePaneIds[index + 1]!)}
          data-index={index}
          role="separator"
          aria-orientation="horizontal"
          aria-label={t("rail.resizeHeight", { title: activeSubPanes.find(pane => pane.id === id)?.label ?? symbol })}
        />
      ))}

      {customPriceTag && !suspended && (
        <AxisPriceTag
          adapter={chartAdapter}
          seriesRef={mainSeriesRef}
          generation={drawingSeriesGeneration}
          quote={axisQuote}
          latestLoaded={!latestWindowMissing}
          upColor={upColor}
          downColor={downColor}
          locale={locale}
          onReturn={showReturnToLatest ? returnToLatest : null}
          disabled={returnToLatestDisabled}
          pending={latestWindowRestorePending}
          onContextMenu={priceScaleMenu.handleContextMenu}
        />
      )}

      <MainChartLegend
        allowSourceCrosshairFallback={!usesDerivedAxis}
        crosshairStore={paneCrosshairStore}
        lines={mainLegendLines}
        seriesStore={seriesStore}
        contractVolume={contractVolume}
        displaySubscription={displaySubscription}
      />

      <IndicatorPaneLabels
        collapsedPaneIds={collapsedPaneIds}
        crosshairStore={paneCrosshairStore}
        linesByPaneId={paneLegendLinesById}
        panes={activeSubPanes}
      />

      {activeSubPanes.some((pane) => Boolean(pane.dataMarketPane)) && (
        <MarketPaneLabels
          panes={activeSubPanes}
          collapsedPaneIds={collapsedPaneIds}
          crosshairStore={paneCrosshairStore}
        />
      )}

      {activePaneIds.map((paneId) => {
        const pane = paneId === "main"
          ? null
          : activeSubPanes.find((candidate) => candidate.id === paneId) || null;
        const panePosition = activePaneIds.indexOf(paneId);
        const collapsed = collapsedPaneIds.includes(paneId);
        return (
          <PaneControlBar
            key={`controls-${paneId}`}
            paneId={paneId}
            paneLabel={pane?.label || t("legend.mainPane", { symbol })}
            canMoveUp={panePosition > 0}
            canMoveDown={panePosition >= 0 && panePosition < activePaneIds.length - 1}
            canCollapse={collapsed || activePaneIds.length - collapsedPaneIds.length > 1}
            canMaximize={activePaneIds.length > 1}
            canDelete={Boolean(pane?.owner && onRemoveSubPane)}
            collapsed={collapsed}
            hovered={hoveredPaneId === paneId}
            maximized={maximizedPaneId === paneId}
            onMove={(direction) => handleMovePane(paneId, direction)}
            onToggleCollapse={() => handleTogglePaneCollapse(paneId)}
            onToggleMaximize={() => handleTogglePaneMaximize(paneId)}
            onDelete={() => { if (pane) handleDeletePane(pane); }}
          />
        );
      })}

      {cursorOverlayClass && (
        <div className="chart-pane-cursor-overlay" aria-hidden="true">
          <div
            ref={cursorOverlayRef}
            className={`chart-pane-cursor ${cursorOverlayClass}`}
          />
        </div>
      )}


      <PanePriceScaleMenu
        menu={priceScaleMenu}
        locale={locale}
        onReturnToLatest={showReturnToLatest ? returnToLatest : null}
        returnToLatestDisabled={returnToLatestDisabled}
        returnToLatestPending={latestWindowRestorePending}
        onInvertScaleChange={onInvertScaleChange}
        onPriceScaleModeChange={onPriceScaleModeChange}
        onAddAlertAtPrice={onAddAlertAtPrice}
      />

      {supportsDrawingFeatures && (drawingControlsHost || shouldMountDrawingEngine) && <DrawingObjectList host={drawingControlsHost} readOnly={drawingReadOnly}
        apis={drawingObjectApis} symbol={symbol} currentInterval={interval}
        panes={activeSubPanes} onSelectPane={publishHoveredPaneId} />}

      {DrawingEngineHost && shouldMountDrawingEngine && drawingPaneSurfaces
        .filter((surface) => drawingPaneMountKeys.has(surface.drawingKey))
        .map((surface) => (
          <NativePaneDrawingHost
            key={`${surface.drawingKey}:${drawingReloadRevisions[surface.drawingKey] ?? 0}:${drawingDocumentGeneration}`}
            component={DrawingEngineHost}
            {...(surface.paneId === "main" ? { chartAdapter } : {})}
            paneId={surface.paneId}
            paneIndex={surface.paneIndex}
            series={surface.series}
            chartRef={chartRef}
            chartContainerRef={containerRef}
            seriesDataRef={displayRowsRef}
            sourceTimeHorizonRef={drawingSourceTimeHorizonRef}
            sourceIntervalRef={drawingSourceIntervalRef}
            sourceIntervalSecondsRef={drawingSourceIntervalSecondsRef}
            projectionConfigRef={drawingProjectionConfigRef}
            frameInvalidationRevision={
              drawingFontMetricRevision + drawingSeriesGeneration + seriesReady
            }
            captureDrawingFrame={capturePaneDrawingFrame}
            hostProps={{
              readOnly: drawingReadOnly,
              activeTool: drawingToolForPane(
                effectiveDrawingTool,
                drawingInteractionPaneId,
                surface.paneId,
              ),
              manageChartCursor: surface.paneId === drawingCursorOwnerPaneId,
              ...(onDrawingToolChange === undefined ? {} : { onToolChange: onDrawingToolChange }),
              penColor,
              penSize,
              textFontSize,
              textBold,
              textItalic,
              fibLevels,
              fibInverted,
              positionSize,
              drawingSnapEnabled,
              drawingContinuousEnabled,
              drawingAutoSelectEnabled,
              drawingKey: surface.drawingKey,
              drawingSeriesGeneration: surface.seriesGeneration,
              drawingChartType: resolvedChartType,
              drawingInterval: interval,
              drawingCoordinateKey: surface.coordinateKey,
              drawingAnchorMode,
              initialHidden: drawingsHidden ?? drawingsHiddenRef.current,
            }}
            interactionKey={surface.interactionKey}
            onPaneApiChange={handleDrawingApiChange}
            onPaneAdapterChange={handleDrawingAdapterChange}
            onPaneSelectedDrawingChange={handleSelectedDrawingChange}
          />
        ))}

      {indicatorStatusText && !loading && (
        <div className="chart-indicator-status" role="status">{indicatorStatusText}</div>
      )}
      {backendSynthetic.binding && backendSynthetic.status !== "ready" && !loading && (
        <div className="chart-indicator-status" role="status">
          {t(backendSynthetic.status === "loading-older" ? "status.loadingOlder"
            : backendSynthetic.status === "preparing" ? "chart.syntheticPreparing" : "chart.syntheticUnavailable", {}, locale)}
        </div>
      )}
      {backendSynthetic.binding && backendSynthetic.status === "ready" && backendSynthetic.pageLimit && !loading && (
        <div className="chart-indicator-status" role="status">
          {t(/budget/i.test(backendSynthetic.pageLimit) ? "chart.syntheticOlderLimit" : "chart.syntheticOlderFailed", {}, locale)}
        </div>
      )}
      <ChartLoadingStatus
        loading={loading}
        text={t("chart.loadingKlines", { symbol, interval: formatIntervalLabel(interval) }, locale)}
        datasetKey={datasetKey}
        dataMeta={dataMeta}
        seriesStore={seriesStore}
        paintedDatasetKey={drawingSurfaceDataKey}
      />
    </div>
    </div>
  );
});

export default memo(SingleChartPanes);
