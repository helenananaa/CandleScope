/** Exercise actual desktop reviews in the separate, fresh publisher profile. */
import assert from "node:assert/strict";
import { readFile, unlink } from "node:fs/promises";
import path from "node:path";
import { uninstallWithImpact } from "./desktop-impact.mjs";

export async function exerciseComposition({
  output, report, testAuthors, running, installed, cli, generate, close, step, pass, registry, receipts, launch,
}) {
  const decisions = path.join(path.dirname(registry), "read-decisions.json");
  const readChoices = async () => JSON.parse(await readFile(decisions, "utf8").catch(e => {
    if (e.code === "ENOENT") return "{}";
    throw e;
  }));
  const packages = [];
  const sourceId = "test.releases", deskId = "test.desk", candleId = "test.channel";
  let page, center;
  const card = id => center.locator('[data-extension-id="' + id + '"]');
  const link = state => card(deskId).locator('[data-series-link][data-service-state="' + state + '"]');
  const archive = () => card(sourceId).locator("details.extension-history").filter({ hasText: "bitcoin" });
  const snapshot = () => page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/manage/unified/extensions")
    && r.request().method() === "POST" && r.ok()).then(r => r.json());

  step("build and verify a three-author pilot with a typed provider and two data packages");
  for (const [template, pluginId, peer] of [["shared-releases-ts", sourceId, deskId], ["release-desk", deskId, sourceId],
    ["rolling-channel", candleId, null]]) {
    const publisher = "author." + template;
    testAuthors.set(pluginId, publisher);
    const source = path.join(output, template), file = source + ".cspkg";
    const setup = cli("scaffold", source, "--template", template, "--name", template, "--plugin-id", pluginId,
      ...(peer ? ["--peer-id", peer] : []));
    const { key, fingerprint } = generate(template);
    try {
      const signed = cli("build", source, file, "--publisher", publisher, "--key", key);
      const proof = cli("verify-local", file, "--publisher", publisher, "--plugin-id", pluginId, "--fingerprint", fingerprint);
      assert.equal(proof.packageSha256, signed.packageSha256);
      const pkg = { pluginId, publisher, fingerprint, packageSha256: signed.packageSha256,
        contentSha256: signed.contentSha256, version: "0.1.0" };
      packages.push({ ...pkg, file, archive: setup.archiveSha256 });
      report.packages.push(pkg);
    } finally { await unlink(key); }
  }
  const files = packages.map(p => p.file);
  const lock = path.join(output, "accepted.lock.json");
  const locked = cli("check", ...files, "--strict", "--lock-out", lock);
  assert.equal(locked.lock.artifacts.length, 3);
  const doctor = cli("doctor", ...files);
  assert.ok(doctor.compatible && !doctor.executionTested);
  pass();

  step("confirm every bound fingerprint and observe the set in one activation");
  ({ page, center } = await launch());
  await center.locator(".pc-toolbar-actions button").last().click();
  await center.locator('input[type="file"]').setInputFiles([...files, lock]);
  const plan = center.locator("[data-set-plan]");
  await plan.waitFor();
  const apply = plan.locator("[data-set-apply]");
  for (const pkg of packages) {
    const member = plan.locator('[data-set-member="' + pkg.pluginId + '"]');
    const box = member.locator('input[type="checkbox"]');
    const input = member.locator("[data-local-review] input");
    assert.ok(await apply.isDisabled() && await box.isDisabled());
    assert.equal(await input.inputValue(), "");
    await input.fill(pkg.fingerprint);
    await box.check();
  }
  await page.locator(".st-panel").screenshot({ path: path.join(output, "set-review.png") });
  await apply.click();
  await plan.waitFor({ state: "detached" });
  const active = [];
  for (const pkg of packages) active.push((await running(pkg, card(pkg.pluginId))).generation);
  assert.equal(new Set(active).size, 3);
  assert.deepEqual(await readChoices(), {});
  pass();

  step("retain explicit sharing and archive evidence without retaining tickets");
  const pending = link("pending");
  await pending.waitFor();
  const select = pending.locator("select[data-read-duration]");
  assert.equal(await select.inputValue(), "once");
  await select.selectOption("remember");
  await pending.locator('input[type="checkbox"]').check();
  await pending.locator("button").click();
  await link("approved").waitFor();
  const history = archive();
  await history.locator("summary").click();
  assert.equal(await history.locator("select").inputValue(), "once");
  await history.locator("select").selectOption("remember");
  await history.locator("input").fill(packages[0].archive);
  await history.locator("button").click();
  await history.locator("input").waitFor({ state: "detached" });
  await card(deskId).locator("[data-series-load]").click();
  await card(deskId).locator(".extension-series [role=status] dd").first().waitFor();
  const prior = await snapshot();
  const shared = doc => doc.contributions.find(r => r.pluginId === deskId && r.id === "activity");
  assert.equal(shared(prior).modes.join("/"), "live/alert/replay/backtest");
  assert.equal(prior.contributions.filter(r => r.pluginId === candleId && r.candleSnapshot).length, 3);
  const saved = await readChoices();
  assert.equal(Object.keys(saved).length, 2);
  for (const [token] of Object.values(saved)) receipts.add(token);
  await close();
  pass();

  step("restart with fresh instances and sample only the live isolated job");
  ({ page, center } = await launch());
  await link("approved").waitFor();
  const current = await snapshot();
  assert.equal(shared(prior).signalId, shared(current).signalId);
  assert.equal(shared(prior).history[0].snapshotId, shared(current).history[0].snapshotId);
  assert.notEqual(shared(prior).history[0].approvalId, shared(current).history[0].approvalId);
  assert.notEqual(shared(prior).instanceId, shared(current).instanceId);
  for (const [i, pkg] of packages.entries()) assert.equal((await installed(pkg.pluginId)).generation, active[i]);
  await card(deskId).locator("[data-series-load]").click();
  await card(deskId).locator(".extension-series [role=status] dd").first().waitFor();
  const diagnostic = center.locator("[data-plugin-diagnostics]");
  const received = page.waitForResponse(r => r.url().endsWith("/manage/unified/diagnostics") && r.request().method() === "POST");
  await diagnostic.locator(":scope > summary").click();
  const info = await (await received).json();
  assert.equal(info.host.contracts.fingerprint, doctor.contracts.fingerprint);
  assert.ok(!info.mode.marketplace && !info.mode.practice && info.mode.publisherPreview);
  const entry = info.plugins.find(p => p.id === sourceId).entries[0];
  assert.ok(entry.resources.peakMemoryBytes > 0 && entry.isolated);
  assert.equal(info.plugins.find(p => p.id === deskId).activeLinks, 1);
  assert.ok(entry.calls.completed >= 1 && entry.calls.limit === 4);
  report.resources = entry.resources;
  report.calls = entry.calls;
  report.contract = info.host.contracts.fingerprint;
  report.savedReads = Object.keys(saved).length;
  assert.doesNotMatch(JSON.stringify(info), /receiptId|instanceId|isolationId|BTCUSDT|apiKey/);
  const sample = diagnostic.locator('[data-runtime-plugin="' + sourceId + '"]');
  await sample.getByText(/MiB/).first().waitFor();
  await sample.screenshot({ path: path.join(output, "job.png") });
  await diagnostic.locator(":scope > summary").click();
  pass();

  step("revoke both remembered decisions and uninstall without residual read proofs");
  await link("approved").locator("button").click();
  await link("pending").waitFor();
  await archive().locator("summary").click();
  await archive().locator("button").click();
  await archive().locator("input").waitFor();
  assert.deepEqual(await readChoices(), {});
  for (const pid of [deskId, sourceId, candleId]) {
    await uninstallWithImpact(page, card(pid));
    await card(pid).waitFor({ state: "detached" });
    assert.equal(await installed(pid), undefined);
  }
  await close();
  pass();
}
