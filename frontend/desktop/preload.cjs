const { contextBridge, ipcRenderer } = require("electron");

const channels = {
  updateCommand: "candlescope:desktop:update",
  updateState: "candlescope:desktop:update-state",
  aiControlStatus: "candlescope:ai-control:status",
  aiControlMode: "candlescope:ai-control:mode",
  aiControlPublish: "candlescope:ai-control:publish",
  aiControlRequest: "candlescope:ai-control:request",
  aiControlReply: "candlescope:ai-control:reply",
  backendEndpoint: "candlescope:desktop:backend-endpoint",
  backendStatus: "candlescope:desktop:backend-status",
  backendStatusGet: "candlescope:desktop:backend-status:get",
  backendRestart: "candlescope:desktop:backend-restart",
  replayPortfolioDownload: "candlescope:desktop:replay-portfolio-download",
  strategyReportSave: "candlescope:desktop:strategy-report-save",
  strategyStorageRead: "candlescope:strategy-storage:read",
  strategyStorageWrite: "candlescope:strategy-storage:write",
  controlRequest: "candlescope:control:request",
  controlResult: "candlescope:control:result",
  controlReady: "candlescope:control:ready",
  controlFile: "candlescope:control:file",
  controlCaptureGuard: "candlescope:control:capture-guard",
  managementSession: "candlescope:desktop:management-session",
  openPublisherPreview: "candlescope:desktop:open-publisher-preview",
  practiceDecision: "candlescope:desktop:practice-decision",
  extensionDiagnostics: "candlescope:desktop:extension-diagnostics",
  openAppPage: "candlescope:desktop:open-app-page",
  researchReturn: "candlescope:desktop:research-return",
  bootstrap: "candlescope:desktop:bootstrap",
  reconcile: "candlescope:desktop:reconcile",
  lifecycle: "candlescope:desktop:lifecycle",
  closeRequested: "candlescope:desktop:close-requested",
  placement: "candlescope:desktop:placement",
  workspaceBusEvent: "candlescope:workspace-bus:event",
  workspaceBusConnect: "candlescope:workspace-bus:connect",
  workspaceBusRegisterLinks: "candlescope:workspace-bus:register-links",
  workspaceBusCommit: "candlescope:workspace-bus:commit",
  workspaceBusLink: "candlescope:workspace-bus:link",
  workspaceBusWindow: "candlescope:workspace-bus:window",
  appWorkAcquire: "candlescope:app-work:acquire",
  appWorkRelease: "candlescope:app-work:release",
  appPreviewRequest: "candlescope:app-preview:request",
  appPreviewRelease: "candlescope:app-preview:release",
  appBudgetDiagnostics: "candlescope:app-budget:diagnostics",
  seriesSnapshotRead: "candlescope:series-snapshot:read",
  seriesSnapshotPublish: "candlescope:series-snapshot:publish",
  seriesSnapshotDiagnostics: "candlescope:series-snapshot:diagnostics",
  appearance: "candlescope:desktop:appearance",
};

function subscribe(channel, listener) {
  if (typeof listener !== "function") throw new TypeError("Desktop listener must be a function");
  const handler = (_event, payload) => listener(payload);
  ipcRenderer.on(channel, handler);
  return () => ipcRenderer.removeListener(channel, handler);
}

// Query the host for every document, including newly opened application windows.
// Renderer command-line arguments are not a reliable per-window bootstrap channel.
const endpoint = ipcRenderer.sendSync(channels.backendEndpoint);
const backendPort = endpoint?.port;
if (!Number.isInteger(backendPort) || backendPort < 1 || backendPort > 65535) {
  throw new Error("Desktop backend endpoint was not configured by the host");
}

