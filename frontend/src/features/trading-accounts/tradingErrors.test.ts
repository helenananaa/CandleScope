import assert from "node:assert/strict";
import test from "node:test";
import { setLocale } from "../../i18n/index.js";
import { ApiError } from "../../services/api.js";
import { tradingErrorMessage } from "./tradingErrors.js";

function reject(code: string, message: string) {
  return tradingErrorMessage(new ApiError({
    code, status: 422, detail: JSON.stringify({ code, message }), url: "/accounts/practice/orders",
  }));
}

test("practice order rejections identify the action and retain numeric bounds", () => {
  setLocale("zh-CN");
  assert.match(reject("TRADING_INVALID", "qty must be greater than zero"), /大于 0/);
  assert.match(reject("TRADING_QUANTITY_RULE", "Quantity must be at least 0.0001"), /最少 0\.0001/);
  assert.match(reject("TRADING_QUANTITY_RULE", "Quantity must be a multiple of 0.001"), /步长为 0\.001/);
  assert.match(reject("TRADING_INSUFFICIENT_POSITION", "Spot practice cannot sell more than you hold"), /持仓/);
  assert.match(reject("TRADING_BRACKET_INVALID", "Stop-loss must be on the losing side of the entry"), /止损.*止盈/);
  assert.match(reject("TRADING_INSUFFICIENT_BALANCE", "Not enough available balance (needs 12345.5, available 10000)"),
    /余额不足.*12,345\.5.*10,000/);
});

test("close balances stay distinguishable and unknown errors keep their detail", () => {
  setLocale("en");
  assert.match(reject("TRADING_INSUFFICIENT_BALANCE", "Not enough available balance (needs 1.000000002, available 1.000000001)"),
    /1\.000000002.*1\.000000001/);
  assert.equal(reject("TRADING_INVALID", "unsupported market"), "unsupported market");
  assert.equal(reject("TRADING_QUANTITY_RULE", "unsupported grid"), "unsupported grid");
  assert.equal(tradingErrorMessage(new Error("no transport")), "no transport");
});
