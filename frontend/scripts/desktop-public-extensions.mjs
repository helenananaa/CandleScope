/** P14. Exercise existing applications, never install or publish them. */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { cp, readFile, unlink } from "node:fs/promises";
import path from "node:path";
import { readReceipt } from "../desktop/update/windows.mjs";
import { awaitStopped, checkPreviewWindow, pythonTree } from "./desktop-extension-processes.mjs";
import { channel, entry, movingAverage, paging, stale } from "./desktop-extension-reads.mjs";

const digest = async file => createHash("sha256").update(await readFile(file)).digest("hex");
async function identity(binary) {
  const resources = path.join(path.dirname(binary), "resources");
  return {
    executable: await digest(binary),
    application: await digest(path.join(resources, "app.asar")),
    policy: await digest(path.join(resources, "backend", "app", "official-plugin-trust.json")),
    runtime: await digest(path.join(resources, "python-runtime", "python", "python.exe")),
  };
}

export async function exercisePublicExtensions({
  executable, previous, installedMode, output, report, testAuthors, stage, authorize, running, installed, cli, generate, launch, close, step, pass,
}) {
  const previousSDK = path.join(path.dirname(previous), "resources", "packages", "candlescope-plugin-sdk", "src", "candlescope_plugin_sdk");
  Object.assign(report, { schema: "candlescope.public-plugins.desktop/1", arch: process.arch,
    distribution: installedMode ? "installed" : "unpacked", crossBuild: !installedMode,
    binaries: await identity(executable), previous: await identity(previous), starts: [], exits: [], traffic: {
      commands: 0, open: 0, next: 0, close: 0, query: 0,
    } });
  if (!installedMode) assert.notEqual(report.previous.application, report.binaries.application, "Use different desktop builds");
  const { traffic } = report;
  let app, center, page, backend, processIds;
  async function start(mode) {
    const before = performance.now();
    ({ app, page, center } = await launch(mode !== "normal", mode === "previous" ? previous : executable, mode === "safe"));
    const elapsedMs = Math.ceil(performance.now() - before);
    const state = await page.evaluate(async () => {
      const sidecar = (await window.candlescopeDesktop.getBootstrap()).sidecar;
      return { backend: sidecar.pid, readyMs: sidecar.readyMs };
    });
    backend = state.backend;
    const version = await app.evaluate(({ app }) => app.getVersion());
    if (installedMode) {
      const receipt = await readFile(path.join(path.dirname(executable), "resources", "windows-install.txt"));
      assert.ok(readReceipt(receipt, version, executable), "NSIS receipt must match the tested executable and version");
    }
    report.starts.push({ mode, elapsedMs, backendMs: state.readyMs, version });
    assert.ok(elapsedMs <= 90_000);
    processIds = pythonTree(backend);
    page.on("request", req => {
      const pathname = new URL(req.url()).pathname;
      if (pathname.endsWith("/extensions/service/command")) traffic.commands++;
      if (pathname.endsWith("/extensions/service/read")) {
        const kind = req.postDataJSON().action;
        assert.ok(["open", "next", "close", "query"].includes(kind));
        traffic[kind]++;
      }
    });
    if (mode !== "normal") assert.equal(await center.locator("[data-open-publisher-preview]").count(), 0);
  }
  async function finish() {
    const ids = new Set([...processIds, ...pythonTree(backend), await app.evaluate(() => process.pid)]);
    const since = performance.now();
    await close();
    report.exits.push({ processes: ids.size, elapsedMs: await awaitStopped([...ids], since) });
  }

  async function author(template, name, legacy = false) {
    const pluginId = "example." + template, publisher = "test." + template;
    testAuthors.set(pluginId, publisher);
    const dir = path.join(output, template);
    const file = dir + ".cspkg";
    const scaffold = cli("scaffold", dir, "--template", template, "--plugin-id", pluginId, "--name", name);
    if (legacy) await cp(previousSDK, path.join(dir, "candlescope_plugin_sdk"), {
      recursive: true, errorOnExist: true, force: false, filter: (src) => !src.endsWith("__pycache__") && !src.endsWith(".pyc"),
    });
    const { key, fingerprint } = generate(template);
    try {
      const signed = cli("build", dir, file, "--publisher", publisher, "--key", key,
        ...(!legacy && !["economic-calendar", "metrics-desk"].includes(template) ? ["--include-python-sdk"] : []));
      const checked = cli("verify-local", file, "--plugin-id", pluginId, "--publisher", publisher, "--fingerprint", fingerprint);
      assert.ok(checked.fingerprintMatched && !checked.publisherVerified);
      assert.equal(checked.packageSha256, signed.packageSha256);
      const pkg = { pluginId, name, version: "0.1.0", publisher, fingerprint,
        packageSha256: signed.packageSha256, contentSha256: signed.contentSha256 };
      report.packages.push(pkg);
      return { ...pkg, file, archive: scaffold.archiveSha256 };
    } finally { await unlink(key); }
  }
  const card = pkg => center.locator(".extension-item").filter({
    has: page.locator("header strong").filter({ hasText: pkg.name }),
  });
  const link = (id, state) => card(desk).locator('[data-series-link$=":use-' + id + '"][data-service-state="' + state + '"]');
  const calendarPanel = () => page.locator('[data-ext-panel="example.economic-calendar:schedule"]');
  async function install(pkg) {
    await stage(pkg);
    await authorize(pkg.fingerprint);
    return running(pkg, card(pkg));
  }
  async function toggle(title) {
    await page.locator(".ext-view-menu:visible").first().click();
    await page.getByRole("menuitemcheckbox").filter({ hasText: title }).click();
    await page.getByRole("menu").waitFor({ state: "hidden" });
  }
  async function settings() {
    await page.locator(".settings-btn:visible").first().click();
    await page.locator(".st-nav-item").filter({ hasText: /插件与扩展|Plugins/i }).first().click();
    await center.waitFor();
  }

  step("new profile opens its own preview from a confirmed user action");
  await start("normal");
  await checkPreviewWindow({ page, center, app, executable, output });
  await finish();
  pass();

  step("prepare a profile with a packaged SDK, receipt and pinned calendar");
  const average = await author("close-average", "Legacy average", true);
  const calendar = await author("economic-calendar", "Legacy calendar");
  await start(installedMode ? "fresh" : "previous");
  const oldReceipt = await install(average);
  const oldResult = await movingAverage(page, average);
  report.previousAverageMs = oldResult.ms;
  await install(calendar);
  const archive = card(calendar).locator(".extension-history");
  if (!(await archive.locator("input").isVisible())) await archive.locator("summary").click();
  await archive.locator("input").fill(calendar.archive);
  await archive.locator("button").click();
  await archive.locator("input").waitFor({ state: "detached" });
  await page.keyboard.press("Escape");
  await toggle("Economic calendar");
  await calendarPanel().locator('[data-ext-event="activity"][data-revision="2"]').getByText(/54 pts/).waitFor();
  await finish();
  pass();

  step("preserve signed code and preferences but retire session rights and old instances");
  await start(installedMode ? "restart" : "upgrade");
  const current = await running(average, card(average));
  assert.equal(current.localPublisher.receiptId, oldReceipt.localPublisher.receiptId);
  assert.equal(current.generation, oldReceipt.generation);
  await running(calendar, card(calendar));
  await calendarPanel().waitFor();
  assert.equal(await calendarPanel().locator("[data-ext-event]").count(), 0);
  await stale(page, oldResult.body);
  const result = await movingAverage(page, average);
  assert.notEqual(result.body.instanceId, oldResult.body.instanceId);
  report.averageMs = result.ms;
  await page.keyboard.press("Escape");
  await toggle("Economic calendar");
  await calendarPanel().waitFor({ state: "hidden" });
  await settings();
  pass();

  step("independent packages, five-page initial read, dated backfill and incremental refresh");
  const activity = await author("paged-activity", "Paged activity · demo");
  const range = await author("range-channel", "Range channel · demo");
  const desk = await author("metrics-desk", "Metrics desk · demo");
  const service = await author("metrics-service", "Metrics service · demo");
  assert.equal(new Set(report.packages.map(p => p.fingerprint)).size, 6);
  await install(activity);
  report.paging = await paging(page, activity);
  pass();

  step("120 changing, fully checked 512-bar requests in the packaged runtime");
  await install(range);
  const series = await channel(page, range, backend);
  report.channel = series.metrics;
  processIds = pythonTree(backend);
  pass();

  step("stopping a worker rejects late calls and releases its process");
  const disable = card(range).getByRole("button", { name: /^(停用|禁用|Disable)$/i });
  const disabling = performance.now();
  await disable.click();
  await card(range).getByRole("button", { name: /^(启用|Enable)$/i }).waitFor();
  await stale(page, series.body);
  assert.ok(!await entry(page, range, "channel"));
  report.disableMs = Math.ceil(performance.now() - disabling);
  const after = pythonTree(backend);
  assert.ok(after.length < processIds.length && after.every(pid => processIds.includes(pid)));
  report.retired = processIds.length - after.length;
  pass();

  step("a missing service degrades one workspace, each method requires a decision");
  await install(desk);
  await link("summary", "SERVICE_UNAVAILABLE").waitFor();
  await install(service);
  for (const method of ["summary", "compare", "pulse", "anchor"]) {
    const pending = link(method, "pending");
    await pending.waitFor();
    const approve = pending.locator(".extension-history-action button");
    assert.ok(await approve.isDisabled());
    await pending.locator('input[type="checkbox"]').check();
    await approve.click();
    await link(method, "approved").waitFor();
  }
  assert.ok(Object.values(traffic).every(n => n === 0));
  await page.keyboard.press("Escape");
  pass();

  step("real workspace queries and a single user command, renew and close the stream");
  await toggle("Market strength");
  const widget = id => page.locator('[data-widget="' + id + '"]');
  await widget("summary").getByText("43", { exact: true }).waitFor();
  await page.locator("[data-workspace-command]").click();
  await widget("anchor").getByText("43", { exact: true }).waitFor();
  await page.locator('[data-workspace-control="asset"]').selectOption("1");
  await widget("summary").getByText("25", { exact: true }).waitFor();
  await page.locator("[data-workspace-stream]").click();
  await widget("pulse").locator('[data-workspace-sequence="2"] svg').waitFor();
  const closed = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/extensions/service/read")
    && r.request().postDataJSON().action === "close");
  await page.locator("[data-workspace-stream]").click();
  assert.ok((await closed).ok());
  await page.locator("[data-method-workspace]").screenshot({ path: path.join(output, "desk.png") });
  assert.ok(traffic.query >= 2 && traffic.commands === 1 && traffic.open === 1 && traffic.next >= 1 && traffic.close === 1);
  await finish();
  pass();

  step("safe mode has no live catalog, keeps disabled state and previously installed packages");
  await start("safe");
  assert.equal((await installed(range.pluginId)).enabled, false);
  assert.ok((await installed(average.pluginId)).enabled);
  assert.ok(!await entry(page, average, "average"));
  await stale(page, result.body);
  await finish();
  pass();

  step("restart restores healthy packages without replaying approvals, commands or subscriptions");
  await start("recovery");
  for (const pkg of [average, calendar, activity, service, desk]) await running(pkg, card(pkg));
  await link("summary", "pending").waitFor();
  assert.equal((await installed(range.pluginId)).enabled, false);
  assert.equal(traffic.commands, 1);
  assert.equal(traffic.open, 1);
  await stale(page, result.body);
  report.recoveredAverageMs = (await movingAverage(page, average)).ms;
  pass();

  step("remove test packages and exit without leftover workers");
  for (const pkg of [desk, service, range, activity, calendar, average]) {
    await card(pkg).getByRole("button", { name: /^(卸载|Uninstall)$/i }).click();
    await card(pkg).waitFor({ state: "hidden" });
    assert.equal(await installed(pkg.pluginId), undefined);
  }
  await finish();
  assert.equal(traffic.commands, 1);
  assert.equal(traffic.open, 1);
  assert.ok([report.averageMs, report.previousAverageMs, report.recoveredAverageMs, report.paging.firstMs,
    report.channel.firstMs, report.channel.maxMs].every(n => n <= 8_000));
  assert.ok(report.channel.p95Ms <= 1_500 && report.disableMs <= 12_000);
  assert.ok(report.channel.heapAfter - report.channel.heapBefore <= 64 * 1024 * 1024);
  assert.ok(report.exits.every(e => e.elapsedMs <= 30_000));
  pass();
}
