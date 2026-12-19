// Run from the frontend with node scripts/replay-viewer-retention.mjs.
// Use the production React hook, replacing only the network/operation boundary.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { build } from "esbuild";
import { freeHarnessPort } from "./replay-harness-port.mjs";
import {
  connectBrowserControl, createTarget, evaluate, findChrome, requestBrowserClose,
  stopProcessTree, waitForHttp, waitForHttpUnavailable,
} from "./replay-soak.mjs";

const operations = `
  const reply = {
    viewer_state: { run_id: "run", selected_track_id: "one", display_interval: "1m", semantic_view_revision: 1 },
    tracks: [{ source_kind: "BAR" }],
  };
  const owner = {
    api: {
      viewerBySession: async () => reply, tracksBySession: async () => reply,
      periodSummaryStatusRun: async () => null,
      previewOrder: async (_, body) => body, orderCapacity: async (_, body) => body,
    },
    operations: { openResource: () => ({ value: { start() {} }, release() {} }) },
    request() {},
  };
  export const useReplayOperations = () => owner;
`;

const fixture = `
  import { createElement } from "react";
  import { createRoot } from "react-dom/client";
  import { flushSync } from "react-dom";
  import { useReplayViewerRuntime } from "./src/features/replay/useReplayViewerRuntime.ts";
  import { SeriesWindowStore } from "./src/features/market-data/window/seriesWindowStore.ts";

  const owner = { replayStore: { seriesStore: new SeriesWindowStore() }, lifecycle: {}, actions: {} };
  const sets = { bars: [], stores: [], controls: [], cancel: [] };
  const root = createRoot(document.body.appendChild(document.createElement("div")));
  let current;
  function Viewer({ index }) {
    const connected = index % 2 === 0;
    const bars = Array.from({ length: 100 }, (_, j) => ({ time: index * 100 + j, close: index }));
    const view = useReplayViewerRuntime({
      ...owner, clientInstanceId: "browser", marketData: { view: { bars } },
      store: {
        sessionId: connected ? "primary" : null,
        sessionConfig: connected ? { source_kind: "bar", base_interval: "1m", display_interval: "1m" } : null,
        virtualTimeMs: connected ? 1000 + index : null, sourceSequence: 10 + index, revision: 1 + index,
      },
    }, { controllerOnly: true, runId: "run" });
    sets.bars.push(new WeakRef(bars));
    sets.stores.push(new WeakRef(view.seriesStore));
    sets.controls.push(new WeakRef(view.actions.submitControl));
    sets.cancel.push(new WeakRef(view.actions.cancelAdvance));
    current = { ready: Boolean(view.marketTracks), actions: view.actions };
    return null;
  }
  window.exercise = async () => {
    for (let index = 0; index <= 100; index++) {
      flushSync(() => root.render(createElement(Viewer, { index })));
      const start = performance.now();
      while (current.ready !== (index % 2 === 0)) {
        if (performance.now() - start > 2000) throw Error("viewer did not converge");
        await new Promise(resolve => setTimeout(resolve, 2));
      }
    }
    const order = await current.actions.previewOrder({}, "NET");
    const capacity = await current.actions.orderCapacity({}, "OPEN");
    return [order.expected_cursor, capacity.expected_cursor];
  };
  window.retained = () => Object.fromEntries(Object.entries(sets).map(([key, refs]) => [
    key, new Set(refs.map(ref => ref.deref()).filter(Boolean)).size,
  ]));
  window.dispose = () => { flushSync(() => root.unmount()); current = null; };
`;

const browser = findChrome(process.argv[2]);
assert.ok(browser, "Chrome or Edge is required for viewer retention testing");
const bundle = await build({
  bundle: true, write: false, minify: true, platform: "browser", format: "iife",
  stdin: { contents: fixture, resolveDir: path.resolve(import.meta.dirname, "..") },
  define: { "import.meta.env": "{}", "process.env.NODE_ENV": '"production"' },
  plugins: [{
    name: "offline-viewer",
    setup(context) {
      context.onResolve({ filter: /\/useReplayOperations\.js$/ }, () => ({ path: "operations", namespace: "offline" }));
      context.onLoad({ filter: /.*/, namespace: "offline" }, () => ({ contents: operations }));
    },
  }],
});
const port = await freeHarnessPort();
const endpoint = "http://127.0.0.1:" + port;
const profile = fs.mkdtempSync(path.join(os.tmpdir(), "replay-viewer-check-"));
const chrome = spawn(browser, [
  "--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=" + port,
  "--user-data-dir=" + profile, "--disable-extensions", "--disable-background-networking",
  "--no-first-run", "--no-default-browser-check", "about:blank",
], { stdio: "ignore", windowsHide: true });
let control, cdp;
try {
  await waitForHttp(endpoint + "/json/version", chrome, 20_000, { allowSuccessfulExitHandoff: true });
  control = await connectBrowserControl(endpoint, 10_000);
  ({ cdp } = await createTarget(endpoint));
  await evaluate(cdp, bundle.outputFiles[0].text);
  const cursor = { virtual_time_ms: 1100, source_sequence: 110, revision: 101 };
  assert.deepEqual(await evaluate(cdp, "window.exercise()"), [cursor, cursor]);
  async function measure() {
    await delay(100);
    await cdp.send("HeapProfiler.collectGarbage");
    await cdp.send("HeapProfiler.collectGarbage");
    return evaluate(cdp, "window.retained()");
  }
  const mounted = await measure();
  await evaluate(cdp, "window.dispose()");
  const unmounted = await measure();
  console.log(JSON.stringify({ switches: 100, mounted, unmounted }));
  // Allow for React's current, alternate and initial render. The old chain
  // retained over one hundred distinct stores and handlers after this loop.
  for (const [key, count] of Object.entries(mounted)) assert.ok(count <= 8, "retained viewer " + key);
  for (const [key, count] of Object.entries(unmounted)) assert.equal(count, 0, "unmounted viewer " + key);
} finally {
  cdp?.close();
  await requestBrowserClose(control);
  await stopProcessTree(chrome);
  await waitForHttpUnavailable(endpoint + "/json/version", 10_000);
  fs.rmSync(profile, { recursive: true, force: true, maxRetries: 12, retryDelay: 250 });
}
