import { app, BrowserWindow, dialog, ipcMain, net, screen, shell } from "electron";
import { installation, installing, markHealthy, offerRecovery, reportLastUpdate, windowsSession } from "./update/windows.mjs";
import { existsSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { randomBytes } from "node:crypto";
import { saveStrategyReport } from "./strategy-report-export.mjs";
import { downloadReplayPortfolio } from "./replay-portfolio-download.mjs";
import { resolvePythonCommand } from "./python-runtime.mjs";
import { resolvePineChartTransport } from "./runtime-config.mjs";
import { configurePublisherPreview, canOpenPreview, openPreview } from "./publisher-preview.mjs";
import { practiceDecision } from "./practice-confirmation.mjs";
import { isTrustedAppUrl } from "./app-origin.mjs";
import { startProfileAssetServer } from "./profile-origin.mjs";

import { LocalMcpHost } from "./local-mcp-host.mjs";
import { ElectronWindowManager } from "./electron-window-manager.mjs";
import { AppWorkBudgetHub } from "./app-work-budget-hub.mjs";
import { DESKTOP_IPC, validateAppearancePayload, validateTopologyPayload } from "./ipc-contract.mjs";
import { createEvidenceSession } from "./evidence-harness-loader.mjs";
import { SidecarSupervisor } from "./sidecar-supervisor.mjs";
import { backendStatusPayload, relayBackendStatus, UNSUPERVISED_BACKEND_STATUS } from "./backend-status.mjs";
import { SeriesSnapshotHub } from "./series-snapshot-hub.mjs";
import { DesktopShellStateStore } from "./shell-state-store.mjs";
import { DesktopStrategyStorage } from "./strategy-storage.mjs";
import { WorkspaceBusConflictError, WorkspaceBusHub } from "./workspace-bus-hub.mjs";
import { UnifiedDesktopHost } from "./unified-entry-host.mjs";
import { WorkflowControlHost } from "./workflow-control-host.mjs";
import { trackControlWindowLifecycle } from "./control-window-lifecycle.mjs";

const disableUnifiedFlag = process.argv.find((argument) => argument.startsWith("--disable-unified-plugin="));
if (process.argv.includes("--extensions-safe-mode") || disableUnifiedFlag) {
  process.env.CANDLESCOPE_EXTENSIONS_SAFE_MODE = "1";
}

const desktopDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(desktopDir, "../..");
const runtimeRoot = app.isPackaged ? process.resourcesPath : repoRoot;
const backendRoot = path.join(runtimeRoot, "backend");
const publisherPreview = configurePublisherPreview(process.env, process.argv.includes("--publisher-preview")
  ? path.join(app.getPath("appData"), "CandleScope Publisher Preview") : null);
// Never inherit a decision credential or return it in the renderer bootstrap.
delete process.env.CANDLESCOPE_DESKTOP_EXERCISE_KEY;
const exerciseKey = publisherPreview && process.argv.includes("--practice-extensions")
  && app.isPackaged && process.platform === "win32" && process.arch === "x64"
  && !process.env.CANDLESCOPE_DESKTOP_URL && !process.env.CANDLESCOPE_PYTHON
  && process.env.CANDLESCOPE_EXTENSIONS_SAFE_MODE !== "1"
  ? randomBytes(32).toString("hex") : null;
app.setName("CandleScope");
// Keep this standalone replay distribution separate from development profiles
// whose database schema may have been advanced by a different checkout.
if (app.isPackaged) {
  app.setPath("userData", path.join(app.getPath("appData"), "CandleScope Replay"));
}
if (process.env.CANDLESCOPE_DESKTOP_USER_DATA) {
  app.setPath("userData", path.resolve(process.env.CANDLESCOPE_DESKTOP_USER_DATA));
}
app.setAppLogsPath(path.join(app.getPath("userData"), "logs"));
const pineChartTransport = resolvePineChartTransport(process.env.CANDLESCOPE_PINE_CHART_TRANSPORT);
const multiWindowEnabled = process.env.MULTI_WINDOW_ENABLED === "1"
  || process.env.VITE_MULTI_WINDOW_ENABLED === "1";
let appUrl = process.env.CANDLESCOPE_DESKTOP_URL || "http://127.0.0.1:15173/";
let assetServer = null;
const managementSession = {
  sessionToken: randomBytes(32).toString("base64url"),
  csrfToken: randomBytes(32).toString("base64url"),
};
let backendPort = Number(process.env.CANDLESCOPE_DESKTOP_BACKEND_PORT || 18080);
const evidenceSession = createEvidenceSession(process.env);
evidenceSession?.configureApp(app);
const gotSingleInstanceLock = app.requestSingleInstanceLock({ source: "desktop-shell" });
const updateConfig = installation(app);
let updates = null;
let rendererReady = false;
let bootComplete = false;
let acknowledged = false;

function acknowledgeUpdate() {
  if (acknowledged || !rendererReady || !bootComplete || !updateConfig) return;
  acknowledged = true;
  void markHealthy(updateConfig).catch(() => console.warn("Could not finalize desktop update backup"));
}

const localMcp = new LocalMcpHost();
const registeredControlContents = new WeakSet();
let manager = null;
let supervisor = null;
let shutdownComplete = false;
let shutdownPromise = null;
const strategyStorage = new DesktopStrategyStorage(path.join(app.getPath("userData"), "strategy-storage-v1.json"));
let unifiedPlugins = null;
let workflowControl = null;
const registeredWorkflowContents = new WeakSet();
const workflowScopes = ["observe", "workspace.edit", "app.edit", ...(process.argv.includes("--control-trust") ? ["app.trust"] : [])];
const workspaceBus = new WorkspaceBusHub();
const appWorkBudget = new AppWorkBudgetHub();
const seriesSnapshots = new SeriesSnapshotHub();
const registeredWorkspaceContents = new WeakSet();

function currentBackendStatus() {
  return supervisor ? backendStatusPayload(supervisor.status()) : UNSUPERVISED_BACKEND_STATUS;
}

function windowIdForSender(sender) {
  return manager?.windowIdForContents(sender) ?? null;
}

const trustedIpc = {
  handle(channel, handler) {
    ipcMain.handle(channel, (event, ...args) => {
      manager.assertTrustedSender(event);
      return handler(event, ...args);
    });
  },
  on(channel, handler) {
    ipcMain.on(channel, (event, ...args) => {
      try {
        manager.assertTrustedSender(event);
        handler(event, ...args);
      } catch { event.returnValue = { ok: false, code: "DESKTOP_SENDER_REJECTED" }; }
    });
  },
};

function registerWorkspaceSender(sender) {
  const windowId = windowIdForSender(sender);
  if (!windowId) throw new Error("WorkspaceBus sender is not a managed CandleScope window");
  if (!registeredWorkspaceContents.has(sender)) {
    registeredWorkspaceContents.add(sender);
    workspaceBus.register(windowId, (message) => {
      if (!sender.isDestroyed()) sender.send(DESKTOP_IPC.workspaceBusEvent, message);
    });
    sender.once("destroyed", () => {
      workspaceBus.disconnect(windowId);
      appWorkBudget.releaseWindow(windowId);
    });
  }
  return windowId;
}

function parseSidecarCommand() {
  const override = process.env.CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON;
  if (override) {
    const parsed = JSON.parse(override);
    if (!Array.isArray(parsed) || parsed.length < 1 || parsed.some((part) => typeof part !== "string")) {
      throw new TypeError("CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON must be a JSON string array");
    }
    return { command: parsed[0], args: parsed.slice(1) };
  }
  return {
    command: resolvePythonCommand({ runtimeRoot, packaged: app.isPackaged, override: process.env.CANDLESCOPE_PYTHON }),
    args: [
      "-m",
      "app.desktop_sidecar",
      "--host",
      "127.0.0.1",
      "--port",
      String(backendPort),
    ],
  };
}

function createSupervisor() {
  if (process.env.CANDLESCOPE_DESKTOP_SKIP_SIDECAR === "1") return null;
  const command = parseSidecarCommand();
  return new SidecarSupervisor({
    ...command,
    gracefulStdin: !process.env.CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON,
    dynamicPort: !process.env.CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON,
    cwd: backendRoot,
    env: {
      ...(app.isPackaged ? {
        PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1",
        CANDLESCOPE_MIHOMO: path.join(runtimeRoot, "python-runtime", "mihomo",
          process.platform === "win32" ? "mihomo.exe" : "mihomo"),
        CANDLESCOPE_BUNDLED_UNIFIED_PYTHON: path.join(runtimeRoot, "python-runtime", "plugins", "unified-python.json"),
        CANDLESCOPE_BUNDLED_UNIFIED_PINE: path.join(runtimeRoot, "python-runtime", "plugins", "unified-pine.json"),
        ...(process.platform === "win32" && existsSync(path.join(runtimeRoot, "plugin-node")) ? {
          CANDLESCOPE_BUNDLED_PLUGIN_NODE: path.join(runtimeRoot, "plugin-node", "node.exe"),
        } : {}),
        CANDLESCOPE_BUNDLED_INDICATOR_RUNTIME_ROUTES: path.join(runtimeRoot, "python-runtime", "plugins", "indicator-runtime-routes.json"),
      } : {}),
      CANDLESCOPE_PINE_CHART_TRANSPORT: pineChartTransport,
      CANDLE_HOST: "127.0.0.1",
      CANDLE_PORT: String(backendPort),
      CANDLE_DATA_DIR: process.env.CANDLE_DATA_DIR || path.join(app.getPath("userData"), "data"),
      CORS_ORIGINS: new URL(appUrl).origin,
      CANDLESCOPE_PLUGIN_PLATFORM_V2_MANAGEMENT_ORIGINS: new URL(appUrl).origin,
      CANDLESCOPE_DESKTOP_PLUGIN_SESSION: managementSession.sessionToken,
      CANDLESCOPE_DESKTOP_PLUGIN_CSRF: managementSession.csrfToken,
      ...(exerciseKey ? { CANDLESCOPE_DESKTOP_EXERCISE_KEY: exerciseKey } : {}),
      ...(disableUnifiedFlag ? {
        CANDLESCOPE_DISABLE_UNIFIED_PLUGIN: disableUnifiedFlag.slice("--disable-unified-plugin=".length),
      } : {}),
      PYTHONPATH: [
        // Resolve the SDK shipped with this host before any prepared runtime copy.
        path.join(runtimeRoot, "packages", "candlescope-plugin-sdk", "src"),
        path.join(runtimeRoot, "python-runtime", "site-packages"),
        process.env.PYTHONPATH,
      ].filter(Boolean).join(path.delimiter),
    },
    healthUrl: `http://127.0.0.1:${backendPort}/health`,
    healthTimeoutMs: Number(process.env.CANDLESCOPE_DESKTOP_SIDECAR_TIMEOUT_MS || 90_000),
    shutdownTimeoutMs: 15_000,
    logPath: path.join(app.getPath("logs"), "backend-sidecar.log"),
  });
}

async function boot() {
  await strategyStorage.load();
  if (app.isPackaged && !process.env.CANDLESCOPE_DESKTOP_URL) {
    assetServer = await startProfileAssetServer(path.join(app.getAppPath(), "dist"), {
      userData: app.getPath("userData"),
      port: Number(process.env.CANDLESCOPE_DESKTOP_UI_PORT || 18079),
    });
    appUrl = assetServer.appUrl;
  }
  if (!isTrustedAppUrl(appUrl, appUrl)) throw new Error("Desktop URL must be a loopback application page");
  supervisor = createSupervisor();
  await supervisor?.start();
  if (supervisor) backendPort = Number(new URL(supervisor.diagnostics().healthUrl).port);

  const store = new DesktopShellStateStore(path.join(app.getPath("userData"), "desktop-windows-v1.json"));
  const cached = await store.load();

  manager = new ElectronWindowManager({
    openExternal: (url) => shell.openExternal(url),
    BrowserWindow,
    screen,
    store,
    channels: DESKTOP_IPC,
    preloadPath: path.join(desktopDir, "preload.cjs"),
    // The window uses the compact transparent prism. Launchers use the white desktop tile.
    windowIcon: path.join(desktopDir, "..", app.isPackaged ? "dist" : "public", "brand", "candlescope-window.png"),
    backendPort,
    appUrl: evidenceSession?.instrumentAppUrl(appUrl) ?? new URL(appUrl).href,
    multiWindowEnabled,
    controlEnabled: true,
    controlScopes: workflowScopes,
  });
  // Pages keep their endpoint across a backend restart; they only need its state.
  if (supervisor) relayBackendStatus(supervisor, (status) => manager.sendAllPages(DESKTOP_IPC.backendStatus, status));

  workflowControl = new WorkflowControlHost({ manager, channels: DESKTOP_IPC,
    directory: path.join(app.getPath("userData"), "control"), executable: process.execPath,
    adapter: app.isPackaged ? path.join(process.resourcesPath, "control/cli.mjs") : path.join(repoRoot, "packages/candlescope-control/cli.mjs"),
    trust: process.argv.includes("--control-trust") });
  localMcp.workflow = workflowControl;
  trustedIpc.on(DESKTOP_IPC.controlReady, (event) => {
    const windowId = windowIdForSender(event.sender);
    const sender = event.sender;
    if (!registeredWorkflowContents.has(sender)) {
      registeredWorkflowContents.add(sender);
      trackControlWindowLifecycle(sender, () => workflowControl.disconnect(windowId));
    }
    workflowControl.ready(windowId);
  });
  trustedIpc.on(DESKTOP_IPC.controlResult, (event, payload) => {
    workflowControl.service?.acceptResult(windowIdForSender(event.sender), payload);
  });
  trustedIpc.handle(DESKTOP_IPC.controlCaptureGuard, (event, shown) => {
    workflowControl.captureGuard.report(windowIdForSender(event.sender), shown);
    return { ok: true };
  });
  trustedIpc.handle(DESKTOP_IPC.controlFile, (event, operation, input) => {
    if (!workflowControl.service) throw new Error("CONTROL_DISABLED");
    return workflowControl.service.fileCall(windowIdForSender(event.sender), operation, input);
  });

  await evidenceSession?.initialize({
    app, screen, manager, supervisor, backendPort, multiWindowEnabled,
    workspaceBus, appWorkBudget, seriesSnapshots, process,
  });

  trustedIpc.handle(DESKTOP_IPC.aiControlStatus, () => localMcp.status());
  trustedIpc.handle(DESKTOP_IPC.aiControlMode, (_event, mode, workflows = false) => localMcp.setMode(mode, workflows));
  trustedIpc.handle(DESKTOP_IPC.aiControlPublish, (event, views) => {
    const windowId = manager.assertTrustedSender(event);
    const sender = event.sender;
    if (!registeredControlContents.has(sender)) {
      registeredControlContents.add(sender);
      sender.on("did-start-navigation", (_event, _url, isInPlace, isMainFrame) => {
        if (isMainFrame && !isInPlace) localMcp.broker.remove(windowId);
      });
      sender.once("destroyed", () => localMcp.broker.remove(windowId));
    }
    if (!localMcp.broker.windows.has(windowId)) localMcp.broker.register(windowId, (value) => {
      if (sender.isDestroyed()) throw new Error("CONTROL_WINDOW_CLOSED");
      sender.send(DESKTOP_IPC.aiControlRequest, value);
    });
    localMcp.broker.publish(windowId, views);
    return { ok: true };
  });
  trustedIpc.on(DESKTOP_IPC.aiControlReply, (event, value) => {
    localMcp.broker.reply(manager.assertTrustedSender(event), value);
  });

  trustedIpc.on(DESKTOP_IPC.appearance, (event, payload) => {
    manager.setAppearance(event.sender, validateAppearancePayload(payload));
  });

  if (updateConfig && !evidenceSession) {
    updates = windowsSession(updateConfig, {
      app, dialog, net,
      publish: (state) => {
        const main = manager.windows.get("main-window");
        if (main && !main.isDestroyed()) main.webContents.send(DESKTOP_IPC.updateState, state);
      },
    });
    trustedIpc.handle(DESKTOP_IPC.updateCommand, (event, action, version) => {
      if (windowIdForSender(event.sender) !== "main-window") throw new Error("Only the main window can manage updates");
      if (action === "healthy") {
        rendererReady = true;
        acknowledgeUpdate();
        return updates.state;
      }
      return updates.command(action, version);
    });
  }
  const previewAvailable = sender => supervisor && windowIdForSender(sender) === "main-window"
    && canOpenPreview({ packaged: app.isPackaged, env: process.env, preview: publisherPreview });
  let lastPreview = -Infinity;
  trustedIpc.handle(DESKTOP_IPC.openPublisherPreview, async (event, ...args) => {
    const owner = BrowserWindow.fromWebContents(event.sender);
    if (args.length || !owner?.isVisible() || !owner.isFocused() || !previewAvailable(event.sender)
        || performance.now() - lastPreview < 3000) return false;
    lastPreview = performance.now();
    try {
      return await openPreview(process.execPath, app.getPath("userData"), process.env);
    } catch { return false; }
  });
  trustedIpc.on(DESKTOP_IPC.backendEndpoint, (event) => {
    event.returnValue = {
      port: backendPort, windowId: windowIdForSender(event.sender), controlScopes: workflowScopes, pineChartTransport,
      backendStatus: currentBackendStatus(),
      installedUpdater: Boolean(updates) && windowIdForSender(event.sender) === "main-window",
      installedVersion: updateConfig?.current,
      canOpenPublisherPreview: Boolean(previewAvailable(event.sender)), publisherPreview,
    };
  });
  trustedIpc.handle(DESKTOP_IPC.backendStatusGet, () => currentBackendStatus());
  trustedIpc.handle(DESKTOP_IPC.backendRestart, async () => {
    // The outcome reaches every page as a status event; a failure stays in that state.
    await supervisor?.restart().catch(() => {});
    return currentBackendStatus();
  });

  if (supervisor) {
    unifiedPlugins = new UnifiedDesktopHost({
      markerPath: path.join(app.getPath("userData"), "unified-desktop-loading.json"),
      context: { electron: { app, BrowserWindow, dialog, ipcMain, screen, shell }, host: { manager, workspaceBus, appWorkBudget, seriesSnapshots } },
      request: async (route, body) => {
        const response = await fetch(`http://127.0.0.1:${backendPort}/api/v2/plugins/manage/unified${route}`, {
          method: "POST", headers: { "Content-Type": "application/json", "X-CandleScope-Plugin-Session": managementSession.sessionToken,
            "X-CandleScope-CSRF": managementSession.csrfToken,
            Origin: new URL(appUrl).origin }, body: JSON.stringify(body), signal: AbortSignal.timeout(10000),
        });
        if (!response.ok) throw new Error(`Plugin lifecycle unavailable: ${response.status}`);
        return response.json();
      },
    });
    await unifiedPlugins.start();
  }
  trustedIpc.handle(DESKTOP_IPC.extensionDiagnostics, () => {
    const diagnostics = unifiedPlugins?.diagnostics();
    return {
      safeMode: Boolean(diagnostics?.safeMode) || process.env.CANDLESCOPE_EXTENSIONS_SAFE_MODE === "1",
      active: diagnostics?.active.map(({ identity }) => ({
        id: identity.pluginId, version: identity.version,
        digest: identity.packageSha256, generation: identity.generation,
      })) ?? [],
      errors: diagnostics?.errors ?? {},
    };
  });
  const practice = practiceDecision({
    key: exerciseKey, management: managementSession,
    endpoint: () => ({ port: backendPort, origin: new URL(appUrl).origin }),
    show: (options, owner) => dialog.showMessageBox(owner, options),
  });
  trustedIpc.handle(DESKTOP_IPC.practiceDecision, (event, ref) => {
    const owner = BrowserWindow.fromWebContents(event.sender);
    const url = event.sender.getURL();
    const frame = event.senderFrame;
    const current = () => Boolean(supervisor && owner && !owner.isDestroyed() && owner.isVisible()
      && !event.sender.isDestroyed() && event.sender.mainFrame === frame
      && event.sender.getURL() === url && windowIdForSender(event.sender));
    if (!current() || !owner.isFocused()) return { code: "PRACTICE_NATIVE_REQUIRED" };
    return practice(ref, current, owner);
  });
  trustedIpc.on(DESKTOP_IPC.managementSession, (event) => {
    event.returnValue = supervisor ? {
      apiBase: `http://127.0.0.1:${backendPort}/api/v2/plugins`,
      ...managementSession,
    } : null;
  });
  trustedIpc.on(DESKTOP_IPC.strategyStorageRead, (event, key) => {
    event.returnValue = strategyStorage.getItem(key);
  });
  trustedIpc.handle(DESKTOP_IPC.strategyStorageWrite, (_event, key, value) => strategyStorage.setItem(key, value));
  trustedIpc.handle(DESKTOP_IPC.strategyReportSave, (event, kind, id) =>
    saveStrategyReport({ owner: BrowserWindow.fromWebContents(event.sender), dialog, port: backendPort }, kind, id));
  trustedIpc.handle(DESKTOP_IPC.replayPortfolioDownload, (event, runId) => downloadReplayPortfolio(event.sender, backendPort, runId));
  trustedIpc.handle(DESKTOP_IPC.openAppPage, (_event, url) => manager.openAppPage(url));

  trustedIpc.handle(DESKTOP_IPC.bootstrap, (event) => {
    const windowId = manager.assertTrustedSender(event);
    const state = store.snapshot();
    return {
      mode: "native",
      multiWindowAvailable: true,
      multiWindowEnabled,
      windowId,
      workspaceId: state.workspaceId,
      shellRevision: state.shellRevision,
      displayCount: screen.getAllDisplays().length,
      sidecar: supervisor?.diagnostics() || { skipped: true },
      logsPath: app.getPath("logs"),
    };
  });
  trustedIpc.handle(DESKTOP_IPC.reconcile, async (_event, raw) => {
    const probeRejection = evidenceSession?.topologyRejection(store.snapshot().shellRevision);
    if (probeRejection) return probeRejection;
    try {
      const result = await manager.reconcile(validateTopologyPayload(raw));
      return { ok: true, ...result };
    } catch (error) {
      return {
        ok: false,
        code: error?.code || "DESKTOP_TOPOLOGY_REJECTED",
        message: error instanceof Error ? error.message : String(error),
        shellRevision: store.snapshot().shellRevision,
      };
    }
  });
  trustedIpc.handle(DESKTOP_IPC.workspaceBusRegisterLinks, (event) => ({
    ok: true, windowId: registerWorkspaceSender(event.sender),
  }));
  trustedIpc.handle(DESKTOP_IPC.workspaceBusConnect, (event, raw) => {
    try {
      const windowId = registerWorkspaceSender(event.sender);
      return workspaceBus.connect(windowId, raw?.snapshot ?? null);
    } catch (error) {
      return {
        ...workspaceBus.stateResult(),
        ok: false,
        code: error?.code || "WORKSPACE_BUS_CONNECT_REJECTED",
        message: String(error?.message || error),
      };
    }
  });
  trustedIpc.handle(DESKTOP_IPC.workspaceBusCommit, (event, raw) => {
    try {
      const windowId = registerWorkspaceSender(event.sender);
      return workspaceBus.commit(windowId, raw);
    } catch (error) {
      const state = workspaceBus.stateResult();
      return {
        ...state,
        ok: false,
        code: error?.code || "WORKSPACE_BUS_COMMIT_REJECTED",
        message: String(error?.message || error),
        conflict: error instanceof WorkspaceBusConflictError ? error.details : null,
      };
    }
  });
  trustedIpc.handle(DESKTOP_IPC.workspaceBusLink, (event, raw) => {
    try {
      const windowId = registerWorkspaceSender(event.sender);
      return workspaceBus.publishLink(windowId, raw);
    } catch (error) {
      return { ok: false, code: "WORKSPACE_LINK_REJECTED", message: String(error?.message || error) };
    }
  });
  trustedIpc.on(DESKTOP_IPC.workspaceBusWindow, (event, raw) => {
    try {
      workspaceBus.reportWindow(registerWorkspaceSender(event.sender), raw);
    } catch {
      // A destroyed or unmanaged sender has no remaining health authority.
    }
  });
  trustedIpc.handle(DESKTOP_IPC.appWorkAcquire, (event, raw) => {
    try {
      const windowId = registerWorkspaceSender(event.sender);
      return appWorkBudget.acquire({ ...raw, windowId });
    } catch {
      return { released: true };
    }
  });
  trustedIpc.on(DESKTOP_IPC.appWorkRelease, (_event, leaseId) => {
    if (typeof leaseId === "string") appWorkBudget.release(leaseId);
  });
  trustedIpc.handle(DESKTOP_IPC.appPreviewRequest, (event, raw) => {
    const windowId = registerWorkspaceSender(event.sender);
    return appWorkBudget.requestPreview({ ...raw, windowId });
  });
  trustedIpc.on(DESKTOP_IPC.appPreviewRelease, (event, raw) => {
    const windowId = windowIdForSender(event.sender);
    if (windowId) appWorkBudget.releasePreview({ ...raw, windowId });
  });
  trustedIpc.handle(DESKTOP_IPC.appBudgetDiagnostics, () => ({
    workspaceBus: workspaceBus.diagnostics(),
    appWork: appWorkBudget.diagnostics(),
    seriesSnapshots: seriesSnapshots.diagnostics(),
  }));
  trustedIpc.on(DESKTOP_IPC.seriesSnapshotRead, (event, rawKey) => {
    event.returnValue = windowIdForSender(event.sender)
      ? seriesSnapshots.read(rawKey)
      : { ok: false, code: "SERIES_SNAPSHOT_SENDER_UNMANAGED", rows: [] };
  });
  trustedIpc.on(DESKTOP_IPC.seriesSnapshotPublish, (event, raw) => {
    if (!windowIdForSender(event.sender)) return;
    try {
      seriesSnapshots.publish(raw);
    } catch {
      // The hub records bounded validation rejects; renderer state is never trusted.
    }
  });
  trustedIpc.handle(DESKTOP_IPC.seriesSnapshotDiagnostics, () => seriesSnapshots.diagnostics());

  screen.on("display-added", () => {
    evidenceSession?.noteDisplayEvent("added");
    manager.recoverOffscreenWindows();
  });
  screen.on("display-removed", () => {
    evidenceSession?.noteDisplayEvent("removed");
    manager.recoverOffscreenWindows();
  });
  screen.on("display-metrics-changed", () => {
    evidenceSession?.noteDisplayEvent("metricsChanged");
    manager.recoverOffscreenWindows();
  });

  if (evidenceSession) {
    await evidenceSession.run({ store, cached, manager });
    app.quit();
    return;
  }
  await manager.restoreCached(cached);
  bootComplete = true;
  acknowledgeUpdate();
  if (updates) void reportLastUpdate(updateConfig, dialog, app.getLocale().startsWith("zh")).catch(() => {});
}

if (!gotSingleInstanceLock || installing(app.getPath("userData"))) {
  app.quit();
} else {
  app.on("second-instance", () => {
    const window = manager?.windows.get("main-window") || manager?.windows.values().next().value;
    if (!window) return;
    if (window.isMinimized()) window.restore();
    window.show();
    window.focus();
  });
  app.whenReady().then(boot).catch(async (error) => {
    const logsPath = app.getPath("logs");
    try {
      await mkdir(logsPath, { recursive: true });
      await writeFile(
        path.join(logsPath, "desktop-startup-error.log"),
        `${new Date().toISOString()} ${error?.stack || error}\n`,
        { flag: "a" },
      );
    } catch (logError) {
      console.error("Could not save startup diagnostics", logError);
    }
    const chinese = app.getLocale().toLowerCase().startsWith("zh");
    if (updateConfig && !bootComplete && await offerRecovery(updateConfig, dialog, chinese).catch(() => false)) {
      supervisor?.beginQuit();
      await Promise.allSettled([localMcp.close(), unifiedPlugins?.stop(), supervisor?.stop(), assetServer?.close()]);
      app.exit(1);
      return;
    }
    const sidecarFailed = error?.code === "SIDECAR_STARTUP_FAILED";
    // The backend named its own cause (for example a data folder it refuses to use).
    const backendFailed = sidecarFailed && Boolean(error?.diagnostics?.backendFailure);
    const originFailed = error?.code === "DESKTOP_ORIGIN_UNAVAILABLE";
    dialog.showErrorBox(
      chinese ? "CandleScope 启动失败" : "CandleScope could not start",
      [
        originFailed
          ? (chinese ? `此配置使用的端口 ${error.port} 被占用。请关闭占用端口的其他应用后重试。配置与数据未被重置。` : `This profile's port ${error.port} is unavailable. Close the other application using it and try again. Your settings and data have not been reset.`)
          : backendFailed
          ? (chinese ? "本地后端在启动过程中停止，原因如下。" : "The local backend stopped while starting, for the reason below.")
          : sidecarFailed
          ? (chinese ? "本地后端未能启动。请检查 Python 运行环境及后端依赖是否完整。" : "The local backend could not start. Check that the Python runtime and backend dependencies are installed.")
          : (chinese ? "应用初始化失败，请查看启动日志以确定原因。" : "Application initialization failed. Check the startup log for details."),
        `${chinese ? "原因" : "Reason"}: ${error instanceof Error ? error.message : String(error)}`,
        chinese ? "日志目录：" : "Log directory:",
        logsPath,
        sidecarFailed ? "backend-sidecar.log / desktop-startup-error.log" : "desktop-startup-error.log",
      ].join("\n\n"),
    );
    await localMcp.close();
    supervisor?.beginQuit();
    await supervisor?.stop();
    await assetServer?.close();
    app.exit(1);
  });
}

app.on("before-quit", () => {
  // A backend that exits while the app quits is not restarted.
  supervisor?.beginQuit();
  manager?.approveQuit();
});

// Close renderer-owned streams before waiting for the backend to shut down.
app.on("will-quit", (event) => {
  if (shutdownComplete || (!supervisor && !assetServer && !localMcp.server)) return;
  event.preventDefault();
  supervisor?.beginQuit();
  shutdownPromise ??= (async () => {
    const stopped = [
      ...await Promise.allSettled([localMcp.close()]),
      ...await Promise.allSettled([unifiedPlugins?.stop()]),
      ...await Promise.allSettled([supervisor?.stop(), assetServer?.close(), strategyStorage.flush()]),
    ];
    const clean = stopped.every(result => result.status === "fulfilled" && result.value !== false);
    if (!clean) console.warn("One or more desktop services failed to stop");
    await updates?.shutdown(clean);
  })().catch(() => {
    dialog.showErrorBox("CandleScope", app.getLocale().startsWith("zh")
      ? "无法安全开始更新。已保留当前版本，请下次启动后重试。"
      : "The update could not start safely. The current version was kept. Try again after reopening.");
  }).finally(() => {
    shutdownComplete = true;
    app.quit();
  });
});
app.on("window-all-closed", () => app.quit());
