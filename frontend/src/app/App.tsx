import { useChartAiControl } from "../features/ai-control/useChartAiControl.js";
import { describeError } from "../i18n/serverErrors.js";
import { hasOpenOverlay } from "../components/ui/overlay/overlayRuntime.js";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal, flushSync } from "react-dom";
import { ForegroundPreloadGate } from "../features/market-data/foregroundPreloadGate.js";
import { MarketDataWorkspaceProvider } from "../features/market-data/MarketDataWorkspaceProvider.js";
import { useChartWorkspaceRuntime } from "../features/chart-workspace/useChartWorkspaceRuntime.js";
import { useAppControl } from "../features/app-control/useAppControl.js";
import { useControlCommands } from "../features/app-control/useControlCommands.js";
import { workspaceCommands } from "../features/app-control/workspaceCommands.js";
import { watchlistCommands } from "../features/app-control/watchlistCommands.js";
import { settingsCommands } from "../features/app-control/settingsCommands.js";
import {
  DEFAULT_CHART_LINK_GROUP_ID,
  type ChartCellId,
} from "../features/chart-workspace/chartWorkspaceTypes.js";
import {
  ChartLinkCoordinator,
  type ChartLinkViewportIssue,
} from "../features/chart-workspace/chartLinkCoordinator.js";
import { chartCellDrawingScopeBase } from "../features/chart-workspace/chartWorkspaceDrawingLink.js";
import { chartWorkspaceCell } from "../features/chart-workspace/chartWorkspaceDocument.js";
import { cellsWithAppearanceOverride, sharedCellAppearanceTheme } from "../features/chart-workspace/chartWorkspaceChartSettings.js";
import { resolveChartLinkTargetsForChannel } from "../features/chart-workspace/chartWorkspaceLinkModel.js";
import { useChartAppearanceOffer } from "./useChartAppearanceOffer.js";
import { updateChecksSupported, useAppUpdateCheck } from "../features/app-update/useAppUpdateCheck.js";
import { UpdateNotification } from "../features/app-update/AppUpdate.js";
import WorkspaceLayoutTree from "../features/chart-workspace/WorkspaceLayoutTree.js";
import WorkspaceLayoutPicker from "../features/chart-workspace/WorkspaceLayoutPicker.js";
import { CHART_WORKSPACE_FEATURE_FLAGS } from "../features/chart-workspace/chartWorkspaceCapacity.js";
import { defaultWorkspaceBus } from "../features/chart-workspace/workspaceBus.js";
import { useChartSettingsRuntime } from "../features/settings/chartAppearanceSettings.js";
import { useCacheLimitsSync } from "../features/settings/cacheLimitSettingsRuntime.js";
import type { IndicatorDefinition } from "../features/indicators/indicatorTypes.js";
import { useFrontendAutoGcRuntime } from "../features/cache-gc/useFrontendAutoGcRuntime.js";
import { createChartCacheSourceSet } from "../features/cache-gc/chartCacheSources.js";
import { useWatchlistRuntime } from "../features/watchlist/useWatchlistRuntime.js";
import { useWatchlistFullCacheRuntime } from "../features/watchlist-full-cache/useWatchlistFullCacheRuntime.js";
import { useMarketDataWorkspaceResources } from "../features/market-data/marketDataWorkspaceContext.js";
import { useReplayEntryCapability } from "../features/replay/useReplayEntryCapability.js";
import { useDrawingToolSelectionState } from "../features/drawings/drawingToolState.js";
import { buildLiveReplayLaunchContext } from "../features/replay-launcher/replayLaunchContext.js";
import { klineSeriesIdentityField, type KlineSeriesIdentityWire } from "../features/market-data/klineSeriesIdentity.js";
import AlertNotificationCenter from "../components/alerts/AlertNotificationCenter.js";
import { t } from "../i18n/index.js";
import { useLocale } from "../i18n/useLocale.js";
import { requestAlertPanelOpen } from "../features/alerts/alertDeliveryClient.js";
import { CHART_STRATEGY_TESTER_ENABLED } from "../features/backtest/chart-tester/chartStrategyTesterFeature.js";
import { StrategyDockLayoutProvider } from "../features/backtest/chart-tester/StrategyDockLayoutProvider.js";
import AppProviders from "./AppProviders.js";
import { useExtensionService } from "../features/extensions/hooks.js";
import LiveChartCell from "./LiveChartCell.js";
import type {
  ActiveChartEnvironment,
  WorkspacePortalHosts,
} from "./LiveChartCell.js";
import MarketPageFrame from "./MarketPageFrame.js";
import MarketWorkspaceFrame from "./MarketWorkspaceFrame.js";
import { useMarketRailLayout } from "./useMarketRailLayout.js";
import {
  loadReplayLauncherDialog,
  loadWorkspacePanel,
} from "./lazySurfaceLoaders.js";
import {
  desktopWindowManager,
  type DesktopBootstrap,
} from "../desktop/desktopWindowManager.js";
import "../index.css";

