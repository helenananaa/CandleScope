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

const [baseline, repeat = "4", mode = "isolated", suite = "full", level = "regular", periods = "5,5,5"] = process.argv.slice(2);
if (!["isolated", "paired"].includes(mode)) throw Error("Expected isolated or paired");
if (!["full", "frames", "focus", "cursor", "drag", "wheel", "paced"].includes(suite)) throw Error("Expected full, frames, focus, cursor, drag, wheel or paced");
if (suite === "focus" && mode !== "paired") throw Error("Focus checks require paired mode");
if (!["regular", "large"].includes(level)) throw Error("Expected regular or large");
if (!["5,5,5", "5,15,30"].includes(periods)) throw Error("Expected 5,5,5 or 5,15,30");
const minutes = [1, ...periods.split(",").map(Number)];
const frameStudy = ["frames", "cursor", "drag", "wheel", "paced"].includes(suite);
const maxBackground = Number(process.env.CHART_BENCH_MAX_BACKGROUND ?? 100);
if (!(maxBackground > 0 && maxBackground <= 100)) throw Error("Invalid CPU percentage");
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
    loader: { ".woff": "dataurl", ".woff2": "dataurl", ".svg": "dataurl", ".ttf": "dataurl", ".png": "dataurl" },
  });
  bundles["/" + version + ".css"] = build.outputFiles.find(f => f.path.endsWith(".css")).contents;
  bundles["/" + version + ".js"] = build.outputFiles.find(f => f.path.endsWith(".js")).contents;
}

