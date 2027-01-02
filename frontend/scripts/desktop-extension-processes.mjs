/** Windows-only observations of a disposable desktop test process tree. */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const query = (body, inputs) => {
  assert.equal(process.platform, "win32");
  const shell = path.join(process.env.SystemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
  const child = spawnSync(shell, ["-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop'\n" + body],
    { windowsHide: true, encoding: "utf8", timeout: 110_000, env: { ...process.env, ...inputs } });
  assert.equal(child.status, 0, child.stderr || child.error?.message);
  return JSON.parse(child.stdout.trim());
};

// Follow only Python hosts descended from the packaged backend. The first
// process is included, so an empty result can never be accepted as a sample.
export function pythonTree(backend) {
  assert.ok(Number.isSafeInteger(backend) && backend > 0);
  const ids = query(
    '$all=@(Get-CimInstance -ClassName Win32_Process -Filter "Name=\'python.exe\' OR Name=\'pythonw.exe\'")\n' +
    '$tree=@($all | Where-Object ProcessId -eq ([int]$env:TEST_BACKEND))\n' +
    'do {\n' +
    '  $new=@($all | Where-Object { $_.ParentProcessId -in $tree.ProcessId -and $_.ProcessId -notin $tree.ProcessId })\n' +
    '  $tree+=$new\n' +
    '} while ($new.Count)\n' +
    'ConvertTo-Json -InputObject @($tree | ForEach-Object ProcessId | Sort-Object) -Compress',
    { TEST_BACKEND: String(backend) });
  assert.ok(ids.includes(backend), "No packaged backend process");
  return ids;
}

export async function awaitStopped(ids, started) {
  function active(pid) {
    try { process.kill(pid, 0); return true; }
    catch (error) {
      if (error.code === "ESRCH") return false;
      throw error;
    }
  }
  while (ids.some(active) && performance.now() - started < 30_000) await delay(200);
  assert.deepEqual(ids.filter(active), [], "An owned desktop process remained after normal exit");
  return Math.ceil(performance.now() - started);
}

// A click in the normal app starts a second *real* desktop, not a Playwright
// session. Check its parent, exact executable, command line, fresh profile and
// visible main window before requesting a normal window close. No global keys.
export async function checkPreviewWindow({ app, page, center, executable, output }) {
  const profile = path.join(output, "normal", "CandleScope Publisher Preview");
  const marker = path.join(profile, ".candlescope-publisher-preview");
  await assert.rejects(readFile(marker), { code: "ENOENT" });
  const button = center.locator("[data-open-publisher-preview]");
  await button.click();
  const confirm = page.locator('[role="alertdialog"] button').last();
  await confirm.click();
  // Playwright may wrap the executable in cmd.exe on Windows.
  const pid = await app.evaluate(() => process.pid);
  assert.ok(Number.isSafeInteger(pid) && pid > 0);
  const child = query(
    '$end=(Get-Date).AddSeconds(90)\n' +
    '$where="ParentProcessId=$([int]$env:TEST_PARENT) AND Name=\'CandleScope.exe\'"\n' +
    '$seen=$null;$early=$false;$watch=[Diagnostics.Stopwatch]::StartNew()\n' +
    'do {\n' +
    '  $found=@(Get-CimInstance -ClassName Win32_Process -Filter $where | Where-Object {\n' +
    '    $_.ExecutablePath -eq $env:TEST_BINARY -and $_.CommandLine -match "(^|\\s)--publisher-preview(\\s|$)" -and $_.CommandLine -notmatch "--type="\n' +
    '  })\n' +
    '  if ($found.Count -gt 1) {throw "Unexpected number of preview children"}\n' +
    '  if ($found.Count -eq 1) {\n' +
    '    $main=Get-Process -Id $found[0].ProcessId -ErrorAction Stop\n' +
    '    if ($main.Path -ne $env:TEST_BINARY) {throw "Image changed"}\n' +
    // Chromium can create an earlier native window before navigation. Only
    // target the titled workspace from index.html, then time the same exit.
    '    $visible=($main.MainWindowHandle -ne [IntPtr]::Zero)\n' +
    '    $loaded=($main.MainWindowTitle -like "* *CandleScope")\n' +
    '    if ($visible -and !$loaded) { $early=$true }\n' +
    '    if ($visible -and $loaded -and (Test-Path -LiteralPath $env:TEST_REGISTRY)) {\n' +
    '      if ((Get-Content -LiteralPath $env:TEST_MARKER -Raw) -ne "candlescope.publisher-preview/1") {throw "Unmarked profile"}\n' +
    '      $seen=$main.Id\n' +
    '      if (-not $main.CloseMainWindow()) {throw "Window close failed"}\n' +
    '      break\n' +
    '    }\n' +
    '  }\n' +
    '  Start-Sleep -Milliseconds 500\n' +
    '} while ((Get-Date) -lt $end)\n' +
    'if (-not $seen) {throw "New isolated preview did not become ready"}\n' +
    'ConvertTo-Json -InputObject @{pid=$seen;earlierWindow=$early;loadedMs=$watch.ElapsedMilliseconds} -Compress',
    { TEST_PARENT: String(pid), TEST_BINARY: executable, TEST_MARKER: marker,
      TEST_REGISTRY: path.join(profile, "platform", "unified", "registry.json") });
  assert.ok(Number.isSafeInteger(child.pid) && child.pid > 0);
  const began = performance.now();
  await awaitStopped([child.pid], began);
  assert.equal(await readFile(marker, "utf8"), "candlescope.publisher-preview/1");
  assert.ok(await page.evaluate(() => !window.candlescopeDesktop.publisherPreview));
  return { earlierWindow: child.earlierWindow, loadedMs: child.loadedMs, exitMs: Math.round(performance.now() - began) };
}
