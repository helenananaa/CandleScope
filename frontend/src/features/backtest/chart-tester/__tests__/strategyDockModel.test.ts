import assert from "node:assert/strict";
import test from "node:test";
import { defaultDockLayout, loadDockLayout, saveDockLayout, strategyDockHeight } from "../strategyDockModel.js";

test("workspace layout inherits the first opened cell once and ignores other cells' old sizes", (t) => {
  const values = new Map([
    ["candlescope.strategy-dock.v1.one\u0000a", '{"height":468,"collapsed":true}'],
    ["candlescope.strategy-dock.v1.one\u0000b", '{"height":388,"collapsed":false}'],
  ]);
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
  } });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, "localStorage", previous);
    else Reflect.deleteProperty(globalThis, "localStorage");
  });
  const first = loadDockLayout("one", "a");
  assert.deepEqual(first, { height: 468, collapsed: true, maximized: false });
  saveDockLayout("one", first.height, first.collapsed);
  assert.deepEqual(loadDockLayout("one", "b"), first);
  assert.deepEqual(loadDockLayout("one", "new"), first);
  assert.deepEqual(loadDockLayout("two", "a"), defaultDockLayout);
  saveDockLayout("one", null, false);
  assert.deepEqual(loadDockLayout("one", "a"), defaultDockLayout);
  assert.equal(values.get("candlescope.strategy-dock.v1.one\u0000a"), '{"height":468,"collapsed":true}');
  values.set("candlescope.strategy-dock.v2.one", '{"height":"400","maximized":true}');
  assert.deepEqual(loadDockLayout("one", "a"), defaultDockLayout);
  values.set("candlescope.strategy-dock.v2.one", "broken");
  assert.deepEqual(loadDockLayout("one", "a"), defaultDockLayout);
});

test("normal dock leaves room for the chart even with a large saved height", () => {
  assert.equal(strategyDockHeight(900, 700), 460);
  assert.equal(strategyDockHeight(280, 700), 280);
  assert.equal(strategyDockHeight(900, 400), 180);
  assert.equal(strategyDockHeight(900, 300), 135);
});
test("only explicit maximize consumes the workspace; invalid saved sizes remain bounded", () => {
  assert.equal(strategyDockHeight(280, 700, true), 700);
  assert.equal(strategyDockHeight(NaN, 700), 280);
  assert.equal(strategyDockHeight(-100, 700), 260);
  assert.equal(strategyDockHeight(280, 0), 36);
});

test("expanded dock reserves useful report space when available but still protects a short chart", () => {
  assert.equal(strategyDockHeight(180, 700), 260);
  assert.equal(strategyDockHeight(180, 400), 180);
});
