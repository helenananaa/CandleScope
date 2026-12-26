import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import test from "node:test";

import { ElectronWindowManager } from "./electron-window-manager.mjs";
import { compareAndSwapShellState, emptyShellState, normalizeShellState } from "./shell-state-store.mjs";

const display = {
  id: 1,
  label: "primary",
  internal: true,
  rotation: 0,
  scaleFactor: 1.5,
  bounds: { x: 0, y: 0, width: 1707, height: 1067 },
  workArea: { x: 0, y: 0, width: 1707, height: 1019 },
};

class FakeWindow extends EventEmitter {
  static created = [];

  constructor(options) {
    super();
    this.options = options;
    this.destroyed = false;
    this.visible = false;
    this.minimized = false;
    this.maximized = false;
    this.bounds = { x: options.x, y: options.y, width: options.width, height: options.height };
    this.sent = [];
    this.webContents = {
      on: () => {},
      setWindowOpenHandler: (handler) => { this.openHandler = handler; },
      send: (channel, payload) => this.sent.push({ channel, payload }),
    };
    FakeWindow.created.push(this);
  }

  async loadURL(url) {
    this.url = url;
    this.emit("ready-to-show");
  }

  isDestroyed() { return this.destroyed; }
  isFocused() { return false; }
  isVisible() { return this.visible; }
  isMinimized() { return this.minimized; }
  isMaximized() { return this.maximized; }
  show() { this.visible = true; }
  focus() { this.focused = true; }
  restore() { this.minimized = false; }
  hide() { this.visible = false; this.emit("hide"); }
  minimize() { this.minimized = true; this.emit("minimize"); }
  maximize() { this.maximized = true; }
  getBounds() { return { ...this.bounds }; }
  getNormalBounds() { return { ...this.bounds }; }
  setBounds(bounds) { this.bounds = { ...bounds }; }
  close() {
    const event = { prevented: false, preventDefault() { this.prevented = true; } };
    this.emit("close", event);
    if (event.prevented) return;
    this.destroyed = true;
    this.emit("closed");
  }
}

class MemoryStore {
  constructor(state) { this.state = normalizeShellState(state); }
  snapshot() { return structuredClone(this.state); }
  async compareAndSwap(expected, candidate) {
    this.state = compareAndSwapShellState(this.state, expected, candidate);
    return this.snapshot();
  }
}

function topology(revision, ids) {
  return {
    schemaVersion: "candlescope.desktop-shell-state/1",
    workspaceId: "workspace-default",
    workspaceRevision: revision,
    activeWindowId: "main-window",
    windows: Object.fromEntries(ids.map((id, index) => [id, {
      id,
      boundsDip: { x: index * 200, y: 0, width: 900, height: 700 },
      monitorFingerprint: null,
      dpiScale: 1.5,
      windowState: "normal",
    }])),
  };
}

function createManager(store, multiWindowEnabled = true, platform = process.platform) {
  FakeWindow.created = [];
  return new ElectronWindowManager({
    BrowserWindow: FakeWindow,
    platform,
    screen: {
      getAllDisplays: () => [display],
      getPrimaryDisplay: () => display,
      getDisplayMatching: () => display,
    },
    store,
    channels: { lifecycle: "lifecycle", placement: "placement", closeRequested: "close", researchReturn: "research-return" },
    preloadPath: "preload.cjs",
    windowIcon: "brand/candlescope-window.png",
    backendPort: 28081,
    appUrl: "http://127.0.0.1:15287/",
    multiWindowEnabled,
  });
}

test("cached four-window topology restores four native windows with scoped URLs", async () => {
  const state = topology(4, ["main-window", "window-2", "window-3", "window-4"]);
  const manager = createManager(new MemoryStore(state));
  await manager.restoreCached(state);
  assert.deepEqual(manager.diagnostics().windowIds, ["main-window", "window-2", "window-3", "window-4"]);
  assert.match(manager.windows.get("window-3").url, /windowId=window-3/);
  for (const [id, window] of manager.windows) {
    assert.equal(window.options.icon, "brand/candlescope-window.png");
    assert.deepEqual(window.options.webPreferences.additionalArguments, ["--candlescope-backend-port=28081", `--candlescope-window-id=${id}`]);
  }
  const appPage = await manager.openAppPage("http://127.0.0.1:15287/replay.html");
  assert.equal(manager.appWindows.get(appPage.windowId).options.icon, "brand/candlescope-window.png");
  assert.deepEqual([...manager.appWindows.values()][0].options.webPreferences.additionalArguments,
    ["--candlescope-backend-port=28081", `--candlescope-window-id=${appPage.windowId}`]);
});

