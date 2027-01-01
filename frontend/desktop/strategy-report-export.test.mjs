import assert from "node:assert/strict";
import { EventEmitter, once } from "node:events";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { saveStrategyReport } from "./strategy-report-export.mjs";

const run = "native_" + "a".repeat(32);
const replay = "nr_" + "b".repeat(32);
const payload = Buffer.from(JSON.stringify({ run_id: run, title: "均线", values: "x".repeat(160_000) }));

function windowStub() {
  return Object.assign(new EventEmitter(), { isDestroyed: () => false });
}

async function fixture(t, handle) {
  const directory = await mkdtemp(path.join(tmpdir(), "strategy-export-"));
  const target = path.join(directory, "我的报告.json");
  const owner = windowStub();
  const server = createServer(handle);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
    assert.equal(owner.listenerCount("closed"), 0);
    await rm(directory, { recursive: true, force: true });
  });
  const dialog = { showSaveDialog: async () => ({ canceled: false, filePath: target }) };
  const options = { owner, dialog, port: server.address().port };
  return { directory, target, owner, dialog, options };
}

test("report kind and generated IDs select only the local export endpoints", async t => {
  const requested = [];
  const { directory, target, owner, dialog, options } = await fixture(t, (req, res) => {
    requested.push(req.url);
    res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
    res.write(payload.subarray(0, 900));
    res.end(payload.subarray(900));
  });
  for (const [kind, id, route] of [
    ["NATIVE", run, "native/runs"], ["CANDLESCOPE", run, "external/runs"], ["REPLAY", replay, "native/replays"],
  ]) {
    let chooser;
    dialog.showSaveDialog = async (parent, config) => {
      chooser = { parent, config };
      return { canceled: false, filePath: target };
    };
    assert.deepEqual(await saveStrategyReport(options, kind, id), { status: "saved", filename: "我的报告.json" });
    assert.equal(chooser.parent, owner);
    assert.equal(chooser.config.defaultPath, id + ".json");
    assert.deepEqual(chooser.config.filters[0].extensions, ["json"]);
    assert.deepEqual(requested.splice(0), [`/api/v1/backtests/${route}/${id}/export`]);
    assert.deepEqual(await readFile(target), payload);
    assert.deepEqual(await readdir(directory), [path.basename(target)]);
  }
});

test("invalid targets never open a dialog or accept a caller-supplied URL", async () => {
  let opened = 0;
  const options = { owner: windowStub(), dialog: { showSaveDialog() { opened++; } }, port: 29001 };
  for (const [kind, id] of [["NATIVE", "../etc"], ["NATIVE", run + "?x"], ["NATIVE", replay],
    ["REPLAY", run], ["EXTERNAL", run], ["NATIVE", null], ["NATIVE", [run]], ["http://localhost", run]]) {
    assert.equal((await saveStrategyReport(options, kind, id)).status, "failed");
  }
  for (const port of [0, 65536, "123", 1.5, NaN]) {
    assert.equal((await saveStrategyReport({ ...options, port }, "NATIVE", run)).status, "failed");
  }
  assert.equal(opened, 0);
});

test("only one dialog per window, and cancelling it never requests data", async t => {
  const { directory, dialog, options } = await fixture(t, () => assert.fail("unexpected request"));
  let finish;
  dialog.showSaveDialog = () => new Promise(resolve => { finish = resolve; });
  const first = saveStrategyReport(options, "NATIVE", run);
  assert.equal((await saveStrategyReport(options, "CANDLESCOPE", run)).status, "busy");
  finish({ canceled: true });
  assert.equal((await first).status, "cancelled");
  dialog.showSaveDialog = async () => ({ canceled: true });
  assert.equal((await saveStrategyReport(options, "NATIVE", run)).status, "cancelled");
  assert.deepEqual(await readdir(directory), []);
});

test("rejected, redirected, empty and truncated responses preserve the old file and clean up", async t => {
  let mode;
  const { directory, target, options } = await fixture(t, (req, res) => {
    assert.ok(req.url.endsWith("/export"));
    if (mode === "redirect") return res.writeHead(302, { Location: "/other" }).end();
    if (mode === "missing") return res.writeHead(404).end();
    if (mode === "html") return res.writeHead(200, { "Content-Type": "text/html" }).end("<html>");
    res.writeHead(200, { "Content-Type": "application/json", "Content-Length": mode === "empty" ? 0 : 2000 });
    if (mode === "empty") return res.end();
    res.write("{");
    setTimeout(() => res.destroy(), 40);
  });
  await writeFile(target, "original");
  for (mode of ["missing", "redirect", "html", "empty", "truncated"]) {
    const response = await saveStrategyReport(options, "NATIVE", run);
    assert.equal(response.status, mode === "missing" ? "missing" : "failed");
    assert.equal(await readFile(target, "utf8"), "original");
    assert.deepEqual(await readdir(directory), [path.basename(target)]);
  }
});

test("closing the owner cancels a pending response without publishing a file", async t => {
  let signal;
  const started = new Promise(resolve => { signal = resolve; });
  const { directory, owner, options } = await fixture(t, (_req, res) => {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.write("{");
    signal();
  });
  const saving = saveStrategyReport(options, "NATIVE", run);
  await started;
  owner.emit("closed");
  assert.equal((await saving).status, "cancelled");
  assert.deepEqual(await readdir(directory), []);
});

test("a filesystem failure surfaces as a failure with no partial report", async t => {
  const { directory, dialog, options } = await fixture(t, (_req, res) => {
    res.writeHead(200, { "Content-Type": "application/json" }).end(payload);
  });
  dialog.showSaveDialog = async () => ({ canceled: false, filePath: path.join(directory, "missing", "file.json") });
  assert.equal((await saveStrategyReport(options, "NATIVE", run)).status, "failed");
  assert.deepEqual(await readdir(directory), []);
});
