import { marketColorsForScheme } from "../../chart-adapter/chartPalette.js";
import { paneColorScheme } from "../../chart-adapter/chartPaneLifecycle.js";
import { findLocalImportCalendar } from "../local-data/localTradingCalendars.js";
import { useChartPresentations } from "../plugins/useChartPresentations.js";
import { formatIntervalLabel } from "../../utils/intervals.js";
import { Button, InlineAlert } from "../../components/ui/index.js";
import { useCallback, useEffect, useMemo, useState, useSyncExternalStore, type ReactNode, type RefObject } from "react";

import MarketChartSurface from "../market-chart-platform/MarketChartSurface.js";
import { useLiveReferenceMarketChartSource } from "../market-chart-platform/useLiveReferenceMarketChartSource.js";
import type { ChartSession } from "../chart-session/chartSessionTypes.js";
import type { KlineBar } from "../market-data/marketDataTypes.js";
import { localChartMarketData } from "../local-data/localChartMarketData.js";
import { researchChartAppearance } from "./researchChartAppearance.js";
import type { MainSeriesCrosshairValue } from "../../chart-adapter/chartAdapterTypes.js";
import { useChartSurfaceRuntime, type ChartSurfaceVisibleRange } from "../../chart-adapter/useChartSurfaceRuntime.js";
import { ChartErrorBoundary } from "../../app/AppProviders.js";
import { drawingToolWhenInteractionReady } from "../../app/drawingInteractionReadiness.js";
import DrawingToolbar from "../../components/DrawingToolbar.js";
import ExportPanel from "../export/ExportPanel.js";
import { useExportRuntime } from "../export/useExportRuntime.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { providedChartCommands } from "../app-control/providedChartCommands.js";
import { drawingCommands } from "../app-control/drawingCommands.js";
import { exportCommands } from "../app-control/exportCommands.js";
import {
  loadUserPrefs,
  updateUserPref,
} from "../chart-session/chartSessionModel.js";
import {
  getVisibleRangeForInterval,
  saveVisibleRangeForInterval,
} from "../chart-session/visibleRangeStorage.js";
import { t } from "../../i18n/index.js";
import type { LocalDatasetManifest } from "../local-data/localDataTypes.js";
import {
  formatResearchRows,
} from "../research-data/researchDataFormat.js";
import LocalAnalysisPanel from "../local-data/LocalAnalysisPanel.js";
import LocalIntervalSelector from "../local-data/LocalIntervalSelector.js";
import { createLocalAnalysisMarkerSource } from "../local-data/localAnalysisMarkerSource.js";
import type { StrategyOverlaySource } from "../backtest/runResult/strategyOverlay.js";
import type { LocalAnalysisEventStore } from "../local-data/localAnalysisStore.js";
import type {
  LocalAnalysisEvent,
  LocalAnalysisFocusRequest,
  LocalAnalysisSnapshot,
} from "../local-data/localAnalysisTypes.js";
import {
  buildLocalChartDataMeta,
  useLocalChartRuntime,
} from "../local-data/useLocalChartRuntime.js";
import { chartIndicatorSelection } from "../indicators/chartIndicatorInput.js";
import { useLocalIndicatorRuntime } from "../local-data/useLocalIndicatorRuntime.js";
import type { IndicatorRuntime } from "../indicators/indicatorRuntimeContract.js";
import type { ActiveIndicatorPersistence } from "../indicators/activeIndicatorStore.js";
import type { IndicatorDefinition, IndicatorPreset } from "../indicators/indicatorTypes.js";
import IndicatorPanel from "../indicators/IndicatorPanel.js";
import { useDrawingRuntime } from "../drawings/useDrawingRuntime.js";
import type { DrawingRuntime } from "../drawings/useDrawingRuntime.js";
import type { DrawingToolId } from "../drawings/drawingTypes.js";
import type { ChartSettings } from "../settings/chartAppearanceSettings.js";
import { usePriceScalePrefs } from "../settings/priceScalePrefsRuntime.js";
import {
  createLocalIndicatorCatalog,
  resolveLocalIndicatorSupport,
} from "../local-data/localIndicatorCatalog.js";
import {
  importedChartDatasetKey,
  importedDrawingKeyBase,
} from "./importedDatasetSource.js";


