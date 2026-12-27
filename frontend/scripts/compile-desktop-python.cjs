const path = require("node:path");
const { spawnSync } = require("node:child_process");

module.exports = async (context) => {
  const resources = context.electronPlatformName === "darwin"
    ? path.join(context.appOutDir, `${context.packager.appInfo.productFilename}.app`, "Contents", "Resources")
    : path.join(context.appOutDir, "resources");
  if (context.electronPlatformName === "win32") require("./build-desktop-updater.cjs")(resources);
  const runtime = path.join(resources, "python-runtime");
  const python = path.join(runtime, "python", ...(context.electronPlatformName === "win32" ? ["python.exe"] : ["bin", "python3"]));
  // Replace even current timestamp caches (including imports made by this
  // interpreter). Archive timestamp rounding must not rewrite signed resources.
  // A packaged source and its cache only ever change together: an update
  // replaces the macOS app bundle, the NSIS installer removes the old version
  // first, and a ZIP carries a fresh cache for every source it carries. So an
  // import loads the cache without reading and hashing the source again; the
  // backend and every backtest run worker import hundreds of modules.
  // ccxt 4.5.60 ships unused BIP configuration templates with invalid imports.
  // Preserve their sources, but do not treat those templates as executable modules.
  const result = spawnSync(python, ["-m", "compileall", "-q", "-f", "--invalidation-mode", "unchecked-hash",
    "-x", "[/\\\\]ccxt[/\\\\]static_dependencies[/\\\\]bip[/\\\\]conf[/\\\\]",
    path.join(resources, "backend", "app"), path.join(resources, "packages"),
    path.join(runtime, "site-packages"), path.join(runtime, "python", "lib")], {
    stdio: "inherit", env: { ...process.env, PYTHONNOUSERSITE: "1" },
  });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error("Packaged Python bytecode compilation failed");
};
