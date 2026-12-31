// Run from the candidate frontend directory with Node 24. The baseline needs
// its tracked src/, data/ and contracts/. Both use the candidate dependencies.
import { spawn } from "node:child_process";
import { once } from "node:events";
import fs from "node:fs";
import http from "node:http";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const [baseline, repeat = "4", mode = "isolated"] = process.argv.slice(2);
if (!["isolated", "paired"].includes(mode)) throw Error("Expected isolated or paired");
const paired = mode === "paired";
if (!baseline || !Number.isSafeInteger(+repeat) || +repeat < 1) throw Error("Supply baseline frontend path and positive pair count");
const esbuild = createRequire(path.resolve("package.json"))("esbuild");
const chrome = process.env.CHROME_PATH ?? "C:/Program Files/Google/Chrome/Application/chrome.exe";
const contents = fs.readFileSync(new URL("./fixture.jsx", import.meta.url), "utf8");
const bundles = {};
for (const [version, dir] of Object.entries({ before: baseline, after: process.cwd() })) {
  const build = await esbuild.build({
    stdin: { contents, resolveDir: path.resolve(dir), loader: "jsx" },
    nodePaths: [path.resolve("node_modules")], bundle: true, minify: true, jsx: "automatic",
    format: "esm", outfile: "fixture.js", write: false,
    define: { "process.env.NODE_ENV": '"production"', "import.meta.env": "{}" },
    loader: { ".woff2": "dataurl", ".svg": "dataurl", ".ttf": "dataurl", ".png": "dataurl" },
  });
  bundles["/" + version + ".js"] = build.outputFiles.find(f => f.path.endsWith(".js")).contents;
}

const server = http.createServer((req, res) => {
  if (Object.hasOwn(bundles, req.url)) {
    res.setHeader("content-type", "text/javascript");
    res.end(bundles[req.url]);
  } else if (req.url === "/paired") {
    // Two same-origin documents in the same tab share the renderer. Only the
    // foreground fixture receives pointer events. Neither changes dimensions.
    res.setHeader("content-type", "text/html; charset=utf-8");
    res.end(`<!doctype html><style>body{margin:0}iframe{position:absolute;inset:0;border:0;width:100%;height:100%}</style>
      <iframe name="before" src="/before"></iframe><iframe name="after" src="/after"></iframe>
      <script>window.selectArm = name => {
        for (const frame of document.querySelectorAll("iframe")) frame.style.zIndex = frame.name === name ? 1 : 0;
        if (document.elementFromPoint(250,140).name !== name) throw Error("Wrong pointer target");
      };</script>`);
  } else if (["/before", "/after"].includes(req.url)) {
    res.setHeader("content-type", "text/html; charset=utf-8");
    res.end(`<!doctype html><style>body{margin:0}#root{display:grid;grid-template-columns:700px 700px}
      section{display:flex;position:relative;width:700px;height:400px}
      .chart-area{position:relative;flex:1;height:100%;min-width:0}
      .chart-pane{position:absolute;inset:0}.chart-pane-cursor-overlay{pointer-events:none}</style>
      <div id="root"></div><script type="module" src="${req.url}.js"></script>`);
  } else { res.writeHead(404).end(); }
});

function cpu() {
  return os.cpus().reduce((a, c) => {
    a.idle += c.times.idle;
    a.total += Object.values(c.times).reduce((s, v) => s + v, 0);
    return a;
  }, { idle: 0, total: 0 });
}

const order = pair => pair % 2 ? ["before", "after"] : ["after", "before"];
function* gestures(arms, cases, startPair) {
  for (const arm of arms) {
    for (const action of ["drag", "hover", "zoom"]) yield [arm, startPair, "both", action, true];
  }
  for (let pair = startPair; pair <= (paired ? +repeat : startPair); pair++) {
    for (const [link, action] of cases) {
      for (const arm of paired ? order(pair) : arms) yield [arm, pair, link, action, false];
    }
  }
}