contextBridge.exposeInMainWorld("candlescopeDesktop", Object.freeze({
  ...(endpoint.installedUpdater ? {
    installedVersion: endpoint.installedVersion,
    updateCommand: (action, version) => ipcRenderer.invoke(channels.updateCommand, action, version),
    onUpdateState: (listener) => subscribe(channels.updateState, listener),
  } : {}),
  strategyStorage: Object.freeze({
    getItem: (key) => ipcRenderer.sendSync(channels.strategyStorageRead, key),
    setItem: (key, value) => ipcRenderer.invoke(channels.strategyStorageWrite, key, value),
  }),
  // Registration is available while off; the host service owns every access grant.
  controlEnabled: true,
  controlScopes: Object.freeze(endpoint.controlScopes ?? ["observe", "workspace.edit", "app.edit"]),
  controlWindowId: endpoint.windowId,
  onControlRequest: (listener) => subscribe(channels.controlRequest, listener),
  sendControlResult: (payload) => ipcRenderer.send(channels.controlResult, payload),
  controlReady: () => ipcRenderer.send(channels.controlReady),
  controlFile: (operation, input) => ipcRenderer.invoke(channels.controlFile, operation, input),
  // Resolves once window captures are refused; render a secret only after that.
  reportControlCaptureGuard: (shown) => ipcRenderer.invoke(channels.controlCaptureGuard, shown === true),
  apiBase: `http://127.0.0.1:${backendPort}/api/v1`,
  // The endpoint survives backend restarts; its state arrives as events.
  backendStatus: endpoint.backendStatus ?? null,
  getBackendStatus: () => ipcRenderer.invoke(channels.backendStatusGet),
  onBackendStatus: (listener) => subscribe(channels.backendStatus, listener),
  restartBackend: () => ipcRenderer.invoke(channels.backendRestart),
  pineChartTransport: endpoint.pineChartTransport,
  aiControlStatus: () => ipcRenderer.invoke(channels.aiControlStatus),
  aiControlSetMode: (mode, workflows = false) => ipcRenderer.invoke(channels.aiControlMode, mode, workflows),
  aiControlPublish: (views) => ipcRenderer.invoke(channels.aiControlPublish, views),
  onAiControlRequest: (listener) => subscribe(channels.aiControlRequest, listener),
  aiControlReply: (value) => ipcRenderer.send(channels.aiControlReply, value),
  saveStrategyReport: (kind, id) => ipcRenderer.invoke(channels.strategyReportSave, kind, id),
  downloadReplayPortfolio: (runId) => ipcRenderer.invoke(channels.replayPortfolioDownload, runId),
  getBootstrap: () => ipcRenderer.invoke(channels.bootstrap),
  getPluginManagementSession: () => ipcRenderer.sendSync(channels.managementSession),
  ...(endpoint.canOpenPublisherPreview === true ? {
    openPublisherPreview: () => navigator.userActivation?.isActive
      ? ipcRenderer.invoke(channels.openPublisherPreview) : Promise.resolve(false),
  } : {}),
  publisherPreview: endpoint.publisherPreview === true,
  confirmPractice: (reference) => ipcRenderer.invoke(channels.practiceDecision, reference),
  getExtensionDiagnostics: () => ipcRenderer.invoke(channels.extensionDiagnostics),
  openAppPage: (url) => ipcRenderer.invoke(channels.openAppPage, url),
  onResearchReturn: (listener) => subscribe(channels.researchReturn, listener),
  reconcileWorkspace: (payload) => ipcRenderer.invoke(channels.reconcile, payload),
  onLifecycle: (listener) => subscribe(channels.lifecycle, listener),
  onCloseRequested: (listener) => subscribe(channels.closeRequested, listener),
  onPlacement: (listener) => subscribe(channels.placement, listener),
  workspaceBusConnect: (payload) => ipcRenderer.invoke(channels.workspaceBusConnect, payload),
  workspaceBusRegisterLinks: () => ipcRenderer.invoke(channels.workspaceBusRegisterLinks),
  workspaceBusCommit: (payload) => ipcRenderer.invoke(channels.workspaceBusCommit, payload),
  workspaceBusPublishLink: (payload) => ipcRenderer.invoke(channels.workspaceBusLink, payload),
  workspaceBusReportWindow: (payload) => ipcRenderer.send(channels.workspaceBusWindow, payload),
  onWorkspaceBusEvent: (listener) => subscribe(channels.workspaceBusEvent, listener),
  acquireAppWork: (payload) => ipcRenderer.invoke(channels.appWorkAcquire, payload),
  releaseAppWork: (leaseId) => ipcRenderer.send(channels.appWorkRelease, leaseId),
  requestAppPreview: (payload) => ipcRenderer.invoke(channels.appPreviewRequest, payload),
  releaseAppPreview: (payload) => ipcRenderer.send(channels.appPreviewRelease, payload),
  getAppBudgetDiagnostics: () => ipcRenderer.invoke(channels.appBudgetDiagnostics),
  readSeriesSnapshot: (key) => ipcRenderer.sendSync(channels.seriesSnapshotRead, key),
  publishSeriesSnapshot: (payload) => ipcRenderer.send(channels.seriesSnapshotPublish, payload),
  getSeriesSnapshotDiagnostics: () => ipcRenderer.invoke(channels.seriesSnapshotDiagnostics),
  integratedTitleBar: process.platform === "win32",
  setAppearance: (appearance) => ipcRenderer.send(channels.appearance, appearance),
}));
