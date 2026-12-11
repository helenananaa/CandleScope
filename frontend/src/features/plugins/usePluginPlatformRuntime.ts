import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  fetchPluginCatalog,
  fetchUnifiedCommands,
  fetchPluginLiveControlStatus,
  fetchPluginManagementDetail,
  fetchPluginMarketplaceCatalog,
  fetchPluginMarketplaceStatus,
  fetchPluginUiSnapshot,
  invalidatePluginControlReads,
  downloadPluginUserFile,
  invokePluginCommand,
  invokeUnifiedCommand,
  PluginPlatformApiError,
  installPluginBundle,
  prepareLocalPluginInstall,
  reviewLocalPluginInstall,
  confirmLocalPluginInstall,
  reviewPluginTrustChange,
  confirmPluginTrustChange,
  activatePluginMarketplaceRelease,
  rollbackPluginMarketplaceMigration,
  applyPluginMarketplaceRelease,
  issueLiveConfirmation,
  killLiveControl,
  mutatePluginPermission,
  mutatePluginState,
  pluginManagementAvailable,
  readPluginSettings,
  revokeLiveAuthority,
  revokeLiveConfirmation,
  setPaperKillSwitch,
  setLiveControlMode,
  syncPluginChartContext,
  fetchLiveAuditExport,
  previewLiveConfirmation,
  submitLiveExecution,
  cancelLiveExecution,
  reconcileLiveExecution,
  preparePluginUserFileSave,
  preparePluginMarketplaceRelease,
  refreshPluginMarketplace,
  stagePluginUserFile,
  writePluginSettings,
} from "./pluginPlatformApi.js";
import { PluginMarkerSource } from "./pluginMarkerSource.js";
import { useBackendRestored } from "../../desktop/backendConnection.js";
import { PluginChartLayerSource } from "./pluginChartLayerSource.js";
import {
  createDeferredAbortableTask,
  PLUGIN_CATALOG_REVALIDATE_MS,
  PLUGIN_CHART_CONTEXT_HEARTBEAT_MS,
  PLUGIN_UI_ACTIVE_POLL_MS,
  pluginCatalogNeedsChartContextSync,
  pluginCatalogNeedsUiPolling,
  pluginLivePollIntervalMs,
} from "./pluginRefreshRuntime.js";
import { buildPluginRegistries } from "./pluginRegistries.js";
import type {
  JsonValue,
  PluginCatalog,
  PluginCommandContribution,
  PluginMarketIdentity,
  PluginLiveControlStatus,
  PluginMarketplaceCatalog,
  PluginPlatformRuntime,
  PluginUiSnapshot,
} from "./pluginPlatformTypes.js";
import { useLocale } from "../../i18n/useLocale.js";
import { t, type MessageKey } from "../../i18n/index.js";

interface PluginNoticeMessage {
  readonly kind: "message";
  readonly key: MessageKey;
  readonly vars?: Readonly<Record<string, string | number>>;
}

interface PluginNoticeError {
  readonly kind: "error";
  readonly cause: unknown;
}

type PluginNoticeState = PluginNoticeMessage | PluginNoticeError;

function noticeMessage(notice: PluginNoticeState | null): string | null {
  if (notice === null) return null;
  return notice.kind === "error"
    ? errorMessage(notice.cause)
    : t(notice.key, notice.vars);
}

function errorMessage(error: unknown): string {
  if (error instanceof PluginPlatformApiError) {
    return error.code === null
      ? t("plugin.host.requestFailedStatus", { status: error.status })
      : error.message;
  }
  return error instanceof Error ? error.message : t("plugin.host.operationFailed");
}

function isAbortError(error: unknown, signal?: AbortSignal): boolean {
  return signal?.aborted === true || (error instanceof Error && error.name === "AbortError");
}

