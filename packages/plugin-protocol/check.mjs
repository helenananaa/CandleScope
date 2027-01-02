/** Keep the author's standalone bindings usable without a frontend installation. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { negotiate, validWire } from "../candlescope-plugin-sdk/typescript/public-api.mts";
const cases = JSON.parse(readFileSync(new URL("./conformance.json", import.meta.url), "utf8"));
for (const [type, expected, value] of cases) {
  assert.equal(validWire(type, value), expected, type);
}
assert.deepEqual(negotiate({ data: "1", unknown: "1" }, { charts: "400" }),
  { enabled: { data: "1" }, missing: { unknown: "1" }, unavailable: { charts: "400" } });
assert.throws(() => negotiate({ data: "1" }, { data: "1" }));
console.log(cases.length, "public API shapes verified");
