import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const [executable, packagePath, driver, output, helloPackage] = process.argv.slice(2).map((value) => path.resolve(value));
const windows = process.platform === "win32";
// macOS has no isolated runtime for restricted sidecars (ADR-PLUGIN-001 P6, #819):
// there the product must refuse this package, and the refusal is the platform result.
const isolationRefusal = "restricted sidecar requires a qualified isolated runtime; unavailable";
const ahoId = "candlescope.aho-corasick";
const { _electron } = createRequire(import.meta.url)(driver);
const profile = path.join(output, "desktop-profile");
const digest = "sha256:" + createHash("sha256").update(await readFile(packagePath)).digest("hex");
const pythonSource = [
  'INDICATOR={"window":2,"outputs":[{"id":"main","type":"histogram"}]}',
  "def compute(bars, params):",
  ' return {"lines":{"main":[value*2 for value in bars["close"]]}}',
].join("\n");
const indicatorBars = [10, 11, 12, 13].map((close, index) => ({
  time: 1_700_000_040 + index * 60,
  open: close, high: close + 1, low: close - 1, close, volume: 100,
  isClosed: index < 3,
}));
const env = {
  ...process.env,
  CANDLESCOPE_RUNTIME_MODE: "LIVE",
  CANDLESCOPE_DESKTOP_USER_DATA: profile,
  CANDLESCOPE_DESKTOP_UI_PORT: "0",
  CANDLESCOPE_DESKTOP_BACKEND_PORT: "0",
  CANDLESCOPE_LOCAL_DATA_DIR: path.join(profile, "local-data"),
  CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT: path.join(profile, "plugins"),
  CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED: "1",
  CANDLE_DATA_DIR: path.join(profile, "data"),
};
for (const key of [
  "ELECTRON_RUN_AS_NODE", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
  "CANDLESCOPE_DESKTOP_URL", "CANDLESCOPE_DESKTOP_SKIP_SIDECAR",
  "CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON", "CANDLESCOPE_PYTHON",
]) delete env[key];

async function launch() {
  const app = await _electron.launch({ executablePath: executable, env, timeout: 120_000 });
  try {
    const page = await app.firstWindow({ timeout: 90_000 });
    await page.waitForURL((url) => url.protocol === "http:" && url.hostname === "127.0.0.1", {
      waitUntil: "load", timeout: 90_000,
    });
    const identity = await app.evaluate(({ app }) => ({
      packaged: app.isPackaged, resources: process.resourcesPath, profile: app.getPath("userData"),
    }));
    assert.equal(identity.packaged, true);
    assert.equal(path.resolve(identity.profile), profile);
    const bootstrap = await page.evaluate(() => window.candlescopeDesktop.getBootstrap());
    const command = bootstrap.sidecar.command.replace(/^\\\\\?\\/, "");
    const bundledPython = path.relative(path.join(identity.resources, "python-runtime"), command);
    assert.ok(!path.isAbsolute(bundledPython) && !bundledPython.startsWith(".."));
    assert.equal(path.basename(bundledPython).toLowerCase(), windows ? "python.exe" : "python3");
    assert.ok(bootstrap.sidecar.running);
    return { app, page, health: bootstrap.sidecar.healthUrl };
  } catch (error) {
    await app.close().catch(() => {});
    throw error;
  }
}

async function invoke(page, title, input) {
  const palette = page.getByTestId("plugin-command-palette");
  if (!await palette.isVisible()) await page.locator("[data-plugin-command-palette]").first().click();
  await palette.getByRole("button", { name: title }).click();
  const form = palette.locator(".plugin-unified-command");
  if (input) await form.locator("textarea").fill(JSON.stringify(input));
  await form.locator("button[type=submit]").click();
  return JSON.parse(await form.locator(".plugin-unified-command-result").innerText());
}

async function search(page) {
  const output = await invoke(page, /Run aho-corasick Search/);
  assert.equal(output.schemaVersion, "candlescope.aho-corasick.matches/1");
  assert.equal(output.matches.length, 6);
  assert.ok(output.matches.some((match) => match.patternIndex === 3 && match.endByte - match.startByte === 6));
  return output;
}

async function install(page, archive) {
  await page.locator(".pc-toolbar-actions").getByRole("button", { name: /Install|安装/ }).click();
  await page.locator(".extension-manager input[type=file]").first().setInputFiles(archive);
  const review = page.locator(".extension-review");
  await review.locator("input[type=checkbox]").check();
  await review.getByRole("button", { name: /Enable this version|确认启用/ }).click();
  await review.waitFor({ state: "detached" });
}

async function refuseRestricted(page, archive) {
  await page.locator(".pc-toolbar-actions").getByRole("button", { name: /Install|安装/ }).click();
  await page.locator(".extension-manager input[type=file]").first().setInputFiles(archive);
  const review = page.locator(".extension-review");
  await review.getByText(isolationRefusal, { exact: true }).waitFor({ timeout: 30_000 });
  // The review offers no confirmation: no checkbox and no enable button.
  assert.equal(await review.locator("input[type=checkbox]").count(), 0);
  assert.equal(await review.getByRole("button", { name: /Enable this version|确认启用/ }).count(), 0);
  await review.getByRole("button", { name: /^(Cancel|取消)$/ }).click();
  await review.waitFor({ state: "detached" });
  return isolationRefusal;
}