const server = http.createServer((req, res) => {
  if (Object.hasOwn(bundles, req.url)) {
    res.setHeader("content-type", req.url.endsWith(".css") ? "text/css" : "text/javascript");
    res.end(bundles[req.url]);
  } else if (req.url === "/paired") {
    // Two same-origin documents in the same tab share the renderer. Only the
    // foreground fixture receives pointer events. Neither changes dimensions.
    res.setHeader("content-type", "text/html; charset=utf-8");
    res.end(`<!doctype html><style>body{margin:0}iframe{position:absolute;inset:0;border:0;width:100%;height:100%}</style>
      <iframe name="before" src="/before"></iframe><iframe name="after" src="/after"></iframe>
      <script>document.body.tabIndex = -1;
      window.selectArm = name => {
        for (const frame of document.querySelectorAll("iframe")) frame.style.zIndex = frame.name === name ? 1 : 0;
        if (document.elementFromPoint(250,140).name !== name) throw Error("Wrong pointer target");
        // Blur the previous document before setup settles, never on the new arm's first click.
        const body = frames[name].document.body;
        if (!frames[name].document.hasFocus()) {
          body.tabIndex = -1;
          body.focus({ preventScroll: true });
        }
        if (!frames[name].document.hasFocus()) throw Error("Wrong focus target " + name);
      };</script>`);
  } else if (["/before", "/after"].includes(req.url)) {
    res.setHeader("content-type", "text/html; charset=utf-8");
    res.end(`<!doctype html><link rel="stylesheet" href="${req.url}.css"><style>body{margin:0}#root{display:grid;grid-template-columns:700px 700px}
      section{display:flex;position:relative;width:700px;height:400px}
      ${frameStudy ? "section:only-child{grid-column:span 2;width:1400px;height:800px}" : ""}</style>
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
const cpuPct = (a, b) => Math.round(100 * (1 - (b.idle - a.idle) / (b.total - a.total)));
// Only gate before the pair, never discard a slow measurement afterward.
async function waitForBackground() {
  const deadline = Date.now() + 900_000;
  for (let seconds = 1; Date.now() < deadline; seconds++) {
    const idle = cpu();
    await delay(1000);
    const pct = cpuPct(idle, cpu());
    if (pct <= maxBackground) return { idleCpuPct: pct, waitSeconds: seconds };
    if (seconds % 60 === 0) console.error("Waiting for background CPU, last second", pct);
  }
  throw Error("No quiet CPU window in 15 minutes");
}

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

async function openChrome() {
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
  async function attach() {
    const target = (await send("Target.getTargets")).targetInfos.find(t => t.type === "page");
    session = (await send("Target.attachToTarget", { targetId: target.targetId, flatten: true })).sessionId;
  }
  async function close() {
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
  return { send, exceptions, attach, close };
}

async function measure(page, startPair, open) {
  const client = await open();
  const { send, exceptions } = client;
  async function run(expression) {
    const reply = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (reply.exceptionDetails) throw Error(reply.exceptionDetails.exception?.description ?? reply.exceptionDetails.text);
    return reply.result.value;
  }
  const metrics = async () => Object.fromEntries((await send("Performance.getMetrics")).metrics.map(m => [m.name, m.value]));
  let pointerY = 140;
  const mouse = (type, x, down) => send("Input.dispatchMouseEvent", { type, x, y: pointerY, buttons: down ? 1 : 0,
    button: down || type === "mouseReleased" ? "left" : "none", clickCount: type === "mouseMoved" ? 0 : 1 });
  try {
    await client.attach?.();
    const product = (await send("Browser.getVersion")).product;
    const browser = process.versions.electron ? "Electron/" + process.versions.electron + " " + product : product;
    await send("Runtime.enable");
    await send("Emulation.setFocusEmulationEnabled", { enabled: true });
    await send("Performance.enable");
    await send("Page.navigate", { url: "http://127.0.0.1:" + server.address().port + "/" + page });
    const arms = paired ? order(startPair) : [page];
    const armWindow = arm => paired ? `frames["${arm}"]` : "window";
    for (const arm of arms) {
      for (let i = 0; i < 250 && !await run(`!!${armWindow(arm)}?.setup`); i++) await delay(80);
    }
    for (const [count, mixed, cases] of suite === "focus" ? [
      [4, true, [["both", "blur"]]],
    ] : suite === "wheel" ? [
      [1, false, [["off", "zoom"]]],
    ] : suite === "drag" || suite === "paced" ? [
      [4, true, [["both", "drag"]]],
    ] : suite === "cursor" ? [
      [1, false, [["off", "hover"]]],
    ] : frameStudy ? [
      [1, false, [["off", "drag"], ["off", "zoom"], ["off", "hover"]]],
      [4, true, [["both", "drag"], ["both", "paneDrag"], ["both", "zoom"], ["both", "hover"]]],
    ] : [
      [4, false, [["off", "drag"], ["both", "drag"], ["both", "zoom"], ["both", "hover"],
        ["anchor", "drag"], ["cross", "drag"], ["date", "drag"]]],
      [4, true, [["both", "drag"], ["both", "zoom"]]],
      [1, false, [["off", "drag"], ["off", "hover"]]],
    ]) {
      let idleCpuPct = null, waitSeconds = 0, previous = null;
      for (const arm of arms) {
        if (paired) await run(`selectArm("${arm}")`);
        await run(`${armWindow(arm)}.setup(${count},${mixed},${level === "large" ? 65102 : 102},${JSON.stringify(minutes)},${suite === "wheel"},${suite === "paced"})`);
      }
      for (const [version, pair, mode, action, warmup] of gestures(arms, cases, startPair)) {
        const steps = warmup ? 32 : frameStudy
          ? { zoom: 102, hover: 130, drag: 174, paneDrag: 174 }[action]
          : { zoom: 70, hover: 100, drag: 85 }[action];
        if (suite !== "full" && !warmup && (!paired || version === order(pair)[0])) {
          ({ idleCpuPct, waitSeconds } = await waitForBackground());
        }
        if (paired) await run(`selectArm("${version}")`);
        pointerY = action === "paneDrag" ? await run(`${armWindow(version)}.indicatorY()`) : 140;
        await mouse("mouseMoved", 620, false);
        await run(`${armWindow(version)}.begin("${mode}")`);
        const startTime = Date.now();
        const a = cpu(), start = await metrics();
        if (action === "blur") {
          const data = await run(`${armWindow(version)}.blurChart()`);
          const end = await metrics(), b = cpu();
          if (exceptions.length) throw Error(JSON.stringify(exceptions));
          console.log(JSON.stringify({ version, pair, browser, count, startTime, mixed, level, periods, action,
            idleCpuPct, waitSeconds, cpuPct: cpuPct(a, b), threadMs: +((end.ThreadTime - start.ThreadTime) * 1000).toFixed(3), ...data }));
          continue;
        }
        const drag = action === "drag" || action === "paneDrag";
        await mouse("mouseMoved", 250, false);
        if (drag) await mouse("mousePressed", 250, true);
        const latency = [];
        const x = i => 250 + Math.round(180 * Math.sin(i * 0.052));
        // Keep the same input schedule while waiting for every CDP acknowledgement.
        // Concurrent commands can coalesce the first move that anchors a drag.
        const paced = !warmup && suite === "paced";
        const startInput = paced ? performance.now() : 0;
        for (let i = 1; i <= steps; i++) {
          if (paced) {
            const due = startInput + i * 1000 / 120 - performance.now();
            if (due > 0.5) await delay(Math.round(due));
          }
          const sent = performance.now();
          if (action === "zoom") await send("Input.dispatchMouseEvent", {
            type: "mouseWheel", x: 250, y: pointerY, deltaX: 0, deltaY: (Math.floor((i - 1) / 8) % 2 ? 1 : -1) * 55,
          });
          else await mouse("mouseMoved", x(i), drag);
          latency.push(performance.now() - sent);
        }
        const elapsed = paced ? performance.now() - startInput : 0;
        if (drag) await mouse("mouseReleased", x(steps), false);
        const data = await run(`${armWindow(version)}.finish("${mode}","${action}",${mixed},${suite === "drag" || suite === "paced"})`);
        const end = await metrics(), b = cpu();
        if (suite === "wheel" && action === "zoom" && data.wheel?.events !== steps)
          throw Error("Incomplete wheel timing " + JSON.stringify(data.wheel));
        if (paced && data.linked?.events !== steps) throw Error("Missing drag events");
        if (exceptions.length) throw Error(JSON.stringify(exceptions));
        if (warmup) continue;
        if (frameStudy && paired) {
          const state = JSON.stringify([data.range, data.sourceTime, data.indicatorValues, data.width, data.priceTags, data.legends]);
          if (version === order(pair)[0]) previous = state;
          else if (state !== previous) throw Error("Pair diverged: " + JSON.stringify({ pair, action, previous, state }));
        }
        delete data.legends;
        latency.sort((a, b) => a - b);
        const lag = q => +latency[Math.ceil(latency.length * q) - 1].toFixed(2);
        const perInput = key => +((end[key] - start[key]) * 1000 / steps).toFixed(3);
        console.log(JSON.stringify({ version, pair, browser, count, startTime, mixed, level, periods: mixed ? periods : null, mode, action, steps,
          idleCpuPct, waitSeconds, cpuPct: cpuPct(a, b),
          actualHz: paced ? +(steps * 1000 / elapsed).toFixed(1) : undefined,
          ackP95: lag(0.95), ackP99: lag(0.99), ackMax: lag(1),
          layouts: end.LayoutCount - start.LayoutCount, styles: end.RecalcStyleCount - start.RecalcStyleCount,
          layoutMs: perInput("LayoutDuration"), styleMs: perInput("RecalcStyleDuration"),
          threadMs: perInput("ThreadTime"), taskMs: perInput("TaskDuration"), scriptMs: perInput("ScriptDuration"), ...data }));
      }
    }
  } finally {
    await client.close();
  }
}

export async function runBench(open) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    if (paired) await measure("paired", 1, open);
    else for (let pair = 1; pair <= +repeat; pair++) {
      for (const version of order(pair)) await measure(version, pair, open);
    }
  } finally { server.close(); }
}

if (!process.versions.electron) await runBench(openChrome);
