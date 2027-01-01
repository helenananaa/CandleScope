/** P7 acceptance against a relocated, packaged application with a fresh profile. */
import assert from "node:assert/strict";
import { uninstallWithImpact } from "./desktop-impact.mjs";
import { unlink } from "node:fs/promises";
import path from "node:path";

export async function exerciseScanners({
  output, report, testAuthors, launch, stage, authorize, running, installed, cli, generate, close, step, pass,
}) {
  async function author(lang, template) {
    const pluginId = "example." + template;
    const name = "Activity scan · " + lang;
    const publisher = "demo." + lang.toLowerCase();
    const version = "0.1.0";
    testAuthors.set(pluginId, publisher);
    const dir = path.join(output, template);
    const file = path.join(output, template + "-" + version + ".cspkg");
    const scaffold = cli("scaffold", dir, "--template", template, "--name", name, "--plugin-id", pluginId);
    const { key, fingerprint } = generate(template);
    try {
      const signed = cli("build", dir, file, "--publisher", publisher, "--key", key,
        ...(lang === "Python" ? ["--include-python-sdk"] : []));
      const verified = cli("verify-local", file, "--publisher", publisher, "--plugin-id", pluginId, "--fingerprint", fingerprint);
      assert.ok(verified.fingerprintMatched && !verified.publisherVerified);
      assert.equal(signed.packageSha256, verified.packageSha256);
      const pkg = { name, pluginId, version, publisher, fingerprint, archive: scaffold.archiveSha256,
        packageSha256: signed.packageSha256, contentSha256: signed.contentSha256 };
      report.packages.push(pkg);
      return { ...pkg, file };
    } finally { await unlink(key); }
  }

  step("scaffold and sign two scanner packages with identical release evidence");
  const py = await author("Python", "activity-scan");
  const ts = await author("TypeScript", "activity-scan-ts");
  assert.notEqual(py.fingerprint, ts.fingerprint);
  assert.equal(py.archive, ts.archive);
  pass();

  const traffic = { live: 0, research: 0, single: 0 };
  let page, center;
  const studio = () => page.locator(".indicator-scanner");
  const card = pkg => center.locator(".extension-item").filter({ hasText: pkg.name });
  const run = () => studio().locator("[data-scan-run]");
  const rows = () => studio().locator("[data-scan-asset]");
  const history = () => studio().getByRole("radio", { name: /历史对比|Compare dates/ });
  const live = () => studio().getByRole("radio", { name: /实时|Live/ });
  const open = pkg => card(pkg).locator("[data-open-scanner]").click();
  const capture = name => studio().screenshot({ animations: "disabled", path: path.join(output, name + ".png") });
  async function ready() {
    ({ page, center } = await launch());
    page.on("request", req => {
      const url = new URL(req.url());
      if (url.pathname.endsWith("/extensions/scan")) traffic[req.postDataJSON().mode]++;
      if (url.pathname.endsWith("/extensions/read")) traffic.single++;
    });
  }
  async function execute(expected) {
    const response = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/extensions/scan"));
    const start = performance.now();
    await run().click();
    const r = await response;
    assert.equal(r.status(), 200);
    const data = await r.json();
    assert.equal(data.mode, expected);
    await studio().locator("[data-scan-results]").waitFor();
    assert.equal(await rows().count(), data.rows.length);
    return { data, ms: Math.round(performance.now() - start) };
  }
  async function closeScan() {
    await page.keyboard.press("Escape");
    await studio().waitFor({ state: "detached" });
  }
  async function approve(pkg) {
    const archive = studio().locator(".extension-history");
    if (!await archive.locator("input").isVisible()) await archive.locator("summary").click();
    await archive.locator("input").fill(pkg.archive);
    await archive.locator("button").click();
    await archive.locator("input").waitFor({ state: "detached" });
    if (await archive.locator("button").isVisible()) await archive.locator("summary").click();
  }
  step("install independent Python and TypeScript scanners without automatic reads");
  await ready();
  for (const pkg of [ts, py]) {
    await stage(pkg);
    await authorize(pkg.fingerprint);
    await running(pkg, card(pkg));
    await card(pkg).locator("[data-open-scanner]").waitFor();
  }
  assert.deepEqual(traffic, { live: 0, research: 0, single: 0 });
  pass();

  step("rank six assets, keep zero distinct from missing and filter without another request");
  await open(ts);
  const first = await execute("live");
  report.firstLiveMs = first.ms;
  const values = data => data.rows.map(r => r.reading.value);
  assert.deepEqual(values(first.data), [72, 54, 87, 0, null, 23]);
  assert.equal(await rows().first().getAttribute("data-scan-asset"), "SOL");
  assert.equal(await studio().locator('[data-hit="true"]').count(), 3);
  assert.equal(await studio().locator('[data-state="missing"]').count(), 1);
  await capture("live");
  await studio().getByRole("radio", { name: /命中|Matches/ }).click();
  assert.equal(await rows().count(), 3);
  await studio().locator("[data-scan-sort]").click();
  assert.equal(await rows().first().getAttribute("data-scan-asset"), "ETH");
  assert.equal(traffic.live, 1);
  await studio().locator('[data-scan-select="BNB"]').click();
  await rows().first().waitFor({ state: "detached" });
  await studio().getByRole("button", { name: /重置|Reset/ }).click();
  await closeScan();
  await open(py);
  assert.deepEqual(values((await execute("live")).data), values(first.data));
  pass();

  step("compare the same as-of releases and corrections with separate approvals");
  const ledgers = [];
  for (const pkg of [py, ts]) {
    if (pkg === ts) await open(pkg);
    await history().click();
    assert.ok(await run().isDisabled());
    await approve(pkg);
    const result = await execute("research");
    assert.equal(result.data.archiveSha256, pkg.archive);
    assert.deepEqual(values(result.data), [76, 59, 37, 0, null, null]);
    assert.equal(await studio().locator('[data-state="withdrawn"]').count(), 1);
    assert.equal(await studio().locator("svg.scan-trend").count(), 6);
    ledgers.push(result.data.rows.map(({ snapshotId, ...rest }) => { assert.ok(snapshotId); return rest; }));
    if (pkg === ts) {
      report.firstResearchMs = result.ms;
      report.researchReceipt = result.data.receiptId;
      await capture("research");
      await studio().locator('[data-scan-asset="BTC"] button').click();
      await studio().locator(".scan-evidence").waitFor();
      await capture("evidence");
      await studio().locator("[data-scan-until]").fill("2025-01-10T08:30");
      const corrected = (await execute("research")).data;
      assert.deepEqual(values(corrected).slice(0, 2), [54, 32]);
      await studio().locator("[data-scan-until]").fill("2025-01-10T08:29:59");
      assert.deepEqual(values((await execute("research")).data).slice(0, 2), [60, 32]);
      await studio().getByRole("button", { name: /重置|Reset/ }).click();
      await history().click();
      assert.equal((await execute("research")).data.receiptId, report.researchReceipt);
    }
    await closeScan();
  }
  assert.deepEqual(ledgers[0], ledgers[1]);
  pass();

  step("open the strategy research entry, repeat a pinned result and revoke it");
  await page.keyboard.press("Escape");
  await page.goto(new URL("/strategy.html", page.url()).href, { waitUntil: "load" });
  const action = page.locator('[data-open-scanner="research"]:visible');
  await action.waitFor();
  await action.click();
  const picker = studio().locator("select").first();
  await picker.selectOption(ts.pluginId + ":leaders");
  if (await history().getAttribute("aria-checked") !== "true") await history().click();
  assert.equal((await execute("research")).data.receiptId, report.researchReceipt);
  await studio().locator(".extension-history summary").click();
  await studio().getByRole("button", { name: /撤销档案信任|Revoke archive/ }).click();
  await rows().first().waitFor({ state: "detached" });
  assert.ok(await run().isDisabled());
  await closeScan();
  await close();
  pass();

  step("restart with no automatic scans, no result restored and no archive approval");
  const before = { ...traffic };
  await ready();
  await open(py);
  await history().waitFor();
  assert.equal(await history().getAttribute("aria-checked"), "true");
  assert.ok(await run().isDisabled());
  assert.equal(await rows().count(), 0);
  assert.deepEqual(traffic, before);
  await live().click();
  assert.deepEqual(values((await execute("live")).data), values(first.data));
  assert.equal(traffic.single, 0);
  report.traffic = { ...traffic };
  await closeScan();
  pass();

  step("uninstall both independent scanners and remove the visible actions");
  for (const pkg of [ts, py]) {
    await uninstallWithImpact(page, card(pkg));
    await card(pkg).waitFor({ state: "hidden" });
    assert.equal(await installed(pkg.pluginId), undefined);
  }
  assert.equal(await center.locator("[data-open-scanner]").count(), 0);
  await close();
  pass();
}