async function awaitRefreshTasks(tasks: Promise<void>[]): Promise<void> {
  const results = await Promise.allSettled(tasks);
  const failed = results.find(
    (result): result is PromiseRejectedResult => result.status === "rejected",
  );
  if (failed) throw failed.reason;
}

function useAbortableInterval(
  task: (signal: AbortSignal) => Promise<void>,
  intervalMs: number,
  enabled: boolean,
): void {
  useEffect(() => {
    if (!enabled) return undefined;
    let running = false;
    let controller: AbortController | null = null;
    const poll = async () => {
      if (running) return;
      running = true;
      controller = new AbortController();
      try {
        await task(controller.signal);
      } catch {
        // Each refresh publishes its own fail-closed state.
      } finally {
        controller = null;
        running = false;
      }
    };
    const timer = window.setInterval(() => void poll(), intervalMs);
    return () => {
      window.clearInterval(timer);
      controller?.abort();
      controller = null;
    };
  }, [enabled, intervalMs, task]);
}

const DISABLED_LIVE_CONTROL: PluginLiveControlStatus = {
  schemaVersion: "candlescope.live-control-status/1",
  available: false,
  mode: "disabled",
  generation: 0,
  policyEpoch: 0,
  updatedAt: null,
  outstandingConfirmationCount: 0,
  confirmationCounts: { consumed: 0, expired: 0, issued: 0, revoked: 0 },
  eventSequence: 0,
  eventSha256: null,
  liveSubmitAvailable: false,
  liveCancelAvailable: false,
  liveTransferAvailable: false,
};

const UNAVAILABLE_LIVE_CONTROL: PluginLiveControlStatus = {
  ...DISABLED_LIVE_CONTROL,
  mode: "unavailable",
};

