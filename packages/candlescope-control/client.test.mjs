import assert from "node:assert/strict";
import test from "node:test";
import { EventEmitter } from "node:events";
import { mkdir, mkdtemp, rm, utimes, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import path from "node:path";
import os from "node:os";
import { DesktopControlService } from "../../frontend/desktop/control-service.mjs";
import { DESKTOP_IPC } from "../../frontend/desktop/ipc-contract.mjs";
import { ControlClient, connectionCandidates } from "./client.mjs";

const macBase = "/Users/me/Library/Application Support";
const installedMac = path.posix.join(macBase, "CandleScope Replay", "control", "connection.json");
const developmentMac = path.posix.join(macBase, "CandleScope", "control", "connection.json");
const missing = () => undefined;

test("without a running profile the installed app's connection file is the one tried", () => {
  assert.deepEqual(connectionCandidates({ platform: "darwin", env: {}, home: "/Users/me", modifiedAt: missing }), [installedMac]);
  assert.deepEqual(connectionCandidates({ platform: "win32", env: { APPDATA: "C:\\Users\\me\\AppData\\Roaming" }, home: "C:\\Users\\me", modifiedAt: missing }),
    ["C:\\Users\\me\\AppData\\Roaming\\CandleScope Replay\\control\\connection.json"]);
  assert.deepEqual(connectionCandidates({ platform: "linux", env: { XDG_CONFIG_HOME: "/xdg" }, home: "/home/me", modifiedAt: missing }),
    ["/xdg/CandleScope Replay/control/connection.json"]);
  assert.deepEqual(connectionCandidates({ platform: "linux", env: {}, home: "/home/me", modifiedAt: missing }),
    ["/home/me/.config/CandleScope Replay/control/connection.json"]);
});

test("existing profile connection files are tried newest first", () => {
  assert.deepEqual(connectionCandidates({ platform: "darwin", env: {}, home: "/Users/me",
    modifiedAt: (file) => file === developmentMac ? 1 : undefined }), [developmentMac]);
  assert.deepEqual(connectionCandidates({ platform: "darwin", env: {}, home: "/Users/me",
    modifiedAt: (file) => file === developmentMac ? 20 : 10 }), [developmentMac, installedMac]);
  assert.deepEqual(connectionCandidates({ platform: "darwin", env: {}, home: "/Users/me",
    modifiedAt: (file) => file === developmentMac ? 10 : 20 }), [installedMac, developmentMac]);
  assert.deepEqual(connectionCandidates({ platform: "win32", env: { APPDATA: "C:\\Roaming" }, home: "C:\\Users\\me",
    modifiedAt: (file) => file === "C:\\Roaming\\CandleScope\\control\\connection.json" ? 1 : undefined }),
  ["C:\\Roaming\\CandleScope\\control\\connection.json"]);
});

test("explicit connection file and desktop profile overrides are the only file tried", () => {
  const unexpected = () => assert.fail("profile discovery must not run");
  assert.deepEqual(connectionCandidates({ platform: "darwin", env: { CANDLESCOPE_CONTROL_FILE: "/tmp/c.json", CANDLESCOPE_DESKTOP_USER_DATA: "/p" },
    home: "/Users/me", modifiedAt: unexpected }), ["/tmp/c.json"]);
  assert.deepEqual(connectionCandidates({ platform: "darwin", env: { CANDLESCOPE_DESKTOP_USER_DATA: "/qa/profile" }, home: "/Users/me", modifiedAt: unexpected }),
    ["/qa/profile/control/connection.json"]);
  assert.deepEqual(connectionCandidates({ platform: "win32", env: { CANDLESCOPE_DESKTOP_USER_DATA: "D:\\qa\\profile" }, home: "C:\\Users\\me", modifiedAt: unexpected }),
    ["D:\\qa\\profile\\control\\connection.json"]);
});

test("Windows without APPDATA asks for an explicit connection file", () => {
  assert.throws(() => connectionCandidates({ platform: "win32", env: {}, home: "C:\\Users\\me", modifiedAt: missing }), /--connection/);
});

async function closedPort() {
  const server = createServer();
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

/** A descriptor left behind by an app that is no longer running. */
async function writeStaleDescriptor(directory, port, mtime) {
  await mkdir(directory, { recursive: true });
  const file = path.join(directory, "connection.json");
  await writeFile(file, JSON.stringify({ schema: "candlescope.control-connection/1", endpoint: `http://127.0.0.1:${port}`,
    token: "c".repeat(64), instanceId: "d".repeat(32) }));
  await utimes(file, mtime, mtime);
  return file;
}

async function profiles(t) {
  const root = await mkdtemp(path.join(os.tmpdir(), "candlescope-profiles-"));
  t.after(async () => { assert.ok(root.startsWith(path.join(os.tmpdir(), "candlescope-profiles-"))); await rm(root, { recursive: true, force: true }); });
  return { root, installed: path.join(root, "CandleScope Replay", "control"), development: path.join(root, "CandleScope", "control"),
    // The files above use the host's path separators, so discovery must do the same.
    discovery: process.platform === "win32"
      ? { platform: "win32", env: { APPDATA: root }, home: root }
      : { platform: "linux", env: { XDG_CONFIG_HOME: root }, home: root } };
}

test("a stale newer descriptor falls back to the running app's older one", async (t) => {
  const { installed, development, discovery } = await profiles(t);
  const window = new EventEmitter(); window.webContents = new EventEmitter(); window.isDestroyed = () => false;
  const desktop = new DesktopControlService({ channels: DESKTOP_IPC, edit: false,
    manager: { windows: new Map([["main-window", window]]), options: {}, windowIdForContents: () => "main-window" } });
  t.after(() => desktop.close());
  const live = await desktop.start(development);
  const hourAgo = new Date(Date.now() - 3_600_000);
  await utimes(live, hourAgo, hourAgo);
  const stale = await writeStaleDescriptor(installed, await closedPort(), new Date());

  const client = new ControlClient(undefined, discovery);
  assert.deepEqual(client.candidates, [stale, live]);
  const capabilities = await client.connect();
  assert.equal(capabilities.instanceId, desktop.instanceId);
  assert.equal(client.connectionFile, live);

  // An explicit file, from --connection or CANDLESCOPE_CONTROL_FILE, never falls back.
  await assert.rejects(new ControlClient(stale).connect(), (error) => error.cause?.code === "ECONNREFUSED");
  await assert.rejects(new ControlClient(undefined, { ...discovery, env: { ...discovery.env, CANDLESCOPE_CONTROL_FILE: stale } }).connect(),
    (error) => error.cause?.code === "ECONNREFUSED");
});

test("when no discovered descriptor answers, the app is reported offline without credentials", async (t) => {
  const { installed, development, discovery } = await profiles(t);
  const port = await closedPort();
  const older = await writeStaleDescriptor(development, port, new Date(Date.now() - 60_000));
  const newer = await writeStaleDescriptor(installed, port, new Date());
  const client = new ControlClient(undefined, discovery);
  await assert.rejects(client.connect(), (error) => error.code === "CONTROL_APP_OFFLINE"
    && error.message.indexOf(newer) < error.message.indexOf(older) && error.message.includes("ECONNREFUSED")
    && error.message.includes("Settings > AI MCP") && !error.message.includes("c".repeat(64)));
  assert.equal(client.connection, undefined);
});
