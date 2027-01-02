export const DESKTOP_IPC = Object.freeze({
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
});

function appearanceColor(value) {
  if (typeof value !== "string" || !/^#[0-9a-f]{6}$/i.test(value)) {
    throw new TypeError("Desktop appearance requires a #rrggbb color");
  }
  return value.toLowerCase();
}

export function validateAppearancePayload(value) {
  const background = appearanceColor(value?.background);
  if (value.titleBar === undefined) return { background };
  return { background, titleBar: {
    color: appearanceColor(value.titleBar?.color),
    symbolColor: appearanceColor(value.titleBar?.symbolColor),
    ...(value.titleBar.blurred === true ? { blurred: true } : {}),
  } };
}

const ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;

function validId(value) {
  return typeof value === "string" && ID_PATTERN.test(value);
}

function validBounds(value) {
  return Boolean(value)
    && [value.x, value.y, value.width, value.height].every(Number.isFinite)
    && value.width > 0
    && value.height > 0;
}

export function validateTopologyPayload(value) {
  if (!value || typeof value !== "object") throw new TypeError("Desktop topology must be an object");
  if (!validId(value.workspaceId)) throw new TypeError("Desktop topology workspaceId is invalid");
  if (!Number.isSafeInteger(value.workspaceRevision) || value.workspaceRevision < 0) {
    throw new TypeError("Desktop topology workspaceRevision is invalid");
  }
  if (!Number.isSafeInteger(value.expectedShellRevision) || value.expectedShellRevision < -1) {
    throw new TypeError("Desktop topology expectedShellRevision is invalid");
  }
  if (!validId(value.activeWindowId)) throw new TypeError("Desktop topology activeWindowId is invalid");
  const windows = value.windows;
  if (!windows || typeof windows !== "object" || Array.isArray(windows)) {
    throw new TypeError("Desktop topology windows must be a record");
  }
  const entries = Object.entries(windows);
  if (entries.length < 1 || entries.length > 4) throw new RangeError("Desktop topology must contain 1 to 4 windows");
  for (const [windowId, state] of entries) {
    if (!validId(windowId) || state?.id !== windowId) throw new TypeError("Desktop topology window identity is invalid");
    if (state.boundsDip !== null && !validBounds(state.boundsDip)) {
      throw new TypeError(`Desktop topology bounds are invalid for ${windowId}`);
    }
    if (!["normal", "maximized", "minimized"].includes(state.windowState)) {
      throw new TypeError(`Desktop topology state is invalid for ${windowId}`);
    }
  }
  if (!windows[value.activeWindowId]) throw new TypeError("Desktop topology activeWindowId is missing");
  return structuredClone(value);
}
