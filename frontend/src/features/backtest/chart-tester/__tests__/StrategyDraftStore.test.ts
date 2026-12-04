import assert from "node:assert/strict";
import test from "node:test";

import { createChartStrategyDraftEditor, openPythonStrategyDraft } from "../chartStrategyTesterDrafts.js";
import {
  STRATEGY_DRAFT_STORAGE_KEY,
  StrategyDraftStore,
  createLocalStorageStrategyDraftAdapter,
  createMemoryStrategyDraftAdapter,
  pendingStrategyDraftSave,
  type StrategyDraftStoreAdapter,
} from "../StrategyDraftStore.js";

const draft = (source: string) => ({
  id: "draft-12345678",
  displayName: "趋势策略",
  language: "pine" as const,
  source,
  cursor: { line: 2, column: 4 },
});

test("draft source, language, cursor, revision, and save state live outside workspace", async () => {
  let now = 100;
  const adapter = createMemoryStrategyDraftAdapter();
  const store = new StrategyDraftStore(adapter, () => ++now);
  const states: string[] = [];
  store.subscribe((_id, view) => states.push(view.saveState));

  const first = await store.save(draft("return close"));
  const second = await store.save(draft("return close > open"));
  assert.equal(first.revision, 0);
  assert.equal(second.revision, 1);
  assert.equal(second.source, "return close > open");
  assert.deepEqual(second.cursor, { line: 2, column: 4 });
  assert.deepEqual(states, ["SAVING", "SAVED", "SAVING", "SAVED"]);

  const restored = new StrategyDraftStore(adapter);
  assert.equal((await restored.load(second.id)).record?.source, second.source);
  assert.equal(restored.snapshot(second.id).saveState, "SAVED");
});

test("concurrent draft saves serialize and preserve the newest revision", async () => {
  let now = 10;
  const store = new StrategyDraftStore(createMemoryStrategyDraftAdapter(), () => ++now);
  const [first, second] = await Promise.all([
    store.save(draft("first")),
    store.save(draft("second")),
  ]);
  assert.equal(first.revision, 0);
  assert.equal(second.revision, 1);
  assert.equal(store.snapshot(second.id).record?.source, "second");
});

function trackedDraftStore(beforeWrite?: (source: string) => Promise<void>) {
  const adapter = createMemoryStrategyDraftAdapter();
  const writes: string[] = [];
  const store = new StrategyDraftStore({ ...adapter, async save(record) {
    writes.push(record.source);
    await beforeWrite?.(record.source);
    await adapter.save(record);
  } });
  return { store, writes, adapter };
}

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

test("only the chart that edited a shared draft saves on debounce or close", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const { store, writes, adapter } = trackedDraftStore();
  const initial = await store.save(draft("original"));
  const a = createChartStrategyDraftEditor(store, initial.id, () => {});
  let shownInB = "";
  const b = createChartStrategyDraftEditor(store, initial.id, (_view, source) => { shownInB = source; });
  await store.load(initial.id);

  a.edit("A's code");
  b.setCursor({ line: 3, column: 1 });
  context.mock.timers.tick(550);
  await store.recent();
  assert.equal(shownInB, "A's code");
  context.mock.timers.tick(550);
  await store.recent();
  a.close();
  b.close();
  await store.recent();
  assert.deepEqual(writes, ["original", "A's code"]);
  assert.equal((await new StrategyDraftStore(adapter).load(initial.id)).record?.source, "A's code");
});

test("an editor keeps typing while its own save is in flight and flushes the last text on close", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const writing = deferred();
  const release = deferred();
  const { store, writes } = trackedDraftStore(async (source) => {
    if (source !== "in flight") return;
    writing.resolve();
    await release.promise;
  });
  const initial = await store.save(draft("original"));
  const editor = createChartStrategyDraftEditor(store, initial.id, () => {});
  await store.load(initial.id);
  editor.edit("in flight");
  context.mock.timers.tick(550);
  await writing.promise;
  editor.edit("queued text");
  context.mock.timers.tick(550);
  editor.edit("last text");
  editor.close();
  release.resolve();
  await store.recent();
  assert.deepEqual(writes, ["original", "in flight", "queued text", "last text"]);
  assert.equal(store.snapshot(initial.id).record?.source, "last text");
});

