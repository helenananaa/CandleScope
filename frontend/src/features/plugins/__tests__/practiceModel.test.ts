import assert from "node:assert/strict";
import test from "node:test";
import { activity, bindReview, overview, projection, timeLeft, validInput, type Draft, type Grant } from "../practiceModel.js";

const actor = { pluginId: "example.practice", publisherId: "lab.studies", ticketId: "spot", id: "view",
  instanceId: "f".repeat(32), generation: 1, publisherKeyId: "hybrid1:" + "d".repeat(64),
  version: "0.1.0", packageSha256: "sha256:" + "1".repeat(64) };
const grant: Grant = { account: "rehearsal", grantId: "a".repeat(32), sections: ["funds", "positions"],
  readUntilMs: 901000, armId: "c".repeat(32), armedUntilMs: 301000 };
const cfg = { title: "Spot", account: "view", assets: [{ base: "BTC", quantity: "0.005" }],
  sides: ["buy", "sell"], maxNotional: "500" };
const source = { actor, title: "Card", sections: ["funds", "positions", "fills"], grant,
  ticket: { kind: "practice-ticket/1", id: "spot", configuration: cfg } };
const index = { nowMs: 1000, change: "sha256:" + "2".repeat(64), controlRevision: 2, stopped: false,
  restartRequired: false, cards: [source], accounts: [{ id: "rehearsal", name: "", quote: "USDT" }],
  limits: { minimum: "1", perOrder: "1000", daily: "5000", remaining: "5000" } };
const card = overview(index).cards[0]!;
const cursor = { epoch: "9".repeat(32), sequence: 2 };
const snapshot = { grantId: grant.grantId, account: grant.account, cursor, quote: "USDT", asOfMs: 1000,
  valuation: "current", positions: [], positionCount: 0,
  funds: { available: "10000", balance: "10000", equity: "10000", usedMargin: "0", unrealizedPnl: "0" } };
const view = projection(snapshot, grant, "USDT");
const draft: Draft = { base: "BTC", side: "buy", quantity: "0.005", price: "60000" };
const terms = { ...draft, fee: "0.3", feeRate: "0.001", notional: "300", net: "300.3",
  remainingAfter: "4700", availableBefore: "10000", availableAfter: "9699.7", holdingAfter: "0.005" };
const quote = { schema: "candlescope.practice-review/1", quote: "USDT", createdMs: 1000, expiresMs: 61000,
  accountId: "acc_" + "a".repeat(20), actor, cursor, terms, reviewId: "b".repeat(32), digest: "sha256:" + "a".repeat(64) };
const bind = (patch: object) => bindReview({ ...quote, ...patch }, card, view, draft);

test("practice authorizations must be scoped to a unique instance, eligible account and unexpired arm", () => {
  for (const override of [{ cards: [source, source] }, { accounts: [] }, { stopped: true },
    { restartRequired: true }, { nowMs: grant.armedUntilMs }, { controlRevision: 0 }]) {
    assert.throws(() => overview({ ...index, ...override }), /PRACTICE_INVALID/);
  }
  for (const change of [{ grant: { ...grant, account: "default" } }, { sections: ["funds"] },
    { grant: { ...grant, sections: ["funds"] } }, { actor: { ...actor, ticketId: null } },
    { grant: { ...grant, armedUntilMs: grant.armedUntilMs! + 1 } },
    { ticket: { ...source.ticket, configuration: { ...cfg, maxNotional: "1001" } } }]) {
    assert.throws(() => overview({ ...index, cards: [{ ...source, ...change }] }), /PRACTICE_INVALID/);
  }
});

