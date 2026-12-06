// Skill acceptance harness (macOS): launches an installed CandleScope app on an
// isolated profile and sandboxed HOME (never the user's real profile), enables
// the desktop workflow MCP through Settings → AI MCP as a user would, writes the
// app's own copied MCP configuration, and keeps the app running until a `stop`
// file appears in the run folder.
//
// Setup once:  npm --prefix packages/candlescope-control ci --ignore-scripts
// Run:         node skills/tools/eval/harness.mjs
// Environment: CANDLESCOPE_APP (default /Applications/CandleScope.app),
//              SKILL_EVAL_DIR (default <repo>/output/skill-eval), RUN_NAME (default main),
//              SKILL_LANG (zh-CN or en, default zh-CN).
// Grants observe, workspace.edit and app.edit only; never app.trust or app.live.
import fs from 'node:fs/promises';
import { createWriteStream, rmSync } from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const EVAL = path.resolve(process.env.SKILL_EVAL_DIR ?? path.join(REPO, 'output/skill-eval'));
const APP = process.env.CANDLESCOPE_APP ?? '/Applications/CandleScope.app';
const EXE = APP.endsWith('.app') ? path.join(APP, 'Contents/MacOS/CandleScope') : APP;
const RUN = path.join(EVAL, 'runs', process.env.RUN_NAME ?? 'main');
const PROFILE = path.join(RUN, 'profile');
const HOME = path.join(RUN, 'home');
const LANGUAGE = process.env.SKILL_LANG ?? 'zh-CN';
let electron;
try {
  ({ _electron: electron } = createRequire(path.join(REPO, 'packages/candlescope-control/package.json'))('playwright-core'));
} catch {
  throw new Error('playwright-core is missing: run `npm --prefix packages/candlescope-control ci --ignore-scripts` first');
}
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(check, timeout = 30000, label = 'state') {
  const end = Date.now() + timeout;
  while (Date.now() < end) { const value = await check(); if (value) return value; await delay(250); }
  throw new Error(`Timed out waiting for ${label}`);
}

await fs.mkdir(PROFILE, { recursive: true });
await fs.mkdir(HOME, { recursive: true });
await fs.rm(path.join(RUN, 'stop'), { force: true });
const env = { HOME, PATH: process.env.PATH ?? '/usr/bin:/bin:/usr/sbin:/sbin', TMPDIR: process.env.TMPDIR ?? '/tmp',
  LANG: LANGUAGE === 'zh-CN' ? 'zh_CN.UTF-8' : 'en_US.UTF-8', TZ: 'UTC', PYTHONUNBUFFERED: '1',
  CANDLESCOPE_DESKTOP_USER_DATA: PROFILE, CANDLE_DATA_DIR: path.join(PROFILE, 'data'),
  CANDLESCOPE_DESKTOP_UI_PORT: '0', CANDLESCOPE_DESKTOP_BACKEND_PORT: '0', CANDLESCOPE_DESKTOP_SIDECAR_TIMEOUT_MS: '210000',
  CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT: path.join(PROFILE, 'plugins'), CANDLESCOPE_LOCAL_DATA_DIR: path.join(PROFILE, 'local-data') };
const log = createWriteStream(path.join(RUN, 'process.log'), { flags: 'a' });
const app = await electron.launch({ executablePath: EXE, args: ['--no-sandbox', `--lang=${LANGUAGE}`, '--force-device-scale-factor=1'], env, timeout: 240000 });
app.process().stdout?.pipe(log, { end: false });
app.process().stderr?.pipe(log, { end: false });
// `ready` exists only while this app is up: cleared however the app or harness ends.
let appClosed = false;
app.on('close', () => { appClosed = true; rmSync(path.join(RUN, 'ready'), { force: true }); });
process.on('exit', () => rmSync(path.join(RUN, 'ready'), { force: true }));
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => { app.close().catch(() => {}).finally(() => process.exit(130)); });
const page = await app.firstWindow({ timeout: 240000 });
const pageErrors = [];
page.on('pageerror', (error) => pageErrors.push({ at: new Date().toISOString(), message: error.message }));
await page.waitForFunction(() => Boolean(window.candlescopeDesktop), null, { timeout: 240000 });
const identity = await app.evaluate(({ app }) => ({ packaged: app.isPackaged, version: app.getVersion(), userData: app.getPath('userData') }));
if (!identity.userData.startsWith(RUN)) { await app.close(); throw new Error('profile redirect failed: ' + identity.userData); }
console.log('launched', JSON.stringify({ packaged: identity.packaged, version: identity.version }));

// Settings → AI MCP. Labels are matched by prefix: accessible names include the
// description, and the grant wording changes once workflow tools are ticked.
const file = path.join(PROFILE, 'control/connection.json');
const grant = page.getByRole('checkbox', { name: /^(允许本机客户端在本次应用会话中修改图表|Allow (this local client|local clients) to change charts)/ });
const workflows = page.getByRole('checkbox', { name: /^(为本次授权启用可选的桌面工作流工具|Enable optional desktop workflow tools for this permission session)/ });
for (let attempt = 1; ; attempt++) {
  try {
    if (!(await grant.count())) {
      await page.getByRole('button', { name: /^(设置|Settings)$/ }).first().click();
      await page.getByRole('button', { name: /^AI MCP$/ }).click();
    }
    await grant.waitFor({ timeout: 30000 });
    await delay(1200);
    for (let k = 0; k < 5; k++) {
      if (!(await workflows.isChecked())) await workflows.check();
      if (!(await grant.isChecked())) await grant.check();
      await delay(300);
      if (await workflows.isChecked() && await grant.isChecked()) break;
    }
    await page.getByRole('button', { name: /^(启用控制|Enable control)$/ }).click();
    await until(async () => { try { await fs.access(file); return true; } catch { return false; } }, 20000, 'control connection file');
    break;
  } catch (error) {
    await page.screenshot({ path: path.join(RUN, `enable-attempt-${attempt}.png`) }).catch(() => {});
    if (attempt >= 3) throw error;
    await page.keyboard.press('Escape').catch(() => {});
    await delay(2000);
  }
}
await delay(800);
const status = await page.evaluate(() => window.candlescopeDesktop.aiControlStatus());
// Only the workflow adapter configuration is kept: it names the connection file,
// not a secret. The chart HTTP endpoint's token stays out of files on purpose.
await fs.writeFile(path.join(RUN, 'workflow-config.json'), JSON.stringify(status.workflow.config, null, 2) + '\n');
await fs.writeFile(path.join(RUN, 'status.json'), JSON.stringify({ version: identity.version, mode: status.mode,
  workflow: { enabled: status.workflow.enabled, adapterAvailable: status.workflow.adapterAvailable, scopes: status.workflow.scopes } }, null, 2) + '\n');
// Close the settings dialog before any capture: it can show connection details.
await page.keyboard.press('Escape');
console.log('control enabled', JSON.stringify(status.workflow.scopes));
await fs.writeFile(path.join(RUN, 'ready'), new Date().toISOString() + '\n');

while (!appClosed) {
  try { await fs.access(path.join(RUN, 'stop')); break; } catch {}
  await delay(500);
}
await fs.writeFile(path.join(RUN, 'page-errors.json'), JSON.stringify(pageErrors, null, 2) + '\n');
if (!appClosed) await app.close();
await fs.rm(path.join(RUN, 'ready'), { force: true });
console.log('closed');
