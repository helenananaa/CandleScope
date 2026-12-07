import assert from "node:assert/strict";
import test from "node:test";
import { resolvePineChartTransport } from "./runtime-config.mjs";

test("Pine chart transport defaults to calculation and requires an explicit snapshot selection", () => {
  assert.equal(resolvePineChartTransport(), "calculation");
  assert.equal(resolvePineChartTransport("calculation"), "calculation");
  assert.equal(resolvePineChartTransport("snapshot"), "snapshot");
  for (const invalid of ["", "legacy", "auto", "Snapshot"]) {
    assert.throws(() => resolvePineChartTransport(invalid), /must be calculation or snapshot/);
  }
});
