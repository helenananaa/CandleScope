import { existsSync, lstatSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import path from "node:path";

/** Set all roots together before Electron or the backend opens the first store. */
export function configurePublisherPreview(env, requestedRoot = null) {
  const root = env.CANDLESCOPE_PLUGIN_PREVIEW_ROOT || requestedRoot;
  if (!root) return false;
  function requireDirectory(directory) {
    const info = lstatSync(directory);
    if (!info.isDirectory() || info.isSymbolicLink() || path.relative(directory, realpathSync.native(directory))) {
      throw new Error("Invalid publisher preview directory");
    }
  }
  if (!path.isAbsolute(root) || env.CANDLESCOPE_PLUGIN_DEVELOPMENT === "1"
    || env.CANDLESCOPE_DESKTOP_SKIP_SIDECAR === "1" || env.CANDLESCOPE_DESKTOP_SIDECAR_COMMAND_JSON) {
    throw new Error("Publisher preview requires an isolated profile and the standard backend");
  }
  const marker = path.join(root, ".candlescope-publisher-preview");
  const format = "candlescope.publisher-preview/1";
  const desktop = path.join(root, "desktop");
  const data = path.join(root, "data");
  const platform = path.join(root, "platform");
  // The explicit desktop switch may create its own profile, but never
  // bootstrap in an existing directory or silently reuse the main profile.
  if (requestedRoot && !existsSync(root)) {
    mkdirSync(root, { mode: 0o700 });
    requireDirectory(root);
    for (const dir of [desktop, data, platform]) mkdirSync(dir, { mode: 0o700 });
    writeFileSync(marker, format, { flag: "wx", mode: 0o600 });
  }
  requireDirectory(root);
  const info = lstatSync(marker);
  if (!info.isFile() || info.isSymbolicLink() || info.size !== format.length || readFileSync(marker, "utf8") !== format) {
    throw new Error("Use unified_plugin.py preview-init to create a new isolated profile");
  }
  for (const dir of [desktop, data, platform]) requireDirectory(dir);
  Object.assign(env, {
    CANDLESCOPE_PLUGIN_PREVIEW_ROOT: root,
    CANDLESCOPE_DESKTOP_USER_DATA: desktop,
    // A fresh preview must not take the normal profile's default origin.
    // startProfileAssetServer records the assigned port across restarts.
    CANDLESCOPE_DESKTOP_UI_PORT: env.CANDLESCOPE_DESKTOP_UI_PORT || "0",
    CANDLE_DATA_DIR: data,
    CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT: platform,
    KLINES_DB_PATH: path.join(data, "candlescope.db"),
    BACKTEST_DB_PATH: path.join(data, "backtest.db"),
    CANDLESCOPE_LOCAL_DATA_DIR: path.join(data, "local-data"),
  });
  return true;
}
