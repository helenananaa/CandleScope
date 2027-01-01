/** P6 smoke for an offline static market. Only the installed UI grants access. */
import assert from "node:assert/strict";
import { uninstallWithImpact } from "./desktop-impact.mjs";
import path from "node:path";

const board = "example.funding-board";
const rates = "example.funding-rates";
const local = "independent.close-average";

export async function exerciseServices({
  output, distribution, report, step, pass, installed, launch, close, readJson, cli, installLocal,
}) {
  const file = name => path.join(distribution, name);
  const source = (await readJson(file("roots.json"))).marketplaces[0];
  const traffic = { cells: 0, reads: 0, remote: 0 };
  step("check four signed indexes and the two distinct market publishers");
  report.indexes = [1, 2, 3, 4].map(i => cli("market-verify", file("index-" + i + ".json"),
    "--market-id", source.marketplaceId, "--roots", file("roots.json")));
  const releases = await readJson(file("index-4.json"));
  assert.deepEqual(report.indexes.map(i => [i.sequence, i.releases, i.revocations]),
    [[1, 2, 0], [2, 3, 0], [3, 3, 1], [4, 5, 1]]);
  assert.equal(new Set([...releases.publishers.map(p => p.keyId), source.keyId]).size, 3);
  report.market = { id: source.marketplaceId, keyId: source.keyId };
  report.marketReleases = releases.releases.map(r => ({
    pluginId: r.pluginId, version: r.version, publisherId: r.publisherId, packageSha256: r.artifact.sha256,
  }));
  pass();

  let page, center;
  async function open() {
    ({ page, center } = await launch());
    page.on("request", req => {
      const url = new URL(req.url());
      if (url.host === new URL(source.indexUrl).host) traffic.remote++;
      if (url.pathname.endsWith("/extensions/read")) {
        traffic.reads++;
        if (req.postDataJSON().panelId) traffic.cells++;
      }
    });
  }
  const shot = (target, name) => target.screenshot({ animations: "disabled", path: path.join(output, name + ".png") });
  const discover = () => center.getByRole("tab", { name: /发现插件|Discover/i }).click();
  const library = () => center.getByRole("tab", { name: /我的插件|Installed/i }).click();
  const sourceCard = () => center.locator("[data-marketplace-source]").first();
  const product = id => center.locator('[data-marketplace-plugin="' + id + '"]');
  const access = state => center.locator('[data-marketplace-access="' + state + '"]');
  const entry = name => center.locator(".extension-item").filter({
    has: page.locator("header strong").filter({ hasText: name }),
  });
  const boardCard = () => entry("Funding board");
  const link = state => boardCard().locator('[data-service-state="' + state + '"]');
  const map = () => page.locator('[data-ext-panel="example.funding-board:board"]');
  const menu = () => page.locator(".ext-view-menu:visible").first();
  async function settings() {
    await page.locator(".settings-btn:visible").first().click();
    await page.locator(".st-nav-item").filter({ hasText: /插件与扩展|Plugins/i }).first().click();
    await center.waitFor();
  }
  async function post(suffix, fn, success = true) {
    const response = page.waitForResponse(r => r.request().method() === "POST" && new URL(r.url()).pathname.endsWith(suffix));
    const [, result] = await Promise.all([fn(), response]).catch(error => {
      throw new Error("Waiting for " + suffix + " · " + error.message);
    });
    assert.equal(result.ok(), success, suffix + " returned " + result.status());
  }
  async function switchMarket(on) {
    await post("/marketplace/session", () => access(on ? "enable" : "pause").click());
    await access(on ? "pause" : "enable").waitFor();
  }
  async function importIndex(n, success = true) {
    await post("/" + source.marketplaceId + "/index", () =>
      sourceCard().locator("input[type=file]:enabled").setInputFiles(file("index-" + n + ".json")), success);
    if (success) await sourceCard().getByText(new RegExp("#" + n + "\\b")).waitFor();
  }
  async function install(id, version) {
    const item = product(id);
    const name = id.slice("example.".length) + "-" + version + ".cspkg";
    const prefix = "/marketplace/" + id + "/";
    // A new catalog can render before the previous mutation has finished
    // refreshing management status. setInputFiles alone skips actionability.
    await post(prefix + version + "/artifact", () => item.locator("input[type=file]:enabled").setInputFiles(file(name)));
    await item.locator("[data-marketplace-contributions]").waitFor();
    await post(prefix + "apply", () => item.locator("[data-marketplace-apply]").click());
    const previous = await installed(id);
    assert.notEqual(previous?.version, version);
    const release = report.marketReleases.find(r => r.pluginId === id && r.version === version);
    const dialog = page.getByRole("alertdialog").filter({ hasText: id });
    async function review() {
      await item.locator("[data-marketplace-activate]").click();
      await dialog.waitFor();
      const message = await dialog.innerText();
      assert.ok(message.includes(version) && message.includes(release.packageSha256));
      assert.ok(await dialog.locator(".ui-dialog-body").evaluate(el => el.scrollWidth <= el.clientWidth + 1),
        "The approval must not require horizontal scrolling");
      if (id === board && version === "0.1.1") {
        assert.ok(message.includes(board + "/rates") && message.includes(board + "/board"));
      }
    }
    await review();
    if (id === board && version === "0.1.1") {
      await dialog.getByRole("button", { name: /^(取消|Cancel)$/i }).click();
      await dialog.waitFor({ state: "hidden" });
      assert.equal((await installed(id)).packageSha256, previous.packageSha256);
      await library();
      await link("approved").waitFor();
      await discover();
      await review();
      report.cancelPreserved = true;
    }
    await post(prefix + "activate", () =>
      dialog.getByRole("button", { name: /激活并观察|Activate and observe/i }).click());
    await item.locator('[data-marketplace-candidate-phase="active"]').waitFor();
    const record = await installed(id);
    assert.equal(record.version, version);
    assert.equal(record.marketplace.marketplaceId, source.marketplaceId);
    assert.equal(record.packageSha256, release.packageSha256);
    assert.equal(record.localPublisher, undefined);
  }
  async function approve() {
    const card = link("pending");
    const grant = card.getByRole("button", { name: /允许共享|Allow sharing/i });
    await grant.waitFor();
    assert.ok(await grant.isDisabled());
    await card.locator('input[type=checkbox]').check();
    await post("/extensions/service", () => grant.click());
    await link("approved").waitFor();
  }
  step("enable the market separately, keep a local plugin running and reject an index gap");
  await open();
  await installLocal();
  await discover();
  await access("enable").waitFor();
  assert.equal(await product(board).count(), 0);
  await switchMarket(true);
  if (source.offlineOnly) assert.equal(await center.locator("[data-marketplace-refresh]").count(), 0);
  await importIndex(2, false);
  await center.getByText(/按顺序导入签名索引|Import signed indexes in order/i).waitFor();
  await importIndex(1);
  await product(board).waitFor();
  if (source.offlineOnly) assert.equal(await center.locator("[data-marketplace-prepare]").count(), 0);
  assert.equal(await installed(board), undefined);
  await shot(sourceCard(), "market");
  await shot(product(board), "candidate");
  pass();

  step("install the consumer first, show an unavailable dependency and leave unrelated code active");
  await install(board, "0.1.0");
  await library();
  await link("SERVICE_UNAVAILABLE").waitFor();
  await shot(boardCard(), "unavailable");
  assert.ok((await installed(local)).enabled);
  await discover();
  await install(rates, "0.1.0");
  await library();
  await link("pending").waitFor();
  await shot(boardCard(), "review");
  assert.equal(traffic.reads, 0);
  await approve();
  assert.equal(traffic.reads, 0);
  pass();

  step("read only the approved field through the native preview and six-asset heatmap");
  await post("/extensions/read", () => boardCard().getByRole("button", { name: /预览最新值|Preview latest/i }).click());
  await boardCard().getByText(/0[.,]012 %/).waitFor();
  assert.ok(!(await boardCard().innerText()).includes("contracts"));
  await shot(boardCard(), "shared");
  await page.keyboard.press("Escape");
  await menu().click();
  const start = performance.now();
  await page.getByRole("menuitemcheckbox").filter({ hasText: "Funding board" }).click();
  await map().locator('.ext-heat-grid[aria-busy="false"]').waitFor();
  report.firstMapMs = Math.round(performance.now() - start);
  assert.equal(await map().locator("[data-ext-asset]").count(), 6);
  assert.equal(await map().locator('[data-ext-asset="ADA"]').getAttribute("data-tone"), "flat");
  assert.equal(await map().locator('[data-ext-asset="DOT"]').getAttribute("data-tone"), "empty");
  assert.equal(await map().getByRole("alert").count(), 0);
  assert.equal(traffic.cells, 6);
  // The fixed panel is already visible. Capture its bounds independently of chart animation.
  const clip = await map().boundingBox();
  assert.ok(clip && clip.width > 0 && clip.height > 0);
  await page.screenshot({ path: path.join(output, "funding.png"), clip });
  pass();

  step("stop an active link and pause the marketplace without stopping the local author");
  await settings();
  await post("/extensions/service", () => link("approved").getByRole("button", { name: /停止共享|Stop sharing/i }).click());
  await link("pending").waitFor();
  await map().waitFor({ state: "detached" });
  await approve();
  await map().waitFor();
  assert.equal(await map().locator("[data-ext-asset]").count(), 0);
  await discover();
  await switchMarket(false);
  await map().waitFor({ state: "detached" });
  await library();
  await entry("Independent average").locator('[data-local-approval="active"]').waitFor();
  assert.ok((await installed(local)).enabled);
  await discover();
  await switchMarket(true);
  await library();
  await link("pending").waitFor();
  await approve();
  await close();
  pass();

  step("restart paused, revalidate the offline cache and replace the consumer only after review");
  await open();
  await discover();
  await access("enable").waitFor();
  await switchMarket(true);
  await sourceCard().getByText(/#1\b/).waitFor();
  await library();
  await link("pending").waitFor();
  await approve();
  await discover();
  await importIndex(2);
  await install(board, "0.1.1");
  await library();
  await link("pending").waitFor();
  await approve();
  pass();

  step("withdraw a signed provider, reject rollback and require matching replacement versions");
  await discover();
  await importIndex(3);
  await product(rates).locator('[data-marketplace-candidate-phase="quarantined"]').waitFor();
  await shot(product(rates), "quarantine");
  await importIndex(2, false);
  await library();
  await link("SERVICE_UNAVAILABLE").waitFor();
  await discover();
  await importIndex(4);
  await product(rates).getByText(/0\.1\.1 · GPL/).waitFor();
  await install(rates, "0.1.1");
  await library();
  await link("SERVICE_VERSION").waitFor();
  await discover();
  await install(board, "0.1.2");
  await library();
  await link("pending").waitFor();
  assert.equal(traffic.reads, 7);
  await approve();
  await post("/extensions/read", () => boardCard().getByRole("button", { name: /预览最新值|Preview latest/i }).click());
  await boardCard().getByText(/0[.,]012 %/).waitFor();
  assert.equal(traffic.remote, 0);
  report.traffic = { ...traffic };
  pass();

  step("remove the active source first and retire both market packages and the local control");
  for (const [name, id] of [["Funding data", rates], ["Funding board", board], ["Independent average", local]]) {
    await uninstallWithImpact(page, entry(name));
    await entry(name).waitFor({ state: "detached" });
    if (id === rates) await link("SERVICE_UNAVAILABLE").waitFor();
    assert.equal(await installed(id), undefined);
  }
  await menu().waitFor({ state: "detached" });
  await close();
  pass();
}
