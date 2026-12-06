import { IndicatorDataManager } from "../indicators/indicatorDataManager.js";
import { ChartDataFlowManager } from "./manager/chartDataFlowManager.js";
import {
  useEffect,
  useState,
  type PropsWithChildren,
} from "react";
import {
  fetchIndicatorWebSocketLimits,
  getIndicatorStreamUrl,
} from "../../services/indicatorApi.js";
import { SharedIndicatorStreamCoordinator } from "../indicators/sharedIndicatorStreamCoordinator.js";
import { ChartWorkScheduler } from "./chartWorkScheduler.js";
import { BatchKlineStreamCoordinator } from "./feed/batchKlineStreamCoordinator.js";
import { defaultKlineApi } from "./feed/klineApi.js";
import { MarketDataManager } from "./manager/marketDataManager.js";
import { MAX_SERIES_BARS } from "./phase1WindowPolicy.js";
import { MarketWindowRegistry } from "./window/marketWindowSession.js";
import {
  MarketDataWorkspaceContext,
  type MarketDataWorkspaceResources,
} from "./marketDataWorkspaceContext.js";
import { MarketDataWorkspaceEffectGuard } from "./marketDataWorkspaceLifecycle.js";
import { desktopWindowManager } from "../../desktop/desktopWindowManager.js";
import { CHART_WORKSPACE_FEATURE_FLAGS } from "../chart-workspace/chartWorkspaceCapacity.js";
import { defaultWorkspaceBus } from "../chart-workspace/workspaceBus.js";
import { observeMarketWindowVisibility } from "./marketWindowVisibility.js";
import { registerSharedMarketCache } from "../cache-gc/sharedMarketCacheOwner.js";

interface WindowBrokerDiagnosticsHandle {
  snapshot(options?: { compact?: boolean }): Record<string, unknown>;
}