test("both charts keep their own unsaved source and the later save wins", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const { store, writes } = trackedDraftStore();
  const initial = await store.save(draft("original"));
  const a = createChartStrategyDraftEditor(store, initial.id, () => {});
  const b = createChartStrategyDraftEditor(store, initial.id, () => {});
  await store.load(initial.id);
  a.edit("A's code");
  context.mock.timers.tick(300);
  b.edit("B's code");
  context.mock.timers.tick(250);
  await store.recent();
  assert.equal(store.snapshot(initial.id).record?.source, "A's code");
  assert.equal(b.source, "B's code");
  context.mock.timers.tick(300);
  await store.recent();
  assert.equal(a.source, "B's code");
  a.close();
  b.close();
  await store.recent();
  assert.deepEqual(writes, ["original", "A's code", "B's code"]);
});

test("metadata updates preserve source and a language change flushes only its editor's pending text", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const { store, writes } = trackedDraftStore();
  const initial = await store.save(draft("original"));
  const editor = createChartStrategyDraftEditor(store, initial.id, () => {});
  editor.setCursor({ line: 3, column: 1 });
  await store.update(initial.id, { displayName: "Renamed" });
  context.mock.timers.tick(550);
  await store.recent();
  assert.deepEqual(writes, ["original", "original"]);
  assert.deepEqual(store.snapshot(initial.id).record?.cursor, initial.cursor);

  editor.edit("edited before switching");
  const switched = await editor.flush("python");
  editor.close();
  await store.recent();
  assert.equal(switched?.displayName, "Renamed");
  assert.equal(switched?.language, "python");
  assert.deepEqual(writes, ["original", "original", "edited before switching"]);
});

test("only the creating editor can retry its failed initial source", async () => {
  let fail = true;
  const { store, writes } = trackedDraftStore(async () => {
    if (fail) throw new Error("disk unavailable");
  });
  const input = draft("new draft");
  await assert.rejects(store.save(input), /disk unavailable/);
  const creator = createChartStrategyDraftEditor(store, input.id, () => {}, input.source);
  const follower = createChartStrategyDraftEditor(store, input.id, () => {});
  follower.close();
  assert.deepEqual(writes, ["new draft"]);
  fail = false;
  assert.equal((await creator.flush())?.source, input.source);
  creator.close();
  assert.deepEqual(writes, ["new draft", "new draft"]);
});

test("a save that failed while its editor closed can be retried from a new editor", async () => {
  let fail = false;
  const { store, writes } = trackedDraftStore(async () => {
    if (fail) throw new Error("disk unavailable");
  });
  const initial = await store.save(draft("original"));
  const first = createChartStrategyDraftEditor(store, initial.id, () => {});
  await store.load(initial.id);
  fail = true;
  first.edit("edited");
  first.close();
  await store.recent();

  fail = false;
  const reopened = createChartStrategyDraftEditor(store, initial.id, () => {});
  await store.load(initial.id);
  assert.equal(reopened.source, "edited");
  assert.equal((await reopened.retry())?.source, "edited");
  reopened.close();
  assert.equal(store.snapshot(initial.id).saveState, "SAVED");
  assert.deepEqual(writes, ["original", "edited", "edited"]);
});

test("a language change during a failing save leaves nothing unsaved", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const writing = deferred();
  const release = deferred();
  let attempts = 0;
  const { store } = trackedDraftStore(async (source) => {
    if (source !== "edited" || ++attempts > 1) return;
    writing.resolve();
    await release.promise;
    throw new Error("disk unavailable");
  });
  const initial = await store.save(draft("original"));
  const editor = createChartStrategyDraftEditor(store, initial.id, () => {});
  await store.load(initial.id);
  editor.edit("edited");
  context.mock.timers.tick(550);
  await writing.promise;
  const switched = editor.flush("python");
  release.resolve();
  assert.equal((await switched)?.source, "edited");
  await store.save({ ...draft("peer text"), id: initial.id });
  assert.equal(editor.source, "peer text");
  editor.close();
});

test("adapter failures become an explicit ERROR state", async () => {
  const adapter: StrategyDraftStoreAdapter = {
    load: async () => null,
    list: async () => [],
    save: async () => { throw new Error("disk unavailable"); },
    remove: async () => undefined,
  };
  const store = new StrategyDraftStore(adapter, () => 1);
  await assert.rejects(store.save(draft("source")), /disk unavailable/);
  assert.equal(store.snapshot(draft("source").id).saveState, "ERROR");
  assert.equal(store.snapshot(draft("source").id).error, "disk unavailable");
  assert.equal(store.snapshot(draft("source").id).record?.source, "source");
  assert.equal((await store.load(draft("source").id)).record?.source, "source");
  assert.equal(store.snapshot(draft("source").id).saveState, "ERROR");
  assert.deepEqual((await store.recent()).map((record) => record.source), ["source"]);
});

