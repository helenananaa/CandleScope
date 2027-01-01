// Run with: node scripts/check-candlestick-pixels.mjs
// Build both sides from the installed library. No user workspace or network.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { candlestickBordersPlugin } from "./vite-candlestick-borders.mjs";

const root = dirname(import.meta.dirname);
const scales = [1, 1.25, 1.5, 2, 2.5];

async function bundle(dir, variant, name) {
  const { build } = await import("vite");
  const dist = dirname(fileURLToPath(import.meta.resolve("lightweight-charts")));
  const entry = join(dist, `lightweight-charts.${variant}.mjs`);
  const optimized = name === "Candidate";
  const result = await build({
    root,
    configFile: false,
    cacheDir: join(dir, "cache"),
    plugins: optimized ? [candlestickBordersPlugin()] : [],
    logLevel: "error",
    build: { write: false, minify: "esbuild", lib: { entry, name, formats: ["iife"] } },
  });
  const code = (Array.isArray(result) ? result[0] : result).output[0].code;
  assert.equal(code.includes("solid candle border fills modified by CandleScope"), optimized);
  writeFileSync(join(dir, name + ".js"), code);
}

// This function runs in the isolated renderer. Compare actual bitmap pixels
// at the active device scale, including the original library's narrow bars.
async function checkPlots() {
  const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
  const bars = Array.from({ length: 820 }, (_, i) => {
    const open = 100 + Math.sin(i * 0.14) * 5;
    const close = open + [0, 0.001, -1, 0.75, -0.25][i % 5];
    return { time: 1700000000 + i * 60, open, close, high: Math.max(open, close) + 1, low: Math.min(open, close) - 1 };
  });
  const make = api => {
    const host = document.body.appendChild(document.createElement("div"));
    host.style.cssText = "position:absolute;inset:0";
    const chart = api.createChart(host, {
      width: 640, height: 200, rightPriceScale: { visible: false }, timeScale: { visible: false },
    });
    const series = chart.addSeries(api.CandlestickSeries, { lastValueVisible: false, priceLineVisible: false });
    const canvas = host.querySelector("canvas");
    const ctx = canvas.getContext("2d");
    const fill = ctx.fillRect;
    let count = 0;
    ctx.fillRect = function (...args) {
      count++;
      return fill.apply(this, args);
    };
    const copy = document.createElement("canvas");
    const read = copy.getContext("2d", { willReadFrequently: true });
    return {
      style(options) { series.applyOptions(options); },
      paint(data, spacing) {
        count = 0;
        series.setData(data);
        chart.timeScale().applyOptions({ barSpacing: spacing });
      },
      image() {
        const { width, height } = canvas;
        if (!count || !height || Math.abs(width - 640 * devicePixelRatio) > 1) throw Error("Missing plot or wrong scale");
        copy.width = width;
        copy.height = height;
        read.drawImage(canvas, 0, 0);
        const rgba = read.getImageData(0, 0, width, height).data;
        return { pixels: new Uint32Array(rgba.buffer), count };
      },
      dispose() { chart.remove(); host.remove(); },
    };
  };
  const base = make(window.Reference);
  const next = make(window.Candidate);
  const solid = "#168a71";
  const up = "#22c55e", down = "#ef4444";
  const defaults = {
    upColor: up, downColor: down, borderUpColor: up, borderDownColor: down,
    wickUpColor: up, wickDownColor: down, borderVisible: true, wickVisible: true,
  };
  const styles = {
    solid: { colors: () => [solid, solid] },
    hollow: { colors: i => [i % 2 ? solid : "transparent", solid] },
    separate: { colors: () => [solid, "#d64067"] },
    alpha: { colors: () => ["rgba(12,45,97,.45)", "rgba(12,45,97,.45)"] },
    override: { colors: i => i % 3 ? ["#b03f62", "#b03f62"] : ["#ffe800", "#691bc9"] },
    // Ordinary bars use the up/down series options without per-bar colors.
    series: { options: defaults },
    noWicks: { options: { ...defaults, wickVisible: false } },
    noBorders: { options: { ...defaults, borderVisible: false } },
  };
  const cases = [];
  try {
    for (const [style, { colors, options }] of Object.entries(styles)) {
      if (options) {
        base.style(options);
        next.style(options);
      }
      const data = colors ? bars.map((bar, i) => {
        const [color, borderColor] = colors(i);
        return { ...bar, color, borderColor };
      }) : bars;
      // Include the single and four-chart spacings from the live workspace.
      for (const spacing of [
        0.5, 0.8, 1, 1.13098, 1.25, 1.5, 2, 2.46154, 2.75, 3, 3.5, 4, 5.60825, 6, 8, 12, 16.48485, 24, 32,
      ]) {
        base.paint(data, spacing);
        next.paint(data, spacing);
        await frame();
        await frame();
        const a = base.image(), b = next.image();
        let diff = 0;
        for (let i = 0; i < a.pixels.length; i++) if (a.pixels[i] !== b.pixels[i]) diff++;
        if (diff || a.pixels.length !== b.pixels.length || b.count > a.count) {
          throw Error(JSON.stringify({ style, spacing, devicePixelRatio, diff, before: a.count, after: b.count }));
        }
        cases.push({ style, spacing, before: a.count, after: b.count });
      }
    }
    return { dpr: devicePixelRatio, cases };
  } finally {
    base.dispose();
    next.dispose();
  }
}

