// Local production-UI smoke test. Use only a fresh output directory and QA data.
// The production chart does not expose its closed row count to the DOM. Read
// SingleChartPanes' existing SeriesWindowStore, without patching the application.
import { spawn, execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";

const { values: args } = parseArgs({ options: {
  out: { type: "string" }, python: { type: "string", default: "python" },
  periods: { type: "string", default: "89m" }, exchange: { type: "string", default: "binance" },
  market: { type: "string", default: "futures" }, timeout: { type: "string", default: "480" },
  planner: { type: "boolean" }, reopen: { type: "boolean" }, ema: { type: "boolean" },
  "seed-db": { type: "string" }, "unstable-once": { type: "boolean" },
  "proxy-settings": { type: "string" },
  "js-close": { type: "boolean" }, "observe-minutes": { type: "string", default: "0" },
} });
const repo = path.resolve(import.meta.dirname, "../../..");
const frontend = path.join(repo, "frontend");
const require = createRequire(path.join(frontend, "package.json"));
const { chromium } = require(process.env.CANDLE_QA_PLAYWRIGHT || "playwright-core");
const { preview } = await import(pathToFileURL(require.resolve("vite")).href);
const periods = args.periods.split(",");
const targets = { "1m": 100, "89m": 221, "97m": 203, "101m": 195, "10007m": 128, "90s": 219 };
const { exchange, market: marketType } = args;
const symbol = exchange === "okx" ? (marketType === "spot" ? "BTC-USDT" : "BTC-USDT-SWAP") : "BTCUSDT";
const timeout = Number(args.timeout) * 1000;
const observe = Number(args["observe-minutes"]);
if (!Number.isInteger(observe) || observe < 0 || observe > 60) throw Error("Use 0 to 60 observation minutes");
if (!args.out || ![1, 2, 4].includes(periods.length) || new Set(periods).size !== periods.length
    || !periods.every(x => Object.hasOwn(targets, x)) || !Number.isFinite(timeout) || timeout < 1000
    || !["binance", "okx"].includes(exchange) || !["spot", "futures"].includes(marketType)) {
  throw Error("Supply --out and one, two or four distinct supported periods");
}
if (!fs.existsSync(path.join(frontend, "dist/index.html"))) throw Error("Build the frontend first");
if (args["unstable-once"] && (!args["seed-db"] || periods.length !== 1 || periods[0] !== "89m")) {
  throw Error("The unstable viewport fixture requires an isolated, populated 89m --seed-db");
}
const parent = path.resolve(args.out);
const data = path.join(parent, "data");
fs.mkdirSync(parent);
fs.mkdirSync(data);
if (args["proxy-settings"]) {
  // Supply a disposable QA pool with verified egress groups, never a personal profile.
  fs.copyFileSync(args["proxy-settings"], path.join(data, "proxy_settings.json"), fs.constants.COPYFILE_EXCL);
}
if (args["seed-db"]) {
  const backup = [
    "import pathlib, sqlite3, sys",
    "src = sqlite3.connect(pathlib.Path(sys.argv[1]).as_uri() + '?mode=ro', uri=True)",
    "dest = sqlite3.connect(sys.argv[2])",
    "src.backup(dest)",
    "src.close()",
    "dest.close()",
  ].join("\n");
  execFileSync(args.python, ["-c", backup, path.resolve(args["seed-db"]), path.join(data, "candlescope.db")],
    { windowsHide: true });
}

function configure({ exchange, marketType, symbol, periods, ema, jsClose }) {
  // Playwright also runs init scripts in the chart's isolated script frames.
  if (window.top !== window) return;
  const session = interval => ({ symbol, interval, exchange, marketType });
  localStorage.setItem("candlescope-user-prefs", JSON.stringify({
    lastInterval: periods[0], lastExchange: exchange, lastSymbol: symbol, lastMarketType: marketType,
  }));
  localStorage.setItem("candlescope-custom-intervals", JSON.stringify(periods.filter(i => i !== "1m")));
  if (periods.length === 1 && !ema && !jsClose) return;
  const cell = i => ({ kind: "cell", cellId: "cell-" + i });
  const split = (id, direction, first, second) => ({ kind: "split", id, direction, ratio: 0.5, first, second });
  const top = split("top", "columns", cell(1), cell(2));
  const layoutTree = periods.length === 1 ? cell(1) : periods.length === 2 ? top
    : split("root", "rows", top, split("bottom", "columns", cell(3), cell(4)));
  const cells = Object.fromEntries(periods.map((interval, i) => {
    const id = "cell-" + (i + 1);
    const indicators = ema ? [20, 60].map(period => ({
      id: id + "-ema-" + period, name: "EMA", engineName: "EMA", kind: "builtin",
      executionTarget: "local", params: { period }, visible: true,
    })) : [];
    if (jsClose) indicators.push({
      id: id + "-js-close", name: "QA close", kind: "script", executionTarget: "local",
      language: "frontend-js", securityMode: "safe", params: {}, visible: true,
      script: 'plot("close", bars.map(bar => bar.close), {pane:"main",color:"#f59e0b"});',
    });
    return [id, { id, session: session(interval), indicators, linkGroupId: null, strategyAttachment: null }];
  }));
  const doc = { schemaVersion: 9, revision: 1, activeWindowId: "main-window",
    windows: { "main-window": { id: "main-window", layoutTree, layoutLocked: false,
      activeCellId: "cell-1", maximizedCellId: null, windowState: "normal" } },
    cells, linkGroups: { g: { id: "g", name: "chart", parentId: null } } };
  const record = { id: "workspace-default", name: "QA", createdAt: Date.now(), updatedAt: Date.now(),
    schemaVersion: 1, document: doc };
  localStorage.setItem("candlescope-active-workspace-id-v3", record.id);
  localStorage.setItem("candlescope-active-workspace-bootstrap-v3", JSON.stringify(record));
}

function inspect(includeRows) {
  const panes = [...document.querySelectorAll("[data-chart-cell-id]")];
  const charts = {};
  const first = panes[0];
  let node = first?.[Object.keys(first).find(k => k.startsWith("__reactFiber$"))];
  while (node?.return) node = node.return;
  function visit(fiber) {
    if (!fiber) return;
    const p = fiber.memoizedProps;
    if (p?.datasetKey && p.seriesStore && p.interval && !charts[p.interval]) {
      const rows = p.seriesStore.snapshot();
      const closed = rows.filter(r => r.is_closed);
      const lines = p.mainOverlayLines || [];
      const emaReady = [20, 60].every(period => {
        const points = lines.find(line => line.indicatorId?.endsWith("-ema-" + period))?.data;
        return closed.length >= period && points?.[0]?.time === closed[period - 1].time
          && points[closed.length - period]?.time === closed.at(-1).time;
      });
      const mirror = lines.find(line => line.indicatorId?.endsWith("-js-close"))?.data;
      const jsReady = closed.length > 0 && mirror?.[closed.length - 1]?.time === closed.at(-1)?.time;
      charts[p.interval] = { closed: closed.length, total: rows.length, emaReady, jsReady,
        overlays: lines.map(line => line.data.length),
        ...(includeRows ? { rows, lines } : {}),
        ...(mirror ? { mirroredTail: !!rows.length && mirror.at(-1)?.time === rows.at(-1)?.time
          && mirror.at(-1)?.value === rows.at(-1)?.close } : {}) };
    }
    visit(fiber.child);
    visit(fiber.sibling);
  }
  visit(node?.stateNode?.current);
  return { charts, settled: panes.length > 0 && panes.every(p => p.dataset.marketDataSettled === "true") };
}

async function run(name) {
  const dir = path.join(parent, name);
  fs.mkdirSync(dir);
  const write = (file, value) => fs.writeFileSync(path.join(dir, file + ".json"), JSON.stringify(value));
  const endpoint = path.join(dir, "endpoint.json");
  const env = { ...process.env, CANDLE_DATA_DIR: data, DATA_DIR: data, REPLAY_ENABLED: "0",
    HISTORY_SYMBOL_PLANNER_ENABLED: args.planner ? "1" : "0", CANDLESCOPE_DESKTOP_INSTANCE_ID: "qa447-" + name,
    CANDLESCOPE_DESKTOP_ENDPOINT_FILE: endpoint, PYTHONUNBUFFERED: "1", PYTHONDONTWRITEBYTECODE: "1",
    PYTHONPATH: [path.join(repo, "backend"), ...["candlescope-plugin-sdk", "candlescope-backtest-sdk"]
      .map(p => path.join(repo, "packages", p, "src")), process.env.PYTHONPATH].filter(Boolean).join(path.delimiter) };
  const log = fs.openSync(path.join(dir, "backend.log"), "w");
  const start = Date.now();
  const child = spawn(args.python, ["-c", "from app.desktop_sidecar import serve; serve('127.0.0.1', 0)"],
    { env, cwd: path.join(repo, "backend"), stdio: ["pipe", log, log], windowsHide: true });
  fs.closeSync(log);
  child.stdin.on("error", () => {});
  let browser, server, exited = false;
  const done = new Promise(resolve => {
    child.once("error", err => { exited = true; resolve(String(err)); });
    child.once("exit", code => { exited = true; resolve(code); });
  });
  const stats = { exchange, marketType, symbol, periods, planner: Boolean(args.planner), ema: Boolean(args.ema),
    jsClose: Boolean(args["js-close"]), seeded: Boolean(args["seed-db"]), klineResponses: 0, errors: [], history: [] };
  try {
    while (!fs.existsSync(endpoint) && !exited && Date.now() - start < 90000) await sleep(100);
    if (exited || !fs.existsSync(endpoint)) throw Error("Sidecar startup failed, see backend.log");
    const url = "http://127.0.0.1:" + JSON.parse(fs.readFileSync(endpoint, "utf8")).port;
    while (!await fetch(url + "/health", { signal: AbortSignal.timeout(3000) }).then(r => r.ok, () => false)) {
      if (exited || Date.now() - start > 90000) throw Error("Sidecar health check failed");
      await sleep(200);
    }
    stats.startupMs = Date.now() - start;
    process.env.VITE_API_PROXY_TARGET = url;
    server = await preview({ root: frontend, preview: { host: "127.0.0.1", port: 0 }, logLevel: "error" });
    browser = await chromium.launch({ channel: "chrome", headless: true });
    const page = await browser.newPage({ viewport: { width: 1480, height: 940 } });
    const probes = [];
    const streams = new Map(periods.map(p => [p, { updates: 0, recent: [] }]));
    if (observe) page.on("websocket", socket => {
      if (!socket.url().includes("/stream")) return;
      socket.on("framereceived", event => {
        let frame;
        try { frame = JSON.parse(String(event.payload)); } catch { return; }
        const stream = streams.get(frame?.interval);
        if (!stream || frame.type !== "kline" || frame.symbol !== symbol || frame.exchange !== exchange
            || frame.market_type !== marketType || !frame.data) return;
        stream.updates++;
        stream.recent.push({ t: Date.now(), time: frame.data.time, close: frame.data.close, volume: frame.data.volume });
        if (stream.recent.length > 64) stream.recent.shift();
      });
    });
    if (args["unstable-once"] && name === "first") {
      // Only the test browser sees the rejected snapshot. The sidecar and
      // database are unchanged. Later requests get the unmodified response.
      await page.route("**/klines/history?*", async route => {
        const query = new URL(route.request().url()).searchParams;
        if (stats.injected || query.get("interval") !== "89m" || query.get("max_wait_ms") !== "0"
            || query.get("intent") !== "viewport") return route.continue();
        const response = await route.fetch();
        const body = await response.json();
        if (!body.stream_version?.stable || !body.complete || body.data?.length < targets["89m"]
            || body.backfill_triggered !== false) {
          stats.errors.push("A stable, populated read-only probe was required for fault injection");
          return route.fulfill({ response });
        }
        stats.injected = true;
        body.stream_version.stable = false;
        Object.assign(body, { complete: false, history_state: "pending", retryable: true });
        return route.fulfill({ response, json: body });
      });
    }
    page.on("pageerror", error => stats.errors.push(error.message));
    page.on("response", response => {
      if (!response.url().includes("/klines/")) return;
      stats.klineResponses++;
      if (response.status() >= 400) stats.errors.push("HTTP " + response.status());
      if ((!args["seed-db"] && !observe) || !response.ok()) return;
      const url = new URL(response.url());
      if (!/\/klines\/history(?:\/composed)?$/.test(url.pathname)
          || !periods.includes(url.searchParams.get("interval"))) return;
      const start = response.request().timing().startTime;
      probes.push(response.json().then(r => ({
        interval: url.searchParams.get("interval"), countBack: Number(url.searchParams.get("count_back")),
        waitMs: Number(url.searchParams.get("max_wait_ms")), requestMs: Math.round(start - t0),
        scoped: url.searchParams.has("request_generation"), snapshotStable: r.stream_version?.stable,
        rows: r.data?.length, complete: r.complete, reason: r.terminal_reason, state: r.history_state,
        missing: r.missing_ranges?.length, source: r.source, deferred: r.cache?.history_composition_deferred,
        retryAtMs: r.retry_at_ms == null ? null : r.retry_at_ms - t0, repair: r.backfill_triggered,
      }), () => ({ unreadable: true })));
    });
    await page.addInitScript(configure, { exchange, marketType, symbol, periods, ema: args.ema, jsClose: stats.jsClose });
    const t0 = Date.now();
    await page.goto(server.resolvedUrls.local[0], { waitUntil: "domcontentloaded" });
    let previous;
    while (Date.now() - t0 < timeout) {
      const state = await page.evaluate(inspect, false);
      const t = Date.now() - t0;
      const key = JSON.stringify(state, (name, value) => name === "mirroredTail" ? undefined : value);
      if (key !== previous) {
        previous = key;
        stats.history.push({ t, ...state });
        write("results", stats);
      }
      if (periods.every(p => state.charts[p]?.closed > 0)) stats.firstClosedMs ??= t;
      if (periods.every(p => state.charts[p]?.closed >= 50)) stats.fiftyClosedMs ??= t;
      const complete = state.settled && periods.every(p => state.charts[p]?.closed >= targets[p]);
      if (complete) stats.candlesReadyMs ??= t;
      else delete stats.candlesReadyMs;
      if (complete && (!args.ema || periods.every(p => state.charts[p].emaReady))
          && (!stats.jsClose || periods.every(p => state.charts[p].jsReady))) {
        stats.readyMs ??= t;
        if (t - stats.readyMs > 5000) {
          stats.stable = true;
          break;
        }
      } else delete stats.readyMs;
      await sleep(180);
    }
    if (!stats.stable) {
      delete stats.readyMs;
      stats.errors.push("Timed out before the complete viewport was stable for five seconds");
    }
    const sample = async file => {
      const { charts, settled } = await page.evaluate(inspect, true);
      write(file, Object.entries(charts).map(([interval, chart]) => ({ interval, ...chart })));
      const observed = Date.now();
      const panes = {};
      for (const interval of periods) {
        const chart = charts[interval];
        const last = chart?.rows.at(-1);
        const mirror = chart?.lines.find(line => line.indicatorId?.endsWith("-js-close"))?.data.at(-1);
        const stream = streams.get(interval);
        const match = stream.recent.findLast(frame => last && frame.time === last.time
          && frame.close === last.close && frame.volume === last.volume);
        panes[interval] = { closed: chart?.closed, updates: stream.updates, open: last?.time,
          close: last?.close, volume: last?.volume, final: last?.is_closed,
          frameAgeMs: match ? observed - match.t : null,
          ...(stats.jsClose ? { jsLatestMatches: !!last && mirror?.time === last.time && mirror.value === last.close } : {}) };
      }
      // Keep the scheduled sample even if drawing the latest tick is still
      // in flight. Record the next matching observation separately.
      if (stats.jsClose && observe) {
        const waiting = new Set(periods.filter(p => !panes[p].jsLatestMatches));
        while (waiting.size && Date.now() - observed < 3500) {
          await sleep(100);
          const state = await page.evaluate(inspect, false);
          for (const period of waiting) {
            if (state.charts[period]?.mirroredTail) {
              panes[period].nextJsMatchMs = Date.now() - observed;
              waiting.delete(period);
            }
          }
        }
      }
      return { t: observed - t0, settled, panes };
    };
    const first = await sample("bars");
    if (observe && stats.stable) {
      stats.samples = [first];
      write("results", stats);
      if (name === "first") {
        for (let minute = 1; minute <= observe; minute++) {
          await sleep(Math.max(0, t0 + first.t + minute * 60_000 - Date.now()));
          const point = await sample("bars-" + minute);
          stats.samples.push(point);
          write("results", stats);
          console.log("observation", minute, point.t, point.settled, Object.values(point.panes).map(p => p.updates));
        }
      }
    }
    if (probes.length) stats.probes = await Promise.all(probes);
    if (args["unstable-once"] && name === "first") {
      const [initial, retry] = (stats.probes || []).filter(p => p.scoped && p.countBack === targets["89m"]);
      if (!stats.injected || initial?.snapshotStable !== false || retry?.waitMs !== 1500) {
        stats.errors.push("No scoped viewport retry observed after the injected conflict");
      }
    }
    await page.screenshot({ path: path.join(dir, "chart.png") });
    console.log(name, stats.firstClosedMs, stats.fiftyClosedMs, stats.readyMs, stats.history.at(-1));
    if (!stats.readyMs || stats.errors.length) process.exitCode = 1;
  } finally {
    write("results", stats);
    await browser?.close().catch(() => {});
    await server?.close().catch(() => {});
    if (!exited) child.stdin.end("shutdown\n");
    const timer = setTimeout(() => child.kill(), 30000);
    const code = await done;
    clearTimeout(timer);
    if (code !== 0) throw Error("Sidecar exit " + code);
  }
}

await run("first");
if (args.reopen && !process.exitCode) await run("reopen");
