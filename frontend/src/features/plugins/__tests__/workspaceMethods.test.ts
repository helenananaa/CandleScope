import assert from "node:assert/strict";
import test from "node:test";
import { checkAndMerge, optionsFor } from "../portableViews.js";
import { viewKeys } from "../studyViewPreferences.js";
import desk from "../../../../../examples/unified-plugins/metrics-desk/manifest.json" with { type: "json" };
import board from "../../../../../examples/unified-plugins/research-board/manifest.json" with { type: "json" };
import { chartTarget, displayRows, readPacket } from "../surfaceChannel.js";
import { methodLinks, workspacesFor } from "../workspaceCatalog.js";
import { inputsFor, observe, rowsFor, workspaceLayout } from "../workspaceState.js";

const party = (pluginId: string) => ({
  pluginId, generation: 1, version: "0.1.0", publisherId: "sample.studio",
  packageSha256: "sha256:" + "3".repeat(64), publisherKeyId: "hybrid1:" + "2".repeat(64),
});
const reviews = desk.contributions.slice(0, -1).map((entry, i) => ({
  pluginId: desk.id, id: entry.id, request: entry.configuration, approved: true, reason: null,
  reviewId: String(i).repeat(32), indicators: [], protocol: 2, consumer: party(desk.id),
  provider: party("example.metrics-service"),
}));
const links = methodLinks(reviews);
const wire = { ...desk.contributions.at(-1)!, pluginId: desk.id, instanceId: "live", viewKey: "sha256:" + "a".repeat(64) };
const view = workspacesFor([wire], links)[0]!;

test("only explicit compatible links can resolve a desk, missing providers leave placeholders", () => {
  assert.equal(links.length, 4);
  assert.equal(view.widgets.length, 4);
  assert.equal(methodLinks([...reviews, ...reviews]).length, 0);
  assert.equal(methodLinks([{ ...reviews[0], protocol: 3 }]).length, 0);
  assert.equal(workspacesFor([wire], links.slice(1)).length, 0);
  const missing = methodLinks(reviews.map(row => ({ ...row, approved: false, reason: "SERVICE_UNAVAILABLE",
    provider: null, protocol: null })));
  assert.equal(workspacesFor([wire], missing)[0]!.widgets.length, 4);
  const broken = structuredClone(wire);
  broken.configuration.widgets![0]!.view = "button";
  assert.deepEqual(workspacesFor([broken], links), []);
});

test("selection, folding and ordering persist without transient permissions or rows", () => {
  let buffer = "";
  const storage = { getItem: () => buffer, setItem: (_key: string, value: string) => { buffer = value; } };
  const store = workspaceLayout(view, "chart.1", storage);
  const changes = { ...store.load(), hidden: ["summary", "untrusted"], order: ["pulse", "pulse", "missing"],
    selections: { asset: "ETH", days: 0, token: "secret" }, reviewId: "secret", rows: [{ v: 123 }] };
  store.save(changes);
  assert.doesNotMatch(buffer, /reviewId|secret|token|rows|instanceId|approved|untrusted|missing/);
  const restored = workspaceLayout({ ...view, instanceId: "new" }, "chart.1", storage).load();
  assert.deepEqual(restored.hidden, ["summary"]);
  assert.deepEqual(restored.order, ["pulse", "summary", "compare", "anchor"]);
  assert.deepEqual(inputsFor(view.widgets[0]!, restored), { asset: "ETH", days: 7 });
  assert.equal(workspaceLayout(view, "other", storage).load().selections.asset, "BTC");
});

test("reject unexpected fields, non-finite samples, wrong protocol and out-of-order results", () => {
  const widget = view.widgets[0]!;
  const row = { asset: "BTC", score: 0, anchor: null };
  const reply = { protocol: 2, sequence: 1, rows: [row] };
  assert.deepEqual(rowsFor(widget, reply, 1), [row]);
  assert.throws(() => rowsFor(widget, reply, 2));
  for (const change of [{ protocol: 1 }, { rows: [{ ...row, secret: "x" }] },
    { rows: [{ ...row, score: Infinity }] }, { rows: [row, row] }])
    assert.throws(() => rowsFor(widget, { ...reply, ...change }, 1));
});

