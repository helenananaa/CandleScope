const path = require("node:path");
const { spawnSync } = require("node:child_process");
const compile = require("./compile-desktop-python.cjs");

module.exports = async (context) => {
  const resources = context.electronPlatformName === "darwin"
    ? path.join(context.appOutDir, context.packager.appInfo.productFilename + ".app", "Contents", "Resources")
    : path.join(context.appOutDir, "resources");
  const runtime = path.join(resources, "python-runtime");
  require("./desktop-plugin-sdk.cjs")(resources, runtime);
  const python = path.join(runtime, "python", ...(context.electronPlatformName === "win32" ? ["python.exe"] : ["bin", "python3"]));
  // Verify the copied archives and install this build's public policy before
  // bytecode compilation and platform code signing. No signing secrets here.
  const result = spawnSync(python, ["-I", "-S", "-B", path.join(__dirname, "desktop_plugin_signatures.py"),
    runtime, "--install-policy", path.join(resources, "backend", "app", "official-plugin-trust.json")],
    { stdio: "inherit" });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error("Bundled plugin verification failed");
  await compile(context);
};
