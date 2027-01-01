/** Windows-only exercise in the fresh publisher profile created by the caller.
 * The dialog helper is scoped to this child PID and this exact synthetic trade.
 */
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { unlink } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const invoke = promisify(execFile);
const helper = fileURLToPath(new URL("./desktop-practice-prompt.ps1", import.meta.url));

export async function exercisePractice({
  executable, output, report, testAuthors, launch, stage, authorize, running, installed, cli, generate, close, step, pass,
}) {
  assert.equal(process.platform, "win32");
  async function author(template, name, publisher) {
    const pluginId = "example." + template;
    const version = "0.1.0";
    testAuthors.set(pluginId, publisher);
    const dir = path.join(output, template);
    const file = path.join(output, template + "-" + version + ".cspkg");
    cli("scaffold", dir, "--template", template, "--name", name, "--plugin-id", pluginId);
    const { key, fingerprint } = generate(template);
    try {
      const signed = cli("build", dir, file, "--publisher", publisher, "--key", key);
      const checked = cli("verify-local", file, "--publisher", publisher, "--plugin-id", pluginId, "--fingerprint", fingerprint);
      assert.ok(checked.fingerprintMatched && !checked.executorsAttached);
      assert.equal(signed.packageSha256, checked.packageSha256);
      const pkg = { name, pluginId, version, publisher, fingerprint,
        packageSha256: signed.packageSha256, contentSha256: signed.contentSha256 };
      report.packages.push(pkg);
      return { ...pkg, file };
    } finally { await unlink(key); }
  }

  step("scaffold two independent data-only authors");
  const view = await author("practice-balance", "Practice balance", "demo.reader");
  const ticket = await author("practice-ticket", "Spot rehearsal", "demo.exercise");
  assert.notEqual(view.fingerprint, ticket.fingerprint);
  pass();
  let page, center, app;
  let reads = 0, previews = 0;
  const desk = () => page.locator(".exercise-dialog");
  const at = selector => desk().locator("[data-exercise-" + selector + "]");
  const item = pkg => center.locator(".extension-item").filter({ hasText: pkg.name });
  const open = pkg => item(pkg).locator("[data-open-exercise]").click();
  const capture = name => desk().screenshot({ animations: "disabled", path: path.join(output, name + ".png") });
  const available = async value => {
    const field = at("available");
    await field.waitFor();
    assert.equal((await field.innerText()).trim(), value + " USDT");
  };
  const leave = async () => {
    await page.keyboard.press("Escape");
    await desk().waitFor({ state: "detached" });
  };
  const activity = () => desk().getByRole("radio", { name: /操作记录|Activity log/ }).click();
  const start = async () => {
    ({ app, page, center } = await launch(true));
    page.setDefaultTimeout(18_000);
    page.on("request", r => {
      if (!r.url().endsWith("/extensions/practice")) return;
      const { action } = r.postDataJSON();
      if (action === "read") reads++;
      if (action === "prepare") previews++;
    });
    await center.locator("[data-exercise-center]").waitFor();
  };

  step("ordinary publisher preview blocks activation without exercise opt-in");
  ({ app, page, center } = await launch(false));
  await stage(ticket);
  assert.ok(await center.locator("[data-local-review] input").isDisabled());
  assert.equal(await center.locator("[data-exercise-center]").count(), 0);
  await close();
  pass();

  step("approve both authors separately without initiating account reads or orders");
  await start();
  for (const pkg of [view, ticket]) {
    await stage(pkg);
    await authorize(pkg.fingerprint);
    await running(pkg, item(pkg));
    await item(pkg).locator("[data-open-exercise]").waitFor();
  }
  assert.equal(reads + previews, 0);
  pass();

  step("grant a restricted viewer only funds and independently revoke it");
  await open(view);
  await at("grant").waitFor();
  assert.equal(await at("available").count(), 0);
  for (const key of ["positions", "fills"]) await at('field="' + key + '"').uncheck();
  await capture("scope");
  await at("grant").click();
  await available("10000");
  assert.equal(await at("ticket").count(), 0);
  assert.equal(await desk().locator(".exercise-block").count(), 0);
  await at("revoke").click();
  await at("grant").waitFor();
  assert.equal(await at("available").count(), 0);
  await leave();
  pass();

  step("reject an oversized request and preview a 300 USDT order without a fill");
  await open(ticket);
  const begin = performance.now();
  await at("grant").click();
  await available("10000");
  report.firstViewMs = Math.round(performance.now() - begin);
  assert.equal(await at("prepare").count(), 0);
  await at("arm").click();
  await at("price").fill("120000");
  await at("prepare").click();
  await desk().getByText(/请检查可用资金和交易限额|Check available funds/).waitFor();
  assert.equal(await at("confirm").count(), 0);
  const prepare = async () => {
    await at("price").fill("60000");
    const start = performance.now();
    await at("prepare").click();
    await at("review").waitFor();
    report.firstPreviewMs ??= Math.round(performance.now() - start);
    assert.match(await at("net").innerText(), /300\.3/);
    return at("review").getAttribute("data-exercise-review");
  };
  const cancelled = await prepare();
  await available("10000");
  await capture("review");
  pass();

  async function decide(reference, choice) {
    assert.match(reference, /^[a-f0-9]{32}$/);
    // Playwright may launch through cmd.exe. Only target the Electron main process.
    const ownerPid = await app.evaluate(() => process.pid);
    await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().find(w => w.isVisible())?.focus());
    await at("confirm").click();
    const reply = await invoke(path.join(process.env.SystemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
      ["-NoProfile", "-NonInteractive", "-File", helper, "-ExerciseProcess", String(ownerPid),
        "-ReviewId", reference, "-Choice", choice],
      { windowsHide: true, timeout: 25_000, env: { ...process.env, CANDLESCOPE_QA_EXERCISE_BINARY: executable } });
    assert.ok(reply.stdout.includes("Native rehearsal prompt matched " + reference + " " + choice));
    await at('outcome="' + (choice === "accept" ? "filled" : "cancelled") + '"').waitFor();
    report.confirmations.push(choice);
  }
  report.confirmations = [];
  step("cancel the actual Windows prompt and observe the original balance");
  await decide(cancelled, "cancel");
  await available("10000");
  assert.equal(await at("fill").count(), 0);
  pass();

  step("explicitly accept a new Windows prompt and record exactly one native fill");
  const accepted = await prepare();
  assert.notEqual(accepted, cancelled);
  await decide(accepted, "accept");
  await available("9699.7");
  assert.equal(await at("fill").count(), 1);
  assert.equal(await at("position").count(), 1);
  assert.match(await at("fill").innerText(), /0\.3 USDT/);
  await capture("filled");
  pass();

  step("global pause retires an unconfirmed proposal");
  await prepare();
  await at("stop").click();
  await desk().getByRole("button", { name: /解除暂停|Resume practice/ }).waitFor();
  assert.equal(await at("confirm").count(), 0);
  await activity();
  await at("audit").waitFor();
  assert.equal(await at('event="filled"').count(), 1);
  assert.equal(await at('event="cancelled"').count(), 1);
  assert.equal(await at('event="pending"').count(), 0);
  await at('event="filled"').locator("summary").first().click();
  await capture("history");
  await leave();
  await close();
  pass();

  step("restart paused, inspect the committed ledger only after a new read decision");
  const traffic = { reads, previews };
  await start();
  await open(ticket);
  await at("grant").waitFor();
  assert.equal(await at("available").count(), 0);
  assert.deepEqual({ reads, previews }, traffic);
  await desk().getByRole("button", { name: /解除暂停|Resume practice/ }).waitFor();
  await at("grant").click();
  await available("9699.7");
  assert.equal(await at("fill").count(), 1);
  await at("stop").click();
  await at("arm").waitFor();
  assert.equal(await at("prepare").count(), 0);
  await leave();
  pass();

  step("uninstall both signed packages and retain an independent host receipt");
  for (const pkg of [ticket, view]) {
    await item(pkg).getByRole("button", { name: /^(卸载|Uninstall)$/ }).click();
    await item(pkg).waitFor({ state: "hidden" });
    assert.equal(await installed(pkg.pluginId), undefined);
  }
  await center.locator("[data-exercise-center]").click();
  await activity();
  await at("audit").waitFor();
  assert.equal(await at('event="filled"').count(), 1);
  report.traffic = { reads, previews };
  await leave();
  await close();
  pass();
}