test("close a lease delivered after cancellation, commands never run as observations", async () => {
  const paths: unknown[] = [];
  const inputs = { asset: "BTC", days: 7 };
  let complete!: (value: unknown) => void;
  const pending = new Promise<unknown>(done => { complete = done; });
  const transport = async (_path: string, body: unknown) => { paths.push(body); return pending; };
  const unexpected = () => assert.fail("published after disposal");
  observe(view, view.widgets[3]!, inputs, unexpected, unexpected, transport)();
  assert.equal(paths.length, 0);
  const close = observe(view, view.widgets[1]!, inputs, unexpected, unexpected, transport);
  close();
  complete({ protocol: 2, sequence: 1, rows: [], subscription: "1".repeat(32), intervalMs: 1500 });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(paths.length, 2);
  assert.equal((paths[1] as { action: string }).action, "close");
});

test("portable layout is inert, pinned, and a fallback only for unconfigured charts", async () => {
  const cells = new Map<string, string>();
  const store = { getItem: (k: string) => cells.get(k) ?? null, setItem: (k: string, v: string) => { cells.set(k, v); } };
  const original = workspaceLayout(view, "private-chart", store);
  const pref = original.save({ ...original.load(), hidden: ["summary"], selections: { asset: "ETH" } });
  const catalog = { desks: [view], screens: [] };
  const pack = optionsFor(catalog, store);
  assert.equal(pack.workspace.length, 1);
  assert.doesNotMatch(JSON.stringify(pack), /private-chart|instanceId|reviewId|approved|credential|subscription/);
  cells.clear();
  original.save({ ...pref, hidden: [] });
  await checkAndMerge(catalog, pack, store);
  assert.deepEqual(workspaceLayout(view, "new-chart", store).load(), pref);
  assert.deepEqual(original.load().hidden, []);
  const before = cells.get(viewKeys.workspace);
  for (const change of [{ viewKey: "obsolete" }, { command: "send" }, { hidden: ["other"] }, { scope: "private-chart" }]) {
    await assert.rejects(checkAndMerge(catalog, { ...pack, workspace: [{ ...pack.workspace[0], ...change }] }, store));
  }
  assert.equal(cells.get(viewKeys.workspace), before);
});

test("only a signed visible column can resolve a chart market", () => {
  const methods = methodLinks(board.contributions.slice(0, -1).map((entry, i) => ({
    ...reviews[i], id: entry.id, request: entry.configuration, pluginId: board.id, consumer: party(board.id),
    provider: party("example.research-source"),
  })));
  const active = { ...wire, ...board.contributions.at(-1)!, pluginId: board.id, identity: party(board.id) };
  const desk = workspacesFor([active], methods)[0]!;
  const compare = desk.widgets.find(w => w.id === "compare")!;
  const rows = displayRows(compare, [{ asset: "BTC", score: 60, sample: 10, extra: "kept private" }]);
  assert.deepEqual(rows, [{ asset: "BTC", score: 60 }]);
  assert.equal(chartTarget(compare.surface!, rows[0])?.symbol, "BTCUSDT");
  assert.equal(chartTarget(compare.surface!, { asset: "BTCUSDT" }), undefined);
  assert.equal(chartTarget(compare.surface!), undefined);
  assert.deepEqual(workspacesFor([{ ...active, identity: party("elsewhere") }], methods), []);
  const invalid = structuredClone(active);
  invalid.configuration.widgets![2]!.surface!.focusColumn = "sample";
  assert.deepEqual(workspacesFor([invalid], methods), []);
});

test("the isolated bridge binds sequence, revision, challenge, bounds and direction", () => {
  const challenge = "a".repeat(32);
  const ready = { challenge, sequence: 1, type: "ready" };
  const select = { challenge, sequence: 2, type: "select", row: 0, revision: 3 };
  const read = (data: unknown, n = 2) => readPacket(JSON.stringify(data), challenge, n, 3, 2);
  assert.deepEqual(read(ready, 1), ready);
  assert.equal(read(ready), null);
  assert.equal(read({ ...ready, height: 120 }, 1), null);
  assert.deepEqual(read(select), select);
  assert.ok(read({ ...select, type: "notice", row: 1 }));
  assert.ok(read({ challenge, sequence: 2, type: "height", height: 540 }));
  for (const patch of [{ type: "command" }, { type: "ready" }, { challenge: "a" }, { row: -1 }, { row: 2 },
    { row: false }, { row: 0.1 }, { sequence: 1 }, { revision: 1 }, { revision: 4 }, { symbol: "other" },
    { type: "height", height: 280 }, { method: "anchor" }]) {
    assert.equal(read({ ...select, ...patch }), null);
  }
  assert.equal(readPacket("not json", challenge, 2, 3, 2), null);
  assert.equal(readPacket(select, challenge, 2, 3, 2), null);
  assert.equal(readPacket(" ".repeat(512) + JSON.stringify(select), challenge, 2, 3, 2), null);
});
