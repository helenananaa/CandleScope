import test from "node:test";
import assert from "node:assert/strict";
import { createHash, generateKeyPairSync, sign } from "node:crypto";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { gzipSync } from "node:zlib";
import { blocks, planDelta } from "./update/blockmap.mjs";
import { checkPolicy, MANIFEST, setupName } from "./update/manifest.mjs";
import { pathsCovered, readReceipt } from "./update/windows.mjs";
import { UpdateSession } from "./update/session.mjs";

const ed = generateKeyPairSync("ed25519");
const pq = generateKeyPairSync("ml-dsa-65");
const publicKeys = {
  ed25519: ed.publicKey.export({ type: "spki", format: "pem" }),
  mldsa65: pq.publicKey.export({ type: "spki", format: "pem" }),
};
const file = bytes => ({ size: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex") });
const old = "1.2.1", next = "1.2.2";

test("update instructions reject ASCII controls and bidi overrides and isolates", () => {
  const validate = instructions => checkPolicy({ version: next, minimum: old, mode: "confirm", instructions }, next);
  for (const [start, end] of [[0, 31], [127, 127], [0x202a, 0x202e], [0x2066, 0x2069]]) {
    for (let code = start; code <= end; code++) {
      assert.throws(() => validate("Save" + String.fromCharCode(code) + "first"), /update policy/);
    }
  }
  validate("保存后更新 ~ ✅");
  validate("a".repeat(400));
  assert.throws(() => validate("a".repeat(401)), /update policy/);
});

function build(version, mode = "automatic", minimum = old) {
  const bytes = Buffer.from(version === old ? "aabbccdd" : "aaxxccdd");
  const name = setupName(version);
  const checksums = bytes.toString().match(/../g).map(text => text.repeat(12));
  const map = gzipSync(JSON.stringify({ version: "2", files: [{ offset: 0, checksums, sizes: [2, 2, 2, 2] }] }));
  const data = Buffer.from(JSON.stringify({
    schema: "candlescope.nsis.x64/ed25519+ml-dsa-65/v1", version, mode, minimum,
    notes: ["Updated chart"], instructions: "Save first", installer: file(bytes), blockmap: file(map),
  }));
  const signed = { payload: data.toString("base64"), ed25519: sign(null, data, ed.privateKey).toString("base64"),
    mldsa65: sign(null, data, pq.privateKey).toString("base64") };
  return { [MANIFEST]: Buffer.from(JSON.stringify(signed)), [name]: bytes, [name + ".blockmap"]: map };
}

async function harness(t, { mode, minimum, cache = true, intercept, approve = true } = {}) {
  const root = await mkdtemp(path.join(tmpdir(), "desktop-updates-"));
  t.after(() => rm(root, { recursive: true }));
  const cached = path.join(root, "installer.exe");
  const directory = path.join(root, "updates");
  const releases = { [old]: build(old), [next]: build(next, mode, minimum) };
  if (cache) await writeFile(cached, releases[old][setupName(old)]);
  const requests = [], states = [], installs = [], quits = [];
  const session = new UpdateSession({
    current: old, cache: cached, directory, publicKeys,
    confirm: async () => approve, handoff: (...args) => installs.push(args), quit: () => quits.push(true),
    publish: state => states.push(state),
    async fetch(url, options) {
      assert.equal(options.credentials, "omit");
      const [, version, name] = /^https:\/\/github\.com\/helenananaa\/CandleScope\/releases\/download\/v([\d.]+)\/([^/]+)$/.exec(url);
      const bytes = releases[version][name];
      const range = options.headers.Range;
      const request = { name, range, version, bytes, signal: options.signal };
      requests.push(request);
      const replacement = await intercept?.(request);
      if (replacement) return replacement;
      if (!range) return new Response(bytes);
      assert.equal(range, "bytes=2-3");
      return new Response(bytes.subarray(2, 4), { status: 206, headers: { "content-range": "bytes 2-3/8" } });
    },
  });
  const run = action => session.command(action, next);
  return { run, session, requests, states, installs, quits, directory };
}

test("only a matching per-user NSIS receipt enables updates", () => {
  const app = "D:\\Apps\\Candle Scope";
  const raw = Buffer.from("\ufeff" + old + "\r\n" + app + "\r\n" + "00000000-0000-4000-8000-000000000001"
    + "\r\nC:\\Local\\cache\\installer.exe", "utf16le");
  assert.ok(readReceipt(raw, old, app + "\\CandleScope.exe"));
  assert.equal(readReceipt(raw, next, app + "\\CandleScope.exe"), null);
  assert.equal(readReceipt(raw, old, "C:\\unpacked\\CandleScope.exe"), null);
  assert.equal(readReceipt(Buffer.from(""), old, app + "\\CandleScope.exe"), null);
});

test("external or excluded data paths keep the installation on manual updates", () => {
  const profile = "D:\\CS Profile";
  assert.ok(pathsCovered(profile, {}));
  assert.ok(pathsCovered(profile, { CANDLE_DATA_DIR: profile + "\\data", KLINES_DB_PATH: profile + "\\data\\db" }));
  for (const value of ["C:\\other", "D:\\other", profile + "\\cache", profile + "\\updates-v1\\data", profile + "\\data\\..\\..\\other"]) {
    assert.ok(!pathsCovered(profile, { CANDLESCOPE_LOCAL_DATA_DIR: value }));
  }
});

test("delta reuses matching ranges, validates complete setup and waits for explicit restart", async t => {
  const h = await harness(t);
  await h.run("prepare");
  assert.equal((await h.run("download")).phase, "ready");
  assert.equal((await readFile(h.session.installer)).toString(), "aaxxccdd");
  assert.deepEqual(h.requests.filter(r => r.name.endsWith(".exe")).map(r => r.range), ["bytes=2-3"]);
  assert.ok(h.states.some(state => state.kind === "delta" && state.received === 2));
  assert.equal(h.installs.length + h.quits.length, 0);
  await h.run("restart");
  assert.equal(h.quits.length, 1);
  assert.equal(h.installs.length, 0);
  await h.session.shutdown(true);
  assert.equal(h.installs[0][2], true);
  await h.session.shutdown(true);
  assert.equal(h.installs.length, 1);
});

test("cancel or reject scheduling, cancel a download, and never install after unclean shutdown", async t => {
  const declined = await harness(t, { approve: false });
  await declined.run("prepare");
  await declined.run("download");
  assert.equal((await declined.run("restart")).phase, "ready");
  await declined.session.shutdown(true);
  assert.equal(declined.quits.length + declined.installs.length, 0);
  for (const clean of [false, true]) {
    const h = await harness(t, { cache: false });
    await h.run("prepare");
    await h.run("download");
    assert.equal((await h.run("exit")).phase, "scheduled");
    assert.equal((await h.run("unschedule")).phase, "ready");
    await h.run("exit");
    if (clean) {
      await h.session.shutdown(true);
      assert.equal(h.installs[0][2], false);
    } else {
      await assert.rejects(h.session.shutdown(false), /incomplete shutdown/);
      assert.equal(h.installs.length, 0);
    }
    assert.equal(h.quits.length, 0);
  }
});

test("missing cache, corrupt map, unsupported or incorrect ranges all fall back to verified full setup", async t => {
  for (const reason of ["missing", "map", "ignored", "span", "digest"]) {
    const h = await harness(t, { cache: reason !== "missing", intercept({ name, range, bytes }) {
      if (reason === "map" && name.endsWith(".blockmap")) return new Response(Buffer.alloc(bytes.length));
      if (!range) return;
      if (reason === "ignored") return new Response(bytes);
      return new Response("ZZ", { status: 206, headers: { "content-range": reason === "span" ? "bytes 4-5/8" : "bytes 2-3/8" } });
    } });
    await h.run("prepare");
    assert.equal((await h.run("download")).phase, "ready", reason);
    assert.ok(h.states.some(state => state.kind === "full"));
    assert.equal((await readFile(h.session.installer)).toString(), "aaxxccdd");
    await h.session.shutdown(true);
    assert.equal(h.installs.length, 0);
  }
});

test("missing signatures and wrong platform policy never start downloads or handoff", async t => {
  for (const options of [
    { mode: "manual" }, { minimum: next },
    { intercept: () => new Response("{}") },
    { intercept: () => new Response("x".repeat(33000)) },
    { intercept: () => new Response("no", { status: 404 }) },
  ]) {
    const h = await harness(t, options);
    assert.ok(["manual", "unverified"].includes((await h.run("prepare")).phase));
    await assert.rejects(h.run("download"));
    await assert.rejects(h.run("restart"));
    await assert.rejects(h.session.command("prepare", old));
    await assert.rejects(h.session.command("prepare", "../bad"));
    assert.equal(h.requests.length, 1);
    await h.session.shutdown(true);
    assert.equal(h.installs.length, 0);
  }
});

test("failed integrity checks and a setup changed after download cannot reach the installer", async t => {
  for (const replace of [false, true]) {
    const h = await harness(t, { cache: false, intercept: ({ name }) =>
      !replace && name.endsWith(".exe") ? new Response("badsetup") : undefined });
    await h.run("prepare");
    await h.run("download");
    if (replace) {
      await writeFile(h.session.installer, "badsetup");
      await h.run("restart");
    } else assert.deepEqual(await readdir(h.directory), []);
    assert.equal(h.session.state.phase, "failed");
    assert.equal(h.quits.length, 0);
    await h.session.shutdown(true);
    assert.equal(h.installs.length, 0);
  }
});

test("cancelling an in-flight download releases the single writer and discards the partial file", async t => {
  const started = Promise.withResolvers();
  const h = await harness(t, { cache: false, intercept: ({ name, signal }) => {
    if (!name.endsWith(".exe")) return;
    started.resolve();
    return new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
  } });
  await h.run("prepare");
  const work = h.run("download");
  await started.promise;
  assert.equal((await h.run("download")).phase, "downloading");
  await h.run("cancel");
  await work;
  assert.deepEqual(await readdir(h.directory), []);
  assert.equal(h.session.state.phase, "idle");
  assert.equal(h.requests.filter(r => r.name.endsWith(".exe")).length, 1);
});

test("block maps reject bogus offsets and combine nearby changes", async () => {
  const invalid = { version: "2", files: [{ offset: 100, checksums: [], sizes: [] }] };
  await assert.rejects(blocks(gzipSync(JSON.stringify(invalid)), 8));
  const before = [{ start: 0, length: 5, hash: "a" }, { start: 5, length: 100, hash: "b" }];
  const after = [{ start: 0, length: 1, hash: "c" }, { ...before[0], start: 1 },
    { start: 6, length: 2, hash: "d" }, { ...before[1], start: 8 }];
  assert.deepEqual(planDelta(before, after), { bytes: 8, plan: [
    { local: false, offset: 0, length: 8 }, { local: true, offset: 5, length: 100 },
  ] });
});
