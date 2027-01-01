/** The source shipped with the host and the SDK installed by the runtime
 * builder must be interchangeable, including when reusing a prepared runtime. */
const fs = require("node:fs");
const path = require("node:path");
const { createHash } = require("node:crypto");

function digest(root) {
  const hash = createHash("sha256");
  let count = 0;
  function visit(prefix) {
    for (const name of fs.readdirSync(path.join(root, prefix)).sort()) {
      const relative = prefix + name;
      const file = path.join(root, relative);
      const stat = fs.lstatSync(file);
      if (stat.isSymbolicLink()) throw new Error("Unexpected linked plugin SDK source");
      if (stat.isDirectory() && name !== "__pycache__") visit(relative + "/");
      else if (/\.(?:py|json)$/.test(name) && stat.isFile()) {
        hash.update(relative + "\0");
        hash.update(createHash("sha256").update(fs.readFileSync(file, "utf8").replaceAll("\r\n", "\n")).digest());
        count++;
      }
    }
  }
  visit("");
  if (!count) throw new Error("Empty plugin SDK");
  return hash.digest("hex");
}

module.exports = function checkPluginSdk(repository, runtime) {
  const source = path.join(repository, "packages", "candlescope-plugin-sdk", "src", "candlescope_plugin_sdk");
  const installed = path.join(runtime, "site-packages", "candlescope_plugin_sdk");
  if (!fs.existsSync(installed) || digest(source) !== digest(installed)) {
    throw new Error("Prepared plugin SDK does not match the host. Run npm run desktop:runtime:prepare.");
  }
};
