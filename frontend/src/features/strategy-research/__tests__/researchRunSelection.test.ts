import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import { structuralMock } from "../../../test/testHelpers.js";
import { StrategyDataManager } from "../../market-data/manager/strategyDataManager.js";
import type { ChartStrategyRunRequest } from "../../backtest/chart-tester/chartStrategyTesterUiModel.js";
import { createMemoryStrategyDraftAdapter, StrategyDraftStore } from "../../backtest/chart-tester/StrategyDraftStore.js";
import { useResearchDraft } from "../useResearchDraft.js";
import { useStrategyResearchRun } from "../useStrategyResearchRun.js";

function mount(t: TestContext) {
  const document = Object.assign(new EventTarget(), { nodeType: 9, nodeName: "#document", activeElement: null });
  const events = new EventTarget();
  const globals = { document, window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true,
    addEventListener: events.addEventListener.bind(events), removeEventListener: events.removeEventListener.bind(events),
    dispatchEvent: events.dispatchEvent.bind(events) };
  const originals = Object.keys(globals).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const);
  Object.assign(globalThis, globals);
  const root = createRoot(structuralMock<Element>({ nodeType: 1, nodeName: "DIV", tagName: "DIV",
    ownerDocument: document, addEventListener() {}, removeEventListener() {} }));
  t.after(async () => {
    await act(async () => root.unmount());
    for (const [key, old] of originals) {
      if (old) Object.defineProperty(globalThis, key, old);
      else Reflect.deleteProperty(globalThis, key);
    }
  });
  return root;
}

const noop = () => {};
test("a failed autosave retries the latest draft and cursor without another edit", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = mount(t);
  const adapter = createMemoryStrategyDraftAdapter();
  const store = new StrategyDraftStore(adapter);
  const draft = await store.save({ id: "draft-autosave", displayName: "Example", source: "period = 10",
    cursor: null, language: "python" });
  const save = adapter.save.bind(adapter);
  const writes: string[] = [];
  adapter.save = async record => {
    writes.push(record.source);
    if (writes.length === 1) throw new Error("temporary failure");
    return save(record);
  };
  let current!: ReturnType<typeof useResearchDraft>;
  function Panel() {
    const editor = useResearchDraft(store, draft.id, noop, noop, true);
    useLayoutEffect(() => { current = editor; });
    return null;
  }
  await act(async () => root.render(createElement(Panel)));
  await act(async () => { current.setSource("period = 21"); current.setCursor({ line: 1, column: 8 }); });
  await act(async () => { t.mock.timers.tick(550); });
  assert.equal(store.snapshot(draft.id).saveState, "ERROR");
  assert.equal(current.saveFailed, true);
  assert.equal(current.source, "period = 21");
  assert.equal((await new StrategyDraftStore(adapter).load(draft.id)).record?.source, "period = 10");
  await act(async () => { t.mock.timers.tick(2000); });
  const restored = (await new StrategyDraftStore(adapter).load(draft.id)).record;
  assert.equal(restored?.source, "period = 21");
  assert.equal(current.saveFailed, false);
  assert.deepEqual(restored?.cursor, { line: 1, column: 8 });
  await act(async () => { t.mock.timers.tick(30_000); });
  assert.deepEqual(writes, ["period = 21", "period = 21"]);
});

test("autosave preserves a language change while the first write is still pending", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = mount(t);
  const adapter = createMemoryStrategyDraftAdapter();
  const store = new StrategyDraftStore(adapter);
  const draft = await store.save({ id: "draft-language", displayName: "Example", source: "a = 1",
    cursor: null, language: "python" });
  let current!: ReturnType<typeof useResearchDraft>;
  function Panel() {
    const editor = useResearchDraft(store, draft.id, noop, noop, true);
    useLayoutEffect(() => { current = editor; });
    return null;
  }
  await act(async () => root.render(createElement(Panel)));
  const save = adapter.save.bind(adapter);
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  adapter.save = async record => {
    await wait;
    return save(record);
  };
  await act(async () => { void current.saveDraft({ ...draft, language: "pine" }); });
  await act(async () => { current.setSource("plot(close)"); current.setCursor({ line: 1, column: 4 }); });
  await act(async () => { t.mock.timers.tick(550); });
  await act(async () => { release(); await store.waitForSave(draft.id); });
  const restored = (await new StrategyDraftStore(adapter).load(draft.id)).record;
  assert.equal(restored?.language, "pine");
  assert.equal(restored?.source, "plot(close)");
  assert.deepEqual(restored?.cursor, { line: 1, column: 4 });
});