async function unifiedPlugins(page) {
  return await page.evaluate(async () => {
    const { apiBase, sessionToken } = window.candlescopeDesktop.getPluginManagementSession();
    const response = await fetch(apiBase + "/manage/unified", {
      headers: { "X-CandleScope-Plugin-Session": sessionToken },
    });
    if (!response.ok) throw new Error("plugin catalog " + response.status);
    return (await response.json()).plugins.map(({ id, desired }) => ({ id, enabled: desired.enabled }));
  });
}

async function assertAhoNotEnabled(page) {
  const record = (await unifiedPlugins(page)).find(({ id }) => id === ahoId);
  assert.ok(!record?.enabled, JSON.stringify(record));
}

async function verifyHello(page) {
  assert.deepEqual(await invoke(page, /Say hello/, { name: "波浪" }), {
    message: "Hello, 波浪!", contributionId: "hello",
  });
}

async function computePython(session, script) {
  const response = await fetch(new URL("/api/v1/indicators/compute", session.health), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      mode: "script", language: "python", symbol: "BTCUSDT", interval: "1m",
      exchange: "binance", market_type: "spot", script, ohlcv: indicatorBars,
    }),
  });
  assert.equal(response.status, 200);
  return await response.json();
}

async function verifyPython(session) {
  const result = await computePython(session, pythonSource);
  if (!result.ok) {
    const managed = await session.page.evaluate(async () => {
      const { apiBase, sessionToken } = window.candlescopeDesktop.getPluginManagementSession();
      const response = await fetch(apiBase + "/manage/unified", {
        headers: { "X-CandleScope-Plugin-Session": sessionToken },
      });
      if (!response.ok) return { status: response.status };
      const { errors, safeMode, plugins } = await response.json();
      return { errors, safeMode, scripts: plugins
        .filter(({ id }) => ["candlescope.python-indicator", "candlescope.pine-compat"].includes(id))
        .map(({ id, desired, error, entries }) => ({ id, enabled: desired.enabled, error, entries })) };
    }).catch((error) => ({ error: error.message }));
    const runtime = await fetch(new URL("/api/v1/indicators/diagnostics", session.health))
      .then((response) => response.json())
      .then(({ scriptRuntimeRouting }) => scriptRuntimeRouting ?? null)
      .catch((error) => ({ error: error.message }));
    assert.fail(JSON.stringify({ result, managed, runtime }));
  }
  assert.equal(result.lines[0].type, "histogram");
  const values = result.lines[0].data.map(({ value }) => value);
  assert.deepEqual(values, [22, 24]);
  assert.equal(result.meta.inputWindow.formingBarsExcluded, 1);
  return values;
}

let running;
const report = { packageSha256: digest, platform: process.platform, arch: process.arch };
try {
  assert.ok(["win32", "darwin"].includes(process.platform), process.platform);
  running = await launch();
  assert.equal((await computePython(running, "def broken")).ok, false);
  const initialIndicator = await verifyPython(running);
  report.pythonIndicator = {
    sourceSha256: createHash("sha256").update(pythonSource).digest("hex"),
    barsSha256: createHash("sha256").update(JSON.stringify(indicatorBars)).digest("hex"),
    invalidSourceRejected: true, values: initialIndicator, formingBarsExcluded: 1,
  };
  const first = running.page;
  await first.locator(".settings-btn").first().click();
  await first.locator(".st-nav-item").filter({ hasText: /^\s*(Plugins|插件与扩展)\s*$/ }).click();
  if (windows) {
    await install(first, packagePath);
  } else {
    report.restrictedSidecar = { result: "refused", message: await refuseRestricted(first, packagePath) };
    await assertAhoNotEnabled(first);
  }
  if (helloPackage) await install(first, helloPackage);
  await first.locator(".st-content-header button").click();
  const initial = windows ? await search(first) : undefined;
  report.installedSearch = windows ? "passed" : "not run: restricted sidecar refused on macOS";
  if (helloPackage) {
    await verifyHello(first);
    report.helloPackageSha256 = "sha256:" + createHash("sha256").update(await readFile(helloPackage)).digest("hex");
    report.installedHello = "passed";
  }
  const health = running.health;
  await running.app.close();
  running = undefined;
  let exited = false;
  for (let attempt = 0; attempt < 30; attempt += 1) {
    try { await fetch(health, { signal: AbortSignal.timeout(500) }); }
    catch { exited = true; break; }
    await delay(200);
  }
  assert.equal(exited, true);
  running = await launch();
  assert.deepEqual(await verifyPython(running), initialIndicator);
  report.pythonIndicator.restart = "passed";
  if (windows) {
    assert.deepEqual(await search(running.page), initial);
    report.restartSearch = "passed";
  } else {
    await assertAhoNotEnabled(running.page);
    report.restrictedSidecar.afterRestart = "still not enabled";
    report.restartSearch = "not run: restricted sidecar refused on macOS";
  }
  if (helloPackage) {
    await verifyHello(running.page);
    report.restartHello = "passed";
  }
  report.result = "passed";
} catch (error) {
  report.result = "failed";
  report.error = error.stack;
  if (running) {
    await running.page.screenshot({ path: path.join(output, "installed-failure.png") }).catch(() => {});
  }
  throw error;
} finally {
  await writeFile(path.join(output, "installed.json"), JSON.stringify(report, null, 2) + "\n");
  if (running) await running.app.close();
}
