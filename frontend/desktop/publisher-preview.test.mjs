import assert from "node:assert/strict";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { canOpenPreview, configurePublisherPreview, openPreview, previewEnvironment } from "./publisher-preview.mjs";
import { EventEmitter } from "node:events";

test("ordinary launches keep their exact existing environments", () => {
  const env = { CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT: "installed", CANDLE_DATA_DIR: "production" };
  const before = { ...env };
  assert.equal(configurePublisherPreview(env), false);
  assert.deepEqual(env, before);
});

test("the explicit desktop switch creates and reopens one clean profile without an SDK", async (t) => {
  const parent = await mkdtemp(path.join(tmpdir(), "new-publisher-"));
  t.after(() => rm(parent, { recursive: true, force: true }));
  const root = path.join(parent, "CandleScope Publisher Preview");
  const env = {};
  assert.ok(configurePublisherPreview(env, root));
  assert.equal(env.CANDLESCOPE_PLUGIN_PREVIEW_ROOT, root);
  assert.equal(env.CANDLESCOPE_DESKTOP_UI_PORT, "0");
  const again = {};
  assert.ok(configurePublisherPreview(again, root));
  assert.deepEqual(again, env);
  const custom = { CANDLESCOPE_DESKTOP_UI_PORT: "18088" };
  configurePublisherPreview(custom, root);
  assert.equal(custom.CANDLESCOPE_DESKTOP_UI_PORT, "18088");
  assert.throws(() => configurePublisherPreview({}, parent));
});

test("the preview requires a fresh marker and switches all storage roots together", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "publisher-preview-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const base = { CANDLESCOPE_PLUGIN_PREVIEW_ROOT: root, KLINES_DB_PATH: "production.db",
    CANDLE_DATA_DIR: "production", CANDLESCOPE_DESKTOP_USER_DATA: "normal",
    CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT: "installed" };
  const env = { ...base };
  assert.throws(() => configurePublisherPreview(env));
  const marker = path.join(root, ".candlescope-publisher-preview");
  await writeFile(marker, "candlescope.publisher-preview/1");
  assert.throws(() => configurePublisherPreview(env));
  assert.deepEqual(env, base);
  for (const dir of ["desktop", "data", "platform"]) await mkdir(path.join(root, dir));
  for (const override of ["CANDLESCOPE_PLUGIN_DEVELOPMENT", "CANDLESCOPE_DESKTOP_SKIP_SIDECAR",
    "CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON"]) {
    assert.throws(() => configurePublisherPreview({ ...base, [override]: "1" }));
  }
  assert.equal(configurePublisherPreview(env), true);
  assert.equal(env.CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT, path.join(root, "platform"));
  assert.equal(env.CANDLESCOPE_DESKTOP_USER_DATA, path.join(root, "desktop"));
  for (const name of ["KLINES_DB_PATH", "BACKTEST_DB_PATH", "CANDLESCOPE_LOCAL_DATA_DIR"]) {
    assert.equal(path.dirname(env[name]), path.join(root, "data"));
  }
  assert.equal(env.CANDLE_DATA_DIR, path.join(root, "data"));
  await writeFile(marker, "candlescope.publisher-preview/2");
  assert.throws(() => configurePublisherPreview(env));
});

test("only a packaged Windows desktop can open the isolated profile without inheriting authorizations", async t => {
  const flags = { packaged: true, env: {}, preview: false, platform: "win32", arch: "x64" };
  assert.equal(canOpenPreview(flags), true);
  for (const changes of [{ preview: true }, { arch: "arm64" }, { packaged: false }, { platform: "darwin" },
    { env: { CANDLESCOPE_PYTHON: "test.exe" } }, { env: { CANDLESCOPE_EXTENSIONS_SAFE_MODE: "1" } },
    { env: { CANDLESCOPE_DESKTOP_URL: "http://localhost" } }, { env: { CANDLESCOPE_PLUGIN_DEVELOPMENT: "1" } }])
    assert.equal(canOpenPreview({ ...flags, ...changes }), false);
  const root = await mkdtemp(path.join(tmpdir(), "preview-open-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const userData = path.join(root, "normal");
  await mkdir(userData);
  const app = path.join(root, "CandleScope.exe");
  const passed = [];
  const launch = (...args) => {
    passed.push(args);
    const child = new EventEmitter();
    child.unref = () => {};
    queueMicrotask(() => child.emit("spawn"));
    return child;
  };
  const supplied = { CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT: path.join(userData, "plugins"), APP_API_KEY: "private",
    CANDLESCOPE_DESKTOP_PLUGIN_CSRF: "private", KLINES_DB_PATH: path.join(userData, "db"), CANDLE_DATA_DIR: userData,
    CANDLESCOPE_DESKTOP_USER_DATA: userData, CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS: "private",
    PYTHONPATH: "private", NODE_OPTIONS: "private", ELECTRON_RUN_AS_NODE: "1", TEMP: root };
  assert.equal(await openPreview(app, userData, supplied, launch), true);
  const [[exe, args, options]] = passed;
  assert.equal(exe, app);
  assert.deepEqual(args, ["--publisher-preview"]);
  assert.equal(options.shell, false);
  assert.equal(options.env.CANDLESCOPE_DESKTOP_BACKEND_PORT, "0");
  assert.equal(options.env.CANDLESCOPE_DESKTOP_UI_PORT, "0");
  assert.equal(options.env.TEMP, root);
  assert.equal(options.env.CANDLESCOPE_PLUGIN_PREVIEW_ROOT, path.join(root, "CandleScope Publisher Preview"));
  assert.ok(!JSON.stringify(options.env).includes("private") && !options.env.ELECTRON_RUN_AS_NODE);
  assert.equal(path.dirname(options.env.KLINES_DB_PATH), options.env.CANDLE_DATA_DIR);
  assert.throws(() => previewEnvironment(userData, { CANDLE_DATA_DIR: options.env.CANDLE_DATA_DIR }));
  assert.throws(() => previewEnvironment(options.env.CANDLESCOPE_PLUGIN_PREVIEW_ROOT, {}));
  assert.deepEqual(previewEnvironment(userData, supplied), options.env);
  const fail = () => {
    const child = new EventEmitter();
    queueMicrotask(() => child.emit("error", new Error("start failed")));
    return child;
  };
  await assert.rejects(openPreview(app, userData, supplied, fail), /start failed/);
});
