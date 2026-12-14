import { restoreWindowPlacement, snapshotDisplay } from "./window-placement.mjs";
import { DesktopTopologyRevisionConflictError } from "./shell-state-store.mjs";
import { isTrustedAppUrl } from "./app-origin.mjs";
import { isSupportLink } from "./support-links.mjs";

function sameJson(left, right) {
  return JSON.stringify(left) === JSON.stringify(right);
}

export class ElectronWindowManager {
  constructor(options) {
    this.options = options;
    this.windows = new Map();
    this.appWindows = new Map();
    this.nextAppWindow = 1;
    this.closingApproved = new Set();
    this.boundTimers = new Map();
    this.quitting = false;
    this.reopening = null;
    this.reconcileQueue = Promise.resolve();
    // Native fill shown before the page paints and while resizing; follows the app theme.
    this.backgroundColor = options.backgroundColor ?? "#0d0e10";
  }

  setAppearance(sender, background) {
    this.backgroundColor = background;
    const id = this.windowIdForContents(sender);
    const window = id ? this.windows.get(id) ?? this.appWindows.get(id) : null;
    if (window && !window.isDestroyed()) window.setBackgroundColor(background);
  }

  diagnostics() {
    return {
      windowCount: this.windows.size,
      windowIds: [...this.windows.keys()].sort(),
      displays: this.options.screen.getAllDisplays().map(snapshotDisplay),
      multiWindowEnabled: this.options.multiWindowEnabled,
    };
  }

  windowIdForContents(sender) {
    return [...this.windows, ...this.appWindows]
      .find(([, window]) => !window.isDestroyed() && window.webContents === sender)?.[0] ?? null;
  }

  assertTrustedSender(event) {
    const id = this.windowIdForContents(event.sender);
    if (!id || !event.senderFrame || event.senderFrame !== event.sender.mainFrame
      || !isTrustedAppUrl(event.sender.getURL(), this.options.appUrl)) {
      throw new Error("Desktop IPC requires a managed application main frame");
    }
    return id;
  }

  protectWindow(window) {
    window.webContents.setWindowOpenHandler(({ url }) => {
      if (isTrustedAppUrl(url, this.options.appUrl)) void this.openAppPage(url).catch(() => {});
      else if (isSupportLink(url) && isTrustedAppUrl(window.webContents.getURL(), this.options.appUrl)) {
        void this.options.openExternal?.(url).catch(() => {});
      }
      return { action: "deny" };
    });
    const protectNavigation = (event, url) => {
      if (!isTrustedAppUrl(url, this.options.appUrl)) {
        event.preventDefault();
      } else if ([...this.appWindows.values()].includes(window) && this.isLivePage(url)) {
        event.preventDefault();
        void this.openAppPage(url).catch(() => {});
      }
    };
    window.webContents.on("will-navigate", protectNavigation);
    window.webContents.on("will-redirect", protectNavigation);
    window.webContents.on("will-attach-webview", (event) => event.preventDefault());
  }

  isLivePage(value) {
    const path = new URL(value, this.options.appUrl).pathname;
    const base = new URL(".", this.options.appUrl).pathname;
    return path === base || path === `${base}index.html`;
  }

  async openAppPage(value) {
    const target = new URL(value, this.options.appUrl);
    if (!isTrustedAppUrl(target.href, this.options.appUrl)) throw new Error("Untrusted application page");
    if (this.isLivePage(target.href)) {
      if (this.quitting) throw new Error("Desktop is quitting");
      let live = this.windows.get("main-window");
      if (!live || live.isDestroyed() || this.reopening) {
        // A replay or research page can outlive the workspace. Share one
        // load, including any placement write queued by the close event.
        this.reopening ??= this.reconcileQueue.then(async () => {
          if (this.quitting) throw new Error("Desktop is quitting");
          const state = this.options.store.snapshot();
          return this.createWindow(state.workspaceId || "workspace-default",
            state.windows["main-window"] ?? { id: "main-window", windowState: "normal" });
        }).finally(() => { this.reopening = null; });
        live = await this.reopening;
      }
      if (this.quitting || live.isDestroyed()) throw new Error("Live workspace window is unavailable");
      if (live.isMinimized()) live.restore();
      live.show();
      live.focus();
      const researchReturnId = target.searchParams.get("research-version");
      if (researchReturnId && /^[\w-]{8,80}$/.test(researchReturnId)) {
        live.webContents.send(this.options.channels.researchReturn, researchReturnId);
      }
      return { windowId: this.windowIdForContents(live.webContents) };
    }
    const id = `app-window-${this.nextAppWindow++}`;
    target.searchParams.set("windowId", id);
    const window = new this.options.BrowserWindow({
      width: 1280, height: 850, show: false, title: "CandleScope", backgroundColor: this.backgroundColor,
      webPreferences: { preload: this.options.preloadPath, contextIsolation: true, nodeIntegration: false, sandbox: true, backgroundThrottling: false,
        additionalArguments: [`--candlescope-backend-port=${this.options.backendPort}`, `--candlescope-window-id=${id}`, ...(this.options.controlEnabled ? ["--candlescope-control-enabled", ...(this.options.controlScopes ? [`--candlescope-control-scopes=${this.options.controlScopes.join(",")}`] : [])] : [])] },
    });
    this.appWindows.set(id, window);
    this.protectWindow(window);
    window.once("ready-to-show", () => { if (!window.isDestroyed()) window.show(); });
    window.on("closed", () => this.appWindows.delete(id));
    try { await window.loadURL(target.href); } catch (error) { window.close(); throw error; }
    return { windowId: id };
  }

