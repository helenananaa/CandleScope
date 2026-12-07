import assert from "node:assert/strict";
import test from "node:test";
import { alertExpressionDraftSchema, alertDraftPatchSchema } from "./alertCommandSchema.js";
import { indicatorDefinitionSchema } from "./chartCommands.js";
import { canonicalWatchlistSymbol } from "./watchlistCommands.js";
import { chartLinkPolicySchema } from "./workspaceCommands.js";

test("desktop link policy accepts independent overlay channels while rejecting unsupported fields", () => {
  const patch = { accountSource: true, tradingOverlays: false, noteOverlays: true, studyMode: true, studyCursor: false };
  assert.deepEqual(chartLinkPolicySchema.parse(patch), patch);
  assert.throws(() => chartLinkPolicySchema.parse({ accountSource: "yes" }));
  assert.throws(() => chartLinkPolicySchema.parse({ accountSource: true, placeOrders: true }));
});

const condition = { id: "condition", type: "condition", not: false, left: "close", comparator: ">", rightType: "number", rightValue: "100", rangeMin: "", rangeMax: "", percentValue: "" };
test("alert drafts reject unknown fields and enforce expression node and nesting budgets", () => {
  assert.deepEqual(alertDraftPatchSchema.parse({ expression: condition }), { expression: condition });
  assert.throws(() => alertDraftPatchSchema.parse({ arbitraryExecutor: "x" }));
  assert.throws(() => alertExpressionDraftSchema.parse({ ...condition, execute: "x" }));
  const group = (children: unknown[]) => ({ id: "group", type: "group", not: false, op: "AND", children });
  assert.throws(() => alertExpressionDraftSchema.parse(group(Array.from({ length: 256 }, () => condition))), /EXPRESSION_LIMIT/);
  let nested: unknown = condition; for (let n = 0; n < 17; n++) nested = group([nested]);
  assert.throws(() => alertExpressionDraftSchema.parse(nested), /EXPRESSION_LIMIT/);
});
test("watchlist import accepts only canonical symbol identities", () => {
  for (const key of ["spot:BTCUSDT", "okx:spot:BTC-USDT", "futures:ETHUSDT", "gate:swap.inverse:BTC_USD", "twelvedata:stock:AAPL:NASDAQ", "twelvedata:forex:EUR/USD"]) assert.equal(canonicalWatchlistSymbol.parse(key), key);
  for (const key of ["BTCUSDT", "spot:btcusdt", "binance:spot:BTCUSDT", "okx:spot:BTC-USDT:extra", "spot:", "spot:BTC USDT", "gate:.swap:BTC_USD", "twelvedata:stock:AAPL::NASDAQ", "twelvedata:stock::AAPL"]) assert.throws(() => canonicalWatchlistSymbol.parse(key));
});

// Retirement must also apply to the newly added desktop command surface.
test("desktop indicator commands reject retired scripts without relabeling", () => {
  const legacy = { id: "legacy", name: "Legacy", kind: "script", language: "pyne", script: "plot(close)" };
  assert.throws(() => indicatorDefinitionSchema.parse(legacy), /PYNE_RETIRED/);
  assert.equal(legacy.language, "pyne");
  for (const language of ["pine", "javascript", "community-example"]) {
    assert.equal(indicatorDefinitionSchema.parse({ ...legacy, language }).language, language);
  }
});