async function measure(page, startPair) {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "chart-1043-"));
  const proc = spawn(chrome, ["--headless=new", "--no-first-run", "--no-default-browser-check",
    "--disable-background-networking", "--window-size=1440,960", "--user-data-dir=" + profile,
    "--remote-debugging-pipe", "about:blank"], { windowsHide: true, stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"] });
  let id = 0, buffer = "", session;
  const pending = new Map(), exceptions = [];
  proc.stdio[4].setEncoding("utf8").on("data", data => {
    buffer += data;
    const lines = buffer.split("\0");
    buffer = lines.pop();
    for (const line of lines) {
      const msg = JSON.parse(line);
      if (msg.id) pending.get(msg.id)?.(msg);
      if (msg.method === "Runtime.exceptionThrown") exceptions.push(msg.params.exceptionDetails);
    }
  });
  function send(method, params = {}, sessionId = session) {
    return new Promise((resolve, reject) => {
      const key = ++id;
      const timer = setTimeout(() => reject(Error("Timeout: " + method)), 30000);
      pending.set(key, reply => {
        clearTimeout(timer);
        pending.delete(key);
        if (reply.error) reject(Error(JSON.stringify(reply.error)));
        else resolve(reply.result);
      });
      proc.stdio[3].write(JSON.stringify({ id: key, sessionId, method, params }) + "\0");
    });
  }
  async function run(expression) {
    const reply = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (reply.exceptionDetails) throw Error(reply.exceptionDetails.exception?.description ?? reply.exceptionDetails.text);
    return reply.result.value;
  }
  const metrics = async () => Object.fromEntries((await send("Performance.getMetrics")).metrics.map(m => [m.name, m.value]));
  const mouse = (type, x, down) => send("Input.dispatchMouseEvent", { type, x, y: 140, buttons: down ? 1 : 0,
    button: down || type === "mouseReleased" ? "left" : "none", clickCount: type === "mouseMoved" ? 0 : 1 });
  try {
    const target = (await send("Target.getTargets")).targetInfos.find(t => t.type === "page");
    session = (await send("Target.attachToTarget", { targetId: target.targetId, flatten: true })).sessionId;
    const browser = (await send("Browser.getVersion")).product;
    await send("Runtime.enable");
    await send("Performance.enable");
    await send("Page.navigate", { url: "http://127.0.0.1:" + server.address().port + "/" + page });
    const arms = paired ? order(startPair) : [page];
    const armWindow = arm => paired ? `frames["${arm}"]` : "window";
    for (const arm of arms) {
      for (let i = 0; i < 250 && !await run(`!!${armWindow(arm)}?.setup`); i++) await delay(80);
    }
    for (const [count, mixed, cases] of [
      [4, false, [["off", "drag"], ["both", "drag"], ["both", "zoom"], ["both", "hover"],
        ["anchor", "drag"], ["cross", "drag"], ["date", "drag"]]],
      [4, true, [["both", "drag"], ["both", "zoom"]]],
      [1, false, [["off", "drag"], ["off", "hover"]]],
    ]) {
      for (const arm of arms) {
        if (paired) await run(`selectArm("${arm}")`);
        await run(`${armWindow(arm)}.setup(${count},${mixed})`);
      }
      for (const [version, pair, mode, action, warmup] of gestures(arms, cases, startPair)) {
        const steps = warmup ? 32 : action === "zoom" ? 70 : action === "hover" ? 100 : 85;
        if (paired) await run(`selectArm("${version}")`);
        await mouse("mouseMoved", 620, false);
        await run(`${armWindow(version)}.begin("${mode}")`);
        const a = cpu(), start = await metrics();
        const drag = action === "drag";
        await mouse("mouseMoved", 250, false);
        if (drag) await mouse("mousePressed", 250, true);
        const x = i => 250 + Math.round(180 * Math.sin(i * 0.052));
        for (let i = 1; i <= steps; i++) {
          if (action === "zoom") await send("Input.dispatchMouseEvent", {
            type: "mouseWheel", x: 250, y: 140, deltaX: 0, deltaY: (Math.floor((i - 1) / 8) % 2 ? 1 : -1) * 55,
          });
          else await mouse("mouseMoved", x(i), drag);
        }
        if (drag) await mouse("mouseReleased", x(steps), false);
        const data = await run(`${armWindow(version)}.finish("${mode}","${action}",${mixed})`);
        const end = await metrics(), b = cpu();
        if (exceptions.length) throw Error(JSON.stringify(exceptions));
        if (warmup) continue;
        const perInput = key => +((end[key] - start[key]) * 1000 / steps).toFixed(3);
        console.log(JSON.stringify({ version, pair, browser, count, mixed, mode, action, steps,
          cpuPct: Math.round(100 * (1 - (b.idle - a.idle) / (b.total - a.total))),
          threadMs: perInput("ThreadTime"), taskMs: perInput("TaskDuration"), scriptMs: perInput("ScriptDuration"), ...data }));
      }
    }
  } finally {
    const closed = once(proc, "close");
    const kill = setTimeout(() => proc.kill(), 5000);
    if (proc.exitCode === null) {
      void send("Browser.close", {}, null).catch(() => {});
      await closed;
    }
    clearTimeout(kill);
    for (const finish of [...pending.values()]) finish({ error: "closed" });
    // Use a new profile for each arm. Windows can release its locks after exit.
    try { fs.rmSync(profile, { recursive: true, force: true, maxRetries: 8 }); }
    catch { console.error("Profile still in use:", profile); }
  }
}

server.listen(0, "127.0.0.1");
await once(server, "listening");
try {
  if (paired) await measure("paired", 1);
  else for (let pair = 1; pair <= +repeat; pair++) {
    for (const version of order(pair)) await measure(version, pair);
  }
} finally { server.close(); }