  sendAll(channel, payload) {
    for (const window of this.windows.values()) {
      if (!window.isDestroyed()) window.webContents.send(channel, payload);
    }
  }

  /** Like sendAll, but also reaches application pages (backtest, strategy, replay). */
  sendAllPages(channel, payload) {
    this.sendAll(channel, payload);
    for (const window of this.appWindows.values()) {
      if (!window.isDestroyed()) window.webContents.send(channel, payload);
    }
  }

  lifecycle(windowId, state) {
    const window = this.windows.get(windowId);
    if (!window || window.isDestroyed()) return;
    const display = this.options.screen.getDisplayMatching(window.getBounds());
    this.sendAll(this.options.channels.lifecycle, {
      windowId,
      state,
      focused: window.isFocused(),
      visible: window.isVisible(),
      minimized: window.isMinimized(),
      placement: {
        boundsDip: window.getNormalBounds(),
        monitorFingerprint: snapshotDisplay(display).fingerprint,
        dpiScale: display.scaleFactor,
        windowState: window.isMinimized() ? "minimized" : window.isMaximized() ? "maximized" : "normal",
      },
    });
  }

  schedulePlacement(windowId) {
    const window = this.windows.get(windowId);
    if (this.quitting || !window || window.isDestroyed() || window.isMinimized()) return;
    const previous = this.boundTimers.get(windowId);
    if (previous) clearTimeout(previous);
    const timer = setTimeout(() => this.flushPlacement(windowId), 150);
    this.boundTimers.set(windowId, timer);
  }

  flushPlacement(windowId) {
    if (!this.boundTimers.has(windowId)) return;
    clearTimeout(this.boundTimers.get(windowId));
    this.boundTimers.delete(windowId);
    const window = this.windows.get(windowId);
    if (!window || window.isDestroyed()) return;
    const display = this.options.screen.getDisplayMatching(window.getNormalBounds());
    const placement = {
      boundsDip: window.getNormalBounds(),
      monitorFingerprint: snapshotDisplay(display).fingerprint,
      dpiScale: display.scaleFactor,
      windowState: window.isMaximized() ? "maximized" : "normal",
    };
    if (!this.options.multiWindowEnabled && windowId === "main-window") {
      // Single-window builds never submit workspace topology from the renderer.
      // Update only native placement, preserving the document and hidden peers.
      this.reconcileQueue = this.reconcileQueue.then(async () => {
        const state = this.options.store.snapshot();
        state.windows[windowId] = { ...state.windows[windowId], id: windowId, ...placement };
        await this.options.store.compareAndSwap(state.shellRevision, state);
      }).catch(error => console.error("Could not save main window placement", error));
    }
    if (!this.quitting) this.sendAll(this.options.channels.placement, { windowId, ...placement });
  }

