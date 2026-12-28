const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { renameSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const { createHash, randomUUID } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { setTimeout: delay } = require("node:timers/promises");
const { _electron } = require(process.env.CANDLESCOPE_QA_PLAYWRIGHT || "playwright-core");

const [appPath, qaPath, receiptPath, mode] = process.argv.slice(2);
const api = "/api/v2/plugins";
const market = api + "/manage/marketplace";
const unified = api + "/manage/unified";
const sha = bytes => "sha256:" + createHash("sha256").update(bytes).digest("hex");
const windows = process.platform === "win32";
const retired = process.env.CANDLESCOPE_QA_LEGACY_EXECUTION_RETIRED === "1";
const legacyRuns = windows && !retired;
const { trackInstalledProcesses } = require("../unified-installed-processes.cjs");
const read = async file => JSON.parse(await fs.readFile(file, "utf8"));
// Playwright puts no time limit on evaluate or on ElectronApplication.close(); an application
// whose main thread is blocked (for example by a modal startup error box) would otherwise
// hang the job without a word.
const EVALUATE_MS = 60000;
const CLOSE_MS = 60000;
const progress = text => console.error(`[marketplace QA ${new Date().toISOString()}] ${text}`);
class TimeLimit extends Error {}
async function within(ms, label, promise) {
  let timer;
  const expired = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new TimeLimit(`${label} did not finish within ${ms / 1000} s`)), ms);
  });
  try {
    return await Promise.race([promise, expired]);
  } finally {
    clearTimeout(timer);
  }
}
// The tails of the application's own logs: the startup error box's text and the backend's.
async function logTails(userData) {
  const tails = {};
  for (const name of ["desktop-startup-error.log", "backend-sidecar.log"]) {
    try {
      tails[name] = (await fs.readFile(path.join(userData, "logs", name), "utf8")).slice(-4000);
    } catch (err) {
      if (err.code !== "ENOENT") tails[name] = String(err);
    }
  }
  return tails;
}

