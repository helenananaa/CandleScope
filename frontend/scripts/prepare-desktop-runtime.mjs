import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { prepareDesktopRuntime } from "./desktop-runtime-cache.mjs";

const frontend = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repo = path.dirname(frontend);
const cache = path.join(frontend, ".desktop-runtime");
const downloads = path.join(cache, "downloads");
const uv = process.env.CANDLESCOPE_UV || "uv";
const run = (command, args, options = {}) => {
  const result = spawnSync(command, args, { cwd: repo, stdio: "inherit", ...options });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`${command} exited with ${result.status}`);
  return result;
};

const destination = await prepareDesktopRuntime(cache, async staging => {
  run(uv, ["python", "install", "3.12", "--install-dir", downloads, "--no-bin", "--no-registry"]);
  const found = spawnSync(uv, ["python", "find", "3.12", "--managed-python"], {
    encoding: "utf8", env: { ...process.env, UV_PYTHON_INSTALL_DIR: downloads },
  });
  if (found.status !== 0) throw new Error(found.stderr || "Managed Python was not found");
  const executable = await fs.realpath(found.stdout.trim());
  const sourceRoot = process.platform === "win32" ? path.dirname(executable) : path.dirname(path.dirname(executable));
  const relativeSource = path.relative(await fs.realpath(downloads), sourceRoot);
  if (!relativeSource || relativeSource === ".." || relativeSource.startsWith(`..${path.sep}`) || path.isAbsolute(relativeSource)) {
    throw new Error("Refusing to package a system Python");
  }
  await fs.cp(sourceRoot, path.join(staging, "python"), { recursive: true, verbatimSymlinks: true });
  const python = path.join(staging, "python", ...(process.platform === "win32" ? ["python.exe"] : ["bin", "python3"]));
  if (process.platform === "darwin" || process.platform === "win32") {
    run(python, [path.join(frontend, "scripts", "prepare-mihomo.py"),
      "--output", path.join(staging, "mihomo"), "--cache", path.join(cache, "mihomo-downloads")]);
  }
  // Install wheels into a relocatable directory; never copy an editable project venv.
  // Desktop ships local replay/archive import, so include its pinned Parquet dependencies.
  const ccxtWheel = process.env.CANDLESCOPE_CCXT_WHEEL;
  const lockPath = path.join(repo, "backend", "ccxt-fork.lock.json");
  const requirements = (await Promise.all(["requirements.txt", "requirements-parquet.txt"]
    .map((file) => fs.readFile(path.join(repo, "backend", file), "utf8"))))
    .flatMap((contents) => contents.split(/\r?\n/))
    .filter((line) => !/^\s*-(?:e|r)\s/.test(line));
  const localWheels = [];
  if (ccxtWheel) {
    const localWheel = path.resolve(ccxtWheel);
    const { wheel_url, wheel_sha256 } = JSON.parse(await fs.readFile(lockPath, "utf8"));
    const pin = `ccxt @ ${wheel_url}#sha256=${wheel_sha256}`;
    const index = requirements.indexOf(pin);
    const actual = createHash("sha256").update(await fs.readFile(localWheel)).digest("hex");
    if (index < 0 || actual !== wheel_sha256) {
      throw new Error("Local CCXT wheel differs from the release lock");
    }
    requirements.splice(index, 1);
    localWheels.push(localWheel);
  }
  const requirementsPath = path.join(staging, "requirements.txt");
  await fs.writeFile(requirementsPath, requirements.join("\n"));
  const site = path.join(staging, "site-packages");
  run(uv, ["pip", "install", "--python", python, "--target", site, "-r", requirementsPath,
    ...localWheels,
    // Build for the managed interpreter, never copy a developer's extension.
    path.join(repo, "backend", "native", "tape"),
    path.join(repo, "packages", "candlescope-plugin-sdk"), path.join(repo, "packages", "candlescope-backtest-sdk")]);
  run(python, ["-c", "import fastapi, uvicorn, numpy, pandas, orjson, ccxt, exchange_calendars, pyarrow.parquet, candlescope_plugin_sdk, candlescope_backtest_sdk"], {
    env: { ...process.env, PYTHONPATH: site, PYTHONNOUSERSITE: "1" },
  });
  run(python, ["-c", [
    "import importlib.util",
    "if importlib.util.find_spec('_candlescope_tape') is not None:",
    "    import _candlescope_tape as tape",
    "    assert tape.TAPE_ABI == 1",
    "else:",
    "    print('Optional replay kernel unavailable, using Python replay')",
  ].join("\n")], { env: { ...process.env, PYTHONPATH: site, PYTHONNOUSERSITE: "1" } });
  run(python, [path.join(repo, "backend", "scripts", "verify_ccxt_runtime.py"),
    "--lock", lockPath,
    "--output", path.join(staging, "ccxt-receipt.json")], {
    env: { ...process.env, PYTHONPATH: site, PYTHONNOUSERSITE: "1" },
  });
  const installed = spawnSync(uv, ["pip", "freeze", "--python", python, "--path", site], { encoding: "utf8" });
  if (installed.status !== 0) throw new Error(installed.stderr);
  await fs.writeFile(path.join(staging, "installed-requirements.txt"), installed.stdout);
  run(python, [path.join(frontend, "scripts", "prepare-desktop-plugins.py"),
    "--output", path.join(staging, "plugins"), "--cache", path.join(cache, "plugin-build"), "--uv", uv], {
    env: { ...process.env, PYTHONPATH: site, PYTHONNOUSERSITE: "1" },
  });
  await fs.writeFile(path.join(staging, "manifest.json"), JSON.stringify({
    platform: process.platform, arch: process.arch, builtAt: new Date().toISOString(),
    python: path.basename(sourceRoot),
  }, null, 2));
});
console.log(`Prepared standalone backend runtime: ${destination}`);
