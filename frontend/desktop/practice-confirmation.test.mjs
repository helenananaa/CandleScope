import { test } from "node:test";
import assert from "node:assert/strict";
import { practiceDecision, practicePrompt } from "./practice-confirmation.mjs";

const key = "test-editor-only";
// Digest computed by candlescope_plugin_sdk.platform_v2.canonical_sha256.
const ref = { reviewId: "a".repeat(32), digest: "sha256:59816560ac8004b8b3118fbbfd7a061e8a441419b903766e65bb623aa09d5efc", locale: "zh-CN" };
const quote = {
  schema: "candlescope.practice-review/1", quote: "USDT", createdMs: 1000, expiresMs: 61000,
  accountId: "acc_" + "a".repeat(20), reviewId: ref.reviewId, digest: ref.digest,
  actor: { pluginId: "example.practice", publisherId: "lab.studies", ticketId: "spot",
    id: "view", instanceId: "f".repeat(32), generation: 1, publisherKeyId: "hybrid1:" + "d".repeat(64),
    version: "0.1.0", packageSha256: "sha256:" + "1".repeat(64) },
  cursor: { epoch: "9".repeat(32), sequence: 2 },
  terms: { base: "BTC", side: "buy", quantity: "0.005", price: "60000", fee: "0.3",
    feeRate: "0.001", notional: "300", net: "300.3", remainingAfter: "4700", availableBefore: "10000",
    availableAfter: "9699.7", holdingAfter: "0.005" },
};

function setup({ answer = 0, active = () => true, change, inspect = quote,
  fail, now = () => 5000, endpoint = () => ({ port: 3888, origin: "http://127.0.0.1:3711" }) } = {}) {
  const sent = [], prompts = [];
  const handle = practiceDecision({
    key, management: { sessionToken: "session", csrfToken: "csrf" }, now, endpoint,
    post: async (url, options) => {
      assert.equal(url, "http://127.0.0.1:3888/api/v2/plugins/manage/unified/extensions/practice/decision");
      const msg = JSON.parse(options.body);
      assert.deepEqual(Object.keys(msg).sort(), ["action", "digest", "reviewId"]);
      assert.equal(options.redirect, "error");
      assert.equal(options.headers["X-CandleScope-Exercise-Approval"], key);
      sent.push(msg.action);
      if (msg.action === fail) throw Error("network interrupted");
      return { ok: true, json: async () => msg.action === "inspect" ? inspect
        : { status: msg.action === "confirm" ? "filled" : "cancelled", reviewId: ref.reviewId,
          orderId: "ord_" + ref.reviewId.slice(0, 20), unexpected: key } };
    },
    show: async (options, owner) => {
      assert.equal(owner, "originating-window");
      prompts.push(options);
      await change?.();
      return { response: answer };
    },
  });
  return { sent, prompts, run: (raw = ref) => handle(raw, active, "originating-window") };
}

test("a native decision is sourced from the host and defaults to cancellation", async () => {
  for (const answer of [0, 1, -1, undefined]) {
    const { run, sent, prompts } = setup({ answer });
    const response = await run();
    assert.deepEqual(sent, ["inspect", answer === 1 ? "confirm" : "decline"]);
    assert.equal(response.status, answer === 1 ? "filled" : "cancelled");
    assert.equal(prompts[0].defaultId, 0);
    assert.equal(prompts[0].cancelId, 0);
    assert.match(prompts[0].message, /买入 0.005 BTC × 60000 USDT/);
    assert.match(prompts[0].detail, /300.3 USDT/);
    assert.match(prompts[0].detail, /lab.studies/);
    assert.ok(!JSON.stringify(response).includes(key));
  }
});

test("reject renderer terms, invalid source data, stale sessions, redirects and forged references", async () => {
  const bad = setup();
  for (const change of [{ price: "1" }, { uri: "http://example.invalid" }, { reviewId: 1 },
    { digest: "fake" }, { locale: "zh\ninjected title" }]) {
    assert.ok((await bad.run({ ...ref, ...change })).code);
  }
  assert.equal(bad.sent.length, 0);
  assert.equal(practicePrompt(quote, ref, "en", quote.expiresMs), null);
  for (const change of [{ quote: "EUR" }, { digest: "changed" }, { createdMs: 5010 },
    { terms: { ...quote.terms, price: "60010" } }, { cursor: { ...quote.cursor, sequence: 3 } },
    { actor: { ...quote.actor, publisherId: "vendor\nclaim" } },
    { terms: { ...quote.terms, net: 300.3 } }, { terms: { ...quote.terms, base: "USDT\ntrusted" } }]) {
    const attempt = setup({ inspect: { ...quote, ...change }, answer: 1 });
    assert.ok((await attempt.run()).code);
    assert.deepEqual(attempt.sent, ["inspect"]);
  }
  let current = true;
  const closed = setup({ answer: 1, active: () => current, change: () => { current = false; } });
  await closed.run();
  assert.deepEqual(closed.sent, ["inspect", "decline"]);
  let port = 3888;
  const restarted = setup({ answer: 1, endpoint: () => ({ port, origin: "http://127.0.0.1:3711" }),
    change: () => { port++; } });
  assert.equal((await restarted.run()).code, "PRACTICE_STALE");
  assert.deepEqual(restarted.sent, ["inspect"]);
});

test("there is only one prompt, an uncertain result never triggers a resubmit", async () => {
  const { run, sent } = setup({ fail: "confirm", answer: 1 });
  const first = run();
  assert.deepEqual(await run(), { code: "BUSY" });
  assert.deepEqual(await first, { code: "PRACTICE_UNCERTAIN" });
  assert.deepEqual(sent, ["inspect", "confirm"]);
});
