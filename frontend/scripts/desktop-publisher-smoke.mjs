/** Opt-in test against a relocated desktop build. Creates a new profile and
 * independent author, and drives only the shipped plugin center for approvals.
 * Use the same playwright-core installation as desktop-package-smoke.mjs.
 * Pass --release-history to check P4 approval and an offline strategy.
 * Pass --presentations to check P5 data-only events and concurrent panels.
 * Pass --scanners to check P7 with two independently signed language implementations.
 * Pass --practice to check P8 in an isolated exercise ledger, including native confirmation.
 * Pass --extensions --upgrade-from EXE for P14 across a previous and current build.
 * Pass --installed-extensions for installed-profile restart coverage (no upgrade claim).
 * Pass --preview-window or --blocked-market ROOTS to probe startup without installing code.
 * Pass --research for the cross-market isolated ranking and canvas examples.
 * Pass --composition for a signed set and persistent opt-in read approvals.
 * Pass --service-market DIR for P6 with the matching build-pinned offline index sequence. */
import assert from "node:assert/strict";
import { uninstallWithImpact } from "./desktop-impact.mjs";
import { exercisePresentations } from "./desktop-presentations.mjs";
import { exerciseServices } from "./desktop-services.mjs";
import { exerciseScanners } from "./desktop-scanners.mjs";
import { exercisePractice } from "./desktop-practice.mjs";
import { spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdir, readFile, unlink, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

function arg(name) {
  const index = process.argv.indexOf(name);
  assert.ok(index > 0 && process.argv[index + 1], "Missing " + name);
  return path.resolve(process.argv[index + 1]);
}

const executable = arg("--executable");
const python = arg("--python");
const { _electron } = createRequire(import.meta.url)(arg("--playwright-module"));
const output = arg("--out");
const repo = fileURLToPath(new URL("../../", import.meta.url));
const profile = path.join(output, "preview");
const source = path.join(output, "author");
const historyMode = process.argv.includes("--release-history");
const id = historyMode ? "independent.public-releases" : "independent.close-average";
const publisher = "independent.studies";
const windowMode = process.argv.includes("--preview-window");
const untrustedRoots = process.argv.includes("--blocked-market") ? arg("--blocked-market") : null;
const researchMode = process.argv.includes("--research");
const compositionMode = process.argv.includes("--composition");
const presentationMode = process.argv.includes("--presentations");
const scanMode = process.argv.includes("--scanners");
const practiceMode = process.argv.includes("--practice");
const installedMode = process.argv.includes("--installed-extensions");
const extensionsMode = process.argv.includes("--extensions") || installedMode;
assert.ok(!(installedMode && (process.argv.includes("--extensions") || process.argv.includes("--upgrade-from"))));
const previous = installedMode ? executable : extensionsMode ? arg("--upgrade-from") : null;
const distribution = process.argv.includes("--service-market") ? arg("--service-market") : null;
assert.ok([historyMode, windowMode, untrustedRoots, researchMode, compositionMode, presentationMode, distribution, scanMode, practiceMode, extensionsMode].filter(Boolean).length <= 1, "Choose one desktop exercise");
const testAuthors = windowMode || untrustedRoots || researchMode || compositionMode || presentationMode || scanMode || practiceMode || extensionsMode ? new Map() : new Map([[id, publisher]]);
const registry = path.join(profile, "platform", "unified", "registry.json");
const receipts = new Set();
const manifest = path.join(source, "manifest.json");
const tool = path.join(repo, "backend", "scripts", "unified_plugin.py");
const readJson = async (file) => JSON.parse(await readFile(file, "utf8"));
const report = { platform: process.platform, packages: [], checks: [], result: "running" };
const step = (name) => { report.phase = name; console.log("START", name); };
const pass = () => { report.checks.push(report.phase); console.log("PASS", report.phase); };
const save = () => writeFile(path.join(output, "report.json"), JSON.stringify(report, null, 2) + "\n");
const env = { ...process.env, CANDLESCOPE_PLUGIN_PREVIEW_ROOT: profile,
  CANDLESCOPE_DESKTOP_UI_PORT: "0", CANDLESCOPE_DESKTOP_BACKEND_PORT: "0" };
for (const key of ["ELECTRON_RUN_AS_NODE", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
  "CANDLESCOPE_DESKTOP_URL", "CANDLESCOPE_DESKTOP_SKIP_SIDECAR", "CANDLESCOPE_PLUGIN_DEVELOPMENT",
  "CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON", "CANDLESCOPE_PYTHON", "CANDLESCOPE_EXTENSIONS_SAFE_MODE",
  "CANDLESCOPE_DISABLE_UNIFIED_PLUGIN"]) delete env[key];
if (distribution || untrustedRoots) {
  delete env.CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ENABLED;
  env.CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS = untrustedRoots || path.join(distribution, "roots.json");
}

function cli(...args) {
  const result = spawnSync(python, ["-B", tool, ...args], {
    encoding: "utf8", cwd: output, windowsHide: true, timeout: 60_000,
  });
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout).result;
}
function generate(name) {
  const key = path.join(output, name + ".key");
  return { key, fingerprint: cli("keygen", "--key", key, "--public", name + ".pub").keyId };
}
async function build(version, limit, identity) {
  const spec = await readJson(manifest);
  spec.version = version;
  spec.contributions[0].configuration.input.window = limit;
  await writeFile(manifest, JSON.stringify(spec));
  const file = path.join(output, version + ".cspkg");
  const { packageSha256, contentSha256 } = cli("build", source, file,
    "--key", identity.key, "--publisher", publisher, "--include-python-sdk");
  const checked = cli("verify-local", file, "--publisher", publisher,
    "--plugin-id", id, "--fingerprint", identity.fingerprint);
  assert.ok(checked.fingerprintMatched && !checked.publisherVerified);
  report.packages.push({ version, packageSha256, contentSha256 });
  return { file, version, packageSha256, ...identity };
}