  async createWindow(workspaceId, saved) {
    const existing = this.windows.get(saved.id);
    if (existing && !existing.isDestroyed()) return existing;
    const displays = this.options.screen.getAllDisplays();
    const primary = this.options.screen.getPrimaryDisplay();
    const restored = restoreWindowPlacement(saved, displays, primary.id);
    const window = new this.options.BrowserWindow({
      ...restored.boundsDip,
      minWidth: 640,
      minHeight: 480,
      show: false,
      backgroundColor: this.backgroundColor,
      title: saved.id === "main-window" ? "CandleScope" : `CandleScope — ${saved.id}`,
      webPreferences: {
        preload: this.options.preloadPath,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        spellcheck: false,
        additionalArguments: [`--candlescope-backend-port=${this.options.backendPort}`, `--candlescope-window-id=${saved.id}`, ...(this.options.controlEnabled ? ["--candlescope-control-enabled", ...(this.options.controlScopes ? [`--candlescope-control-scopes=${this.options.controlScopes.join(",")}`] : [])] : [])],
        // Keep replay controller heartbeats alive behind other windows.
        backgroundThrottling: false,
      },
    });
    this.windows.set(saved.id, window);
    this.protectWindow(window);
    window.once("ready-to-show", () => {
      if (!window.isDestroyed()) window.show();
    });
    window.on("focus", () => this.lifecycle(saved.id, "focused"));
    window.on("blur", () => this.lifecycle(saved.id, "visible-secondary"));
    window.on("minimize", () => this.lifecycle(saved.id, "minimized"));
    window.on("restore", () => this.lifecycle(saved.id, "restored"));
    window.on("show", () => this.lifecycle(saved.id, "shown"));
    window.on("hide", () => this.lifecycle(saved.id, "hidden"));
    window.on("move", () => this.schedulePlacement(saved.id));
    window.on("resize", () => this.schedulePlacement(saved.id));
    window.on("maximize", () => this.schedulePlacement(saved.id));
    window.on("unmaximize", () => this.schedulePlacement(saved.id));
    window.on("close", (event) => {
      if (saved.id === "main-window") {
        this.flushPlacement(saved.id);
        return;
      }
      if (this.quitting || this.closingApproved.has(saved.id) || !this.windows.has("main-window")) return;
      event.preventDefault();
      this.sendAll(this.options.channels.closeRequested, { windowId: saved.id });
    });
    window.on("closed", () => {
      this.windows.delete(saved.id);
      this.closingApproved.delete(saved.id);
    });
    const target = new URL(this.options.appUrl);
    target.searchParams.set("workspaceId", workspaceId);
    target.searchParams.set("windowId", saved.id);
    try {
      await window.loadURL(target.href);
    } catch (error) {
      this.closingApproved.add(saved.id);
      window.close();
      throw error;
    }
    if (saved.windowState === "maximized") window.maximize();
    else if (saved.windowState === "minimized") window.minimize();
    return window;
  }

  async restoreCached(state) {
    const requested = this.options.multiWindowEnabled
      ? Object.values(state.windows)
      : [state.windows["main-window"]].filter(Boolean);
    const fallback = requested.length > 0 ? requested : [{
      id: "main-window",
      boundsDip: null,
      monitorFingerprint: null,
      dpiScale: null,
      windowState: "normal",
    }];
    for (const saved of fallback.slice(0, 4)) {
      await this.createWindow(state.workspaceId || "workspace-default", saved);
    }
  }

  reconcile(payload) {
    const captured = structuredClone(payload);
    const operation = this.reconcileQueue.then(() => this.reconcileNow(captured));
    this.reconcileQueue = operation.catch(() => {});
    return operation;
  }

  async reconcileNow(payload) {
    const current = this.options.store.snapshot();
    const projectedWindows = this.options.multiWindowEnabled
      ? payload.windows
      : { "main-window": payload.windows["main-window"] || Object.values(payload.windows)[0] };
    const candidate = {
      schemaVersion: current.schemaVersion,
      workspaceId: payload.workspaceId,
      workspaceRevision: payload.workspaceRevision,
      shellRevision: current.shellRevision,
      activeWindowId: projectedWindows[payload.activeWindowId]
        ? payload.activeWindowId
        : "main-window",
      windows: projectedWindows,
    };
    if (current.workspaceId === candidate.workspaceId
      && current.workspaceRevision === candidate.workspaceRevision) {
      if (!sameJson(current, candidate)) {
        throw new DesktopTopologyRevisionConflictError(
          payload.expectedShellRevision,
          current.shellRevision,
        );
      }
      return { shellRevision: current.shellRevision, idempotent: true };
    }
    if (payload.expectedShellRevision !== current.shellRevision) {
      throw new DesktopTopologyRevisionConflictError(
        payload.expectedShellRevision,
        current.shellRevision,
      );
    }
    if (candidate.workspaceId === current.workspaceId
      && candidate.workspaceRevision < current.workspaceRevision) {
      throw new DesktopTopologyRevisionConflictError(
        candidate.workspaceRevision,
        current.workspaceRevision,
      );
    }
    const committed = await this.options.store.compareAndSwap(current.shellRevision, candidate);
    for (const saved of Object.values(projectedWindows)) {
      await this.createWindow(payload.workspaceId, saved);
    }
    for (const [windowId, window] of this.windows) {
      if (projectedWindows[windowId]) continue;
      this.closingApproved.add(windowId);
      window.close();
    }
    return { shellRevision: committed.shellRevision, idempotent: false };
  }

  recoverOffscreenWindows() {
    const displays = this.options.screen.getAllDisplays();
    const primary = this.options.screen.getPrimaryDisplay();
    const cached = this.options.store.snapshot();
    for (const [windowId, window] of this.windows) {
      if (window.isDestroyed()) continue;
      const saved = cached.windows[windowId] || {
        id: windowId,
        boundsDip: window.getNormalBounds(),
      };
      const restored = restoreWindowPlacement(saved, displays, primary.id);
      window.setBounds(restored.boundsDip, false);
      this.schedulePlacement(windowId);
    }
  }

  approveQuit() {
    this.quitting = true;
    this.flushPlacement("main-window");
    for (const timer of this.boundTimers.values()) clearTimeout(timer);
    this.boundTimers.clear();
  }
}
