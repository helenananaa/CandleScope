// Launch with Electron. Pass the baseline and candidate workspace-bus-hub.mjs
// files in that order, and supply a fresh --user-data-dir under the test root.
const { app, BrowserWindow, ipcMain } = require("electron");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { setTimeout: delay } = require("node:timers/promises");

const paths = process.argv.slice(1).filter(name => name.endsWith(".mjs"));
if (paths.length !== 2 || !app.commandLine.hasSwitch("user-data-dir")) {
  throw Error("Set --user-data-dir and supply two hub module paths");
}
app.commandLine.appendSwitch("disable-background-timer-throttling");
const profile = path.resolve(app.commandLine.getSwitchValue("user-data-dir"));
fs.mkdirSync(profile, { recursive: true });
app.setPath("userData", profile);
app.setPath("sessionData", profile);
const preload = path.join(profile, "cursor-preload.cjs");
fs.writeFileSync(preload, `
  const { contextBridge, ipcRenderer } = require("electron");
  contextBridge.exposeInMainWorld("links", {
    send: event => ipcRenderer.invoke("bench-link", event),
    on: cb => ipcRenderer.on("bench-recv", (_, message) => cb(message))
  });`, { flag: "wx" });

const sendPositions = `(async () => {
  const start = performance.now(), pending = [];
  let i = 0;
  window.sendPosition = time => links.send({ workspaceId: "ws", sourceWindowId: "source", sourceCellId: "cell-1",
    kind: "crosshair", payload: { time, sent: performance.timeOrigin + performance.now() } });
  await new Promise(resolve => {
    const timer = setInterval(() => {
      pending.push(sendPosition(++i));
      if (performance.now() - start >= 1650) { clearInterval(timer); resolve(); }
    }, 8);
  });
  await Promise.all(pending);
  return i;
})()`;

const quantile = (values, q) => +values.toSorted((a, b) => a - b)[Math.ceil(q * values.length) - 1].toFixed(2);
async function run() {
  const windows = [0, 1].map(() => new BrowserWindow({ show: false, width: 720, height: 440,
    webPreferences: { preload, contextIsolation: true, nodeIntegration: false, sandbox: true, backgroundThrottling: false } }));
  const [source, target] = windows.map(win => win.webContents);
  await Promise.all(windows.map(win => win.loadURL("data:text/html,<!doctype html><title>Link test</title>")));
  let hub;
  ipcMain.handle("bench-link", (event, data) => {
    if (event.sender !== source) throw Error("Unexpected sender");
    return hub.publishLink("source", data);
  });
  await target.executeJavaScript(`window.samples = [];
    links.on(m => { if (m.type === "link") samples.push([m.event.payload.time, performance.timeOrigin + performance.now(), m.event.payload.sent]); });
    true`);
  for (const index of [0, 1, 1, 0, 0, 1]) {
    const { WorkspaceBusHub } = await import(pathToFileURL(path.resolve(paths[index])).href);
    hub = new WorkspaceBusHub();
    hub.register("source", () => {});
    hub.register("target", message => target.send("bench-recv", message));
    await target.executeJavaScript("window.samples = []; true");
    const sent = await source.executeJavaScript(sendPositions);
    await delay(100);
    await source.executeJavaScript("sendPosition(null)");
    await delay(100);
    const points = await target.executeJavaScript("window.samples"), clear = points.pop();
    if (points.length < 2) throw Error("Missing IPC stream");
    const intervals = points.slice(1).map((row, i) => row[1] - points[i][1]);
    const result = {
      version: index ? "after" : "before", electron: process.versions.electron, sent, received: points.length,
      rate: +((points.length - 1) * 1000 / (points.at(-1)[1] - points[0][1])).toFixed(2),
      p50: quantile(intervals, 0.5), p95: quantile(intervals, 0.95),
      ageP95: quantile(points.map(row => row[1] - row[2]), 0.95),
      reversed: points.filter((row, i) => i && row[0] <= points[i - 1][0]).length,
      final: points.at(-1)[0] === sent, cleared: clear[0] === null, pending: hub.diagnostics().pendingCrosshair,
    };
    console.log(JSON.stringify(result));
    if (index && (!result.final || !result.cleared || result.pending || result.reversed)) throw Error("Incorrect cursor delivery");
    hub.disconnect("source");
    hub.disconnect("target");
  }
  windows.forEach(win => win.destroy());
}

setTimeout(() => app.exit(3), 90000).unref();
app.whenReady().then(run).then(() => app.exit(0), e => { console.error(e); app.exit(1); });
