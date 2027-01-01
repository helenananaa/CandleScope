import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import test from "node:test";

const source = await readFile(new URL("./preload.cjs", import.meta.url), "utf8");
function load(argv, endpoint, extraIpc = {}, platform = process.platform) {
  let bridge;
  vm.runInNewContext(source, {
    process: { argv, platform, env: { CANDLESCOPE_DESKTOP_BACKEND_PORT: "18080" } },
    require: () => ({ contextBridge: { exposeInMainWorld: (_name, value) => { bridge = value; } }, ipcRenderer: { sendSync(channel) {
      assert.equal(channel, "candlescope:desktop:backend-endpoint");
      return endpoint;
    }, ...extraIpc } }),
  });
  return bridge;
}
test("preload queries the host actual port even without renderer arguments", () => {
  assert.equal(load([], { port: 29123 }).apiBase, "http://127.0.0.1:29123/api/v1");
});
test("host endpoint overrides stale renderer arguments and inherited environment", () => {
  assert.equal(load(["--candlescope-backend-port=18080"], { port: 29124 }).apiBase,
    "http://127.0.0.1:29124/api/v1");
});
test("missing, rejected or invalid host endpoint cannot connect to another service", () => {
  for (const endpoint of [undefined, null, { ok: false, code: "DESKTOP_SENDER_REJECTED" },
    ...[0, 65536, NaN, 1.5, "18080"].map(port => ({ port }))]) {
    assert.throws(() => load(["--candlescope-backend-port=18080"], endpoint), /not configured/);
  }
});

test("extension diagnostics uses the readonly native IPC channel", async () => {
  const calls = [];
  const bridge = load(["--candlescope-backend-port=29123"], { port: 29123 }, { invoke: async (channel) => { calls.push(channel); return { active: [] }; } });
  assert.deepEqual(await bridge.getExtensionDiagnostics(), { active: [] });
  assert.deepEqual(calls, ["candlescope:desktop:extension-diagnostics"]);
});


test("portfolio export exposes only a run-id native download command", async () => {
  const calls = [];
  const bridge = load([], { port: 29123 }, { invoke: async (...args) => { calls.push(args); return { started: true }; } });
  assert.deepEqual(await bridge.downloadReplayPortfolio("run-a"), { started: true });
  assert.deepEqual(calls, [["candlescope:desktop:replay-portfolio-download", "run-a"]]);
});

test("report export forwards only a report kind and identifier to the trusted command", async () => {
  const calls = [];
  const bridge = load([], { port: 29123 }, { invoke: async (...args) => { calls.push(args); return { status: "cancelled" }; } });
  assert.deepEqual(await bridge.saveStrategyReport("CANDLESCOPE", "native_run", "ignored"), { status: "cancelled" });
  assert.deepEqual(calls, [["candlescope:desktop:strategy-report-save", "CANDLESCOPE", "native_run"]]);
});

test("workspace link registration uses its own native channel without a layout snapshot", async () => {
  const calls = [];
  const bridge = load([], { port: 29123 }, { invoke: async (...args) => { calls.push(args); return { ok: true, windowId: "window-2" }; } });
  assert.deepEqual(await bridge.workspaceBusRegisterLinks(), { ok: true, windowId: "window-2" });
  assert.deepEqual(calls, [["candlescope:workspace-bus:register-links"]]);
});

test("Pine transport is delivered from the host endpoint for each window", () => {
  assert.equal(load([], { port: 29123, pineChartTransport: "snapshot" }).pineChartTransport, "snapshot");
  assert.equal(load([], { port: 29124, pineChartTransport: "calculation" }).pineChartTransport, "calculation");
});
test("only Windows renderers reserve space for overlay controls", () => {
  for (const platform of ["win32", "darwin", "linux"]) {
    assert.equal(load([], { port: 29125 }, {}, platform).integratedTitleBar, platform === "win32");
  }
});
test("the update bridge is opt-in from the host and only forwards commands and a version", async () => {
  assert.equal(load(["--installed-updater"], { port: 29123 }).updateCommand, undefined);
  const calls = [];
  const listeners = new Map();
  const bridge = load([], { port: 29123, installedUpdater: true, installedVersion: "1.2.2" }, {
    invoke: async (...args) => { calls.push(args); return { phase: "available" }; },
    on: (channel, handler) => listeners.set(channel, handler),
    removeListener: (channel, handler) => { if (listeners.get(channel) === handler) listeners.delete(channel); },
  });
  assert.equal(bridge.installedVersion, "1.2.2");
  await bridge.updateCommand("prepare", "1.3.0", "untrusted");
  assert.deepEqual(calls, [["candlescope:desktop:update", "prepare", "1.3.0"]]);
  const states = [];
  const off = bridge.onUpdateState(state => states.push(state));
  listeners.get("candlescope:desktop:update-state")({}, { phase: "ready" });
  assert.deepEqual(states, [{ phase: "ready" }]);
  off();
  assert.equal(listeners.size, 0);
});
test("app appearance is reported on its own channel", () => {
  const sent = [];
  const bridge = load([], { port: 29125 }, { send: (channel, payload) => sent.push([channel, payload]) });
  bridge.setAppearance({ background: "#ffffff" });
  assert.deepEqual(sent, [["candlescope:desktop:appearance", { background: "#ffffff" }]]);
});

test("backend state starts from the host endpoint and follows host events", async () => {
  const invoked = [];
  const listeners = new Map();
  const initial = { phase: "running", generation: 1, attempt: 0, maxAttempts: 3, retryAt: null, error: null, exit: null };
  const bridge = load([], { port: 29126, backendStatus: initial }, {
    invoke: async (...args) => { invoked.push(args); return { ...initial, phase: "failed" }; },
    on: (channel, handler) => listeners.set(channel, handler),
    removeListener: (channel, handler) => { if (listeners.get(channel) === handler) listeners.delete(channel); },
  });
  assert.deepEqual(bridge.backendStatus, initial);
  assert.equal(load([], { port: 29126 }).backendStatus, null);

  const seen = [];
  const unsubscribe = bridge.onBackendStatus((status) => seen.push(status));
  listeners.get("candlescope:desktop:backend-status")({}, { phase: "restarting", attempt: 1 });
  assert.deepEqual(seen, [{ phase: "restarting", attempt: 1 }]);
  unsubscribe();
  assert.equal(listeners.has("candlescope:desktop:backend-status"), false);

  assert.equal((await bridge.getBackendStatus()).phase, "failed");
  await bridge.restartBackend();
  assert.deepEqual(invoked, [["candlescope:desktop:backend-status:get"], ["candlescope:desktop:backend-restart"]]);
});

test("the capture guard reports a boolean on its own channel and returns the host reply", async () => {
  const calls = [];
  const bridge = load([], { port: 29126 }, { invoke: async (...args) => { calls.push(args); return { ok: true }; } });
  assert.deepEqual(await bridge.reportControlCaptureGuard(true), { ok: true });
  await bridge.reportControlCaptureGuard("yes");
  assert.deepEqual(calls, [["candlescope:control:capture-guard", true], ["candlescope:control:capture-guard", false]]);
});
