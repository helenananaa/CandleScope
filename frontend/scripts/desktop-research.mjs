/** Two independent publishers, isolated task views, host-only navigation and cleanup in Electron. */
import assert from "node:assert/strict";
import { unlink } from "node:fs/promises";
import path from "node:path";
import { uninstallWithImpact } from "./desktop-impact.mjs";

export async function exerciseResearch({
  output, report, testAuthors, stage, authorize, running, installed, cli, generate, close, step, pass, launch,
}) {
  step("create an independent Python service and a signed research board");
  const board = "lab.ranking", engine = "lab.signals";
  const packages = [];
  for (const [template, pluginId, peer] of [["research-source", engine, board], ["research-board", board, engine]]) {
    const publisher = "demo." + template;
    testAuthors.set(pluginId, publisher);
    const project = path.join(output, template), file = project + ".cspkg";
    cli("create", project, "--template", template, "--plugin-id", pluginId, "--peer-id", peer);
    const { key, fingerprint } = generate(template);
    try {
      const signed = cli("build", project, file, "--publisher", publisher, "--key", key,
        ...(pluginId === engine ? ["--include-python-sdk"] : []));
      const pkg = { pluginId, publisher, fingerprint, packageSha256: signed.packageSha256,
        contentSha256: signed.contentSha256, version: "0.1.0" };
      report.packages.push(pkg);
      packages.push({ ...pkg, file });
    } finally { await unlink(key); }
  }
  assert.notEqual(packages[0].fingerprint, packages[1].fingerprint);
  assert.ok(cli("check", ...packages.map(p => p.file), "--strict").compatible);
  pass();

  step("approve both packages and explicitly review the query and stream");
  const { page, center } = await launch();
  const card = id => center.locator('[data-extension-id="' + id + '"]');
  const method = (action, state) => card(board).locator('[data-series-link="' + board +
    ':use-' + action + '"][data-service-state="' + state + '"]');
  for (const pkg of packages) {
    await stage(pkg);
    await authorize(pkg.fingerprint);
    await running(pkg, card(pkg.pluginId));
  }
  for (const id of ["summary", "compare", "pulse", "anchor"]) {
    const pending = method(id, "pending");
    await pending.waitFor();
    const input = pending.locator('input[type="checkbox"]').first();
    if (!await input.isVisible()) await card(board).locator("[data-read-group] summary").click();
    await input.check();
    await pending.locator("button:enabled").first().click();
    await method(id, "approved").waitFor();
  }
  await page.keyboard.press("Escape");
  pass();

  step("start the ranking, filter and select a row by its original index");
  await page.locator(".ext-view-menu:visible").first().click();
  await page.getByRole("menuitemcheckbox").filter({ hasText: "Cross-market lab" }).click();
  const panel = page.locator("[data-method-workspace]").first();
  const wide = page.locator("[data-workspace-expand]").first();
  await wide.click();
  await page.locator("[data-workspace-wide]").waitFor();
  const ranking = panel.locator('[data-widget="compare"]');
  const stream = panel.locator('[data-widget="pulse"]');
  await ranking.locator("[data-surface-start]").waitFor();
  assert.equal(await panel.locator("iframe").count(), 0);
  await ranking.locator("[data-surface-start]").click();
  const frame = ranking.frameLocator("iframe");
  await frame.getByRole("button", { name: /ETH/ }).waitFor();
  assert.equal(await ranking.locator("iframe").getAttribute("sandbox"), "allow-scripts");
  assert.ok(await ranking.locator("iframe").evaluate(el => el.contentDocument === null));
  const confirm = ranking.locator("[data-surface-locate]");
  await confirm.filter({ hasText: "ETHUSDT" }).waitFor();
  await frame.getByRole("button", { name: "Reverse ranking" }).click();
  const filter = frame.getByRole("searchbox");
  await filter.fill("sol");
  assert.equal(await frame.locator("output button").count(), 1);
  await frame.locator("output button").click();
  await confirm.filter({ hasText: "SOLUSDT" }).waitFor();
  await filter.clear();
  const command = panel.locator("[data-workspace-command]");
  await command.waitFor();
  assert.equal(await panel.locator('[data-widget="anchor"] .ext-method-metrics').count(), 0);
  const pageBefore = await ranking.locator("iframe").getAttribute("src");
  await command.click();
  await panel.locator('[data-widget="anchor"] .ext-method-metrics').filter({ hasText: "46" }).waitFor();
  await ranking.locator('[data-surface-revision="2"]').waitFor();
  assert.equal(await ranking.locator("iframe").getAttribute("src"), pageBefore);
  await frame.locator("output button").filter({ hasText: "SOL" }).click();
  await confirm.filter({ hasText: "SOLUSDT" }).waitFor();
  await ranking.screenshot({ path: path.join(output, "ranking.png") });
  pass();

  step("redraw the canvas after subscription renewal, then stop without an automatic restart");
  await stream.locator("[data-surface-start]").click();
  await stream.locator('[data-surface-revision="2"] .ext-surface-choice').waitFor();
  const canvas = stream.frameLocator("iframe").locator("canvas");
  await canvas.click({ position: { x: 32, y: 50 } });
  const pixels = await canvas.evaluate(c => {
    const rgba = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
    let count = 0;
    for (let i = 3; i < rgba.length; i += 4) if (rgba[i]) count++;
    return count;
  });
  assert.ok(pixels > 100);
  report.canvasPixels = pixels;
  await stream.screenshot({ path: path.join(output, "timeline.png") });
  await page.locator("[data-workspace-wide]").screenshot({ path: path.join(output, "research.png") });
  const before = await ranking.locator("iframe").getAttribute("src");
  await wide.click();
  await page.locator("[data-workspace-wide]").waitFor({ state: "detached" });
  assert.equal(await ranking.locator("iframe").getAttribute("src"), before);
  assert.ok(await stream.locator("iframe").isVisible());
  await stream.locator("[data-surface-stop]").click();
  await stream.locator("iframe").waitFor({ state: "detached" });
  await ranking.locator("[data-surface-stop]").click();
  await panel.locator("iframe").waitFor({ state: "detached" });
  assert.ok(await stream.locator("[data-surface-start]").isVisible());
  pass();

  step("revoke each service and remove the publisher grants");
  await page.locator(".settings-btn:visible").first().click();
  await page.locator(".st-nav-item").filter({ hasText: /插件与扩展|Plugins/i }).first().click();
  for (const id of ["anchor", "pulse", "compare", "summary"]) {
    await method(id, "approved").locator("button").first().click();
    await method(id, "pending").waitFor();
  }
  for (const pid of [board, engine]) {
    await uninstallWithImpact(page, card(pid));
    await card(pid).waitFor({ state: "detached" });
    assert.equal(await installed(pid), undefined);
  }
  await close();
  pass();
}