export function ImportedDatasetIntervalStrip({
  manifest,
  interval,
  intervalScope,
  onSelect,
}: {
  manifest: LocalDatasetManifest;
  interval: string;
  intervalScope: string | null;
  onSelect(interval: string): void;
}) {
  return (
    <div className="local-interval-strip" data-testid="strategy-research-interval-strip">
      <LocalIntervalSelector
        key={intervalScope}
        manifest={manifest}
        interval={interval}
        onSelect={onSelect}
      />
      <div className="local-dataset-truthbar">
        <span>
          {`${formatIntervalLabel(interval)}${interval === manifest.interval ? t("local.sourceData") : t("local.derived", { interval: formatIntervalLabel(manifest.interval) })} · ${manifest.timezone} · ${t("local.sourceBars", { count: formatResearchRows(manifest.rows) })} · ${manifest.volume_available ? "OHLCV" : t("local.volumeUnavailable")}`}
        </span>
        <span title={manifest.data_epoch}>{t("local.dataVersion", { id: manifest.data_epoch.slice(7, 19) })}</span>
      </div>
    </div>
  );
}

function StrategyResearchChartPanes({
  manifest,
  interval,
  runtime,
  bars,
  dataMeta,
  eventStore,
  focusRequest,
  indicators,
  chartSurfaceRef,
  drawings,
  drawingTool,
  settings,
  resolvedTheme,
  invertScale,
  priceScaleMode,
  savedVisibleRange,
  onVisibleRangeChange,
  onInvertScaleChange,
  onPriceScaleModeChange,
  onDrawingInteractionReadyChange,
  onRemoveIndicator,
  onCrosshairMove,
  overlaySource = null,
}: {
  /** The research run drawn on this chart (ADR-BACKTEST-015 P1c). */
  overlaySource?: StrategyOverlaySource | null;
  manifest: LocalDatasetManifest;
  interval: string;
  runtime: ReturnType<typeof useLocalChartRuntime>;
  bars: KlineBar[];
  dataMeta: ReturnType<typeof buildLocalChartDataMeta>;
  eventStore: LocalAnalysisEventStore;
  focusRequest: LocalAnalysisFocusRequest | null;
  indicators: IndicatorRuntime;
  chartSurfaceRef: ReturnType<typeof useChartSurfaceRuntime>["ref"];
  drawings: DrawingRuntime;
  drawingTool: DrawingToolId | null;
  settings: ChartSettings;
  resolvedTheme: string;
  invertScale: boolean;
  priceScaleMode: number;
  savedVisibleRange: ReturnType<typeof getVisibleRangeForInterval>;
  onVisibleRangeChange(range: unknown): void;
  onInvertScaleChange(value: boolean): void;
  onPriceScaleModeChange(mode: number): void;
  onDrawingInteractionReadyChange(ready: boolean): void;
  onRemoveIndicator(indicatorId: string): void;
  onCrosshairMove(value: MainSeriesCrosshairValue | null): void;
}) {
  const focusTime = runtime.focusTime;
  const presentations = useChartPresentations({
    scope: "reference:" + manifest.dataset_id, mode: "reference",
    enabled: manifest.source === "local_dataset", market: { exchange: "local", marketType: "spot", symbol: manifest.symbol },
    chartType: settings.chartType, interval, series: runtime.loading || runtime.error ? null : runtime.seriesStore,
  });
  const analysisMarkerSource = useMemo(() => createLocalAnalysisMarkerSource({
    eventStore,
    seriesStore: runtime.seriesStore,
    interval,
  }), [eventStore, interval, runtime.seriesStore]);
  const markerSources = useMemo(
    () => [analysisMarkerSource, overlaySource?.markers, presentations.markerSource],
    [analysisMarkerSource, overlaySource, presentations.markerSource],
  );
  // The dataset's paged reader, drawn through the shared chart surface (ADR-BACKTEST-015 P5d3). It is a
  // reference: a run reads the backend snapshot of the dataset, not this chart.
  const session = useMemo<ChartSession>(() => ({
    exchange: "local", marketType: "local_dataset", symbol: manifest.symbol, interval,
  }), [interval, manifest.symbol]);
  const { seriesStore, loading, loadingMore, error, hasMoreLeft, loadMoreLeft, restoreLatestWindow, retry } = runtime;
  const marketData = useMemo(() => localChartMarketData(
    { seriesStore, loading, loadingMore, error, hasMoreLeft, loadMoreLeft, restoreLatestWindow, retry },
    { session, bars, dataMeta },
  ), [bars, dataMeta, error, hasMoreLeft, loadMoreLeft, loading, loadingMore, restoreLatestWindow, retry, seriesStore, session]);
  const source = useLiveReferenceMarketChartSource({
    sourceId: "research-imported",
    session,
    datasetKey: importedChartDatasetKey(manifest, interval),
    marketData,
    syntheticOrigin: { kind: "LOCAL_DATASET", dataset_id: manifest.dataset_id, data_epoch: manifest.data_epoch },
    paused: false,
  });
  useEffect(() => {
    overlaySource?.setSeries(runtime.seriesStore);
    // A run may finish after the first viewport event. Use the painted
    // range immediately, without waiting for a user scroll or a saved range.
    const surface = chartSurfaceRef.current;
    const unsubscribe = overlaySource && surface
      ? surface.subscribeLinkedViewportReady(() => overlaySource.setVisibleRange(surface.getVisibleRange()))
      : undefined;
    return () => { unsubscribe?.(); overlaySource?.setSeries(null); };
  }, [chartSurfaceRef, overlaySource, runtime.seriesStore]);
  const handleViewport = useCallback((range: ChartSurfaceVisibleRange) => {
    indicators.actions.ensureVisibleIndicatorRange(range);
    overlaySource?.setVisibleRange(range);
  }, [indicators.actions, overlaySource]);
  useEffect(() => {
    if (focusRequest === null) return undefined;
    let active = true;
    let unsubscribe = () => {};
    void focusTime(focusRequest.time).then((barTime) => {
      const surface = chartSurfaceRef.current;
      if (!active || barTime === null || !surface) return;
      const position = () => { if (surface.centerVisibleTime(barTime)) unsubscribe(); };
      unsubscribe = surface.subscribeLinkedViewportReady(position);
      position();
    });
    return () => { active = false; unsubscribe(); };
  }, [chartSurfaceRef, focusRequest, focusTime]);

  return (
    <div
      className="strategy-research-imported-chart"
      data-testid="strategy-research-imported-chart"
      data-dataset-id={manifest.dataset_id}
      data-data-epoch={manifest.data_epoch}
      data-interval={interval}
    >
      {presentations.control && <div className="ext-reference-toolbar">{presentations.control}</div>}
      {presentations.panels}
      {runtime.error !== null && (
        <InlineAlert tone="danger" className="local-chart-error"
          action={<Button size="sm" onClick={runtime.retry}>{t("replay.retry")}</Button>}>
          {runtime.error}
        </InlineAlert>
      )}
      <MarketChartSurface
        source={source}
        markerSources={markerSources}
        chartLayerSource={overlaySource?.layer ?? null}
        errorBoundary={ChartErrorBoundary}
        chartProps={{
          ref: chartSurfaceRef,
          symbol: source.session.symbol,
          interval: source.session.interval,
          datasetKey: source.datasetKey,
          drawingKeyBase: importedDrawingKeyBase(manifest),
          sessionBased: findLocalImportCalendar(manifest.calendar_id) !== null,
          onCrosshairMove,
          ...researchChartAppearance(settings, resolvedTheme),
          timezone: settings.timezone ?? manifest.timezone,
          savedVisibleRange,
          onViewportRangeChange: handleViewport,
          onVisibleRangeChange,
          followLatest: false,
          drawingTool,
          onDrawingToolChange: drawings.actions.setDrawingTool,
          onDrawingInteractionReadyChange,
          penColor: drawings.view.penColor,
          penSize: drawings.view.penSize,
          textFontSize: drawings.view.textFontSize,
          textBold: drawings.view.textBold,
          textItalic: drawings.view.textItalic,
          fibLevels: drawings.view.fibLevels,
          fibInverted: drawings.view.fibInverted,
          positionSize: drawings.view.positionSize,
          drawingSnapEnabled: drawings.view.drawingSnapEnabled,
          drawingContinuousEnabled: drawings.view.drawingContinuousEnabled,
          drawingAutoSelectEnabled: drawings.view.drawingAutoSelectEnabled,
          onSelectedDrawingChange: drawings.actions.handleSelectedDrawingChange,
          mainOverlayLines: indicators.view.mainOverlayLines,
          indicatorColorPreview: indicators.view.colorPreview,
          indicatorLayout: indicators.view.indicatorLayout,
          studyOverlays: indicators.view.studyOverlays,
          subPanes: indicators.view.subPanes,
          indicatorMarkers: indicators.view.markers,
          indicatorFills: indicators.view.fills,
          indicatorHlines: indicators.view.hlines,
          indicatorBgcolors: indicators.view.bgcolors,
          indicatorDrawings: indicators.view.drawings,
          indicatorBarcolors: indicators.view.barcolors,
          invertScale,
          onInvertScaleChange,
          priceScaleMode,
          onPriceScaleModeChange,
          onRemoveSubPane: (pane) => {
            if (pane.owner?.kind === "indicator") onRemoveIndicator(pane.owner.id);
          },
        }}
      />
    </div>
  );
}