test("a failed draft stays open until the newest edit can be written, including on close", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = mount(t);
  const adapter = createMemoryStrategyDraftAdapter();
  const store = new StrategyDraftStore(adapter);
  const draft = await store.save({ id: "draft-switch01", displayName: "Example", source: "a = 1",
    cursor: null, language: "python" });
  const selected: Array<string | null> = [];
  const select = (id: string | null) => { selected.push(id); };
  let current!: ReturnType<typeof useResearchDraft>;
  function Panel() {
    const editor = useResearchDraft(store, draft.id, select, noop, true);
    useLayoutEffect(() => { current = editor; });
    return null;
  }
  await act(async () => root.render(createElement(Panel)));
  const save = adapter.save.bind(adapter);
  const writes: string[] = [];
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  adapter.save = async record => {
    writes.push(record.source);
    if (writes.length === 1) throw new Error("offline");
    await wait;
    return save(record);
  };
  await act(async () => { current.setSource("a = 2"); });
  await act(async () => { await assert.rejects(current.selectDraft(null), /offline/); });
  assert.deepEqual(selected, []);
  await act(async () => { current.setSource("a = 3"); });
  const closing = () => {
    const event = new Event("beforeunload", { cancelable: true });
    Object.defineProperty(event, "returnValue", { writable: true, value: "" });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  };
  await act(async () => {
    assert.equal(closing(), true);
    t.mock.timers.tick(2000);
  });
  await act(async () => { release(); await current.flushPendingDraft(); });
  assert.deepEqual(writes, ["a = 2", "a = 3"]);
  assert.equal(closing(), false);
  assert.equal((await new StrategyDraftStore(adapter).load(draft.id)).record?.source, "a = 3");
  await act(async () => current.selectDraft(null));
  assert.deepEqual(selected, [null]);
});

for (const phase of ["creating", "running", "loading result"]) {
  test(`manual history wins while ${phase} even when the old response ignores cancellation`, async t => {
    const root = mount(t);
    const calls: string[] = [];
    let release!: () => void;
    const wait = new Promise<void>(resolve => { release = resolve; });
    const identity = { cellScope: "strategy-research", runId: "active" };
    const bundle = (id: string) => ({ run: { run_id: id }, report: {}, chart: { symbol: "BTC", interval: "1m" },
      config: { exchange: "binance", market_type: "spot" } });
    t.mock.method(StrategyDataManager.prototype, "listExperiments", async () => []);
    t.mock.method(StrategyDataManager.prototype, "restoreRun", async (id: string) => bundle(id));
    t.mock.method(StrategyDataManager.prototype, "runResearch", async (request: { onRunCreated: (...args: unknown[]) => void }) => {
      if (phase === "creating") await wait;
      request.onRunCreated({ run_id: "active", state: "RUNNING" }, identity);
      if (phase === "running") await wait;
      return { kind: "TERMINAL", run: { run_id: "active" }, identity };
    });
    t.mock.method(StrategyDataManager.prototype, "loadResult", async (id: string) => {
      if (phase === "loading result") await wait;
      return bundle(id);
    });
    const source = { schemaVersion: "candlescope.research-source/1", kind: "CURRENT_CHART",
      exchange: "binance", marketType: "spot", symbol: "BTC", interval: "1m", workspaceId: "ws", cellId: "cell" } as const;
    let current!: ReturnType<typeof useStrategyResearchRun>;
    function Host({ runId }: { runId: string | null }) {
      const runtime = useStrategyResearchRun({ source, imported: null, interval: "1m", runtimeMode: "LIVE",
        draftId: "draft-script01", draftContentRevision: 1, restoreRunId: runId,
        onRunId: id => { if (id) calls.push(id); } });
      useLayoutEffect(() => { current = runtime; });
      return null;
    }
    const render = (runId: string | null) => act(async () => root.render(createElement(Host, { runId })));
    await render(null);
    await act(async () => current.onRun(structuralMock<ChartStrategyRunRequest>({ attachment: {} })));
    if (phase !== "creating") {
      assert.deepEqual(calls, ["active"]);
      await render("active");
    }
    await render("chosen");
    assert.equal(current.result?.run.run_id, "chosen");
    const before = calls.length;
    await act(async () => { release(); });
    assert.equal(current.result?.run.run_id, "chosen");
    assert.equal(calls.length, before, "no stale selection may be written back to workspace storage");
    await render("active");
    assert.equal(current.result?.run.run_id, "active", "the completed run is still available in history");
  });
}