async function render() {
  const { app, BrowserWindow, screen } = await import("electron");
  await app.whenReady();
  const win = new BrowserWindow({
    width: 1200, height: 600, show: false, skipTaskbar: true,
    webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false, backgroundThrottling: false },
  });
  try {
    // Windows can suspend requestAnimationFrame before the first show.
    win.setOpacity(0);
    win.setIgnoreMouseEvents(true);
    win.showInactive();
    await win.loadFile(join(process.argv[2], "fixture.html"));
    const display = screen.getDisplayMatching(win.getBounds()).scaleFactor;
    for (const dpr of scales) {
      win.webContents.setZoomFactor(dpr / display);
      await new Promise(resolve => setTimeout(resolve, 200));
      const result = await win.webContents.executeJavaScript(`(${checkPlots.toString()})()`);
      assert.ok(Math.abs(result.dpr - dpr) < 1e-6);
      const merged = result.cases.filter(c => c.after < c.before);
      const eligible = ["solid", "hollow", "override", "series", "noWicks"];
      const byStyle = eligible.map(style => merged.filter(c => c.style === style).length);
      assert.ok(byStyle.every(n => n > 0));
      assert.ok(merged.every(c => eligible.includes(c.style)));
      const series = result.cases.filter(c => c.style === "series").map(c => [c.spacing, c.before, c.after]);
      console.log(JSON.stringify({ dpr, passed: result.cases.length, merged: merged.length, byStyle, series }));
    }
  } finally {
    win.destroy();
  }
}

if (process.versions.electron) {
  const { app, dialog } = await import("electron");
  app.commandLine.appendSwitch("disable-backgrounding-occluded-windows");
  app.commandLine.appendSwitch("disable-renderer-backgrounding");
  dialog.showErrorBox = (_, message) => console.error(message);
  const watchdog = setTimeout(() => app.exit(2), 160000);
  watchdog.unref();
  render().then(() => app.quit(), error => { console.error(error); app.exit(1); });
} else {
  const { default: electron } = await import("electron");
  const dir = mkdtempSync(join(tmpdir(), "candlescope-pixels-"));
  try {
    writeFileSync(join(dir, "fixture.html"),
      '<!doctype html><body><script src="Reference.js"></script><script src="Candidate.js"></script>');
    for (const variant of ["development", "production"]) {
      for (const name of ["Reference", "Candidate"]) await bundle(dir, variant, name);
      console.log(variant);
      execFileSync(electron, [fileURLToPath(import.meta.url), dir, "--user-data-dir=" + join(dir, "profile")], {
        stdio: "inherit", windowsHide: true, timeout: 180000,
      });
    }
  } finally {
    rmSync(dir, { recursive: true, force: true, maxRetries: 3 });
  }
}
