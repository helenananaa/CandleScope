// Run in a private, hidden Electron window using the same protocol as Chrome.
import { app, BrowserWindow } from "electron";
import path from "node:path";
import os from "node:os";

// Keep Windows from opening an interactive error dialog during a benchmark.
const fail = err => {
  console.error(err?.stack || String(err));
  app.exit(1);
};
process.on("uncaughtException", fail);
process.on("unhandledRejection", fail);
app.on("window-all-closed", () => {});

async function openDesktop() {
  const window = new BrowserWindow({
    show: false, useContentSize: true, width: 1440, height: 960,
    webPreferences: { offscreen: true, backgroundThrottling: false, sandbox: true, nodeIntegration: false, contextIsolation: true },
  });
  // Hidden onscreen windows may throttle animation frames down to 1 Hz.
  // This is an offscreen workload, not a measure of displayed frame rate.
  window.webContents.setFrameRate(240);
  await window.loadURL("about:blank");
  const client = window.webContents.debugger;
  client.attach();
  const exceptions = [];
  client.on("message", (_, method, params) => {
    if (method === "Runtime.exceptionThrown") exceptions.push(params.exceptionDetails);
  });
  return {
    async send(method, params = {}) {
      let timer;
      try {
        return await Promise.race([
          client.sendCommand(method, params),
          new Promise((_, reject) => { timer = setTimeout(() => reject(Error("Timeout: " + method)), 30000); }),
        ]);
      } finally { clearTimeout(timer); }
    },
    exceptions,
    close() {
      if (client.isAttached()) client.detach();
      if (!window.isDestroyed()) window.destroy();
    },
  };
}

app.whenReady().then(async () => {
  if (process.argv[4] !== "paired") throw Error("Use paired mode in the Electron runner");
  if (path.resolve(app.getPath("userData")) !== path.resolve(os.tmpdir(), "profile")) {
    throw Error("Run Electron with --user-data-dir=<temporary run directory>/profile");
  }
  const { runBench } = await import("./bench.mjs");
  await runBench(openDesktop);
  app.exit(0);
}).catch(fail);
