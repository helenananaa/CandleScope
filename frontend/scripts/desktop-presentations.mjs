/** P5 Windows acceptance exercise. Use the common private profile and author CLI. */
import assert from "node:assert/strict";
import { unlink } from "node:fs/promises";
import path from "node:path";

export async function exercisePresentations({
  output, report, testAuthors, launch, stage, authorize, running, installed,
  cli, generate, close, step, pass, importLibrary,
}) {
  async function author(template, name, publisher, dataOnly) {
    const pluginId = "example." + template;
    const version = "0.1.0";
    testAuthors.set(pluginId, publisher);
    const dir = path.join(output, template);
    const file = path.join(output, template + "-" + version + ".cspkg");
    const scaffold = cli("scaffold", dir, "--template", template, "--name", name, "--plugin-id", pluginId);
    const { key, fingerprint } = generate(template);
    const signed = cli("build", dir, file, "--publisher", publisher, "--key", key,
      ...(dataOnly ? [] : ["--include-python-sdk"]));
    await unlink(key);
    const verified = cli("verify-local", file, "--publisher", publisher, "--plugin-id", pluginId, "--fingerprint", fingerprint);
    assert.ok(verified.fingerprintMatched && !verified.publisherVerified);
    assert.equal(signed.packageSha256, verified.packageSha256);
    const pkg = { name, pluginId, version, publisher, fingerprint, packageSha256: signed.packageSha256,
      contentSha256: signed.contentSha256, archive: scaffold.archiveSha256 };
    report.packages.push(pkg);
    return { ...pkg, file };
  }

  step("two independent authors, a data-only event archive and one restricted series entry");
  const calendar = await author("economic-calendar", "Economic calendar · sample", "demo.calendar", true);
  const heat = await author("market-heatmap", "Market heatmap · sample", "demo.markets", false);
  assert.notEqual(calendar.fingerprint, heat.fingerprint);
  pass();

  let { page, center } = await launch();
  const card = pkg => center.locator(".extension-item").filter({ hasText: pkg.name });
  const events = () => page.locator('[data-ext-panel="example.economic-calendar:schedule"]');
  const map = () => page.locator('[data-ext-panel="example.market-heatmap:map"]');
  const closePanel = panel => panel.locator("header button").last().click();
  const capture = async (locator, name) => locator.screenshot({ path: path.join(output, name + ".png") });
  const menu = () => page.locator(".ext-view-menu:visible").first();
  async function toggle(title) {
    await menu().click();
    await page.getByRole("menuitemcheckbox").filter({ hasText: title }).click();
    await page.getByRole("menu").waitFor({ state: "hidden" });
  }
  async function review() {
    const section = card(calendar).locator(".extension-history");
    if (!(await section.locator("input").isVisible())) await section.locator("summary").click();
    const input = section.locator("input");
    assert.equal(await input.inputValue(), "");
    await input.fill(calendar.archive);
    await section.locator("button").click();
    await section.locator("input").waitFor({ state: "detached" });
    await section.getByRole("button", { name: /撤销档案信任|Revoke archive approval/i }).waitFor();
  }
  async function latest() {
    await events().locator('[data-ext-event="activity"][data-revision="2"]').getByText(/54 pts/).waitFor();
    await events().locator('[data-ext-event="claims"]').getByText(/已撤回|Withdrawn/).waitFor();
    await events().locator('[data-ext-event="prices"]').getByText(/0 %/).waitFor();
    assert.equal(await events().locator("[data-ext-event]").count(), 6);
  }
  async function fullMap() {
    await map().locator('.ext-heat-grid[aria-busy="false"]').waitFor();
    assert.equal(await map().locator("[data-ext-asset]").count(), 12);
    assert.equal(await map().locator('[data-ext-asset="ADA"]').getAttribute("data-tone"), "flat");
    assert.equal(await map().locator('[data-ext-asset="DOT"]').getAttribute("data-tone"), "empty");
    assert.equal(await map().locator('[data-tone="empty"]').count(), 1);
    assert.equal(await map().getByRole("alert").count(), 0);
  }
  const traffic = { cells: 0, archive: 0 };
  function count(request) {
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/extensions/read")) traffic.cells++;
    if (path.endsWith("/extensions/events")) traffic.archive++;
  }
  page.on("request", count);
  step("install both signed packages and independently review only the calendar archive");
  for (const pkg of [calendar, heat]) {
    await stage(pkg);
    await authorize(pkg.fingerprint);
    await running(pkg, card(pkg));
  }
  await review();
  assert.deepEqual(traffic, { cells: 0, archive: 0 });
  await page.keyboard.press("Escape");
  pass();

  step("compose the event list, drawings and heatmap on one live chart");
  await menu().click();
  await page.getByRole("menuitemcheckbox").filter({ hasText: "Market heatmap" }).waitFor();
  await capture(page.getByRole("menu"), "menu");
  await page.keyboard.press("Escape");
  assert.deepEqual(traffic, { cells: 0, archive: 0 });
  await toggle("Economic calendar");
  await latest();
  await toggle("Release flags");
  const started = performance.now();
  await toggle("Market heatmap");
  await fullMap();
  report.firstMapMs = Math.round(performance.now() - started);
  await latest();
  assert.deepEqual(traffic, { cells: 12, archive: 1 });
  await capture(map(), "heatmap");
  await capture(page.locator(".ext-panel-dock").first(), "coexist");
  pass();

  step("close one panel and preserve the other, reuse the event read");
  await closePanel(events());
  await events().waitFor({ state: "hidden" });
  await fullMap();
  await toggle("Economic calendar");
  await latest();
  assert.deepEqual(traffic, { cells: 12, archive: 1 });
  report.firstTraffic = { ...traffic };
  await close();
  pass();

  step("restore view preferences without restoring archive trust or background network work");
  ({ page, center } = await launch());
  page.on("request", count);
  await running(calendar, card(calendar));
  await running(heat, card(heat));
  await events().waitFor();
  await map().waitFor();
  assert.equal(await map().locator("[data-ext-asset]").count(), 0);
  assert.equal(await events().locator("[data-ext-event]").count(), 0);
  await review();
  await page.keyboard.press("Escape");
  await latest();
  assert.equal(traffic.cells, 12);
  await map().getByRole("button", { name: /刷新|Refresh/i }).last().click();
  await fullMap();
  assert.equal(traffic.cells, 24);
  await closePanel(map());
  await map().waitFor({ state: "hidden" });
  await latest();
  pass();

  await importLibrary();
  step("annotate the imported UTC hourly chart and clear the drawings independently");
  await toggle("Economic calendar");
  await latest();
  await toggle("Release flags");
  const chart = page.getByTestId("strategy-research-imported-chart");
  await chart.locator("canvas").first().waitFor();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await capture(chart, "calendar");
  await closePanel(events());
  await events().waitFor({ state: "hidden" });
  await capture(chart, "markers");
  await toggle("Release flags");
  await capture(chart, "cleared");
  assert.equal(traffic.cells, 24);
  pass();

  step("remove both authors and confirm the chart menu disappears");
  await page.goto(new URL("/", page.url()).href, { waitUntil: "load" });
  await page.locator(".settings-btn:visible").first().click();
  await page.locator(".st-nav-item").filter({ hasText: /插件与扩展|Plugins/i }).first().click();
  for (const pkg of [calendar, heat]) {
    await card(pkg).getByRole("button", { name: /^(卸载|Uninstall)$/ }).click();
    await card(pkg).waitFor({ state: "hidden" });
    assert.equal(await installed(pkg.pluginId), undefined);
  }
  await page.keyboard.press("Escape");
  await menu().waitFor({ state: "hidden" });
  await page.locator(".ext-panel-dock").waitFor({ state: "detached" });
  await close();
  pass();
}
