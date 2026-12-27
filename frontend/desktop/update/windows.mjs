import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { copyFile, lstat, mkdir, mkdtemp, readFile, readdir, rename, rm as nodeRemove, unlink } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";
import { setTimeout as pause } from "node:timers/promises";
import { stable } from "./manifest.mjs";
import { UpdateSession } from "./session.mjs";

const runner = "CandleScope.Update.exe";
const idPattern = /^[0-9a-f]{32}$/;
// Electron treats *.asar as virtual directories. Traversing a retired program
// tree with its patched fs opens the archive and leaves it locked on Windows.
const removeTree = process.versions.electron ? createRequire(import.meta.url)("original-fs").promises.rm : nodeRemove;

// User data is shared by NSIS and ZIP builds. Only the installer can supply a
// matching per-user receipt. A moved/copied installation stays on manual updates.
export function readReceipt(bytes, version, executable) {
  const [installed, location, guid, cache] = bytes.toString("utf16le").replace(/^\uFEFF/, "").split(/\r?\n/);
  if (!stable(version) || installed !== version || location?.toLowerCase() !== path.win32.dirname(executable).toLowerCase()
    || !/^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(guid)
    || !/^[a-z]:\\.+\\installer\.exe$/i.test(cache)) return null;
  return { cache };
}

export function installation(app) {
  if (process.platform !== "win32" || process.arch !== "x64" || !app.isPackaged || process.env.CANDLESCOPE_DESKTOP_URL
    || process.env.CANDLESCOPE_DESKTOP_SKIP_SIDECAR === "1" || process.env.CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON) return null;
  const profile = app.getPath("userData");
  // A profile snapshot cannot cover a separately managed data or plugin folder.
  if (!pathsCovered(profile, process.env)) return null;
  try {
    const current = app.getVersion();
    const receipt = readReceipt(readFileSync(path.join(process.resourcesPath, "windows-install.txt")), current, process.execPath);
    return receipt && { current, profile, cache: receipt.cache, directory: path.join(profile, "updates-v1"),
      publicKeys: {
        ed25519: readFileSync(new URL("./public-key.pem", import.meta.url)),
        mldsa65: readFileSync(new URL("./ml-dsa-65.pem", import.meta.url)),
      } };
  } catch { return null; }
}

export function pathsCovered(profile, env) {
  return ["CANDLE_DATA_DIR", "KLINES_DB_PATH", "CANDLESCOPE_LOCAL_DATA_DIR", "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT"]
    .every(key => {
      if (!env[key]) return true;
      const relative = path.win32.relative(profile, env[key]);
      return relative && !path.win32.isAbsolute(relative) && !/^(?:\.\.|updates-v1|cache|gpuCache|code cache|logs|crashpad|shadercache|blob_storage|dawn\w+cache)(?:\\|$)/i.test(relative);
    });
}

export function installing(profile) {
  if (process.platform !== "win32") return false;
  try { readFileSync(path.join(profile, "updates-v1", "active")); }
  catch (error) { return ["EBUSY", "EACCES", "EPERM"].includes(error.code); }
  return false;
}

async function handoff(config, action, target) {
  const { directory, profile, current } = config;
  await mkdir(directory, { recursive: true });
  const stage = await mkdtemp(path.join(directory, "handoff-"));
  const helper = path.join(stage, runner);
  await copyFile(path.join(process.resourcesPath, runner), helper);
  const args = [String(process.pid), process.execPath, profile, current, action];
  if (target) args.push(target.version, target.installer.sha256);
  const child = spawn(helper, args, { detached: true, windowsHide: true, stdio: "ignore", cwd: stage });
  let failed = false;
  child.once("error", () => { failed = true; });
  child.unref();
  // Do not quit until the helper holds the profile guard and has opened the parent's process handle.
  for (let n = 0; n < 200 && !failed && child.exitCode === null; n++) {
    if (await readFile(path.join(stage, "accepted"), "utf8").catch(() => "") === "1") return;
    await pause(50);
  }
  if (child.exitCode === null && !failed) child.kill();
  throw new Error("The update helper did not start");
}

async function readPending(config) {
  const [id, version] = (await readFile(path.join(config.directory, "pending"), "utf8").catch(() => "")).split("\n");
  return idPattern.test(id) && version === config.current ? id : null;
}

