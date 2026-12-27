import assert from "node:assert/strict";
import test from "node:test";
import { keyedOverviewRows } from "./overviewRows.js";

for (const field of ["positionId", "orderId", "ccy"] as const) {
  test(`overview keeps the same ${field} anchored across inserts, removals and value updates`, () => {
    const first = { [field]: "A" };
    const target = { [field]: "B", contracts: "1", price: "10", eq: "50" };
    const last = { [field]: "C" };
    const updated = { ...target, contracts: "2", price: "22", eq: "49" };
    const original = keyedOverviewRows([first, target, last], field)[1]!;
    for (const snapshot of [[updated, last], [last, first, updated], [first, updated]]) {
      const row = keyedOverviewRows(snapshot, field).find(entry => entry.item[field] === "B")!;
      assert.equal(row.key, original.key);
      assert.equal(row.item, updated);
    }
  });
}

test("repeated currencies and incomplete records stay distinct when another currency is added", () => {
  const items = [{ ccy: "USDT" }, { ccy: "USDT" }, {}, {}];
  const keys = keyedOverviewRows(items, "ccy").map(row => row.key);
  assert.equal(new Set(keys).size, items.length);
  const next = keyedOverviewRows([{ ccy: "BTC" }, ...items], "ccy");
  assert.deepEqual(next.slice(1).map(row => row.key), keys);
});