export type StrategyResearchImportedChrome = {
  toolbar: ReactNode;
  exportOverlay: ReactNode;
  chart: ReactNode;
  indicatorPanel: ReactNode;
};

export function StrategyResearchImportedWorkspace({
  manifest,
  interval,
  indicatorPresets,
  indicatorPersistence,
  indicatorScopeControls,
  eventStore,
  focusRequest,
  indicatorPanelOpen,
  onCloseIndicatorPanel,
  onCrosshairMove,
  onActiveIndicatorCountChange,
  pageExportRef,
  settings,
  onSettingsChange,
  resolvedTheme,
  children,
  overlaySource = null,
}: {
  overlaySource?: StrategyOverlaySource | null;
  manifest: LocalDatasetManifest;
  interval: string;
  indicatorPresets: readonly IndicatorPreset[];
  indicatorPersistence?: ActiveIndicatorPersistence;
  indicatorScopeControls?(indicator: IndicatorDefinition): ReactNode;
  eventStore: LocalAnalysisEventStore;
  focusRequest: LocalAnalysisFocusRequest | null;
  indicatorPanelOpen: boolean;
  onCloseIndicatorPanel(): void;
  onCrosshairMove(value: MainSeriesCrosshairValue | null): void;
  onActiveIndicatorCountChange(count: number): void;
  pageExportRef: RefObject<HTMLDivElement | null>;
  settings: ChartSettings;
  onSettingsChange(settings: ChartSettings): void;
  resolvedTheme: string;
  children(parts: StrategyResearchImportedChrome): ReactNode;
}) {
  const chartSurface = useChartSurfaceRuntime();
  const chartRuntime = useLocalChartRuntime(manifest, interval);
  const subscribeSeries = useCallback(
    (listener: () => void) => chartRuntime.seriesStore.subscribe(listener),
    [chartRuntime.seriesStore],
  );
  const getSeriesVersion = useCallback(
    () => Number(chartRuntime.seriesStore.version),
    [chartRuntime.seriesStore],
  );
  const seriesVersion = useSyncExternalStore(
    subscribeSeries,
    getSeriesVersion,
    getSeriesVersion,
  );
  const bars = useMemo(() => {
    void seriesVersion;
    return chartRuntime.seriesStore.snapshot();
  }, [chartRuntime.seriesStore, seriesVersion]);
  const dataMeta = useMemo(() => buildLocalChartDataMeta(
    chartRuntime.seriesStore,
    chartRuntime.loading || chartRuntime.loadingMore ? "loading" : "ready",
    seriesVersion,
  ), [
    chartRuntime.loading,
    chartRuntime.loadingMore,
    chartRuntime.seriesStore,
    seriesVersion,
  ]);
  const indicators = useLocalIndicatorRuntime({
    chart: chartIndicatorSelection({
      symbol: manifest.symbol, interval, exchange: "local", marketType: "local_dataset",
      syntheticSeriesKey: String(chartRuntime.seriesStore.seriesKey ?? "unavailable"),
      syntheticOrigin: { kind: "LOCAL_DATASET", dataset_id: manifest.dataset_id, data_epoch: manifest.data_epoch },
    }, chartRuntime.seriesStore, settings),
    manifest,
    interval,
    bars,
    chartDataMeta: dataMeta,
    seriesVersion,
    // Volume bars take the colours the chart draws its candles in.
    ...(({ upColor, downColor }) => ({ candleUpColor: upColor, candleDownColor: downColor }))(
      marketColorsForScheme(settings, paneColorScheme({ theme: resolvedTheme, customBg: settings.customBg })),
    ),
    ...(indicatorPersistence ? { persistence: indicatorPersistence } : {}),
  });
  const drawings = useDrawingRuntime({
    chartSurfaceActions: chartSurface.actions,
    session: null,
  });
  const priceScale = usePriceScalePrefs({ loadUserPrefs, updateUserPref });
  const exportFlow = useExportRuntime({
    indicators: indicators.view.activeIndicators,
    session: null,
    metadata: {
      exchange: "local",
      marketType: manifest.dataset_id,
      symbol: manifest.symbol,
      interval,
    },
    resolvedTheme,
    chartSurfaceActions: chartSurface.actions,
    pageExportRef,
    drawings,
    loadUserPrefs,
    updateUserPref,
  });
  const indicatorCatalog = useMemo(
    () => createLocalIndicatorCatalog(indicatorPresets),
    [indicatorPresets],
  );
  useControlCommands(() => providedChartCommands("imported", { datasetId: manifest.dataset_id, dataEpoch: manifest.data_epoch, interval }, indicators, chartSurface.actions, drawings));
  useControlCommands(() => drawingCommands("imported", chartSurface, drawings, `${manifest.dataset_id}:${manifest.data_epoch}:${interval}`));
  useControlCommands(() => exportCommands("imported", exportFlow));
  const savedVisibleRange = useMemo(() => getVisibleRangeForInterval(
    manifest.symbol,
    interval,
    manifest.dataset_id,
    "local",
  ), [interval, manifest.dataset_id, manifest.symbol]);
  const handleVisibleRangeChange = useCallback((range: unknown) => {
    saveVisibleRangeForInterval(
      manifest.symbol,
      interval,
      range,
      manifest.dataset_id,
      "local",
      dataMeta,
    );
  }, [dataMeta, interval, manifest.dataset_id, manifest.symbol]);
  const [drawingInteractionReady, setDrawingInteractionReady] = useState(false);
  const drawingTool = drawingToolWhenInteractionReady(
    drawings.view.drawingTool,
    drawingInteractionReady,
  );
  const removeIndicator = useCallback((indicatorId: string) => {
    drawings.actions.handleIndicatorRemoved(indicatorId);
    indicators.actions.removeIndicator(indicatorId);
  }, [drawings.actions, indicators.actions]);
  useEffect(() => {
    onActiveIndicatorCountChange(indicators.view.activeIndicators.length);
  }, [indicators.view.activeIndicators.length, onActiveIndicatorCountChange]);

  const toolbar = (
    <DrawingToolbar
      activeTool={drawingTool}
      onToolChange={drawings.actions.setDrawingTool}
      drawingInteractionReady={drawingInteractionReady}
      penColor={drawings.view.penColor}
      onPenColorChange={drawings.actions.setPenColor}
      penSize={drawings.view.penSize}
      onPenSizeChange={drawings.actions.setPenSize}
      onClearAll={drawings.actions.handleClearDrawing}
      drawingsHidden={drawings.view.drawingsHidden}
      onToggleDrawingsHidden={drawings.actions.handleToggleDrawingsHidden}
      drawingSnapEnabled={drawings.view.drawingSnapEnabled}
      onDrawingSnapEnabledChange={drawings.actions.handleDrawingSnapEnabledChange}
      drawingContinuousEnabled={drawings.view.drawingContinuousEnabled}
      drawingAutoSelectEnabled={drawings.view.drawingAutoSelectEnabled}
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
      onChartTypeChange={(chartType) => onSettingsChange({ ...settings, chartType })}
    />
  );
  const exportOverlay = exportFlow.view.isOpen ? (
    <ExportPanel
      isOpen={exportFlow.view.isOpen}
      options={exportFlow.view.options}
      onOptionsChange={exportFlow.actions.updateOptions}
      onExport={exportFlow.actions.exportChart}
      onClose={exportFlow.actions.closePanel}
      inProgress={exportFlow.status.inProgress}
      error={exportFlow.view.error}
      notice={exportFlow.view.notice}
      metadata={exportFlow.view.metadata}
      loading={chartRuntime.loading || chartRuntime.loadingMore}
      indicatorComputing={indicators.status.computing}
      preview={exportFlow.view.preview}
    />
  ) : null;
  const chart = (
    <StrategyResearchChartPanes
      manifest={manifest}
      interval={interval}
      runtime={chartRuntime}
      bars={bars}
      dataMeta={dataMeta}
      eventStore={eventStore}
      focusRequest={focusRequest}
      indicators={indicators}
      chartSurfaceRef={chartSurface.ref}
      drawings={drawings}
      drawingTool={drawingTool}
      settings={settings}
      resolvedTheme={resolvedTheme}
      invertScale={priceScale.invertScale}
      priceScaleMode={priceScale.priceScaleMode}
      savedVisibleRange={savedVisibleRange}
      onVisibleRangeChange={handleVisibleRangeChange}
      onInvertScaleChange={priceScale.handleInvertScaleChange}
      onPriceScaleModeChange={priceScale.handlePriceScaleModeChange}
      onDrawingInteractionReadyChange={setDrawingInteractionReady}
      onRemoveIndicator={removeIndicator}
      onCrosshairMove={onCrosshairMove}
      overlaySource={overlaySource}
    />
  );
  const indicatorPanel = (
    <IndicatorPanel
      staticCatalog={indicatorCatalog}
      allowCustomIndicators={false}
      customIndicatorsUnavailableReason={t("local.offlineRuntime")}
      isOpen={indicatorPanelOpen}
      onClose={onCloseIndicatorPanel}
      activeIndicators={indicators.view.activeIndicators}
      paramSchemas={indicators.view.paramSchemas}
      {...(indicatorScopeControls ? { activeControls: indicatorScopeControls } : {})}
      onAddIndicator={indicators.actions.addIndicator}
      onReplaceIndicators={indicators.actions.replaceIndicators}
      studyDormancy={indicators.view.studyDormancy}
      indicatorLayout={indicators.view.indicatorLayout}
      onRemoveIndicator={removeIndicator}
      onToggleVisibility={indicators.actions.toggleVisibility}
      onUpdateParams={indicators.actions.updateIndicatorParams}
      onPreviewColor={indicators.actions.previewIndicatorColor}
      onUpdateScript={indicators.actions.updateIndicatorScript}
      computing={indicators.status.showComputing ?? indicators.status.computing}
      realtimeMode="historical-only"
      pineAlertsSupported={indicators.status.realtimeSupported}
      onRecompute={indicators.actions.recompute}
      resolveIndicatorSupport={(indicator) => resolveLocalIndicatorSupport(
        indicator,
        manifest,
      )}
      modeNotice={{
        label: interval === manifest.interval ? t("local.csvSource") : t("local.derivedLabel", { interval: formatIntervalLabel(interval) }),
        description: interval === manifest.interval
          ? t("local.modeSource")
          : t("local.modeDerived", { interval, source: manifest.interval }),
      }}
    />
  );

  return <>{children({ toolbar, exportOverlay, chart, indicatorPanel })}</>;
}

export function ImportedAnalysisPanel({
  manifest,
  snapshot,
  eventStore,
  crosshair,
  onFocus,
  onError,
  defaultOpen,
}: {
  manifest: LocalDatasetManifest;
  snapshot: LocalAnalysisSnapshot;
  eventStore: LocalAnalysisEventStore;
  crosshair: MainSeriesCrosshairValue | null;
  onFocus(event: LocalAnalysisEvent): void;
  onError(message: string | null): void;
  defaultOpen?: boolean;
}) {
  return (
    <LocalAnalysisPanel
      key={manifest.data_epoch}
      {...(defaultOpen === undefined ? {} : { defaultOpen })}
      manifest={manifest}
      snapshot={snapshot}
      eventStore={eventStore}
      crosshair={crosshair}
      onFocus={onFocus}
      onError={onError}
    />
  );
}