let app, page, center, review, item;
const installed = async (pluginId = id) => (await readJson(registry)).plugins[pluginId];
async function launch(preview = true, practice = false, binary = executable, safe = false) {
  const root = preview ? profile : path.join(output, "normal");
  const selected = { ...env };
  if (preview) delete selected.CANDLESCOPE_DESKTOP_UI_PORT;
  if (!preview) {
    delete selected.CANDLESCOPE_PLUGIN_PREVIEW_ROOT;
    selected.CANDLESCOPE_DESKTOP_USER_DATA = path.join(root, "desktop");
    selected.CANDLE_DATA_DIR = path.join(root, "data");
    selected.CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT = path.join(root, "platform");
    selected.CANDLESCOPE_LOCAL_DATA_DIR = path.join(root, "data", "local-data");
    selected.KLINES_DB_PATH = path.join(root, "data", "candlescope.db");
    selected.BACKTEST_DB_PATH = path.join(root, "data", "backtest.db");
  }
  app = await _electron.launch({ executablePath: binary, env: selected, timeout: 120_000,
    args: ["--lang=zh-CN", ...(preview ? ["--publisher-preview"] : []), ...(practice ? ["--practice-extensions"] : []),
      ...(safe ? ["--extensions-safe-mode"] : [])] });
  page = await app.firstWindow({ timeout: 120_000 });
  if (untrustedRoots) {
    report.marketplaceCalls = 0;
    page.on("request", request => {
      if (/\/plugins\/(manage\/)?marketplace\//.test(new URL(request.url()).pathname)) report.marketplaceCalls++;
    });
  }
  page.setDefaultTimeout(45_000);
  await page.waitForURL(url => url.hostname === "127.0.0.1" && (url.pathname === "/" || url.pathname.endsWith(".html")),
    { waitUntil: "load", timeout: 120_000 });
  const identity = await app.evaluate(({ app }) => ({
    packaged: app.isPackaged, userData: app.getPath("userData"), resources: process.resourcesPath,
  }));
  assert.ok(identity.packaged);
  assert.equal(path.resolve(identity.userData), path.join(root, "desktop"));
  const bootstrap = await page.evaluate(() => window.candlescopeDesktop.getBootstrap());
  assert.ok(bootstrap.sidecar.running && bootstrap.sidecar.command.startsWith(path.join(identity.resources, "python-runtime")));
  await page.locator(".settings-btn:visible").first().click();
  await page.locator(".st-nav-item").filter({ hasText: /插件与扩展|Plugins/i }).first().click();
  center = page.getByTestId("plugin-manager");
  await center.waitFor();
  review = center.locator(".extension-review");
  item = center.locator(".extension-item").filter({ hasText: historyMode ? "Release history" : "Independent average" });
  const badge = center.getByText(/独立发布者预览|Independent publisher preview/).first();
  if (preview) await badge.waitFor();
  else assert.equal(await badge.count(), 0);
}
async function close() {
  if (!app) return;
  const closing = app;
  app = null;
  let timer;
  try {
    await Promise.race([
      closing.close(),
      new Promise((_, reject) => { timer = setTimeout(() => {
        closing.process().kill();
        reject(new Error("Application failed to close"));
      }, 30_000); }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}
async function stage(pkg) {
  await center.locator(".pc-toolbar-actions button").last().click();
  await center.locator('input[type="file"]').setInputFiles(pkg.file);
  await review.locator("[data-local-review]").waitFor();
  assert.ok((await review.innerText()).includes(pkg.version));
}
async function authorize(fingerprint) {
  const input = review.locator("[data-local-review] input");
  const box = review.locator('input[type="checkbox"]');
  if (fingerprint) {
    assert.equal(await input.inputValue(), "");
    assert.ok(await box.isDisabled());
    await input.fill(fingerprint);
  } else assert.equal(await input.count(), 0);
  await box.check();
  await review.getByRole("button", { name: /确认启用|Enable this version/i }).click();
}
async function running(pkg, card = item) {
  await review.waitFor({ state: "hidden" });
  await card.locator('[data-local-approval="active"]').waitFor();
  await card.locator(".extension-realms").getByText(/运行中|Running|就绪|可用|Ready|Available/i).first().waitFor();
  const record = await installed(pkg.pluginId);
  assert.equal(record.packageSha256, pkg.packageSha256);
  assert.ok(record.enabled && record.localPublisher.publisherKeyId === pkg.fingerprint);
  receipts.add(record.localPublisher.receiptId);
  return record;
}
async function capture(name) {
  if (name === "approved") await item.scrollIntoViewIfNeeded();
  await page.locator(".st-panel").screenshot({ path: path.join(output, name + ".png") });
}

function pythonCheck(code, ...args) {
  const result = spawnSync(python, ["-B", "-c", code, ...args], {
    encoding: "utf8", cwd: path.join(repo, "backend"), windowsHide: true, timeout: 30_000,
    env: { ...process.env, PYTHONPATH: path.join(repo, "packages", "candlescope-plugin-sdk", "src") },
  });
  assert.equal(result.status, 0, result.stderr);
}

async function exerciseAlertDraft() {
  step("edit a bar-close alert, switch to an unmapped symbol and recover the draft");
  await page.keyboard.press("Escape");
  await page.locator(".alert-toggle-btn:visible").first().click();
  const form = page.locator(".alert-form");
  const products = form.locator(".alert-step").first().locator("select").first();
  await products.selectOption("binance:spot:BTCUSDT");
  const condition = form.locator(".alert-condition").first();
  const left = condition.locator("select").first();
  const option = left.locator('option[value^="ext:"]').first();
  await option.waitFor({ state: "attached" });
  const value = await option.getAttribute("value");
  assert.match(value, /^ext:[a-f0-9]{64}$/);
  assert.ok((await option.textContent()).includes(id));
  await left.selectOption(value);
  const trigger = form.locator('select:has(option[value="bar_close"])');
  assert.equal(await trigger.inputValue(), "bar_close");
  assert.ok(await trigger.isDisabled());
  await condition.locator('select:has(option[value="indicator"])').selectOption("indicator");
  const right = condition.locator('select:has(option[value^="ext:"])').nth(1);
  await right.selectOption(value);
  await left.selectOption("close");
  assert.equal(await right.inputValue(), value);
  assert.ok(await trigger.isDisabled());
  const webhook = form.locator(".alert-channels").getByRole("checkbox", { name: /webhook/i });
  assert.ok(await webhook.isDisabled());
  assert.ok(!(await webhook.isChecked()));
  await form.locator(".ui-alert-body").filter({ hasText: id }).first().waitFor();
  const saveRule = page.locator(".alert-panel-footer button").last();
  assert.ok(await saveRule.isEnabled());
  await condition.screenshot({ path: path.join(output, "alert.png") });
  await products.selectOption("binance:spot:ADAUSDT");
  await form.getByText(/当前品种不支持|Not supported for this symbol/i).first().waitFor();
  assert.ok(await saveRule.isDisabled());
  await products.selectOption("binance:spot:ETHUSDT");
  assert.equal(await right.inputValue(), value);
  assert.ok(await saveRule.isEnabled());
  pass();
}

async function importLibrary() {
  step("import the sample via the desktop research library");
  await page.goto(new URL("/strategy.html?source=imported", page.url()).href, { waitUntil: "load" });
  const form = page.getByTestId("research-data-import-form");
  await form.locator('input[type="file"]').setInputFiles(path.join(repo, "examples", "Release-demo-BTCUSDT-1h.csv"));
  await form.locator(".research-csv-preview").waitFor();
  await form.locator("input[required]").first().fill("BTCUSDT");
  await form.locator('input[placeholder="1m"]').fill("1h");
  await form.locator('select:has(option[value="ms"])').selectOption("ms");
  assert.equal(await form.locator('input[placeholder="UTC"]').inputValue(), "UTC");
  await form.locator(".research-import-submit").click();
  await form.waitFor({ state: "hidden" });
  pass();
}

async function exerciseHistory() {
  step("independent release author");
  const scaffold = cli("scaffold", source, "--template", "public-releases", "--name", "Release history",
    "--plugin-id", id);
  const author = generate("release");
  const file = path.join(output, "release.cspkg");
  const { packageSha256, contentSha256 } = cli("build", source, file, "--key", author.key,
    "--publisher", publisher, "--include-python-sdk");
  await unlink(author.key);
  const pkg = { version: "0.1.0", file, fingerprint: author.fingerprint, packageSha256 };
  report.packages.push({ version: pkg.version, packageSha256, contentSha256, archive: scaffold.archiveSha256 });
  pass();

  step("verify installation and historical evidence separately");
  await launch();
  await stage(pkg);
  await authorize(pkg.fingerprint);
  const active = await running(pkg);
  const archive = item.locator(".extension-history");
  await archive.locator("summary").click();
  assert.ok((await archive.innerText()).includes("ethereum"));
  await archive.locator("input").fill("f".repeat(64));
  assert.ok(await archive.locator("button").isDisabled());
  await archive.locator("input").fill(scaffold.archiveSha256);
  await archive.locator("button").click();
  await archive.locator("input").waitFor({ state: "detached" });
  await archive.getByRole("button", { name: /撤销档案信任|Revoke archive approval/i }).waitFor();
  await capture("history-authorized");
  pass();

  step("preview both assets without a live vendor");
  const preview = item.getByRole("button", { name: /预览最新值|Preview latest/i });
  await preview.click();
  await item.getByText(/59 index/).waitFor();
  await item.locator(".extension-series select").first().selectOption("2");
  await preview.click();
  await item.getByText(/44 index/).waitFor();
  pass();

  await exerciseAlertDraft();

  await importLibrary();

  step("run the approved indicator over the imported bars from the research page");
  const tool = page.locator(".strategy-research-external").first();
  await tool.waitFor();
  const saved = page.getByTestId("strategy-research-saved-strategy");
  if (!(await saved.isVisible())) await tool.locator("summary").click();
  await saved.locator("select").first().selectOption("release");
  const signals = saved.locator("select").nth(1);
  await signals.selectOption({ index: 1 });
  assert.ok((await signals.inputValue()).startsWith("sha256:"));
  await saved.locator("textarea").fill("signal - 55");
  await saved.screenshot({ path: path.join(output, "research.png") });
  const [created] = await Promise.all([
    page.waitForResponse(r => r.request().method() === "POST" && /\/backtests\/runs$/.test(new URL(r.url()).pathname)),
    saved.locator("button").last().click(),
  ]);
  assert.ok(created.ok());
  const runUrl = created.url() + "/" + encodeURIComponent((await created.json()).run_id);
  const panel = page.getByTestId("strategy-research-result-panel");
  await panel.locator('[data-testid="strategy-research-no-precise"]').waitFor();
  assert.equal(await panel.getAttribute("data-fidelity"), "BAR_APPROX");
  assert.equal((await (await page.request.get(runUrl)).json()).state, "COMPLETED");
  await page.screenshot({ path: path.join(output, "backtest.png") });
  await panel.getByRole("tab", { name: /详情|Details/i }).click();
  await panel.getByRole("button", { name: /载入信号记录|Load signal log/i }).click();
  const trace = JSON.parse(await panel.getByTestId("strategy-research-signal-trace").innerText());
  const result = await (await page.request.get(runUrl + "/report")).json();
  report.decisions = trace.map(({ payload: p }) => [p.barOpenMs, p.signal, p.targetAfter]);
  report.hashes = result.hashes;
  report.fills = result.metrics.fill_count;
  assert.deepEqual(report.decisions, [
    [Date.UTC(2025, 0, 3, 5), null, null],
    [Date.UTC(2025, 0, 3, 9), 60, "1"],
    [Date.UTC(2025, 0, 10, 9), 54, "0"],
  ]);
  assert.equal(report.fills, 2);
  assert.equal(result.metrics.trade_count, 1);
  await close();
  pass();

  step("restart retains publisher approval but expires the archive review");
  await launch();
  assert.equal(active.generation, (await running(pkg)).generation);
  await item.locator(".extension-history summary").click();
  assert.equal(await item.locator(".extension-history input").inputValue(), "");
  await uninstallWithImpact(page, item);
  await item.waitFor({ state: "hidden" });
  assert.equal(await installed(), undefined);
  await close();
  pass();
}

async function exerciseAverage() {
  step("independent author and empty profile");
  cli("scaffold", source, "--name", "Independent average", "--plugin-id", id);
  const author = generate("first"), rotated = generate("second");
  const first = await build("0.1.0", 256, author);
  const next = await build("0.1.1", 256, author);
  const module = path.join(source, "average.py");
  const valid = await readFile(module);
  await writeFile(module, "raise SystemExit(1)\n");
  const broken = await build("0.1.2", 256, author);
  await writeFile(module, valid);
  const expanded = await build("0.2.0", 2048, author);
  const replacement = await build("1.0.0", 2048, rotated);
  await Promise.all([unlink(author.key), unlink(rotated.key)]);
  pass();
  step("the normal desktop refuses this publisher");
  await launch(false);
  await center.locator(".pc-toolbar-actions button").last().click();
  await center.locator('input[type="file"]').setInputFiles(first.file);
  await center.locator(".extension-manager [role=alert]").filter({
    hasText: /未授权此发布者|does not authorize the publisher/i,
  }).first().waitFor();
  assert.equal(await review.count(), 0);
  assert.equal((await readJson(path.join(output, "normal", "platform", "unified", "registry.json"))).plugins[id], undefined);
  await close();
  pass();
  step("reject tampering in preview");
  const damaged = path.join(output, "damaged.cspkg");
  pythonCheck(`
from zipfile import ZipFile
from sys import argv
with ZipFile(argv[1]) as source, ZipFile(argv[2], "x") as target:
    for name in source.namelist():
        data = source.read(name)
        target.writestr(name, data + b" " if name == "manifest.json" else data)
`, first.file, damaged);
  await launch();
  await center.locator(".pc-toolbar-actions button").last().click();
  await center.locator('input[type="file"]').setInputFiles(damaged);
  await center.locator(".extension-manager [role=alert]").first().waitFor();
  assert.equal(await review.count(), 0);
  assert.equal(await installed(), undefined);
  pass();
  step("desktop review rejects a wrong fingerprint");
  await stage(first);
  assert.ok(!(await review.textContent()).includes(first.fingerprint));
  assert.ok((await review.locator(".extension-access").innerText()).includes("256"));
  await capture("review");
  await authorize(rotated.fingerprint);
  await center.locator('[role="alert"]').filter({ hasText: /指纹与签名包不匹配|fingerprint does not match/i }).waitFor();
  assert.equal(await installed(), undefined);
  pass();
  step("explicit approval starts a restricted sidecar");
  await review.locator("[data-local-review] input").fill("");
  await authorize(first.fingerprint);
  const original = await running(first);
  await capture("approved");
  pass();
  step("code-only update preserves access limits");
  await stage(next);
  await authorize();
  const updated = await running(next);
  assert.equal(updated.localPublisher.isolationId, original.localPublisher.isolationId);
  assert.equal(updated.localPublisher.expiresAtMs, original.localPublisher.expiresAtMs);
  pass();
  step("a signed candidate that exits on startup restores the working version");
  await stage(broken);
  await authorize();
  await center.getByRole("alert").filter({ hasText: /插件已回滚|rolled back/i }).waitFor();
  const restored = await installed();
  assert.equal(restored.packageSha256, next.packageSha256);
  assert.equal(restored.localPublisher.receiptId, updated.localPublisher.receiptId);
  assert.equal((await readJson(registry)).localTrial, undefined);
  await center.getByRole("alert").getByRole("button", { name: /我的插件|My plugins/i }).click();
  await running(next);
  await page.getByText(/有扩展加载失败|extensions? failed to load/i).waitFor({ state: "hidden", timeout: 15_000 });
  assert.equal(await item.locator("[data-local-approval]").count(), 1);
  pass();
  step("release the unreferenced candidate only after the user confirms");
  await center.getByRole("button", { name: /未引用的插件归档|Unused plugin archives/i }).click();
  const candidate = center.locator(".extension-actions").filter({ hasText: broken.version });
  await candidate.getByRole("button", { name: /^(删除|Delete)$/i }).click();
  const dialog = page.getByRole("alertdialog").filter({ hasText: broken.packageSha256 });
  await dialog.getByRole("button", { name: /^(删除|Delete)$/i }).click();
  await candidate.waitFor({ state: "hidden" });
  assert.equal((await installed()).packageSha256, next.packageSha256);
  pass();
  step("review and roll back via the retained package");
  const history = item.locator("[data-extension-history]");
  await history.locator("summary").click();
  await history.getByText(publisher, { exact: true }).first().waitFor();
  assert.ok((await history.innerText()).includes(next.version + " → " + first.version));
  await history.getByRole("button", { name: /查看旧版本|Review previous version/i }).first().click();
  await review.getByText(/回滚|回退|Roll back/i).first().waitFor();
  await authorize();
  await running(first);
  pass();
  step("wider window requires reapproval");
  await stage(expanded);
  await review.getByText(/权限或能力声明|Access changed/i).first().waitFor();
  const change = await review.locator(".extension-access").innerText();
  assert.ok(change.includes("256") && change.includes("2048"), change);
  await capture("expanded");
  await authorize(expanded.fingerprint);
  const wider = await running(expanded);
  assert.notEqual(wider.localPublisher.isolationId, original.localPublisher.isolationId);
  pass();
  step("key rotation requires an independent fingerprint");
  await stage(replacement);
  await review.getByText(/已换钥|publisher key changed/i).first().waitFor();
  await authorize(replacement.fingerprint);
  const newer = await running(replacement);
  assert.notEqual(newer.localPublisher.isolationId, wider.localPublisher.isolationId);
  pass();
  step("restart with the OS receipt");
  await close();
  await launch();
  const restarted = await running(replacement);
  assert.equal(newer.generation, restarted.generation);
  pass();
  step("revoke and restart without execution");
  const local = item.locator("[data-local-approval]");
  await local.getByRole("button", { name: /撤销授权|Revoke approval/i }).click();
  await local.locator(".ui-alert-action").getByRole("button", { name: /撤销授权|Revoke approval/i }).click();
  await item.locator('[data-local-approval="revoked"]').waitFor();
  assert.equal((await installed()).enabled, false);
  await close();
  await launch();
  await item.locator('[data-local-approval="revoked"]').waitFor();
  assert.equal((await installed()).enabled, false);
  pass();
  step("independent recovery and removal");
  await item.getByRole("button", { name: /^(启用|Enable)$/ }).click();
  await review.locator('[data-local-review="revoked"]').waitFor();
  await authorize(replacement.fingerprint);
  const recovered = await running(replacement);
  assert.notEqual(recovered.localPublisher.isolationId, newer.localPublisher.isolationId);
  await uninstallWithImpact(page, item);
  await item.waitFor({ state: "hidden" });
  assert.equal(await installed(), undefined);
  await close();
  pass();
}

// The fresh directory belongs only to this test. Never adopt an existing profile.
await mkdir(output);
try {
  if (windowMode) {
    step("close the new preview window after loading the workspace");
    const { checkPreviewWindow } = await import("./desktop-extension-processes.mjs");
    await launch(false);
    report.childWindow = await checkPreviewWindow({ page, center, app, executable, output });
    await close();
    pass();
  } else if (untrustedRoots) {
    step("show a safe source verification issue for a non-pinned market without querying a disabled center");
    await launch();
    await center.getByRole("tab", { name: /发现插件|Discover/i }).click();
    await center.locator('[data-market-startup="marketplace-source"]').waitFor();
    assert.equal(await center.locator("[data-marketplace-access]").count(), 0);
    assert.equal(await center.getByText(/404/).count(), 0);
    assert.equal(report.marketplaceCalls, 0);
    await capture("unavailable");
    await close();
    pass();
  } else if (researchMode) {
    const { exerciseResearch } = await import("./desktop-research.mjs");
    await exerciseResearch({
      output, report, testAuthors, stage, authorize, running, installed, cli, generate, close, step, pass,
      launch: async () => { await launch(); return { page, center }; },
    });
  } else if (compositionMode) {
    const { exerciseComposition } = await import("./desktop-composition.mjs");
    await exerciseComposition({
      output, report, testAuthors, running, installed, cli, generate, close, step, pass, registry, receipts,
      launch: async () => { await launch(); return { page, center }; },
    });
  } else if (extensionsMode) {
    const { exercisePublicExtensions } = await import("./desktop-public-extensions.mjs");
    await exercisePublicExtensions({
      executable, previous, installedMode, output, report, testAuthors, stage, authorize, running, installed, cli, generate, close, step, pass,
      launch: async (preview, binary, safe) => {
        await launch(preview, false, binary, safe);
        return { app, page, center };
      },
    });
  } else if (practiceMode) await exercisePractice({
    executable, output, report, testAuthors, stage, authorize, running, installed, cli, generate, pythonCheck, close, step, pass,
    launch: async practice => { await launch(true, practice); return { app, page, center }; },
  });
  else if (scanMode) await exerciseScanners({
    output, report, testAuthors, stage, authorize, running, installed, cli, generate, close, step, pass,
    launch: async () => { await launch(); return { page, center }; },
  });
  else if (presentationMode) await exercisePresentations({
    output, report, testAuthors, stage, authorize, running, installed, cli, generate, close, step, pass,
    launch: async () => { await launch(); return { page, center }; }, importLibrary,
  });
  else if (distribution) await exerciseServices({
    output, distribution, report, step, pass, installed, close, readJson, cli,
    launch: async () => { await launch(); return { page, center }; },
    async installLocal() {
      cli("scaffold", source, "--name", "Independent average", "--plugin-id", id);
      const author = generate("local");
      try {
        const pkg = await build("0.1.0", 64, author);
        await stage(pkg);
        await authorize(author.fingerprint);
        await running(pkg);
      } finally { await unlink(author.key); }
    },
  });
  else if (historyMode) await exerciseHistory();
  else await exerciseAverage();
  step("no test approval remains in the system credential store");
  assert.equal(receipts.size, windowMode || untrustedRoots ? 0 : compositionMode ? 5 : extensionsMode || researchMode ? testAuthors.size : presentationMode || scanMode || practiceMode ? 2 : historyMode || distribution ? 1 : 6);
  pythonCheck(`
from sys import argv
from pathlib import Path
from app.host_credentials import open_host_vault, CredentialVaultError
vault = open_host_vault(Path(argv[1]), "plugin-local-publishers")
for token in argv[2:]:
    try:
        vault.read(token)
    except CredentialVaultError as error:
        assert error.code == "CREDENTIAL_NOT_FOUND", error.code
    else:
        raise AssertionError("A test approval was not retired")
`, path.dirname(registry), ...receipts);
  pass();
  report.result = "passed";
} catch (error) {
  report.result = "failed";
  report.error = String(error).slice(0, 1200);
  if (extensionsMode || researchMode) console.error(error);
  await page?.screenshot({ path: path.join(output, "failure.png"), timeout: 5000 }).catch(() => {});
  process.exitCode = 1;
} finally {
  await save();
  await close();
  // The output was created exclusively for this run. If a UI assertion failed,
  // clean up only this test publisher's receipt in that disposable OS namespace.
  if (compositionMode && report.result !== "passed") {
    pythonCheck(`
from pathlib import Path
from sys import argv
from app.plugins.lifecycle.local_publishers import LocalPublishers
from app.plugins.lifecycle import PackageStore
root = Path(argv[1])
if (root / "read-decisions.json").is_file():
    store = PackageStore(root, local_publishers=LocalPublishers(root))
    with store._locked():
        store.read_decisions.prune({"plugins": {}})
`, path.dirname(registry));
  }
  if (report.result !== "passed") for (const [pluginId, owner] of testAuthors) {
    pythonCheck(`
import json
from pathlib import Path
from sys import argv
from app.plugins.lifecycle.local_publishers import LocalPublishers
registry, pid, publisher = Path(argv[1]), argv[2], argv[3]
record = json.loads(registry.read_bytes())["plugins"].get(pid) if registry.is_file() else None
if record and record.get("localPublisher", {}).get("publisherId") == publisher:
    authority = LocalPublishers(registry.parent)
    authority.retire(pid, record)
    authority.forget(record["localPublisher"]["receiptId"])
    assert not authority.pending, "Cleanup of the test OS receipt failed"
`, registry, pluginId, owner);
  }
  console.log(JSON.stringify(report));
}
