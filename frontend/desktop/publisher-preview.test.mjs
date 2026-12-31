import assert from "node:assert/strict";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { configurePublisherPreview } from "./publisher-preview.mjs";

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
