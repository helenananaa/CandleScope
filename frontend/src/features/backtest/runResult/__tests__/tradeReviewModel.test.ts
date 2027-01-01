import assert from "node:assert/strict";
import test from "node:test";
import { tradeReviewWindow, TRADE_DETAIL_ROWS, CHART_STRATEGY_TRADE_ROW_HEIGHT } from "../../chart-tester/chartStrategyResultModel.js";
import type { RunResultFill, RunResultTrade } from "../runResult.js";
import { matchedTradeFill, orderTrades, recentTrades, tradeReviewCsv, tradeRow, tradeDuration, tradeFee } from "../tradeReviewModel.js";

function trade(index: number, net: string | null): RunResultTrade {
  return { id: "trade-" + index, side: "LONG", qty: "0.1", fees: null, net_pnl: net,
    entry_time_ms: index * 1000, entry_bar_time_ms: null, entry_price: "100",
    exit_time_ms: index * 1000 + 100, exit_bar_time_ms: null, exit_price: "110",
    entry_explanation: null, exit_explanation: null };
}

test("review orders recent exits first, filters without renumbering and sorts unknown amounts last", () => {
  const rows = [trade(1, "0.5"), trade(2, null), trade(3, "-2"), trade(4, "0")].map(tradeRow);
  const ids = (items: typeof rows) => items.map(item => item.number);
  assert.deepEqual(ids(orderTrades(rows, "all", recentTrades)), [4, 3, 2, 1]);
  assert.deepEqual(ids(orderTrades(rows, "won", recentTrades)), [1]);
  assert.deepEqual(ids(orderTrades(rows, "lost", recentTrades)), [3]);
  assert.deepEqual(ids(orderTrades(rows, "all", { by: "net", descending: false })), [3, 4, 1, 2]);
  assert.deepEqual(ids(orderTrades(rows, "all", { by: "net", descending: true })), [1, 4, 3, 2]);
  assert.deepEqual(ids(rows), [1, 2, 3, 4]);
  assert.equal(rows[0]!.returnPercent, 5);
  assert.equal(rows[1]!.returnPercent, null);
  assert.equal(tradeRow({ ...trade(8, "4"), entry_price: "0" }, 7).returnPercent, null);
  assert.equal(tradeDuration(null, "en"), "—");
  assert.equal(tradeDuration(0, "en"), "0s");
  assert.equal(tradeDuration(90000000, "en"), "1d 1h");
  const csv = tradeReviewCsv(orderTrades(rows, "lost", recentTrades));
  assert.match(csv, /\r\n3,LONG,1970-01-01T00:00:03\.000Z,1970-01-01T00:00:03\.100Z,100,110,0\.1,,-2,-20\.00000000/);
  assert.equal(csv.trim().split("\r\n").length, 2);
});

test("fee and signal evidence must match one whole fill on the correct side", () => {
  const row = trade(1, "0.99");
  const fill: RunResultFill = { side: "BUY", time_ms: 1000, bar_time_ms: null, price: "100", qty: "0.1",
    fee: "0.01", order_id: "A", tag: "Entry", explanation: null };
  assert.equal(matchedTradeFill([fill], row, "entry"), fill);
  assert.equal(matchedTradeFill([fill, { ...fill }], row, "entry"), null);
  assert.equal(matchedTradeFill([{ ...fill, qty: "1" }], row, "entry"), null);
  assert.equal(matchedTradeFill([fill], { ...row, side: "SHORT" }, "entry"), null);
  assert.equal(matchedTradeFill([fill], row, "exit"), null);
});

test("fees retain small amounts and export exact leg allocations without charging P&L again", () => {
  const row = tradeRow({ ...trade(4, "0.9999959"), fees: "0.0000041", entry_fee: "0.000003", exit_fee: "0.0000011" }, 3);
  assert.equal(tradeFee(row.trade.fees, "en-US"), "4.1E-6");
  assert.equal(tradeFee("0.0025", "en-US"), "0.0025");
  assert.equal(tradeFee("0", "en-US"), "0.00");
  assert.equal(tradeFee(null, "en-US"), "—");
  assert.equal(tradeFee("", "en-US"), "—");
  const [header, line] = tradeReviewCsv([row]).split("\r\n");
  assert.ok(header?.endsWith(",entry_fee,exit_fee"));
  assert.ok(line?.includes(",0.0000041,0.9999959,"));
  assert.ok(line?.endsWith(",0.000003,0.0000011"));
  assert.ok(!tradeReviewCsv([tradeRow(trade(1, null), 0)]).includes("entry_fee"));
});

test("the virtual viewport covers the last trade and the whole expanded block at any scroll position", () => {
  const h = CHART_STRATEGY_TRADE_ROW_HEIGHT, count = 236;
  for (const expanded of [0, 48, count - 1]) {
    const total = (count + TRADE_DETAIL_ROWS) * h;
    for (const height of [76, 211, 988]) {
      for (let y = 0; y < total; y += 17) {
        const view = tradeReviewWindow(count, y, height, expanded);
        const withDetail = view.start <= expanded && view.end > expanded;
        const bottom = view.offsetTop + (view.end - view.start + (withDetail ? TRADE_DETAIL_ROWS : 0)) * h;
        assert.equal(view.totalHeight, total);
        assert.ok(view.offsetTop <= y && bottom >= Math.min(total, y + height) && bottom <= total);
        assert.ok(view.end <= count && view.start >= 0);
      }
    }
  }
});