test("desktop authority rejects unknown windows, subframes and external navigation", async () => {
  const manager = createManager(new MemoryStore(topology(0, ["main-window"])));
  await manager.restoreCached(manager.options.store.snapshot());
  const window = manager.windows.get("main-window");
  const sender = window.webContents;
  const frame = {};
  sender.mainFrame = frame;
  sender.getURL = () => window.url;
  assert.equal(manager.assertTrustedSender({ sender, senderFrame: frame }), "main-window");
  assert.throws(() => manager.assertTrustedSender({ sender, senderFrame: {} }));
  assert.throws(() => manager.assertTrustedSender({ sender: {}, senderFrame: frame }));
  sender.getURL = () => "https://attacker.example/";
  assert.throws(() => manager.assertTrustedSender({ sender, senderFrame: frame }));
  assert.deepEqual(window.openHandler({ url: "about:blank" }), { action: "deny" });
  assert.equal(manager.appWindows.size, 0);
  const created = await manager.openAppPage("/replay.html?run=one");
  assert.ok(manager.appWindows.has(created.windowId));
  const replay = manager.appWindows.get(created.windowId);
  replay.webContents.mainFrame = {};
  replay.webContents.getURL = () => replay.url;
  assert.equal(manager.assertTrustedSender({
    sender: replay.webContents, senderFrame: replay.webContents.mainFrame,
  }), created.windowId);
  assert.throws(() => manager.assertTrustedSender({
    sender: replay.webContents, senderFrame: {},
  }));
  assert.equal(new URL(manager.appWindows.get(created.windowId).url).searchParams.get("windowId"), created.windowId);
  assert.ok(manager.appWindows.get(created.windowId).options.webPreferences.additionalArguments.includes(`--candlescope-window-id=${created.windowId}`));
  assert.deepEqual(await manager.openAppPage("/"), { windowId: "main-window" });
  assert.equal(manager.appWindows.size, 1);
  assert.equal(window.focused, true);
});
test("research handoff reaches the existing live chart without replacing its page", async () => {
  const state = topology(0, ["main-window"]);
  const manager = createManager(new MemoryStore(state));
  await manager.restoreCached(state);
  const live = manager.windows.get("main-window");
  const currentUrl = live.url;
  await manager.openAppPage("/?research-version=validated-id");
  assert.equal(live.url, currentUrl);
  assert.deepEqual(live.sent.at(-1), {channel: "research-return", payload: "validated-id"});
  const sent = live.sent.length;
  await manager.openAppPage("/?research-version=../../invalid");
  assert.equal(live.sent.length, sent);
});
test("explicit control launch propagates to managed renderer preload", async () => {
  const state = topology(0, ["main-window"]);
  const manager = createManager(new MemoryStore(state)); manager.options.controlEnabled = true;
  await manager.restoreCached(state);
  assert.ok(manager.windows.get("main-window").options.webPreferences.additionalArguments.includes("--candlescope-control-enabled"));
});

test("flag-off restore opens only main-window without deleting cached secondary state", async () => {
  const state = topology(9, ["main-window", "window-2", "window-3"]);
  const store = new MemoryStore(state);
  const manager = createManager(store, false);
  await manager.restoreCached(state);
  assert.deepEqual(manager.diagnostics().windowIds, ["main-window"]);
  assert.deepEqual(Object.keys(store.snapshot().windows), ["main-window", "window-2", "window-3"]);
});

test("About support links open externally only from a trusted managed page", async () => {
  const manager = createManager(new MemoryStore(topology(0, ["main-window"])));
  const opened = [];
  manager.options.openExternal = async url => { opened.push(url); };
  await manager.restoreCached(manager.options.store.snapshot());
  const window = manager.windows.get("main-window");
  window.webContents.getURL = () => window.url;
  const url = "https://github.com/helenananaa/CandleScope/issues/new?body=environment";
  assert.deepEqual(window.openHandler({ url }), { action: "deny" });
  assert.deepEqual(opened, [url]);
  window.openHandler({ url: "https://attacker.example/" });
  window.webContents.getURL = () => "https://attacker.example/";
  window.openHandler({ url });
  assert.deepEqual(opened, [url]);
});

test("reconcile closes one approved native window without touching its peers", async () => {
  const current = topology(2, ["main-window", "window-2", "window-3"]);
  const store = new MemoryStore(current);
  const manager = createManager(store);
  await manager.restoreCached(current);
  const candidate = topology(3, ["main-window", "window-3"]);
  await manager.reconcile({
    ...candidate,
    expectedShellRevision: 2,
  });
  assert.deepEqual(manager.diagnostics().windowIds, ["main-window", "window-3"]);
  assert.equal(manager.windows.get("main-window").isDestroyed(), false);
  assert.equal(manager.windows.get("window-3").isDestroyed(), false);
});

test("first topology commit advances from the empty shell revision", async () => {
  const store = new MemoryStore(emptyShellState());
  const manager = createManager(store);
  const candidate = topology(0, ["main-window"]);
  const result = await manager.reconcile({ ...candidate, expectedShellRevision: -1 });
  assert.deepEqual(result, { shellRevision: 0, idempotent: false });
});