test("account details cannot outlive approval, contain unselected fields or substitute a zero for missing data", () => {
  for (const change of [{ quote: "USD" }, { account: "external" }, { grantId: "0".repeat(32) },
    { asOfMs: grant.readUntilMs }, { fills: [] }, { notes: "extra" }, { positions: undefined },
    { funds: { ...snapshot.funds, equity: 0 } }, { funds: { ...snapshot.funds, private: 1 } },
    { cursor: { ...cursor, sequence: 9007199254740992 } }]) {
    assert.throws(() => projection({ ...snapshot, ...change }, grant, "USDT"), /PRACTICE_INVALID/);
  }
  assert.equal(projection({ ...snapshot, valuation: "unknown" }, grant, "USDT").valuation, "unknown");
  assert.equal(timeLeft(61000, 1000), "01:00");
  assert.equal(timeLeft(61000, 80000), "00:00");
});

test("bound quotes reject a stale view, altered terms, another signer, or an unlicensed asset", () => {
  assert.deepEqual(bind({}), quote);
  for (const change of [{ actor: { ...actor, publisherKeyId: "hybrid1:" + "7".repeat(64) } },
    { actor: { ...actor, instanceId: "3".repeat(32) } }, { expiresMs: 61001 },
    { cursor: { ...cursor, sequence: 3 } }, { cursor: { ...cursor, epoch: "2".repeat(32) } }]) {
    assert.throws(() => bind(change), /PRACTICE_INVALID/);
  }
  for (const change of [{ price: "60001" }, { net: "300" }, { fee: "0.2999999999999999999" },
    { quantity: 0.005 }, { holdingAfter: "0" }, { availableAfter: "9700" }, { remainingAfter: "5000" },
    { availableBefore: "9999", availableAfter: "9698.7" }]) {
    assert.throws(() => bind({ terms: { ...terms, ...change } }), /PRACTICE_INVALID/);
  }
  assert.throws(() => bindReview({ ...quote, terms: { ...terms, base: "ETH" } }, card, view, { ...draft, base: "ETH" }));
});

test("two eight-place inputs retain the nineteenth fee digit and equivalent typed decimal values", () => {
  const entered = { ...draft, price: "1.00000001", quantity: "1.00000001" };
  const exact = { ...terms, ...entered, notional: "1.0000000200000001", fee: "0.0010000000200000001",
    net: "1.0010000200200001001", availableAfter: "9998.9989999799799998999",
    remainingAfter: "4998.9999999799999999", holdingAfter: entered.quantity };
  assert.equal(bindReview({ ...quote, terms: exact }, card, view, entered).terms.net, exact.net);
  assert.equal(bindReview(quote, card, view, { ...draft, price: "60000.000" }).terms.price, "60000");
  for (const value of [0.1, "-1", "0.0", " 1", "1e-8", "0001", "1.234567891", "100000000"]) {
    assert.equal(validInput(value), false);
  }
});

test("a sale reduces an existing holding, credits net proceeds and can be reviewed after removal", () => {
  const sell = { ...draft, side: "sell" as const };
  const sale = { ...quote, terms: { ...terms, ...sell, net: "299.7", holdingAfter: "0", availableAfter: "10299.7" } };
  const item = { symbol: "BTCUSDT", exchange: "rehearsal", marketType: "spot", direction: "long", openQty: "0.005",
    avgEntryPrice: "60000", markPrice: "60000", markAtMs: 1000, markSource: "practice", unrealizedPnl: "0" };
  assert.throws(() => bindReview(sale, card, view, sell));
  const held = projection({ ...snapshot, positionCount: 1, positions: [item] }, grant, "USDT");
  assert.equal(bindReview(sale, card, held, sell).terms.net, "299.7");
  const row = { number: 34, event: "filled", createdMs: 1000, finishedMs: 2000, orderId: "ord_" + "b".repeat(20),
    pluginId: actor.pluginId, review: sale };
  const page = { records: [row], next: null };
  assert.deepEqual(activity(page), page);
  for (const change of [{ event: "cancelled" }, { orderId: "ord_" + "0".repeat(20) }, { finishedMs: sale.expiresMs },
    { review: null }, { pluginId: "different" }]) {
    assert.throws(() => activity({ ...page, records: [{ ...row, ...change }] }), /PRACTICE_INVALID/);
  }
  assert.throws(() => activity({ ...page, records: [row, row] }));
  assert.throws(() => activity({ ...page, next: 33 }));
});
