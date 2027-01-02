import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  activatePluginMarketplaceRelease,
  applyPluginMarketplaceRelease,
  fetchPluginCatalog,
  fetchPluginManagementDetail,
  fetchPluginMarketplaceCatalog,
  fetchPluginMarketplaceStatus,
  fetchUnifiedCommands,
  invokeUnifiedCommand,
  PluginPlatformApiError,
  pluginManagementAvailable,
  preparePluginMarketplaceRelease,
  refreshPluginMarketplace,
  rollbackPluginMarketplaceMigration,
} from "./pluginPlatformApi.js";
import { useBackendRestored } from "../../desktop/backendConnection.js";
import { createDeferredAbortableTask, PLUGIN_CATALOG_REVALIDATE_MS } from "./pluginRefreshRuntime.js";
import { buildPluginRegistries } from "./pluginRegistries.js";
import type {
  JsonValue,
  PluginCatalog,
  PluginCommandContribution,
  PluginMarketIdentity,
  PluginMarketplaceCatalog,
  PluginPlatformRuntime,
} from "./pluginPlatformTypes.js";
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

/**
 * The plugin center's state: Platform v2 installations (read-only, each asking
 * for an update), the marketplace and the commands of active unified plugins.
 */
export function usePluginPlatformRuntime(identity: PluginMarketIdentity): PluginPlatformRuntime {
  const { exchange, interval, marketType, symbol } = identity;
  const [catalog, setCatalog] = useState<PluginCatalog | null>(null);
  const [unifiedCommands, setUnifiedCommands] = useState<PluginCommandContribution[]>([]);
  const [marketplaceCatalog, setMarketplaceCatalog] = useState<PluginMarketplaceCatalog | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorCause, setErrorCause] = useState<unknown>(null);
  const [managerOpen, setManagerOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [noticeState, setNoticeState] = useState<PluginNoticeState | null>(null);
  const [pageVisible, setPageVisible] = useState(
    () => typeof document === "undefined" || document.visibilityState !== "hidden",
  );
  const managementAvailable = useMemo(() => pluginManagementAvailable(), []);
  const catalogRefreshSequenceRef = useRef(0);
  const commandRefreshSequenceRef = useRef(0);
  const marketplaceRefreshSequenceRef = useRef(0);
  const hasMarket = useRef(false);
  const openManager = useCallback(() => setManagerOpen(true), []);
  const closeManager = useCallback(() => setManagerOpen(false), []);

  const refreshCatalogState = useCallback(async (signal?: AbortSignal): Promise<void> => {
    const sequence = ++catalogRefreshSequenceRef.current;
    try {
      const nextCatalog = await fetchPluginCatalog(signal);
      if (signal?.aborted || sequence !== catalogRefreshSequenceRef.current) return;
      hasMarket.current = nextCatalog.platform.enabled;
      if (!hasMarket.current) {
        marketplaceRefreshSequenceRef.current++;
        setMarketplaceCatalog(null);
      }
      setCatalog(nextCatalog);
      setErrorCause(null);
    } catch (caught) {
      if (isAbortError(caught, signal) || sequence !== catalogRefreshSequenceRef.current) return;
      hasMarket.current = false;
      marketplaceRefreshSequenceRef.current++;
      setMarketplaceCatalog(null);
      setCatalog(null);
      setErrorCause(caught);
      throw caught;
    } finally {
      if (!signal?.aborted && sequence === catalogRefreshSequenceRef.current) setLoading(false);
    }
  }, []);

  const refreshMarketplaceCatalogState = useCallback(async (
    signal?: AbortSignal,
  ): Promise<void> => {
    if (!hasMarket.current) return;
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
    await awaitRefreshTasks([refreshCatalogState().then(async () => {
      if (managerOpen) await refreshMarketplaceCatalogState();
    }), refreshUnifiedCommands()]);
  }, [managerOpen, refreshCatalogState, refreshMarketplaceCatalogState, refreshUnifiedCommands]);

  useEffect(() => {
    const bootstrap = createDeferredAbortableTask((signal) => refreshCatalogState(signal));
    bootstrap.start();
    return () => bootstrap.stop();
  }, [refreshCatalogState]);

  useAbortableInterval(refreshCatalogState, PLUGIN_CATALOG_REVALIDATE_MS, pageVisible);

  useEffect(() => {
    if (!managementAvailable || !pageVisible) return undefined;
    const request = new AbortController();
    void refreshUnifiedCommands(request.signal);
    return () => request.abort();
  }, [managementAvailable, pageVisible, refreshUnifiedCommands]);
  useAbortableInterval(refreshUnifiedCommands, 5_000, pageVisible && managementAvailable);

  useEffect(() => {
    if (typeof document === "undefined") return undefined;
    let resumeController: AbortController | null = null;
    const onVisibilityChange = () => {
      const visible = document.visibilityState !== "hidden";
      setPageVisible(visible);
      resumeController?.abort();
      resumeController = null;
      if (!visible) return;
      resumeController = new AbortController();
      void refreshCatalogState(resumeController.signal).catch(() => undefined);
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      resumeController?.abort();
    };
  }, [refreshCatalogState]);

  // A restarted local service has no record of this page's last failed
  // reads; refresh now instead of showing the outage error until the next poll.
  useBackendRestored(() => {
    void refresh().catch(() => undefined);
  });

  useEffect(() => {
    if (!managerOpen || !pageVisible || !catalog?.platform.enabled) return undefined;
    const controller = new AbortController();
    void refreshMarketplaceCatalogState(controller.signal).catch(() => undefined);
    return () => controller.abort();
  }, [managerOpen, pageVisible, catalog?.platform.enabled, refreshMarketplaceCatalogState]);

  const registries = useMemo(() => buildPluginRegistries(unifiedCommands), [unifiedCommands]);
  const error = errorCause === null ? null : errorMessage(errorCause);
  const notice = noticeMessage(noticeState);

  /**
   * Run an operation, report its own result, then refresh. A refresh that fails
   * after the operation worked publishes its own error; it does not turn a
   * completed operation into a failed one.
   */
  const withRefresh = useCallback(async (
    operation: () => Promise<void | PluginNoticeMessage>,
    success: PluginNoticeMessage,
  ) => {
    try {
      const notice = await operation();
      setNoticeState(notice ?? success);
    } catch (caught) {
      setNoticeState({ kind: "error", cause: caught });
      throw caught;
    }
    await refresh().catch(() => undefined);
  }, [refresh]);

  const invokeCommand = useCallback(async (id: string, input: Record<string, JsonValue> = {}) => {
    const unified = unifiedCommands.find((command) => command.id === id)?.unifiedTarget;
    if (!unified) throw new Error(t("plugin.host.operationFailed"));
    return invokeUnifiedCommand(unified, input);
  }, [unifiedCommands]);

  return useMemo<PluginPlatformRuntime>(() => ({
    view: {
      catalog,
      marketplaceCatalog,
      registries,
      loading,
      error,
      managementAvailable,
      managerOpen,
      paletteOpen,
      notice,
      marketIdentity: { exchange, interval, marketType, symbol },
    },
    actions: {
      refresh,
      openManager,
      closeManager,
      openPalette: () => setPaletteOpen(true),
      closePalette: () => setPaletteOpen(false),
      clearNotice: () => setNoticeState(null),
      invokeCommand,
      loadDetail: fetchPluginManagementDetail,
      loadMarketplaceStatus: fetchPluginMarketplaceStatus,
      refreshMarketplace: (marketplaceId) => withRefresh(
        async () => (await refreshPluginMarketplace(marketplaceId))
          ? { kind: "message", key: "unified.update.verifying" } : undefined,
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
    },
  }), [
    catalog,
    marketplaceCatalog,
    closeManager,
    error,
    exchange,
    interval,
    invokeCommand,
    loading,
    managementAvailable,
    managerOpen,
    marketType,
    notice,
    openManager,
    paletteOpen,
    refresh,
    registries,
    symbol,
    withRefresh,
  ]);
}