export function usePluginPlatformRuntime(identity: PluginMarketIdentity, liveChartVisible = true): PluginPlatformRuntime {
  const locale = useLocale();
  const { exchange, interval, marketType, symbol } = identity;
  const [catalog, setCatalog] = useState<PluginCatalog | null>(null);
  const [unifiedCommands, setUnifiedCommands] = useState<PluginCommandContribution[]>([]);
  const [marketplaceCatalog, setMarketplaceCatalog] = useState<PluginMarketplaceCatalog | null>(null);
  const [snapshot, setSnapshot] = useState<PluginUiSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorCause, setErrorCause] = useState<unknown>(null);
  const [managerOpen, setManagerOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [openViewId, setOpenViewId] = useState<string | null>(null);
  const [openSettingsId, setOpenSettingsId] = useState<string | null>(null);
  const [noticeState, setNoticeState] = useState<PluginNoticeState | null>(null);
  const [liveControl, setLiveControl] = useState<PluginLiveControlStatus>(DISABLED_LIVE_CONTROL);
  const [liveControlOpen, setLiveControlOpen] = useState(false);
  const [pageVisible, setPageVisible] = useState(
    () => typeof document === "undefined" || document.visibilityState !== "hidden",
  );
  const managementAvailable = useMemo(() => pluginManagementAvailable(), []);
  const markerSourceRef = useRef<PluginMarkerSource | null>(null);
  const chartLayerSourceRef = useRef<PluginChartLayerSource | null>(null);
  const chartContextSyncRef = useRef<Promise<unknown>>(Promise.resolve());
  const catalogRef = useRef<PluginCatalog | null>(null);
  const snapshotRef = useRef<PluginUiSnapshot | null>(null);
  const catalogRefreshSequenceRef = useRef(0);
  const commandRefreshSequenceRef = useRef(0);
  const snapshotRefreshSequenceRef = useRef(0);
  const marketplaceRefreshSequenceRef = useRef(0);
  const liveRefreshSequenceRef = useRef(0);
  const coordinatedSnapshotRefreshRef = useRef<object | null>(null);
  if (markerSourceRef.current === null) markerSourceRef.current = new PluginMarkerSource();
  if (chartLayerSourceRef.current === null) {
    chartLayerSourceRef.current = new PluginChartLayerSource();
  }
  const openManager = useCallback(() => setManagerOpen(true), []);
  const closeManager = useCallback(() => setManagerOpen(false), []);

  const enqueueChartContextSync = useCallback((
    value: PluginMarketIdentity | null,
  ): Promise<unknown> => {
    const next = chartContextSyncRef.current
      .catch(() => undefined)
      .then(() => syncPluginChartContext(value));
    chartContextSyncRef.current = next;
    return next;
  }, []);

  const refreshCatalogState = useCallback(async (
    options: { signal?: AbortSignal; includeSnapshot?: boolean } = {},
  ): Promise<void> => {
    const { signal, includeSnapshot = false } = options;
    const sequence = ++catalogRefreshSequenceRef.current;
    const snapshotSequence = includeSnapshot
      ? ++snapshotRefreshSequenceRef.current
      : null;
    const coordinatedMarker = includeSnapshot ? {} : null;
    if (coordinatedMarker !== null) {
      coordinatedSnapshotRefreshRef.current = coordinatedMarker;
    }
    try {
      let [nextCatalog, nextSnapshot] = await Promise.all([
        fetchPluginCatalog(signal),
        includeSnapshot ? fetchPluginUiSnapshot(signal) : Promise.resolve(null),
      ]);
      if (
        nextSnapshot !== null
        && nextSnapshot.registryRevision !== nextCatalog.platform.registryRevision
      ) {
        if (signal?.aborted || sequence !== catalogRefreshSequenceRef.current) return;
        invalidatePluginControlReads();
        [nextCatalog, nextSnapshot] = await Promise.all([
          fetchPluginCatalog(signal),
          fetchPluginUiSnapshot(signal),
        ]);
      }
      if (
        nextSnapshot !== null
        && nextSnapshot.registryRevision !== nextCatalog.platform.registryRevision
      ) {
        throw new Error("Plugin catalog changed during refresh; retrying safely");
      }
      if (signal?.aborted || sequence !== catalogRefreshSequenceRef.current) return;

      catalogRef.current = nextCatalog;
      setCatalog(nextCatalog);
      if (
        nextSnapshot !== null
        && snapshotSequence === snapshotRefreshSequenceRef.current
      ) {
        snapshotRef.current = nextSnapshot;
        setSnapshot(nextSnapshot);
      } else if (
        snapshotRef.current !== null
        && snapshotRef.current.registryRevision !== nextCatalog.platform.registryRevision
      ) {
        snapshotRef.current = null;
        setSnapshot(null);
      }
      setErrorCause(null);
    } catch (caught) {
      if (
        isAbortError(caught, signal)
        || sequence !== catalogRefreshSequenceRef.current
      ) return;
      catalogRef.current = null;
      snapshotRef.current = null;
      snapshotRefreshSequenceRef.current += 1;
      setCatalog(null);
      setSnapshot(null);
      setErrorCause(caught);
      throw caught;
    } finally {
      if (
        coordinatedMarker !== null
        && coordinatedSnapshotRefreshRef.current === coordinatedMarker
      ) {
        coordinatedSnapshotRefreshRef.current = null;
      }
      if (
        includeSnapshot
        && !signal?.aborted
        && sequence === catalogRefreshSequenceRef.current
      ) setLoading(false);
    }
  }, []);

  const refreshUiSnapshotState = useCallback(async (
    signal?: AbortSignal,
  ): Promise<void> => {
    if (coordinatedSnapshotRefreshRef.current !== null) return;
    const expectedRevision = catalogRef.current?.platform.registryRevision;
    if (expectedRevision === undefined) return;
    const sequence = ++snapshotRefreshSequenceRef.current;
    try {
      const nextSnapshot = await fetchPluginUiSnapshot(signal);
      if (signal?.aborted || sequence !== snapshotRefreshSequenceRef.current) return;
      const currentRevision = catalogRef.current?.platform.registryRevision;
      if (
        currentRevision !== expectedRevision
        || nextSnapshot.registryRevision !== expectedRevision
      ) {
        if (currentRevision === expectedRevision) {
          await refreshCatalogState({
            includeSnapshot: true,
            ...(signal ? { signal } : {}),
          });
        }
        return;
      }
      snapshotRef.current = nextSnapshot;
      setSnapshot(nextSnapshot);
      setErrorCause(null);
    } catch (caught) {
      if (
        isAbortError(caught, signal)
        || sequence !== snapshotRefreshSequenceRef.current
      ) return;
      snapshotRef.current = null;
      setSnapshot(null);
      setErrorCause(caught);
      throw caught;
    }
  }, [refreshCatalogState]);

  const refreshMarketplaceCatalogState = useCallback(async (
    signal?: AbortSignal,
  ): Promise<void> => {
    const sequence = ++marketplaceRefreshSequenceRef.current;
    try {
      const nextMarketplaceCatalog = await fetchPluginMarketplaceCatalog(signal);
      if (signal?.aborted || sequence !== marketplaceRefreshSequenceRef.current) return;
      setMarketplaceCatalog(nextMarketplaceCatalog);
      setErrorCause(null);
    } catch (caught) {
      if (
        isAbortError(caught, signal)
        || sequence !== marketplaceRefreshSequenceRef.current
      ) return;
      setMarketplaceCatalog(null);
      setErrorCause(caught);
      throw caught;
    }
  }, []);

  const refreshLiveControlState = useCallback(async (
    signal?: AbortSignal,
  ): Promise<void> => {
    const sequence = ++liveRefreshSequenceRef.current;
    try {
      const nextLiveControl = await fetchPluginLiveControlStatus(signal);
      if (signal?.aborted || sequence !== liveRefreshSequenceRef.current) return;
      setLiveControl(nextLiveControl);
    } catch (caught) {
      if (
        isAbortError(caught, signal)
        || sequence !== liveRefreshSequenceRef.current
      ) return;
      setLiveControl((current) => (
        current.mode === "disabled"
          ? UNAVAILABLE_LIVE_CONTROL
          : { ...current, available: false, mode: "unavailable" }
      ));
      throw caught;
    }
  }, []);

  const refreshUnifiedCommands = useCallback(async (signal?: AbortSignal) => {
    if (!managementAvailable) return;
    const sequence = ++commandRefreshSequenceRef.current;
    let commands: PluginCommandContribution[];
    try {
      commands = await fetchUnifiedCommands(signal);
    } catch {
      // A failed or cancelled read says nothing about which commands exist. Keep the
      // last list, so an open command form keeps its input and its last result.
      return;
    }
    if (signal?.aborted || sequence !== commandRefreshSequenceRef.current) return;
    setUnifiedCommands((previous) => previous.length === commands.length && previous.every((command, index) => (
      command.id === commands[index]?.id && command.unifiedTarget?.instanceId === commands[index]?.unifiedTarget?.instanceId
    )) ? previous : commands);
  }, [managementAvailable]);

  const refresh = useCallback(async (): Promise<void> => {
    const tasks = [
      refreshCatalogState({ includeSnapshot: true }),
      refreshLiveControlState(),
      refreshUnifiedCommands(),
    ];
    if (managerOpen) tasks.push(refreshMarketplaceCatalogState());
    await awaitRefreshTasks(tasks);
  }, [
    managerOpen,
    refreshCatalogState,
    refreshLiveControlState,
    refreshMarketplaceCatalogState,
    refreshUnifiedCommands,
  ]);

  useEffect(() => {
    const bootstrap = createDeferredAbortableTask(async (signal) => {
      await awaitRefreshTasks([
        refreshCatalogState({ signal, includeSnapshot: true }),
        refreshLiveControlState(signal),
      ]);
    });
    bootstrap.start();
    return () => bootstrap.stop();
  }, [refreshCatalogState, refreshLiveControlState]);

  const revalidateCatalog = useCallback(
    (signal: AbortSignal) => refreshCatalogState({ signal }),
    [refreshCatalogState],
  );
  useAbortableInterval(
    revalidateCatalog,
    PLUGIN_CATALOG_REVALIDATE_MS,
    pageVisible,
  );

  useEffect(() => {
    if (!managementAvailable || !pageVisible) return undefined;
    const request = new AbortController();
    void refreshUnifiedCommands(request.signal);
    return () => request.abort();
  }, [managementAvailable, pageVisible, refreshUnifiedCommands]);
  useAbortableInterval(refreshUnifiedCommands, 5_000, pageVisible && managementAvailable);

  const uiPollingEnabled = pluginCatalogNeedsUiPolling(catalog, snapshot);
  useAbortableInterval(
    refreshUiSnapshotState,
    PLUGIN_UI_ACTIVE_POLL_MS,
    pageVisible && uiPollingEnabled,
  );

  const livePollIntervalMs = pluginLivePollIntervalMs(liveControl);
  useAbortableInterval(
    refreshLiveControlState,
    livePollIntervalMs,
    pageVisible,
  );

  useEffect(() => {
    if (typeof document === "undefined") return undefined;
    let resumeController: AbortController | null = null;
    const onVisibilityChange = () => {
      const visible = document.visibilityState !== "hidden";
      setPageVisible(visible);
      if (!visible) {
        resumeController?.abort();
        resumeController = null;
        return;
      }
      resumeController?.abort();
      resumeController = new AbortController();
      void awaitRefreshTasks([
        refreshCatalogState({
          signal: resumeController.signal,
          includeSnapshot: true,
        }),
        refreshLiveControlState(resumeController.signal),
      ]).catch(() => undefined);
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      resumeController?.abort();
    };
  }, [refreshCatalogState, refreshLiveControlState]);

  // A restarted local service has no record of this page's last failed
  // reads; refresh now instead of showing the outage error until the next poll.
  useBackendRestored(() => {
    void refresh().catch(() => undefined);
  });

  useEffect(() => {
    if (!managerOpen || !pageVisible) return undefined;
    const controller = new AbortController();
    void refreshMarketplaceCatalogState(controller.signal).catch(() => undefined);
    return () => controller.abort();
  }, [managerOpen, pageVisible, refreshMarketplaceCatalogState]);

  useEffect(() => {
    markerSourceRef.current?.update(snapshot?.chartLayers ?? [], { exchange, interval, marketType, symbol });
    chartLayerSourceRef.current?.update(snapshot?.chartLayers ?? [], {
      exchange,
      interval,
      marketType,
      symbol,
    });
  }, [exchange, interval, marketType, snapshot?.chartLayers, symbol]);

  const chartContextSyncEnabled = (
    pageVisible
    && liveChartVisible
    && managementAvailable
    && pluginCatalogNeedsChartContextSync(catalog)
  );
  useEffect(() => {
    if (!chartContextSyncEnabled) return undefined;
    let disposed = false;
    const sync = () => {
      if (disposed) return;
      void enqueueChartContextSync({ exchange, interval, marketType, symbol })
        .catch(() => undefined);
    };
    sync();
    const heartbeat = window.setInterval(sync, PLUGIN_CHART_CONTEXT_HEARTBEAT_MS);
    return () => {
      disposed = true;
      window.clearInterval(heartbeat);
      void enqueueChartContextSync(null).catch(() => undefined);
    };
  }, [
    chartContextSyncEnabled,
    enqueueChartContextSync,
    exchange,
    interval,
    marketType,
    symbol,
  ]);

  const registries = useMemo(
    () => buildPluginRegistries(catalog, locale, unifiedCommands), [catalog, locale, unifiedCommands],
  );
  const error = errorCause === null ? null : errorMessage(errorCause);
  const notice = noticeMessage(noticeState);
  useEffect(() => {
    if (openViewId && ![...registries.sidePanel, ...registries.bottomPanel].some((item) => item.id === openViewId)) {
      setOpenViewId(null);
    }
    if (openSettingsId && !registries.settings.some((item) => item.id === openSettingsId)) {
      setOpenSettingsId(null);
    }
  }, [openSettingsId, openViewId, registries]);

  const withRefresh = useCallback(async (
    operation: () => Promise<void>,
    success: PluginNoticeMessage,
  ) => {
    try {
      await operation();
      await refresh();
      setNoticeState(success);
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, [refresh]);

  const invokeCommand = useCallback(async (id: string, input: Record<string, JsonValue> = {}) => {
    const unified = unifiedCommands.find((command) => command.id === id)?.unifiedTarget;
    if (unified) return invokeUnifiedCommand(unified, input);
    if (id.includes("/")) throw new Error(t("plugin.host.operationFailed"));
    try {
      const result = await invokePluginCommand(id, input, locale);
      await refresh();
      setNoticeState({ kind: "message", key: "plugin.notice.commandCompleted" });
      return result;
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, [locale, refresh, unifiedCommands]);

  const changeState = useCallback(async (
    pluginId: string,
    action: "enable" | "disable" | "rollback" | "uninstall",
  ) => withRefresh(
    () => mutatePluginState(pluginId, action),
    { kind: "message", key: `plugin.notice.state.${action}` as MessageKey },
  ), [withRefresh]);

  const decidePermission = useCallback(async (
    pluginId: string,
    permissionId: string,
    decision: "grant" | "deny" | "revoke",
    scope?: Record<string, JsonValue>,
  ) => withRefresh(
    () => mutatePluginPermission(pluginId, permissionId, decision, scope),
    { kind: "message", key: `plugin.notice.permission.${decision}` as MessageKey },
  ), [withRefresh]);

  const changePaperKillSwitch = useCallback(async (enabled: boolean) => withRefresh(
    () => setPaperKillSwitch(enabled),
    {
      kind: "message",
      key: enabled ? "plugin.notice.paperKilled" : "plugin.notice.paperResumed",
    },
  ), [withRefresh]);

  const changeLiveControlMode = useCallback(async (
    mode: "armed" | "disarmed",
    reason: string,
    acknowledgeKill: boolean,
  ) => {
    try {
      const status = await setLiveControlMode(mode, reason, acknowledgeKill);
      invalidatePluginControlReads();
      liveRefreshSequenceRef.current += 1;
      setLiveControl(status);
      setNoticeState({
        kind: "message",
        key:
        mode === "armed"
          ? status.liveSubmitAvailable
            ? "plugin.notice.liveArmedExecution"
            : "plugin.notice.liveArmedReceipt"
          : "plugin.notice.liveDisarmed",
      });
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, []);

  const killLive = useCallback(async (reason: string) => {
    try {
      const status = await killLiveControl(reason);
      invalidatePluginControlReads();
      liveRefreshSequenceRef.current += 1;
      setLiveControl(status);
      setNoticeState({ kind: "message", key: "plugin.notice.liveKilled" });
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, []);

  const revokeLive = useCallback(async (
    scopeType: "grant" | "plugin" | "publisher" | "credential",
    subject: string,
    reason: string,
  ) => {
    try {
      const status = await revokeLiveAuthority(scopeType, subject, reason);
      invalidatePluginControlReads();
      liveRefreshSequenceRef.current += 1;
      setLiveControl(status);
      setNoticeState({
        kind: "message",
        key: `plugin.notice.liveRevoked.${scopeType}` as MessageKey,
      });
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, []);

  const downloadLiveAudit = useCallback(async (sink?: (blob: Blob) => Promise<void>) => {
    try {
      const blob = await fetchLiveAuditExport();
      if (sink) { await sink(blob); return; }
      const url = URL.createObjectURL(blob);
      try {
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = "candlescope-live-audit.json";
        anchor.rel = "noopener";
        anchor.click();
      } finally {
        URL.revokeObjectURL(url);
      }
      setNoticeState({ kind: "message", key: "plugin.notice.auditDownloaded" });
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, []);

  const submitLive = useCallback(async (
    accountRef: string,
    shadowRef: string,
    receipt: Parameters<typeof submitLiveExecution>[2],
  ) => {
    try {
      const execution = await submitLiveExecution(accountRef, shadowRef, receipt);
      setNoticeState({ kind: "message", key: "plugin.notice.liveSubmitted" });
      await refresh();
      return execution;
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, [refresh]);

  const cancelLive = useCallback(async (
    accountRef: string,
    shadowRef: string,
    receipt: Parameters<typeof cancelLiveExecution>[2],
  ) => {
    try {
      const execution = await cancelLiveExecution(accountRef, shadowRef, receipt);
      setNoticeState({ kind: "message", key: "plugin.notice.liveCancelled" });
      await refresh();
      return execution;
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, [refresh]);

  const reconcileLive = useCallback(async (
    accountRef: string,
    shadowRef: string,
  ) => {
    try {
      const execution = await reconcileLiveExecution(accountRef, shadowRef);
      setNoticeState({
        kind: "message",
        key: "plugin.notice.liveReconciled",
        vars: { state: execution.state },
      });
      return execution;
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
  }, []);

  return useMemo<PluginPlatformRuntime>(() => ({
    view: {
      catalog,
      marketplaceCatalog,
      snapshot,
      registries,
      loading,
      error,
      managementAvailable,
      managerOpen,
      paletteOpen,
      openViewId,
      openSettingsId,
      notice,
      liveControl,
      liveControlOpen,
      markerSource: markerSourceRef.current!,
      chartLayerSource: chartLayerSourceRef.current!,
      marketIdentity: { exchange, interval, marketType, symbol },
    },
    actions: {
      refresh,
      openManager,
      closeManager,
      openPalette: () => setPaletteOpen(true),
      closePalette: () => setPaletteOpen(false),
      openView: setOpenViewId,
      closeView: () => setOpenViewId(null),
      openSettings: setOpenSettingsId,
      closeSettings: () => setOpenSettingsId(null),
      clearNotice: () => setNoticeState(null),
      invokeCommand,
      readSettings: readPluginSettings,
      writeSettings: async (id, value) => {
        try {
          const saved = await writePluginSettings(id, value);
          setNoticeState({ kind: "message", key: "plugin.notice.settingsSaved" });
          return saved;
        } catch (caught) {
          setNoticeState({ kind: "error", cause: caught });
          throw caught;
        }
      },
      loadDetail: fetchPluginManagementDetail,
      loadMarketplaceStatus: fetchPluginMarketplaceStatus,
      refreshMarketplace: (marketplaceId) => withRefresh(
        () => refreshPluginMarketplace(marketplaceId),
        { kind: "message", key: "plugin.notice.marketplaceRefreshed" },
      ),
      prepareMarketplaceRelease: (pluginId, version) => withRefresh(
        () => preparePluginMarketplaceRelease(pluginId, version),
        { kind: "message", key: "plugin.notice.marketplacePrepared" },
      ),
      applyMarketplaceRelease: (pluginId) => withRefresh(
        () => applyPluginMarketplaceRelease(pluginId),
        { kind: "message", key: "plugin.notice.marketplaceApplied" },
      ),
      activateMarketplaceRelease: (pluginId, approval) => withRefresh(
        () => activatePluginMarketplaceRelease(pluginId, approval),
        { kind: "message", key: "plugin.notice.marketplaceActivated" },
      ),
      rollbackMarketplaceMigration: (pluginId, review) => withRefresh(
        () => rollbackPluginMarketplaceMigration(pluginId, review),
        { kind: "message", key: "plugin.notice.state.rollback" },
      ),
      installBundle: async (file) => {
        try {
          const result = await installPluginBundle(file);
          await refresh();
          setNoticeState({ kind: "message", key: result.restartRequired ? "plugin.runtimeInstalled" : "plugin.notice.bundleInstalled" });
          return result;
        } catch (cause) { setNoticeState({ kind: "error", cause }); throw cause; }
      },
      prepareLocalInstall: prepareLocalPluginInstall,
      reviewLocalInstall: reviewLocalPluginInstall,
      confirmLocalInstall: async (candidateId, previewSha256, confirmationToken) => {
        try {
          const result = await confirmLocalPluginInstall(candidateId, previewSha256, confirmationToken);
          await refresh();
          setNoticeState({ kind: "message", key: result.restartRequired ? "plugin.runtimeInstalled" : "plugin.notice.bundleInstalledConfirmed" });
        } catch (cause) { setNoticeState({ kind: "error", cause }); throw cause; }
      },
      reviewTrustChange: reviewPluginTrustChange,
      confirmTrustChange: (pluginId, changeId, previewSha256, confirmationToken) => withRefresh(
        () => confirmPluginTrustChange(pluginId, changeId, previewSha256, confirmationToken),
        { kind: "message", key: "plugin.notice.trustChanged" },
      ),
      stageUserFile: stagePluginUserFile,
      prepareUserFileSave: preparePluginUserFileSave,
      downloadUserFile: downloadPluginUserFile,
      changeState,
      decidePermission,
      setPaperKillSwitch: changePaperKillSwitch,
      openLiveControl: () => setLiveControlOpen(true),
      closeLiveControl: () => setLiveControlOpen(false),
      setLiveControlMode: changeLiveControlMode,
      killLiveControl: killLive,
      revokeLiveAuthority: revokeLive,
      previewLiveConfirmation: async (accountRef, shadowRef) => {
        try {
          return await previewLiveConfirmation(accountRef, shadowRef);
        } catch (caught) {
          setNoticeState({ kind: "error", cause: caught });
          throw caught;
        }
      },
      issueLiveConfirmation: async (accountRef, shadowRef, preview, ttlSeconds = 60) => {
        try {
          const receipt = await issueLiveConfirmation(accountRef, shadowRef, preview, ttlSeconds);
          setNoticeState({
            kind: "message",
            key: "plugin.notice.receiptIssued",
            vars: { expires: receipt.expiresAt },
          });
          await refresh();
          return receipt;
        } catch (caught) {
          setNoticeState({ kind: "error", cause: caught });
          throw caught;
        }
      },
      revokeLiveConfirmation: async (receiptRef, reason) => {
        try {
          await revokeLiveConfirmation(receiptRef, reason);
          setNoticeState({ kind: "message", key: "plugin.notice.receiptRevoked" });
          await refresh();
        } catch (caught) {
          setNoticeState({ kind: "error", cause: caught });
          throw caught;
        }
      },
      submitLiveExecution: submitLive,
      cancelLiveExecution: cancelLive,
      reconcileLiveExecution: reconcileLive,
      downloadLiveAudit,
    },
  }), [
    catalog,
    marketplaceCatalog,
    changeState,
    decidePermission,
    changePaperKillSwitch,
    error,
    exchange,
    interval,
    invokeCommand,
    loading,
    liveControl,
    liveControlOpen,
    managementAvailable,
    managerOpen,
    marketType,
    notice,
    openManager,
    closeManager,
    openSettingsId,
    openViewId,
    paletteOpen,
    refresh,
    registries,
    snapshot,
    symbol,
    withRefresh,
    changeLiveControlMode,
    killLive,
    revokeLive,
    submitLive,
    cancelLive,
    reconcileLive,
    downloadLiveAudit,
  ]);
}