async function main() {
  const qa = await fs.realpath(qaPath);
  const installed = await fs.realpath(appPath);
  const profile = path.join(qa, "profile");
  const home = path.join(qa, "home");
  await fs.mkdir(home, { recursive: true });
  const fixtures = await read(path.join(qa, "fixtures.json"));
  const resources = windows ? path.join(path.dirname(installed), "resources")
    : path.join(installed, "Contents", "Resources");
  const executable = windows ? installed : path.join(installed, "Contents", "MacOS", "CandleScope");
  progress(`start${mode ? " " + mode : ""}: ${installed}`);
  if (!windows) execFileSync("codesign", ["--verify", "--deep", "--strict", installed]);
  const receipt = {
    platform: process.platform, architecture: process.arch, signatureVerified: windows ? null : true,
    appAsar: sha(await fs.readFile(path.join(resources, "app.asar"))),
    fixtures, sessions: [],
  };
  const env = {
    ...process.env,
    HOME: home, TMPDIR: qa,
    CANDLESCOPE_RUNTIME_MODE: "LIVE", CANDLESCOPE_DESKTOP_USER_DATA: profile,
    CANDLESCOPE_DESKTOP_UI_PORT: "0", CANDLESCOPE_DESKTOP_BACKEND_PORT: "0",
    CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT: path.join(profile, "plugins"),
    CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ENABLED: "1",
    CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS: path.join(qa, "roots.json"),
    CANDLE_DATA_DIR: path.join(profile, "data"),
    CANDLESCOPE_LOCAL_DATA_DIR: path.join(profile, "library"),
    HTTP_PROXY: "http://127.0.0.1:9", HTTPS_PROXY: "http://127.0.0.1:9",
    ALL_PROXY: "http://127.0.0.1:9", NO_PROXY: "127.0.0.1,localhost",
  };
  for (const key of [
    "ELECTRON_RUN_AS_NODE", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
    "CANDLESCOPE_DESKTOP_URL", "CANDLESCOPE_DESKTOP_SKIP_SIDECAR",
    "CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON", "CANDLESCOPE_PYTHON",
  ]) delete env[key];
  const legacyOnly = mode === "--verify-retained-legacy";
  const predecessor = mode === "--verify-restored-predecessor" || legacyOnly;
  if (mode === "--verify-legacy-blocked") {
    env.CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ENABLED = "0";
    delete env.CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS;
  }
  let userData = profile;
  if (predecessor) {
    // The previous application reopens only the migrated plugin data (#914): the retained
    // theme selection, the old catalog entry and the byte-identical files all live under
    // profile/plugins. Every other data location is a new empty folder, so a database that
    // the current application moved to a newer schema (replay training schema 30 in run
    // 49223462800) cannot stop the previous application from starting. Going back across
    // those database versions follows RELEASE_NOTES' restore steps instead. One new folder per
    // attempt, with a short name: programs put sockets under TMPDIR, and macOS limits socket
    // paths to 104 bytes.
    const fresh = await fs.mkdtemp(path.join(qa, "old-app-"));
    const folders = { userData: "user-data", data: "data", library: "library" };
    // HOME and TMPDIR do not move Electron's profile or temp folders on Windows (USERPROFILE,
    // TEMP and TMP do), so there they stay as for the other sessions and are not claimed.
    if (!windows) Object.assign(folders, { home: "home", temp: "tmp" });
    for (const name of Object.values(folders)) await fs.mkdir(path.join(fresh, name));
    const at = key => path.join(fresh, folders[key]);
    userData = at("userData");
    Object.assign(env, {
      CANDLESCOPE_DESKTOP_USER_DATA: userData,
      CANDLE_DATA_DIR: at("data"),
      CANDLESCOPE_LOCAL_DATA_DIR: at("library"),
    });
    if (!windows) Object.assign(env, { HOME: at("home"), TMPDIR: at("temp") });
    // Relative to the QA folder.
    receipt.previousAppFolders = {
      pluginData: path.relative(qa, env.CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT),
      fresh: Object.fromEntries(Object.keys(folders).map(key => [key, path.relative(qa, at(key))])),
    };
  }
  const record = () => writeFileSync(receiptPath, JSON.stringify(receipt, null, 2) + "\n");
  // Also written at every phase, so a run that is stopped from outside still says how far it
  // got: whole (written beside it, then renamed over it) and never stopping the cleanup. The
  // final record() still fails loudly.
  const snapshot = () => {
    try {
      writeFileSync(receiptPath + ".partial", JSON.stringify(receipt, null, 2) + "\n");
      renameSync(receiptPath + ".partial", receiptPath);
    } catch (err) {
      progress(`receipt not written: ${err}`);
    }
  };
  let migratedStorage;
  let healthyGeneration;
  let legacyExport;
  const settings = /^Settings$|^设置$/;
  const discover = /^Discover$|^发现插件$/;
  const pluginSettings = /^(?:Plugins|Plugin center|插件与扩展|插件中心)$/i;

  async function inSession(name, run) {
    const result = { name };
    receipt.sessions.push(result);
    const phase = step => {
      result.phase = step;
      progress(`${name}: ${step}`);
      snapshot();
    };
    let electron;
    let processTree;
    let failed = false;
    try {
      phase("launch");
      electron = await _electron.launch({
        executablePath: executable,
        args: ["--lang=en-US"],
        env,
        timeout: 120000,
      });
      phase("identity");
      const identity = await within(EVALUATE_MS, "electron.evaluate (identity)", electron.evaluate(({ app }) => ({
        packaged: app.isPackaged, pid: process.pid, userData: app.getPath("userData"),
        electron: process.versions.electron,
      })));
      processTree = trackInstalledProcesses(identity.pid);
      assert.equal(identity.packaged, true);
      assert.equal(path.resolve(identity.userData), userData);
      result.electron = identity.electron;
      phase("first window");
      const page = await electron.firstWindow({ timeout: 90000 });
      phase("URL");
      await page.waitForURL(url => url.protocol === "http:" && url.hostname === "127.0.0.1", {
        waitUntil: "load", timeout: 90000,
      });
      phase("bootstrap");
      const bootstrap = await within(EVALUATE_MS, "page.evaluate (bootstrap)",
        page.evaluate(() => window.candlescopeDesktop.getBootstrap()));
      const command = bootstrap.sidecar.command.replace(/^\\\\\?\\/, "");
      const bundledPython = path.relative(path.join(resources, "python-runtime"), command);
      assert.ok(bundledPython && !path.isAbsolute(bundledPython) && !bundledPython.startsWith(".."));
      const connection = await within(EVALUATE_MS, "page.evaluate (connection)", page.evaluate(() => ({
        backend: new URL(window.candlescopeDesktop.apiBase).origin,
        session: window.candlescopeDesktop.getPluginManagementSession(),
        origin: location.origin,
      })));
      const request = async (route, { body, bytes, media, hash, status = 200 } = {}) => {
        const headers = {
          Origin: connection.origin,
          "X-CandleScope-Plugin-Session": connection.session.sessionToken,
        };
        const post = bytes !== undefined || body !== undefined;
        if (post) Object.assign(headers, {
          "Content-Type": media || "application/json",
          "X-CandleScope-CSRF": connection.session.csrfToken,
          "X-CandleScope-User-Action": "marketplace-qa-" + randomUUID(),
        });
        if (hash) headers["X-CandleScope-Bundle-SHA256"] = hash;
        const resp = await fetch(connection.backend + route, {
          method: post ? "POST" : "GET", headers,
          body: post ? bytes ?? JSON.stringify(body) : undefined,
        });
        const payload = await resp.json();
        assert.equal(resp.status, status, JSON.stringify(payload).slice(0, 1300));
        return payload;
      };
      phase("health");
      const health = await request("/health");
      assert.equal(health.runtime_mode, "LIVE");
      result.pluginPlatformStarted = health.plugin_platform_v2?.started === true;
      assert.equal(result.pluginPlatformStarted, true, JSON.stringify(health.plugin_plane));
      assert.ok(health.unified_plugins?.executors_attached, "unified executors did not start");
      const control = {
        page, result, request,
        check: group => phase("check: " + group),
        catalog: () => request(unified),
        oldCatalog: () => request(api + "/catalog"),
        invokeLegacy: (status = 200) => request(api + "/manage/commands/" + fixtures.legacy.id + ".hello/invoke",
          { body: { input: { name: "Marketplace" } }, status }),
        index: async sequence => request(`${market}/${fixtures.marketplaceId}/index`, {
          bytes: await fs.readFile(path.join(qa, `index-${sequence}.json`)),
        }),
        select: async id => request(unified + "/change", { body: {
          action: "select-appearance", kind: "theme", id,
          revision: (await request(unified)).revision,
        } }),
        // A theme's "bg-primary" colour is the --surface-0 design token since the design refactor
        // (extensions/state.ts); the predecessor application still names it --bg-primary.
        color: async color => {
          await page.waitForFunction(expected => ["--surface-0", "--bg-primary"]
            .some(name => getComputedStyle(document.documentElement).getPropertyValue(name).trim() === expected),
          color, { timeout: 30000 });
          return within(EVALUATE_MS, "page.evaluate (colour)", page.evaluate(expected => ({
            theme: document.documentElement.dataset.extensionTheme ?? null,
            background: ["--surface-0", "--bg-primary"]
              .map(name => getComputedStyle(document.documentElement).getPropertyValue(name).trim())
              .find(value => value === expected) ?? null,
          }), color));
        },
      };
      control.openMarket = async () => {
        if (!(await page.getByTestId("plugin-manager").isVisible())) {
          if (!(await page.locator(".st-sidebar").isVisible())) {
            await page.getByRole("button", { name: settings }).first().click({ timeout: 30000 });
          }
          await page.locator(".st-sidebar-nav").getByRole("button", { name: pluginSettings }).click();
        }
        await page.getByTestId("plugin-manager").getByRole("tab", { name: discover }).click();
        await page.locator("[data-plugin-marketplace]").waitFor();
      };
      control.activate = async (release, { failure = false, migration = false, checkCancel = false } = {}) => {
        // Seed the signed artifact via the production guarded upload. The
        // renderer subsequently downloads it from the verified content cache.
        const bytes = await fs.readFile(path.join(qa, "artifacts", release.file));
        assert.equal(sha(bytes), release.sha256);
        await request(`${market}/${release.id}/${release.version}/artifact`, {
          bytes, media: "application/vnd.candlescope.plugin+zip", hash: release.sha256,
        });
        const card = page.locator(`[data-marketplace-plugin="${release.id}"]`);
        await page.getByTestId("plugin-manager").getByRole("button", { name: /^Refresh$|^刷新$/ }).first().click();
        await card.locator(".plugin-marketplace-title").getByText(`${release.version} · MIT`, { exact: true }).waitFor();
        const done = suffix => page.waitForResponse(response =>
          new URL(response.url()).pathname === `${market}/${release.id}/${suffix}`
          && response.request().method() === "POST",
        { timeout: 30000 });
        const button = action => page.locator(`[data-marketplace-${action}="${release.id}"]`);
        let response = done("prepare");
        await button("prepare").click();
        const prepared = await response;
        assert.equal(prepared.status(), 200, await prepared.text());
        const candidate = (await prepared.json()).candidate;
        assert.equal(candidate.bundleSha256, release.sha256);
        assert.equal(candidate.compatibility.cacheReuse, true);
        response = done("apply");
        await button("apply").click();
        assert.equal((await response).status(), 200);
        await button("activate").click();
        const dialog = page.getByRole("alertdialog");
        await dialog.waitFor();
        const review = await dialog.innerText();
        assert.ok(review.includes(release.sha256) && review.includes(release.version));
        if (migration) assert.match(review, /previous version|旧版/);
        if (checkCancel) {
          await dialog.getByRole("button", { name: /^Cancel$|^取消$/ }).click();
          await dialog.waitFor({ state: "hidden" });
          assert.equal(plugin(await control.catalog(), release.id), undefined);
          await button("activate").click();
          await dialog.waitFor();
          result.cancelLeftInactive = true;
        }
        response = done("activate");
        await dialog.getByRole("button", { name: /Activate & observe|激活并观察/ }).click();
        const activated = await response;
        const payload = await activated.json();
        assert.equal(activated.status(), failure ? 409 : 200, JSON.stringify(payload));
        const phase = failure ? "rolled-back" : "active";
        await page.locator(`[data-marketplace-plugin="${release.id}"] [data-marketplace-candidate-phase="${phase}"]`)
          .waitFor({ timeout: 30000 });
        assert.equal((await request(market + "/status")).candidates.find(item => item.pluginId === release.id).phase, phase);
        return payload;
      };
      await run(control);
    } catch (err) {
      failed = true;
      result.failure = String(err);
      result.failedAt = result.phase;
      progress(`${name}: failed at ${result.phase}: ${result.failure}`);
      result.appLogs = await logTails(userData);
      const startupError = result.appLogs["desktop-startup-error.log"];
      if (startupError) progress(`${name}: desktop-startup-error.log ends with:\n${startupError}`);
      throw err;
    } finally {
      try {
        if (electron) {
          phase("close");
          if (processTree) processTree.observe();
          let owned = processTree;
          const closing = electron.close();
          let closeTimeout;
          try {
            await within(CLOSE_MS, "electron.close()", closing);
          } catch (err) {
            if (!(err instanceof TimeLimit)) throw err;
            closeTimeout = err;
            closing.catch(() => {});
            result.closeTimedOut = true;
            // The process Playwright launched (the app itself, or cmd.exe in front of it on
            // Windows). Until Node has seen it exit its PID cannot be reused, and
            // ChildProcess.kill does nothing after that.
            const launcher = electron.process();
            const running = launcher && launcher.exitCode === null && launcher.signalCode === null;
            if (!owned && running) {
              try {
                owned = trackInstalledProcesses(launcher.pid);
              } catch (trackError) {
                result.closeTrackingFailure = String(trackError);
              }
            } else if (owned) {
              // Children started during the stalled close, such as a restarted backend.
              owned.observe();
            }
            // The launcher first, so the app cannot restart the backend it supervises; then
            // what the tracker still matches by PID and start time. Without a tracker the
            // launcher is left alone: killing only cmd.exe on Windows would leave the app
            // running and make Playwright skip its own tree kill when this script exits.
            const killed = [];
            if (running && owned && launcher.kill("SIGKILL")) killed.push(launcher.pid);
            for (const { pid } of owned ? owned.remaining() : []) {
              if (killed.includes(pid)) continue;
              try {
                process.kill(pid, "SIGKILL");
                killed.push(pid);
              } catch (killError) {
                if (killError.code !== "ESRCH") throw killError;
              }
            }
            result.killedAfterCloseTimeout = killed;
            progress(`${name}: ${err.message}; killed ${killed.join(", ") || "nothing"}`);
            // Again after the kill: what the app wrote while it was closing.
            result.appLogs = await logTails(userData);
            snapshot();
          }
          if (owned) {
            for (let attempt = 0; attempt < 10; attempt++) {
              result.remainingOwnedProcesses = owned.remaining();
              if (!result.remainingOwnedProcesses.length) break;
              await delay(250);
            }
          }
          // An earlier failure says more than the close that followed it; both are in the receipt.
          if (closeTimeout && !failed) throw closeTimeout;
          if (owned) assert.deepEqual(result.remainingOwnedProcesses, []);
          phase("closed");
        }
      } finally {
        record();
      }
    }
  }

  function plugin(catalog, id) {
    return catalog.plugins.find(item => item.id === id);
  }
  async function preserved() {
    for (const [relative, expected] of Object.entries(fixtures.sources)) {
      assert.equal(sha(await fs.readFile(path.join(profile, relative))), expected, relative);
    }
  }

  if (mode === "--verify-legacy-blocked") {
    await inSession("preserve single-signed predecessor without executing", async q => {
      const record = plugin(await q.oldCatalog(), fixtures.legacy.id);
      assert.equal(record.version, fixtures.legacy.version);
      assert.equal(record.available, false);
      assert.equal(record.unavailableReason, "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED");
      assert.equal((await q.invokeLegacy(410)).detail.code, record.unavailableReason);
      assert.ok(!(await q.catalog()).plugins.some(p => p.id === fixtures.legacy.id));
      await preserved();
      q.result.legacyFilesByteIdentical = true;
      q.result.legacyExecutionBlocked = true;
    });
    receipt.ok = true;
    record();
    progress("passed");
    return;
  }
  if (predecessor) {
    await inSession("reuse retained plugin data in the previous application", async q => {
      if (!legacyOnly) {
        q.check("retained appearance");
        q.result.retainedAppearance = await q.color(fixtures.upgrade.color);
      }
      q.check("previous catalog");
      const original = plugin(await q.oldCatalog(), fixtures.legacy.id);
      assert.equal(original.version, fixtures.legacy.version);
      assert.equal(original.enabled, true);
      assert.equal(original.available, windows, JSON.stringify(original));
      if (windows) {
        q.check("restored command");
        assert.equal((await q.invokeLegacy()).result.message, "Hello, Marketplace!");
        q.result.restoredCommand = "passed";
      }
      q.check("legacy files");
      await preserved();
      q.result.legacyFilesByteIdentical = true;
      q.check("fresh folders");
      // The backend opened its databases in the new data folder, not the migrated profile's.
      const { fresh } = receipt.previousAppFolders;
      q.result.freshFolderContents = {
        data: (await fs.readdir(path.join(qa, fresh.data))).sort(),
        userData: (await fs.readdir(path.join(qa, fresh.userData))).sort(),
      };
      assert.notDeepEqual(q.result.freshFolderContents.data, []);
    });
    receipt.ok = true;
    record();
    progress("passed");
    return;
  }

  await inSession("install, update and migrate", async q => {
    q.check("legacy plugin");
    await q.openMarket();
    const old = plugin(await q.oldCatalog(), fixtures.legacy.id);
    assert.equal(old.version, fixtures.legacy.version);
    q.result.legacyAvailable = old.available;
    assert.equal(old.available, legacyRuns, JSON.stringify(old));
    if (legacyRuns) assert.equal((await q.invokeLegacy()).result.message, "Hello, Marketplace!");
    if (retired) {
      assert.equal(old.unavailableReason, "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED");
      assert.equal((await q.invokeLegacy(410)).detail.code, old.unavailableReason);
      q.result.legacyExecutionBlocked = true;
    }
    q.check("install");
    const initial = await q.activate(fixtures.initial, { checkCancel: true });
    q.result.installGeneration = initial.activation.generation;
    await q.select(fixtures.initial.id);
    q.result.installedWindow = await q.color(fixtures.initial.color);
    q.check("update");
    await q.index(2);
    // Navigating back refreshes the catalog normally after the fixture index import.
    await q.page.getByTestId("plugin-manager").getByRole("tab", { name: /My plugins|我的插件/ }).click();
    await q.openMarket();
    const upgraded = await q.activate(fixtures.upgrade);
    healthyGeneration = upgraded.activation.generation;
    assert.ok(healthyGeneration > initial.activation.generation);
    q.result.upgradedWindow = await q.color(fixtures.upgrade.color);
    q.check("migrate");
    const migrated = await q.activate(fixtures.successor, { migration: true });
    q.result.migrationGeneration = migrated.activation.migration.generation;
    await q.select(fixtures.successor.id);
    q.result.migratedWindow = await q.color(fixtures.successor.color);
    assert.equal(plugin(await q.oldCatalog(), fixtures.legacy.id), undefined);
    q.check("migrated data");
    migratedStorage = path.join(profile, "plugins", "unified", "marketplace-private",
      fixtures.legacy.id, String(migrated.activation.migration.generation));
    legacyExport = path.join(migratedStorage, "platform-v2");
    assert.deepEqual((await read(path.join(legacyExport, "settings.json"))).records.map(item => item.value),
      [{ density: "compact" }]);
    assert.deepEqual((await read(path.join(legacyExport, "host-storage.json"))).kv,
      [{ key: "bookmark", value: { row: 7 } }]);
    const sandboxCopy = await fs.readFile(path.join(legacyExport, "sandbox", "state.bin"));
    assert.equal(sandboxCopy.toString("utf8"), "original sandbox data\n");
    q.result.copiedData = { settingsRecords: 1, hostKeys: ["bookmark"], sandboxFileSha256: sha(sandboxCopy) };
    await fs.writeFile(path.join(migratedStorage, "qa-new-data.txt"), "new version data\n");
    await preserved();
    q.result.legacyFilesByteIdentical = true;
  });

  await inSession("restart, manual and health rollback", async q => {
    q.check("restarted window");
    q.result.restartedWindow = await q.color(fixtures.successor.color);
    assert.equal(plugin(await q.oldCatalog(), fixtures.legacy.id), undefined);
    assert.equal(await fs.readFile(path.join(migratedStorage, "qa-new-data.txt"), "utf8"), "new version data\n");
    q.check("manual rollback");
    await q.openMarket();
    await q.page.locator(`[data-marketplace-rollback="${fixtures.legacy.id}"]`).click();
    const dialog = q.page.getByRole("alertdialog");
    assert.match(await dialog.innerText(), new RegExp(fixtures.legacy.id));
    const response = q.page.waitForResponse(resp => new URL(resp.url()).pathname ===
      `${market}/${fixtures.legacy.id}/rollback-migration`, { timeout: 30000 });
    await dialog.getByRole("button", { name: /Roll back|回滚/i }).click();
    const restored = await response;
    q.result.manualRollback = await restored.json();
    assert.equal(restored.status(), 200, JSON.stringify(q.result.manualRollback));
    assert.deepEqual(q.result.manualRollback, { restoredVersion: fixtures.legacy.version, runtimeReady: legacyRuns });
    assert.equal(plugin(await q.catalog(), fixtures.legacy.id), undefined);
    assert.equal(plugin(await q.oldCatalog(), fixtures.legacy.id).version, fixtures.legacy.version);
    if (legacyRuns) {
      assert.equal((await q.invokeLegacy()).result.message, "Hello, Marketplace!");
      q.result.legacyCommandAfterRollback = "passed";
    }
    await q.page.waitForFunction(() => !document.documentElement.dataset.extensionTheme);
    q.result.migratedAppearanceRemoved = true;
    await preserved();
    await q.select(fixtures.upgrade.id);
    await q.color(fixtures.upgrade.color);
    q.check("health rollback");
    await q.index(3);
    await q.page.getByTestId("plugin-manager").getByRole("tab", { name: /My plugins|我的插件/ }).click();
    await q.openMarket();
    const failure = await q.activate(fixtures.failed, { failure: true });
    assert.equal(failure.detail.code, "PLUGIN_MARKETPLACE_HEALTH_ROLLBACK");
    assert.equal(failure.detail.details.restoredVersion, fixtures.upgrade.version);
    assert.equal(failure.detail.details.runtimeReady, true);
    const observed = plugin(await q.catalog(), fixtures.upgrade.id);
    assert.equal(observed.desired.packageSha256, fixtures.upgrade.sha256);
    assert.ok(observed.desired.generation > healthyGeneration);
    q.result.healthRollback = { ...failure.detail.details, restoredGeneration: observed.desired.generation };
    q.result.rolledBackWindow = await q.color(fixtures.upgrade.color);
  });

  await inSession("restart after both rollbacks", async q => {
    q.check("final window");
    q.result.finalWindow = await q.color(fixtures.upgrade.color);
    q.check("catalogs");
    const theme = plugin(await q.catalog(), fixtures.upgrade.id);
    assert.equal(theme.desired.packageSha256, fixtures.upgrade.sha256);
    assert.ok(theme.entries.find(item => item.id === "theme").observed.some(item => item.state === "ready"));
    assert.equal(plugin(await q.catalog(), fixtures.legacy.id), undefined);
    assert.equal(plugin(await q.oldCatalog(), fixtures.legacy.id).version, fixtures.legacy.version);
    if (legacyRuns) {
      assert.equal((await q.invokeLegacy()).result.message, "Hello, Marketplace!");
      q.result.legacyCommandAfterRestart = "passed";
    }
    if (retired) {
      assert.equal((await q.invokeLegacy(410)).detail.code, "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED");
      q.result.legacyExecutionBlockedAfterRestart = true;
    }
    q.check("data kept");
    assert.equal(await fs.readFile(path.join(migratedStorage, "qa-new-data.txt"), "utf8"), "new version data\n");
    await preserved();
    q.result.bothVersionsDataPreserved = true;
  });
  receipt.ok = true;
  record();
  progress("passed");
}
main().catch(err => { console.error(err); process.exitCode = 1; }).finally(() => {
  // Ends the run if something the failure left behind (a socket, a child) keeps Node alive.
  setTimeout(() => {
    progress("still running 30 s after finishing; exiting");
    process.exit();
  }, 30000).unref();
});