import WorkspaceCellLinkSelect from "../features/chart-workspace/WorkspaceCellLinkSelect.js";

const ReplayLauncherDialog = lazy(loadReplayLauncherDialog);
const ResearchReturnDialog = lazy(() => import("../features/strategy-research/ResearchReturnDialog.js"));

const WorkspacePanel = lazy(loadWorkspacePanel);

const PHASE8_BUILTIN_INDICATORS: readonly IndicatorDefinition[] = Object.freeze([
  Object.freeze({
    id: "ma",
    name: "MA",
    engineName: "MA",
    kind: "builtin",
    executionTarget: "local",
    params: { period: 20 },
    visible: true,
  }),
  Object.freeze({
    id: "rsi",
    name: "RSI",
    engineName: "RSI",
    kind: "builtin",
    executionTarget: "local",
    params: { period: 14 },
    visible: true,
  }),
]);

function LiveWorkspaceApp() {
  const workspaceBus = CHART_WORKSPACE_FEATURE_FLAGS.multiChart64Enabled
    ? defaultWorkspaceBus(desktopWindowManager.windowId)
    : null;
  const linkBus = workspaceBus ?? (CHART_WORKSPACE_FEATURE_FLAGS.multiWindowEnabled && globalThis.window?.candlescopeDesktop
    ? defaultWorkspaceBus(desktopWindowManager.windowId) : null);
  const workspace = useChartWorkspaceRuntime({ windowId: desktopWindowManager.windowId });
  useChartAiControl(workspace, "market");
  const appControl = useAppControl(workspace, desktopWindowManager.windowId);
  useControlCommands(() => workspaceCommands(workspace));
  const [desktopBootstrap, setDesktopBootstrap] = useState<DesktopBootstrap>(
    desktopWindowManager.cachedBootstrap,
  );
  const [desktopError, setDesktopError] = useState<string | null>(null);
  const [desktopWindowVisible, setDesktopWindowVisible] = useState(
    () => typeof document === "undefined" || document.visibilityState !== "hidden",
  );
  const capacityProbeMetricsRef = useRef({
    startedAt: 0,
    longTasks: [] as Array<{ startTime: number; duration: number; focused: boolean }>,
    inputLatencies: [] as number[],
    longTaskKeys: new Set<string>(),
  });
  const settings = useChartSettingsRuntime();
  useControlCommands(() => settingsCommands(settings));
  useExtensionService("workspace", workspace);
  useExtensionService("settings", settings);
  useExtensionService("desktop", desktopWindowManager);
  // One check per app: the desktop main window asks, other windows and the browser build never do.
  useAppUpdateCheck(updateChecksSupported() && desktopWindowManager.windowId === "main-window");
  const locale = useLocale();
  // The toolbar is window-global, so every chart interaction controller must
  // consume the same active tool instead of retaining a per-cell copy.
  const drawingToolSelection = useDrawingToolSelectionState();
  const replayEntry = useReplayEntryCapability();
  const marketRailLayout = useMarketRailLayout();
  const pageExportRef = useRef<HTMLDivElement | null>(null);
  const [linkCoordinator] = useState(
    () => new ChartLinkCoordinator(
      workspace.view.document,
      workspace.view.activeWorkspaceId,
    ),
  );
  const [viewportLinkIssue, setViewportLinkIssue] = useState<ChartLinkViewportIssue | null>(
    () => linkCoordinator.getViewportIssue(),
  );
  useEffect(() => {
    let cancelled = false;
    void desktopWindowManager.getBootstrap().then((bootstrap) => {
      if (!cancelled) setDesktopBootstrap(bootstrap);
    }).catch((error: unknown) => {
      if (!cancelled) setDesktopError(error instanceof Error ? describeError(error, error.message) : t("shell.desktopHandshake", {}, locale));
    });
    return () => {
      cancelled = true;
    };
  }, [locale]);
  useEffect(() => {
    if (!workspace.view.ready
      || desktopBootstrap.mode !== "native"
      || !desktopBootstrap.multiWindowEnabled
      || desktopWindowManager.windowId !== "main-window") return undefined;
    let cancelled = false;
    void desktopWindowManager.reconcileWorkspace(
      workspace.view.activeWorkspaceId,
      workspace.view.document,
    ).then((result) => {
      if (cancelled) return;
      setDesktopBootstrap(desktopWindowManager.cachedBootstrap);
      setDesktopError(result.ok ? null : `${result.code}: ${result.message || t("shell.topologyRejected", {}, locale)}`);
    }).catch((error: unknown) => {
      if (!cancelled) setDesktopError(error instanceof Error ? describeError(error, error.message) : t("shell.topologySync", {}, locale));
    });
    return () => {
      cancelled = true;
    };
  }, [
    desktopBootstrap.mode,
    desktopBootstrap.multiWindowEnabled,
    workspace.view.activeWorkspaceId,
    locale,
    workspace.view.document,
    workspace.view.ready,
  ]);
  useEffect(() => {
    if (desktopWindowManager.windowId !== "main-window") return undefined;
    const unsubscribeClose = desktopWindowManager.onCloseRequested(({ windowId }) => {
      workspace.actions.closeWindow(windowId);
    });
    const unsubscribePlacement = desktopWindowManager.onPlacement((placement) => {
      workspace.actions.updateWindowPlacement(placement.windowId, placement);
    });
    const unsubscribeLifecycle = desktopWindowManager.onLifecycle((event) => {
      workspace.actions.updateWindowPlacement(event.windowId, event.placement);
    });
    return () => {
      unsubscribeClose();
      unsubscribePlacement();
      unsubscribeLifecycle();
    };
  }, [workspace.actions]);
  useLayoutEffect(() => {
    linkCoordinator.updateDocument(
      workspace.view.document,
      workspace.view.activeWorkspaceId,
    );
  }, [linkCoordinator, workspace.view.activeWorkspaceId, workspace.view.document]);
  useEffect(() => {
    let cancelled = false;
    const transport = linkBus?.attachLinks();
    void transport?.ready.catch((error: unknown) => {
      if (!cancelled) setDesktopError(error instanceof Error ? error.message : String(error));
    });
    const release = linkCoordinator.connectWorkspaceBus(linkBus);
    return () => { cancelled = true; release(); transport?.release(); };
  }, [linkBus, linkCoordinator]);
  useEffect(() => {
    if (!linkBus) return undefined;
    const report = () => linkBus.reportWindow({
      focused: document.hasFocus(),
      visible: document.visibilityState !== "hidden",
    });
    const reportWithVisibility = () => {
      setDesktopWindowVisible(document.visibilityState !== "hidden");
      report();
    };
    reportWithVisibility();
    const unsubscribeLifecycle = desktopWindowManager.onLifecycle(reportWithVisibility);
    document.addEventListener("visibilitychange", reportWithVisibility);
    window.addEventListener("focus", reportWithVisibility);
    window.addEventListener("blur", reportWithVisibility);
    return () => {
      unsubscribeLifecycle();
      document.removeEventListener("visibilitychange", reportWithVisibility);
      window.removeEventListener("focus", reportWithVisibility);
      window.removeEventListener("blur", reportWithVisibility);
    };
  }, [linkBus]);
  useEffect(() => {
    const capacityProbe = new URLSearchParams(location.search).get("capacityProbe");
    if (capacityProbe !== "phase7" && capacityProbe !== "phase8") return undefined;
    const metrics = capacityProbeMetricsRef.current;
    if (metrics.startedAt === 0) metrics.startedAt = performance.now();
    let longTaskObserver: PerformanceObserver | null = null;
    try {
      longTaskObserver = new PerformanceObserver((list) => {
        list.getEntries().forEach((entry) => {
          if (entry.startTime < metrics.startedAt) return;
          const key = `${entry.startTime}:${entry.duration}`;
          if (metrics.longTaskKeys.has(key)) return;
          metrics.longTaskKeys.add(key);
          metrics.longTasks.push({
            startTime: entry.startTime,
            duration: entry.duration,
            focused: document.hasFocus(),
          });
        });
      });
      longTaskObserver.observe({ type: "longtask", buffered: true });
    } catch {
      // Older Chromium builds may not expose the Long Tasks observer.
    }
    const recordInput = () => {
      const startedAt = performance.now();
      requestAnimationFrame(() => requestAnimationFrame(() => {
        metrics.inputLatencies.push(Math.max(0, performance.now() - startedAt));
      }));
    };
    document.addEventListener("mousemove", recordInput, true);
    const target = window as typeof window & {
      __CANDLESCOPE_PHASE7_CONTROL__?: {
        configure64(): void;
        configureBaseline(symbol?: string): void;
        configureHealth(symbols: string[]): void;
        configureW2(symbols: string[]): void;
        configureW3(symbols: string[]): void;
        resetMetrics(): void;
        metrics(): unknown;
        snapshot(): unknown;
      };
    };
    const configureScenario = (symbols: string[], indicators: readonly IndicatorDefinition[]) => {
      const cellIds = Object.keys(workspace.view.document.cells).sort();
      if (cellIds.length !== 64 || symbols.length !== 64) {
        throw new Error("Phase 8 scenario requires exactly 64 Cell ids and symbols");
      }
      flushSync(() => {
        workspace.actions.configureCells(cellIds.map((cellId, index) => ({
          cellId,
          session: {
            exchange: "binance",
            marketType: "spot",
            symbol: symbols[index]!,
            interval: "1m",
          },
          indicators: indicators.map((indicator) => ({
            ...indicator,
            params: { ...(indicator.params || {}) },
          })),
        })));
      });
    };
    const handle = {
      configure64: () => {
        workspace.actions.setLayout("grid-16");
        workspace.actions.createWindow();
        workspace.actions.createWindow();
        workspace.actions.createWindow();
      },
      configureBaseline: (symbol = "BTCUSDT") => {
        const cellIds = Object.keys(workspace.view.document.cells).sort();
        if (cellIds.length !== 64) {
          throw new Error("Phase 8 baseline requires exactly 64 Cell ids");
        }
        configureScenario(cellIds.map(() => symbol), []);
      },
      configureHealth: (symbols: string[]) => {
        if (symbols.length !== 64 || new Set(symbols).size !== 64) {
          throw new Error("Phase 8 health selection requires exactly 64 unique symbols");
        }
        configureScenario(symbols, []);
      },
      configureW2: (symbols: string[]) => {
        const cellIds = Object.keys(workspace.view.document.cells).sort();
        if (cellIds.length !== 64 || symbols.length !== 64 || new Set(symbols).size !== 64) {
          throw new Error("Phase 7 W2 requires exactly 64 unique Cell ids and symbols");
        }
        configureScenario(symbols, []);
        workspace.actions.updateLinkGroupPolicy(
          DEFAULT_CHART_LINK_GROUP_ID,
          "peers",
          { market: false, interval: false, crosshair: true },
        );
        Object.values(workspace.view.document.windows).forEach((windowState) => {
          workspace.actions.setCellLinkGroup(windowState.activeCellId, DEFAULT_CHART_LINK_GROUP_ID);
        });
      },
      configureW3: (symbols: string[]) => {
        if (symbols.length !== 64 || new Set(symbols).size !== 64) {
          throw new Error("Phase 8 W3 requires exactly 64 unique symbols");
        }
        configureScenario(symbols, PHASE8_BUILTIN_INDICATORS);
      },
      resetMetrics: () => {
        metrics.startedAt = performance.now();
        metrics.longTasks.length = 0;
        metrics.inputLatencies.length = 0;
        metrics.longTaskKeys.clear();
      },
      metrics: () => ({
        durationMs: Math.max(0, performance.now() - metrics.startedAt),
        longTasks: metrics.longTasks.slice(),
        inputLatencies: metrics.inputLatencies.slice(),
      }),
      snapshot: () => ({
        workspaceId: workspace.view.activeWorkspaceId,
        document: workspace.view.document,
        windowId: desktopWindowManager.windowId,
        ready: workspace.view.ready,
        status: workspace.status,
      }),
    };
    target.__CANDLESCOPE_PHASE7_CONTROL__ = handle;
    return () => {
      longTaskObserver?.disconnect();
      document.removeEventListener("mousemove", recordInput, true);
      if (target.__CANDLESCOPE_PHASE7_CONTROL__ === handle) delete target.__CANDLESCOPE_PHASE7_CONTROL__;
    };
  }, [workspace.actions, workspace.status, workspace.view]);
  useEffect(() => {
    if (!workspaceBus || !workspace.view.ready || !desktopWindowVisible) return undefined;
    let active = true;
    void workspaceBus.requestPreview(workspace.view.activeCellId).then((result) => {
      if (active && !result.ok) setDesktopError(`${result.code}: ${result.message || t("shell.previewLaneFull", {}, locale)}`);
    });
    return () => {
      active = false;
      workspaceBus.releasePreview(workspace.view.activeCellId);
    };
  }, [desktopWindowVisible, locale, workspace.view.activeCellId, workspace.view.ready, workspaceBus]);
  useEffect(
    () => linkCoordinator.subscribeViewportIssue(setViewportLinkIssue),
    [linkCoordinator],
  );
  useEffect(() => {
    const target = window as typeof window & {
      __CANDLESCOPE_MULTI_CHART_CAPACITY__?: unknown;
      __CANDLESCOPE_CHART_LINK_DIAGNOSTICS__?: {
        snapshot: () => ReturnType<ChartLinkCoordinator["snapshot"]>;
        publishCrosshair: ChartLinkCoordinator["publishCrosshair"];
        publishTimeAnchor: ChartLinkCoordinator["publishTimeAnchor"];
        publishDateRange: ChartLinkCoordinator["publishDateRange"];
      };
    };
    const capacityProbe = new URLSearchParams(location.search).get("capacityProbe");
    if (target.__CANDLESCOPE_MULTI_CHART_CAPACITY__ === undefined
      && capacityProbe !== "phase7"
      && capacityProbe !== "phase8") return;
    const diagnostics = {
      snapshot: () => linkCoordinator.snapshot(),
      publishCrosshair: linkCoordinator.publishCrosshair.bind(linkCoordinator),
      publishTimeAnchor: linkCoordinator.publishTimeAnchor.bind(linkCoordinator),
      publishDateRange: linkCoordinator.publishDateRange.bind(linkCoordinator),
    };
    target.__CANDLESCOPE_CHART_LINK_DIAGNOSTICS__ = diagnostics;
    return () => {
      if (target.__CANDLESCOPE_CHART_LINK_DIAGNOSTICS__ === diagnostics) {
        delete target.__CANDLESCOPE_CHART_LINK_DIAGNOSTICS__;
      }
    };
  }, [linkCoordinator]);
  useEffect(() => {
    if (!workspaceBus) return undefined;
    const target = window as typeof window & {
      __CANDLESCOPE_WORKSPACE_BUS__?: { snapshot(): Promise<Record<string, unknown>> };
    };
    const handle = { snapshot: () => workspaceBus.diagnostics() };
    target.__CANDLESCOPE_WORKSPACE_BUS__ = handle;
    return () => {
      if (target.__CANDLESCOPE_WORKSPACE_BUS__ === handle) delete target.__CANDLESCOPE_WORKSPACE_BUS__;
    };
  }, [workspaceBus]);
  const marketWorkspace = useMarketDataWorkspaceResources();
  const [foregroundPreloadGate] = useState(() => marketWorkspace?.dataManager.foregroundPreloadGate ?? new ForegroundPreloadGate());
  const [activeEnvironment, setActiveEnvironment] = useState<{
    workspaceId: string;
    workspaceRuntimeKey: string;
    cellId: ChartCellId;
    value: ActiveChartEnvironment;
  } | null>(null);
  const [replayLaunchContext, setReplayLaunchContext] = useState<
    ReturnType<typeof buildLiveReplayLaunchContext> | null
  >(null);
  const [replayLaunchSeries, setReplayLaunchSeries] = useState<KlineSeriesIdentityWire | undefined>(undefined);
  const [workspacePanelOpen, setWorkspacePanelOpen] = useState(false);
  const [workspacePanelLoaded, setWorkspacePanelLoaded] = useState(false);
  const currentActiveEnvironment = activeEnvironment?.workspaceId === workspace.view.activeWorkspaceId
    && activeEnvironment.workspaceRuntimeKey === workspace.view.runtimeKey
    && activeEnvironment.cellId === workspace.view.activeCellId
    ? activeEnvironment
    : null;

  const watchlist = useWatchlistRuntime(currentActiveEnvironment
    ? { subscriptionContext: currentActiveEnvironment.value.subscriptionContext }
    : {});
  useControlCommands(() => watchlistCommands(watchlist));
  const marketRail = useMemo(() => ({
    openViewIds: marketRailLayout.openViewIds,
    panelCollapsed: marketRailLayout.panelCollapsed,
    onToggleView: marketRailLayout.actions.toggleView,
    onCloseView: marketRailLayout.actions.closeView,
    onTogglePanelCollapsed: marketRailLayout.actions.togglePanelCollapsed,
    viewHeights: marketRailLayout.viewHeights,
    onViewHeightChange: marketRailLayout.actions.setViewHeight,
  }), [
    marketRailLayout.actions.closeView,
    marketRailLayout.actions.setViewHeight,
    marketRailLayout.actions.togglePanelCollapsed,
    marketRailLayout.actions.toggleView,
    marketRailLayout.openViewIds,
    marketRailLayout.panelCollapsed,
    marketRailLayout.viewHeights,
  ]);

  const {
    cacheLimits,
    ephemeralCacheBars,
    frontendCacheBudgetBytes,
    sqliteStorageBudgetBytes,
    storageRowLimitsEnabled,
  } = settings.settings;
  useCacheLimitsSync({
    cacheLimits,
    ephemeralCacheBars,
    sqliteStorageBudgetBytes,
    storageRowLimitsEnabled,
  });
  const frontendAutoGcPolicy = useMemo(() => ({
    maxEstimatedBytes: frontendCacheBudgetBytes,
  }), [frontendCacheBudgetBytes]);
  // Every mounted chart pane holds K-line windows; the budget and trims cover all of them.
  const [chartCacheSources] = useState(createChartCacheSourceSet);
  useFrontendAutoGcRuntime({
    chartDataCacheDiagnostics: chartCacheSources.snapshot,
    policy: frontendAutoGcPolicy,
    trimChartDataCacheEntries: chartCacheSources.trim,
  });

  const activeSession = currentActiveEnvironment?.value.session ?? workspace.view.activeCell.session;
  const activeSubscriptionContext = currentActiveEnvironment?.value.subscriptionContext;
  useWatchlistFullCacheRuntime({
    data: marketWorkspace?.dataManager ?? null,
    enabled: currentActiveEnvironment?.value.marketDataReady === true,
    watchlists: watchlist.view.watchlists,
    subscriptionTiers: watchlist.view.subscriptionTiers,
    seriesIdentities: watchlist.view.seriesIdentities,
    subscriptionSeries: watchlist.view.subscriptionSeries,
    exchangeCatalog: activeSubscriptionContext?.exchangeCatalog ?? null,
    exchangeCatalogStatus: activeSubscriptionContext?.exchangeCatalogStatus ?? "loading",
    customIntervalRecords: activeSubscriptionContext?.customIntervalRecords ?? [],
    currentSession: activeSession,
  });

  const openReplayLauncher = useCallback(() => {
    // Replay prepares the chart's own series, not the exchange default (ADR-DATA-002 D1).
    setReplayLaunchSeries(klineSeriesIdentityField(activeSession.exchange, activeSession).identity);
    setReplayLaunchContext(buildLiveReplayLaunchContext({
      exchange: activeSession.exchange,
      marketType: activeSession.marketType,
      symbol: activeSession.symbol,
      displayInterval: activeSession.interval,
      watchlists: watchlist.view.watchlists,
    }));
  }, [
    activeSession,
    watchlist.view.watchlists,
  ]);
  const closeReplayLauncher = useCallback(() => setReplayLaunchContext(null), []);
  const closeWorkspacePanel = useCallback(() => setWorkspacePanelOpen(false), []);

  const handleActiveEnvironmentChange = useCallback((
    cellId: ChartCellId,
    value: ActiveChartEnvironment,
  ) => {
    setActiveEnvironment({
      workspaceId: workspace.view.activeWorkspaceId,
      workspaceRuntimeKey: workspace.view.runtimeKey,
      cellId,
      value,
    });
  }, [workspace.view.activeWorkspaceId, workspace.view.runtimeKey]);

  const toggleWorkspaceMaximize = workspace.actions.toggleMaximize;
  useEffect(() => {
    if (workspace.view.window.maximizedCellId == null) return undefined;
    const handleKeyDown = (event: KeyboardEvent) => {
      // An open drawer or dialog takes Escape first; the next Escape restores the layout.
      if (event.key !== "Escape" || event.defaultPrevented || hasOpenOverlay()) return;
      toggleWorkspaceMaximize(workspace.view.window.maximizedCellId!);
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [toggleWorkspaceMaximize, workspace.view.window.maximizedCellId]);

  const [topBarHost, setTopBarHost] = useState<HTMLElement | null>(null);
  const [drawingToolbarHost, setDrawingToolbarHost] = useState<HTMLElement | null>(null);
  const [rightRailHost, setRightRailHost] = useState<HTMLElement | null>(null);
  const [featureSurfacesHost, setFeatureSurfacesHost] = useState<HTMLElement | null>(null);
  const [bottomPanelHost, setBottomPanelHost] = useState<HTMLElement | null>(null);
  const [statusBarHost, setStatusBarHost] = useState<HTMLElement | null>(null);
  const [strategyPanelOpen, setStrategyPanelOpen] = useState(false);
  const [researchReturnId, setResearchReturnId] = useState(() => new URLSearchParams(window.location.search).get("research-version"));
  useEffect(() => window.candlescopeDesktop?.onResearchReturn?.(setResearchReturnId), []);
  const closeResearchReturn = useCallback(() => {
    setResearchReturnId(null);
    const url = new URL(window.location.href); url.searchParams.delete("research-version");
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);
  }, []);
  const appliedResearchReturn = useCallback((cellId: string) => {
    workspace.actions.setActiveCell(cellId); setStrategyPanelOpen(true); closeResearchReturn();
  }, [workspace.actions, closeResearchReturn]);
  const portalHosts = useMemo<WorkspacePortalHosts>(() => ({
    topBar: topBarHost,
    drawingToolbar: drawingToolbarHost,
    rightRail: rightRailHost,
    featureSurfaces: featureSurfacesHost,
    bottomPanel: bottomPanelHost,
    statusBar: statusBarHost,
  }), [
    bottomPanelHost,
    drawingToolbarHost,
    featureSurfacesHost,
    rightRailHost,
    statusBarHost,
    topBarHost,
  ]);
  const setWorkspaceLayout = workspace.actions.setLayout;
  const openWorkspaceManager = useCallback(() => {
    setWorkspacePanelLoaded(true);
    setWorkspacePanelOpen(true);
  }, []);
  const workspaceControls = useMemo(() => (
    <WorkspaceLayoutPicker
      tree={workspace.view.window.layoutTree}
      layout={workspace.view.layout}
      cellCount={workspace.view.layoutCellIds.length}
      maxCellsPerWindow={workspace.view.maxCellsPerWindow}
      ready={workspace.view.ready}
      locked={workspace.view.layoutLocked}
      saveState={workspace.status.saveState}
      onSelectLayout={setWorkspaceLayout}
      onOpenManager={openWorkspaceManager}
      onPreloadManager={loadWorkspacePanel}
    />
  ), [
    openWorkspaceManager,
    setWorkspaceLayout,
    workspace.status.saveState,
    workspace.view.layout,
    workspace.view.layoutCellIds.length,
    workspace.view.layoutLocked,
    workspace.view.maxCellsPerWindow,
    workspace.view.ready,
    workspace.view.window.layoutTree,
  ]);
  // Charts that set their own appearance in their header menu; Settings counts them and can reset all.
  const appearanceOverrides = cellsWithAppearanceOverride(workspace.view.document, workspace.view.layoutCellIds).length;
  const resetCellAppearance = workspace.actions.resetCellAppearance;
  const appearanceWorkspace = useMemo(
    () => ({ overrides: appearanceOverrides, resetAll: resetCellAppearance }),
    [appearanceOverrides, resetCellAppearance],
  );
  useChartAppearanceOffer({
    workspace: workspace.view.runtimeKey,
    ready: workspace.view.ready,
    charts: workspace.view.layoutCellIds.length,
    shared: sharedCellAppearanceTheme(workspace.view.document, workspace.view.layoutCellIds),
    appTheme: settings.settings.theme,
    adopt: (theme) => {
      settings.setSettings((previous) => ({ ...previous, theme }));
      resetCellAppearance();
    },
  });

  const gridClassName = [
    "multi-chart-grid",
    `layout-${workspace.view.layout}`,
    workspace.view.window.maximizedCellId ? "has-maximized-cell" : "",
  ].filter(Boolean).join(" ");

  return (
    <>
      <MarketPageFrame
        skipToChart
        rootRef={pageExportRef}
        topBar={<div className="workspace-portal-host" ref={setTopBarHost} />}
        intervalSelector={null}
        workspace={(
          <MarketWorkspaceFrame
            toolbar={<div className="workspace-portal-host" ref={setDrawingToolbarHost} />}
            exportOverlay={null}
            chart={(
              <div
                className={gridClassName}
                data-workspace-layout={workspace.view.layout}
                data-workspace-id={workspace.view.activeWorkspaceId}
                data-window-id={workspace.view.window.id}
                data-layout-locked={workspace.view.layoutLocked ? "true" : "false"}
                aria-busy={!workspace.view.ready}
              >
                <StrategyDockLayoutProvider key={workspace.view.activeWorkspaceId}
                  workspaceId={workspace.view.activeWorkspaceId} activeCellId={workspace.view.activeCellId}
                  open={workspace.view.ready && strategyPanelOpen}>
                <WorkspaceLayoutTree
                  tree={workspace.view.window.layoutTree}
                  maximizedCellId={workspace.view.window.maximizedCellId}
                  disabled={!workspace.view.ready || workspace.view.layoutLocked}
                  onSplitRatioChange={workspace.actions.setLayoutRatio}
                  onCellDrop={workspace.actions.swapCells}
                  renderCell={(cellId, layoutRole, obscured) => (
                    <LiveChartCell
                      key={`${workspace.view.runtimeKey}:${cellId}`}
                      workspaceId={workspace.view.activeWorkspaceId}
                      windowId={workspace.view.window.id}
                      cell={chartWorkspaceCell(workspace.view.document, cellId)}
                      linkGroupControl={<WorkspaceCellLinkSelect
                        document={workspace.view.document}
                        cellId={cellId}
                        disabled={!workspace.view.ready}
                        onChange={workspace.actions.setCellLinkGroup}
                        onCreate={workspace.actions.createLinkGroup}
                      />}
                      linkGroup={workspace.view.document.linkGroups[
                        chartWorkspaceCell(workspace.view.document, cellId).linkGroupId ?? ""
                      ] ?? null}
                      linkedDrawingScopeBase={chartCellDrawingScopeBase(
                        workspace.view.activeWorkspaceId,
                        workspace.view.document,
                        cellId,
                      )}
                      layoutRole={layoutRole}
                      active={workspace.view.activeCellId === cellId}
                      maximized={workspace.view.window.maximizedCellId === cellId}
                      obscured={obscured}
                      layoutCellIds={workspace.view.layoutCellIds}
                      maxCellsPerWindow={workspace.view.maxCellsPerWindow}
                      layoutEditingDisabled={!workspace.view.ready || workspace.view.layoutLocked}
                      pageExportRef={pageExportRef}
                      foregroundPreloadGate={foregroundPreloadGate}
                      drawingToolSelection={drawingToolSelection}
                      globalSettings={settings}
                      watchlist={watchlist}
                      marketRail={marketRail}
                      replayEntry={replayEntry}
                      portalHosts={portalHosts}
                      workspaceControls={workspaceControls}
                      linkCoordinator={linkCoordinator}
                      onActivate={workspace.actions.setActiveCell}
                      onSplitCell={workspace.actions.splitCell}
                      onCloseCell={workspace.actions.closeCell}
                      onSwapCells={workspace.actions.swapCells}
                      onToggleMaximize={workspace.actions.toggleMaximize}
                      onSessionChange={workspace.actions.updateCellSession}
                      onChartSettingsChange={workspace.actions.updateCellChartSettings}
                      appearanceWorkspace={appearanceWorkspace}
                      styleLinkedCharts={resolveChartLinkTargetsForChannel(workspace.view.document, cellId, "chartStyle").length}
                      onQuickReplayChange={workspace.actions.updateCellQuickReplay}
                      onAccountOverlayChange={workspace.actions.updateCellAccountOverlay}
                      onDrawingsHiddenChange={workspace.actions.setCellDrawingsHidden}
                      onPriceScaleChange={workspace.actions.updateCellPriceScale}
                      onIndicatorsChange={workspace.actions.updateCellIndicators}
                      onMarketStudiesChange={workspace.actions.updateCellMarketStudies}
                      strategyPanelOpen={strategyPanelOpen}
                      onStrategyPanelOpenChange={setStrategyPanelOpen}
                      onStrategyAttachmentChange={workspace.actions.updateCellStrategyAttachment}
                      onRetiredStrategyAttachmentRemove={workspace.actions.removeCellRetiredStrategyAttachment}
                      onNativeStrategiesChange={workspace.actions.updateCellNativeStrategies}
                      onStrategyTesterModeChange={workspace.actions.updateCellStrategyTesterMode}
                      onOpenReplayLauncher={openReplayLauncher}
                      onActiveEnvironmentChange={handleActiveEnvironmentChange}
                      chartCacheSources={chartCacheSources}
                      {...(window.candlescopeDesktop?.controlEnabled ? { onControlObservation: appControl.reportCell } : {})}
                    />
                  )}
                />
                </StrategyDockLayoutProvider>
              </div>
            )}
            bottomPanel={CHART_STRATEGY_TESTER_ENABLED
              ? <div className="workspace-portal-host" ref={setBottomPanelHost} />
              : null}
            rightRail={<div className="workspace-portal-host" ref={setRightRailHost} />}
          />
        )}
        featureSurfaces={<div className="workspace-portal-host" ref={setFeatureSurfacesHost} />}
        statusBar={<div className="workspace-portal-host" ref={setStatusBarHost} />}
      />
      <AlertNotificationCenter onOpenAlerts={requestAlertPanelOpen} />
      {researchReturnId && <Suspense fallback={null}><ResearchReturnDialog id={researchReturnId} workspace={workspace}
        onClose={closeResearchReturn} onApplied={appliedResearchReturn} /></Suspense>}
      {featureSurfacesHost && workspacePanelLoaded && createPortal(
        <Suspense fallback={null}>
          <WorkspacePanel
            isOpen={workspacePanelOpen}
            onClose={closeWorkspacePanel}
            runtime={workspace}
            desktop={{
              mode: desktopBootstrap.mode,
              multiWindowEnabled: desktopBootstrap.multiWindowEnabled,
              displayCount: desktopBootstrap.displayCount,
              error: desktopError,
            }}
            viewportIssue={viewportLinkIssue}
          />
        </Suspense>,
        featureSurfacesHost,
      )}
      {replayLaunchContext !== null && (
        <Suspense fallback={null}>
          <ReplayLauncherDialog
            launchContext={replayLaunchContext}
            launchSeries={replayLaunchSeries}
            onRequestClose={closeReplayLauncher}
          />
        </Suspense>
      )}
    </>
  );
}

export default function App() {
  return (
    <AppProviders>
      <MarketDataWorkspaceProvider>
        <LiveWorkspaceApp />
        <UpdateNotification />
      </MarketDataWorkspaceProvider>
    </AppProviders>
  );
}
