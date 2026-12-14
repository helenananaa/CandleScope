import assert from "node:assert/strict";
import test from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { hookRoot } from "../../../test/hookRoot.js";
import { useCustomIntervals } from "../customIntervalStore.js";
import { useExchangeCatalog } from "../exchangeCatalogRuntime.js";

test("two chart commands in one turn retain both intervals and respect deletes", async (t) => {
  const root = hookRoot(t);
  let a!: ReturnType<typeof useCustomIntervals>, b!: typeof a;
  function Host() {
    const first = useCustomIntervals(), second = useCustomIntervals();
    useLayoutEffect(() => { a = first; b = second; });
    return null;
  }
  await act(async () => root.render(createElement(Host)));
  await act(async () => { a.addCustomInterval("7m"); b.addCustomInterval("13m"); });
  assert.deepEqual(a.savedCustomIntervals, ["7m", "13m"]);
  assert.deepEqual(b.savedCustomIntervals, a.savedCustomIntervals);
  await act(async () => { b.removeCustomInterval("7m"); a.togglePinCustomInterval("13m"); });
  assert.deepEqual(a.savedCustomIntervals, ["13m"]);
  assert.equal(b.customIntervalRecords[0]?.pinned, true);
  assert.deepEqual(JSON.parse(localStorage.getItem("candlescope-custom-intervals")!), ["13m"]);
  // A storage event from another window may arrive after the next command.
  localStorage.setItem("candlescope-custom-intervals-v2", JSON.stringify(["17m"]));
  await act(async () => { b.addCustomInterval("19m"); });
  assert.deepEqual(a.savedCustomIntervals, ["17m", "19m"]);
});

test("a mounted chart retries failed capability discovery and stops after success", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = hookRoot(t);
  t.mock.method(console, "warn", () => {});
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => ++calls <= 2
    ? Response.json({}, { status: 503 }) : Response.json({ exchanges: [] }));
  let status = "";
  function Host({ enabled }: { enabled: boolean }) {
    const catalog = useExchangeCatalog(enabled);
    useLayoutEffect(() => { status = catalog.exchangeCatalogStatus; });
    return null;
  }
  const render = (enabled: boolean) => act(async () => root.render(createElement(Host, { enabled })));
  await render(true);
  assert.equal(status, "fallback");
  await render(false);
  await act(async () => { t.mock.timers.tick(60_000); });
  assert.equal(calls, 1);
  await render(true);
  await act(async () => { t.mock.timers.tick(5_000); });
  assert.equal(status, "ready");
  await act(async () => { t.mock.timers.tick(60_000); });
  assert.equal(calls, 3);
});