// Run after boot and a renderer acknowledgement, never just because the installer returned zero.
export async function markHealthy(config) {
  const { directory } = config;
  const id = await readPending(config);
  if (id) {
    const backup = path.join(directory, "backups", id);
    const previous = path.join(path.dirname(process.execPath), "..", ".cs-" + id);
    const receipt = await readFile(path.join(previous, "resources", "windows-install.txt"));
    const priorVersion = receipt.toString("utf16le").replace(/^\uFEFF/, "").split(/\r?\n/)[0];
    if (!readReceipt(receipt, priorVersion, process.execPath) || !(await lstat(backup)).isDirectory()
      || !(await lstat(previous)).isDirectory()) throw new Error("Missing rollback snapshot");
    const retained = path.join(directory, "last-backup");
    const old = (await readFile(retained, "utf8").catch(() => "")).split("\n")[0];
    await rename(path.join(directory, "pending"), retained);
    await removeTree(previous, { recursive: true, maxRetries: 3 });
    // Retain the most recent successful cold profile backup. Failed recovery
    // directories are never pruned automatically.
    if (idPattern.test(old) && old !== id) {
      const obsolete = path.join(directory, "backups", old);
      if ((await lstat(obsolete).catch(() => null))?.isDirectory()
        && !(await lstat(path.join(obsolete, "after-update")).catch(() => null))) {
        await removeTree(obsolete, { recursive: true, maxRetries: 3 });
      }
    }
  }
  for (const item of await readdir(directory, { withFileTypes: true }).catch(() => [])) {
    const file = path.join(directory, item.name);
    if (item.isDirectory() && /^handoff-[a-zA-Z0-9]{6}$/.test(item.name)) {
      await removeTree(file, { recursive: true }).catch(() => {});
    } else if (item.isFile() && /^CandleScope-\d+\.\d+\.\d+-windows-x64-setup\.exe$/.test(item.name)
      && item.name === "CandleScope-" + config.current + "-windows-x64-setup.exe") {
      await unlink(file).catch(() => {});
    }
  }
}

export async function offerRecovery(config, dialog, chinese) {
  if (!config || !await readPending(config)) return false;
  const answer = await dialog.showMessageBox({
    type: "warning", title: "CandleScope", defaultId: 1, cancelId: 1,
    message: chinese ? "新版启动失败，要恢复更新前的程序和数据吗？" : "Startup failed. Restore the previous app and data?",
    detail: chinese ? "本次启动后的数据会另存，恢复完成后重新打开。" : "New data will be kept separately. CandleScope will reopen after recovery.",
    buttons: chinese ? ["恢复并重启", "保留现场"] : ["Restore and restart", "Keep files"],
  });
  if (answer.response !== 0) return false;
  await handoff(config, "restore");
  return true;
}

export function windowsSession(config, { app, dialog, net, publish }) {
  const zh = app.getLocale().startsWith("zh");
  return new UpdateSession({
    ...config, publish, fetch: (url, options) => net.fetch(url, options),
    quit: () => app.quit(),
    handoff: (target, _file, restart) => handoff(config, restart ? "restart" : "exit", target),
    confirm: async (action, target) => {
      const now = action === "restart";
      const label = zh ? (now ? "立即重启更新" : "退出时更新") : (now ? "Restart and update" : "Update on exit");
      const detail = zh
        ? "请先保存工作并结束交易、策略和回测。退出后将备份本地数据并安装新版。"
        : "Save your work and finish trading, strategies and backtests. The app will back up your data and install the update after quitting.";
      const result = await dialog.showMessageBox({
        type: "question", title: "CandleScope", defaultId: 1, cancelId: 1,
        message: label + " · CandleScope " + target.version,
        detail: [target.instructions, detail].filter(Boolean).join("\n\n"),
        buttons: [label, zh ? "取消" : "Cancel"],
      });
      return result.response === 0;
    },
  });
}

export async function reportLastUpdate(config, dialog, zh) {
  const file = path.join(config.directory, "result");
  const result = await readFile(file, "utf8").catch(() => "");
  if (!result) return;
  await unlink(file).catch(() => {});
  if (result === "installed") return;
  const restored = result === "restored";
  await dialog.showMessageBox({
    type: "warning", title: "CandleScope",
    message: restored
      ? (zh ? "更新失败，已恢复之前的版本。" : "Update failed. The previous version was restored.")
      : (zh ? "未能完成更新，请检查可用空间和备份目录。" : "Update incomplete. Check disk space and the backup folder."),
    detail: config.directory,
  });
}
