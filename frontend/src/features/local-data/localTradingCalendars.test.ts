import assert from "node:assert/strict";
import test from "node:test";
import { aShareRulesApply, isAShareStockSymbol } from "./localTradingCalendars.js";

const CALENDAR = "cn.a-share.exchange-date.utc";

test("A-share rules apply to stocks on the A-share calendar, as the backend's listing_board reads them", () => {
  for (const symbol of ["SH600519", "600519.SH", "sz300750", "sz302132", "sz000001", "002594", "SH688981", "sh689009",
    "bj830799", "920118", "430047"]) {
    assert.equal(isAShareStockSymbol(symbol), true, symbol);
  }
  // Funds, bonds, indices and names without a code trade under other rules; 000001 alone may be the Shanghai index.
  for (const symbol of ["SH510300", "159915", "sh000001", "000001", "SZ600519", "sh113050", "Moutai"]) {
    assert.equal(isAShareStockSymbol(symbol), false, symbol);
  }
  assert.equal(aShareRulesApply(CALENDAR, undefined, "SH600519"), true);
  assert.equal(aShareRulesApply(CALENDAR, "CNY", "SH600519"), true);
  assert.equal(aShareRulesApply(CALENDAR, "USD", "SH600519"), false);
  assert.equal(aShareRulesApply(null, undefined, "SH600519"), false);
});