test("workspace switches compare independent shell versions and retain document versions", async () => {
  const current = topology(50, ["main-window", "window-2"]);
  const store = new MemoryStore(current);
  const manager = createManager(store);
  await manager.restoreCached(current);
  const next = { ...topology(0, ["main-window"]), workspaceId: "workspace-new" };
  assert.deepEqual(await manager.reconcile({ ...next, expectedShellRevision: 50 }), {
    shellRevision: 51, idempotent: false,
  });
  assert.equal(store.snapshot().workspaceRevision, 0);
  assert.deepEqual(manager.diagnostics().windowIds, ["main-window"]);
  assert.deepEqual(await manager.reconcile({ ...current, expectedShellRevision: 51 }), {
    shellRevision: 52, idempotent: false,
  });
  assert.equal(store.snapshot().workspaceRevision, 50);
  await assert.rejects(manager.reconcile({ ...next, expectedShellRevision: 50 }), /revision conflict/);
});

test("equal document versions in different workspaces are valid and same-workspace regressions fail", async () => {
  const store = new MemoryStore(topology(4, ["main-window"]));
  const manager = createManager(store);
  const next = { ...topology(4, ["main-window"]), workspaceId: "workspace-other" };
  assert.equal((await manager.reconcile({ ...next, expectedShellRevision: 4 })).shellRevision, 5);
  assert.equal((await manager.reconcile({ ...next, expectedShellRevision: 5 })).idempotent, true);
  await assert.rejects(manager.reconcile({ ...next, workspaceRevision: 3, expectedShellRevision: 5 }), /revision conflict/);
});

test("app appearance recolors the sending window and windows opened afterwards", async () => {
  const state = topology(1, ["main-window"]);
  const manager = createManager(new MemoryStore(state));
  await manager.restoreCached(state);
  const main = manager.windows.get("main-window");
  assert.equal(main.options.backgroundColor, "#0d0e10");
  const applied = [];
  main.setBackgroundColor = (color) => applied.push(color);
  manager.setAppearance(main.webContents, { background: "#ffffff" });
  assert.deepEqual(applied, ["#ffffff"]);
  await manager.openAppPage("http://127.0.0.1:15287/replay.html");
  assert.equal([...manager.appWindows.values()][0].options.backgroundColor, "#ffffff");
  manager.setAppearance({ unknown: true }, { background: "#0d0e10" });
  assert.deepEqual(applied, ["#ffffff"], "unknown senders change only the default for new windows");
});

test("Windows overlays native controls on every page and follows each window's theme", async () => {
  const state = topology(1, ["main-window", "window-2"]);
  const manager = createManager(new MemoryStore(state), true, "win32");
  await manager.restoreCached(state);
  const main = manager.windows.get("main-window");
  const dark = { height: 48, color: "#141518", symbolColor: "#e9eaec" };
  for (const window of manager.windows.values()) {
    assert.equal(window.options.titleBarStyle, "hidden");
    assert.equal(window.options.autoHideMenuBar, true);
    assert.deepEqual(window.options.titleBarOverlay, dark);
  }
  const light = { color: "#f7f7f8", symbolColor: "#17181b" };
  const applied = [];
  main.setBackgroundColor = () => {};
  main.setTitleBarOverlay = (overlay) => applied.push(overlay);
  manager.setAppearance(main.webContents, { background: "#ffffff", titleBar: light });
  assert.deepEqual(applied, [{ height: 48, ...light }]);
  manager.setAppearance(main.webContents, { background: "#ffffff", titleBar: { ...light, blurred: true } });
  assert.deepEqual(applied.at(-1), { height: 48, color: "#00000000", symbolColor: "#00000000" });
  const { windowId } = await manager.openAppPage("http://127.0.0.1:15287/strategy.html");
  const child = manager.appWindows.get(windowId);
  assert.equal(child.options.titleBarStyle, "hidden");
  assert.deepEqual(child.options.titleBarOverlay, { height: 48, ...light });
  assert.equal(child.options.autoHideMenuBar, true);
  manager.setAppearance(main.webContents, { background: "#0d0e10", titleBar: dark });
  assert.deepEqual(applied.at(-1), dark);
});

test("other platforms retain native title bars", async () => {
  const state = topology(1, ["main-window"]);
  for (const platform of ["darwin", "linux"]) {
    const manager = createManager(new MemoryStore(state), true, platform);
    await manager.restoreCached(state);
    const { options } = manager.windows.get("main-window");
    assert.equal(options.titleBarStyle, undefined);
    assert.equal(options.titleBarOverlay, undefined);
    assert.equal(options.autoHideMenuBar, undefined);
  }
});
