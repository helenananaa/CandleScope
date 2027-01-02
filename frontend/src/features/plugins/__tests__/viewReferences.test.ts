import assert from "node:assert/strict";
import test from "node:test";
import { markChartReferences, viewReferences } from "../studyViewPreferences.js";
import { describeImpact, readImpact } from "../changeImpact.js";

test("only inert view pins and chart IDs reach the host across documents", () => {
  const data = new Map<string, string>();
  const store = { getItem: (k: string) => data.get(k) ?? null, setItem() {} };
  const pin = "sha256:" + "3".repeat(64);
  const second = "sha256:" + "1".repeat(64);
  data.set("candlescope:chart-presentations:1", JSON.stringify([{ scope: "private", keys: [pin, pin, "note"] }]));
  data.set("candlescope:method-layout:1", JSON.stringify([{ viewKey: second, choices: ["a"] }]));
  data.set("candlescope:scan-options:1", JSON.stringify([
    { key: JSON.stringify(["one.plugin:scan", "loss", "amount"]), threshold: 45 }, { key: "{" },
  ]));
  const close = markChartReferences(["two.plugin:live", "text"]);
  try {
    assert.deepEqual(viewReferences(store), ["one.plugin:scan", second, pin, "two.plugin:live"]);
  } finally { close?.(); }
  assert.deepEqual(viewReferences(store), ["one.plugin:scan", second, pin]);
  assert.match(describeImpact(readImpact({ views: ["demo.calendar/list"] })), /demo.calendar\/list/);
  assert.throws(() => readImpact({ views: [null] }));
});

test("manual impact includes named alerts and never truncates the last affected user", () => {
  const alerts = Array.from({ length: 13 }, (_, i) => "id-" + i);
  const alertLabels = alerts.map((_, i) => "BTC close " + i);
  assert.match(describeImpact(readImpact({ alerts, alertLabels })), /BTC close 12 \(id-12\)/);
  assert.throws(() => readImpact({ alerts, alertLabels: ["short"] }));
});