test("loading an older durable draft never erases a newer failed in-memory edit", async () => {
  const durable = createMemoryStrategyDraftAdapter();
  let failSave = false;
  const adapter: StrategyDraftStoreAdapter = {
    load: (id) => durable.load(id),
    list: () => durable.list(),
    save: async (record) => {
      if (failSave) throw new Error("quota reached");
      await durable.save(record);
    },
    remove: (id) => durable.remove(id),
  };
  let now = 100;
  const store = new StrategyDraftStore(adapter, () => ++now);
  await store.save(draft("durable"));
  failSave = true;
  await assert.rejects(store.save(draft("newer in memory")), /quota reached/);

  const reloaded = await store.load(draft("durable").id);
  assert.equal(reloaded.record?.revision, 1);
  assert.equal(reloaded.record?.source, "newer in memory");
  assert.equal(reloaded.saveState, "ERROR");
});

test("recent drafts are bounded, newest-first, and ignore malformed adapter rows", async () => {
  let now = 20;
  const adapter = createMemoryStrategyDraftAdapter();
  const store = new StrategyDraftStore(adapter, () => ++now);
  await store.save(draft("first"));
  await store.save({ ...draft("second"), id: "draft-abcdefgh" });
  await store.save({ ...draft("third"), id: "draft-87654321" });

  assert.deepEqual((await store.recent(2)).map((record) => record.source), ["third", "second"]);
  const malformedAdapter: StrategyDraftStoreAdapter = {
    load: async () => null,
    list: async () => [null, { id: "broken" }],
    save: async () => undefined,
    remove: async () => undefined,
  };
  assert.deepEqual(await new StrategyDraftStore(malformedAdapter).recent(), []);
});

test("local storage adapter fails closed on malformed content and writes only its own key", async () => {
  const values = new Map<string, string>([[STRATEGY_DRAFT_STORAGE_KEY, "{broken"]]);
  const adapter = createLocalStorageStrategyDraftAdapter({
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
  });
  assert.equal(await adapter.load("draft-12345678"), null);
  const store = new StrategyDraftStore(adapter, () => 5);
  await store.save(draft("source"));
  assert.deepEqual([...values.keys()], [STRATEGY_DRAFT_STORAGE_KEY]);
  assert.match(values.get(STRATEGY_DRAFT_STORAGE_KEY) ?? "", /return|source/);
});

test("pending draft flush captures unsaved source even before autosave fires", () => {
  const record = {
    schemaVersion: 1 as const,
    id: "draft-12345678",
    revision: 0,
    displayName: "趋势策略",
    language: "pine" as const,
    source: "return close",
    cursor: { line: 1, column: 1 },
    createdAt: 1,
    updatedAt: 1,
  };
  assert.equal(pendingStrategyDraftSave({
    draft: record,
    source: record.source,
    cursor: record.cursor,
  }), null);
  assert.deepEqual(pendingStrategyDraftSave({
    draft: record,
    source: "return close > open",
    cursor: { line: 2, column: 4 },
  }), {
    id: record.id,
    displayName: record.displayName,
    language: record.language,
    source: "return close > open",
    cursor: { line: 2, column: 4 },
  });
});


test("Python draft source, language and cursor survive reopening", async () => {
  const adapter = createMemoryStrategyDraftAdapter();
  const store = new StrategyDraftStore(adapter);
  const saved = await store.save({ ...draft("class Strategy: pass"), language: "python" });
  const restored = (await new StrategyDraftStore(adapter).load(saved.id)).record;
  assert.equal(restored?.language, "python");
  assert.equal(restored?.source, saved.source);
  assert.deepEqual(restored?.cursor, saved.cursor);
});


test("entering Python from the existing language menu preserves an edited Python draft", async () => {
  const store = new StrategyDraftStore(createMemoryStrategyDraftAdapter());
  const original = await openPythonStrategyDraft(store, null);
  const changed = await store.save({ ...original, source: original.source.replace("self.fast = 3", "self.fast = 4") });
  const reopened = await openPythonStrategyDraft(store, changed.id);
  assert.equal(reopened.id, changed.id);
  assert.equal(reopened.source, changed.source);
});