export function MarketDataWorkspaceProvider({ children }: PropsWithChildren) {
  const [resources] = useState<MarketDataWorkspaceResources>(() => {
    const workspaceBus = CHART_WORKSPACE_FEATURE_FLAGS.multiChart64Enabled
      ? defaultWorkspaceBus(desktopWindowManager.windowId)
      : null;
    const dataManager = new MarketDataManager({
      api: defaultKlineApi,
      batchHistory: true,
      streams: new BatchKlineStreamCoordinator(),
    });
    const indicatorStreamCoordinator = new SharedIndicatorStreamCoordinator({
      // Fail closed until /indicators/diagnostics advertises its limit.
      maxSubscriptions: 1, url: getIndicatorStreamUrl,
    });
    const indicatorDataManager = new IndicatorDataManager({
      cache: dataManager.cache, gate: dataManager.foregroundPreloadGate, streams: indicatorStreamCoordinator,
    });
    return {
      dataManager,
      indicatorStreamCoordinator,
      indicatorDataManager,
      dataFlow: new ChartDataFlowManager(dataManager, indicatorDataManager),
      klineApi: dataManager,
      requestCoordinator: dataManager.requestCoordinator,
      streamCoordinator: dataManager,
      workScheduler: new ChartWorkScheduler({
        appBudget: workspaceBus?.isNative()
          ? {
              acquire: (cellId, lane) => workspaceBus.acquireWork(cellId, lane),
              release: (lease) => workspaceBus.releaseWork(lease as Awaited<ReturnType<typeof workspaceBus.acquireWork>>),
            }
          : null,
      }),
      windowRegistry: new MarketWindowRegistry({
        maxBars: MAX_SERIES_BARS,
        sharedSnapshot: workspaceBus?.isNative()
          ? {
              read: (key) => desktopWindowManager.readSeriesSnapshot(key),
              publish: (key, rows) => desktopWindowManager.publishSeriesSnapshot(key, rows),
            }
          : null,
      }),
    };
  });
  const [resourceEffectGuard] = useState(() => new MarketDataWorkspaceEffectGuard());
  useEffect(() => registerSharedMarketCache(resources.dataManager.cache), [resources]);

  useEffect(() => {
    if (!resources.indicatorStreamCoordinator) return undefined;
    const controller = new AbortController();
    void fetchIndicatorWebSocketLimits(controller.signal)
      .then(({ maxSubscriptions }) => {
        resources.indicatorStreamCoordinator?.setMaxSubscriptions(maxSubscriptions);
      })
      .catch(() => {
        // The broker remains at the safe one-subscription shard fallback.
      });
    return () => controller.abort();
  }, [resources]);

  useEffect(() => {
    const scheduler = resources.workScheduler;
    if (!scheduler) return undefined;
    return observeMarketWindowVisibility((visible) => scheduler.setWindowVisible(visible));
  }, [resources]);

  useEffect(() => {
    if (typeof window === "undefined") return undefined;
    const globalRef = window as unknown as {
      __CANDLESCOPE_WINDOW_BROKER__?: WindowBrokerDiagnosticsHandle;
    };
    const handle: WindowBrokerDiagnosticsHandle = {
      snapshot: (options = {}) => {
        const indicator = resources.indicatorStreamCoordinator?.diagnostics() || null;
        const klineHttp = resources.requestCoordinator?.diagnostics() || null;
        const klineStream = resources.streamCoordinator.diagnostics() as Record<string, unknown>;
        const scheduler = resources.workScheduler?.diagnostics() || null;
        const common = {
          enabled: true,
          klineBatchEnabled: true,
          authoritativeCommits: resources.windowRegistry.sharedSnapshotDiagnostics().authoritativeAdmissions,
          displayCommits: (scheduler?.cells || []).reduce(
            (sum, cell) => sum + Number(cell.committed?.["candle-display"] || 0),
            0,
          ),
          seriesStores: resources.windowRegistry.entries().length,
          sharedSeries: resources.windowRegistry.sharedSnapshotDiagnostics(),
          marketDataManager: resources.dataManager.diagnostics(),
          dataFlow: resources.dataFlow.diagnostics(),
        };
        if (!options.compact) {
          return { ...common, indicator, klineHttp, klineStream, scheduler };
        }
        return {
          ...common,
          indicator: indicator ? {
            logicalClients: indicator.logicalClients,
            logicalSubscriptions: indicator.logicalSubscriptions,
            sharedSubscriptions: indicator.sharedSubscriptions,
            deduplicatedSubscriptions: indicator.deduplicatedSubscriptions,
            privateScriptSubscriptions: indicator.privateScriptSubscriptions,
            maxSubscriptions: indicator.maxSubscriptions,
            physicalShards: indicator.physicalShards,
            subscriptions: indicator.subscriptions,
          } : null,
          klineHttp: klineHttp ? {
            completedPhysical: klineHttp.completedPhysical,
            joinedLogical: klineHttp.joinedLogical,
            logicalInflight: klineHttp.logicalInflight,
            physicalInflight: klineHttp.physicalInflight,
            totalLogical: klineHttp.totalLogical,
            totalPhysical: klineHttp.totalPhysical,
          } : null,
          klineStream: {
            mode: klineStream["mode"],
            physicalStreams: klineStream["physicalStreams"],
            open: klineStream["open"],
            logicalSubscribers: klineStream["logicalSubscribers"],
            logicalSubscriptions: klineStream["logicalSubscriptions"],
            activeLogicalSubscriptions: klineStream["activeLogicalSubscriptions"],
            counts: klineStream["counts"],
          },
          scheduler: scheduler ? {
            activeAsync: scheduler.activeAsync,
            activeHydration: scheduler.activeHydration,
            disposed: scheduler.disposed,
            pendingAsync: scheduler.pendingAsync,
            pendingFrames: scheduler.pendingFrames,
            runnableFrames: scheduler.runnableFrames,
            windowVisible: scheduler.windowVisible,
          } : null,
        };
      },
    };
    globalRef.__CANDLESCOPE_WINDOW_BROKER__ = handle;
    return () => {
      if (globalRef.__CANDLESCOPE_WINDOW_BROKER__ === handle) {
        delete globalRef.__CANDLESCOPE_WINDOW_BROKER__;
      }
    };
  }, [resources]);

  useEffect(() => {
    return resourceEffectGuard.mount(resources);
  }, [resourceEffectGuard, resources]);

  return (
    <MarketDataWorkspaceContext.Provider value={resources}>
      {children}
    </MarketDataWorkspaceContext.Provider>
  );
}
