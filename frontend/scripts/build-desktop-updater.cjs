const path = require("node:path");
const { execFileSync } = require("node:child_process");

// The installer replaces Electron and the embedded Python interpreter. The tiny
// handoff process must not hold either of them open. It uses Windows .NET Framework.
module.exports = (resources) => {
  const compiler = path.join(process.env.SystemRoot, "Microsoft.NET", "Framework64", "v4.0.30319", "csc.exe");
  execFileSync(compiler, ["/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/warnaserror+", "/codepage:65001",
    "/out:" + path.join(resources, "CandleScope.Update.exe"),
    "/reference:System.Drawing.dll", "/reference:System.Windows.Forms.dll",
    path.join(__dirname, "windows-update", "Progress.cs"),
    path.join(__dirname, "windows-update", "Update.cs")], { stdio: "inherit", windowsHide: true });
};
