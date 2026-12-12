import assert from "node:assert/strict";
import test from "node:test";
import { approval, describeContribution, describePermission } from "../unifiedApproval.js";

const digest = `sha256:${"a".repeat(64)}`;

test("a package that asks for capabilities is approved with their digest", () => {
  // ADR-PLUGIN-001 P3: the store refuses an approval that does not name them.
  assert.equal(approval({ packageSha256: digest, manifest: { trust: "full-trust" } }), `full-trust:${digest}`);
  const capabilities = { sha256: `sha256:${"b".repeat(64)}`, permissions: [], contributions: [] };
  assert.equal(approval({ packageSha256: digest, manifest: { trust: "restricted" }, capabilities }),
    `restricted:${digest}:capabilities:sha256:${"b".repeat(64)}`);
});

test("the review shows each permission with its whole scope as JSON", () => {
  assert.equal(describePermission("chart.compute/1"), "chart.compute/1");
  assert.equal(describePermission({ id: "network.connect/1", scope: { domains: ["fx.example.com"], ports: [443] } }),
    'network.connect/1 · {"domains":["fx.example.com"],"ports":[443]}');
  // The approval digest tells these apart, so the review does too.
  const shown = [{ ports: [443] }, { ports: ["443"] }, { ports: "443" }, {}, { a: 1, b: 2 }, { "a: 1; b": 2 }]
    .map((scope) => describePermission({ id: "network.connect/1", scope }));
  assert.equal(new Set(shown).size, shown.length);
  assert.notEqual(describePermission({ id: "network.connect/1", scope: {} }), "network.connect/1");
  // Plugin input of an unexpected shape is shown, never read as a known one.
  assert.equal(describePermission({ id: "secrets.use/1", scope: { credentials: [null] } }),
    'secrets.use/1 · {"credentials":[null]}');
  // Invisible characters are spelled out, so a look-alike domain looks different.
  assert.equal(describePermission({ id: "network.connect/1", scope: { domains: ["fx.example\u200B.com", "a\u00A0b", "\u202Eevil"] } }),
    'network.connect/1 · {"domains":["fx.example\\u{200B}.com","a\\u{A0}b","\\u{202E}evil"]}');
  // Variation selectors and other default-ignorable code points are spelled out too.
  assert.equal(describePermission({ id: "network.connect/1", scope: { domains: ["fx.example.com\uFE0F", "a\u034Fb", "c\u{E0101}"] } }),
    'network.connect/1 · {"domains":["fx.example.com\\u{FE0F}","a\\u{34F}b","c\\u{E0101}"]}');
  // Combining marks stay as they are, so Thai or Hindi values remain readable.
  assert.equal(describePermission({ id: "other.thing/1", scope: { name: "\u0E01\u0E34" } }),
    'other.thing/1 · {"name":"\u0E01\u0E34"}');
});

test("right-to-left strings keep their place among the JSON punctuation", () => {
  // Each such string is isolated, so a base left-to-right line cannot swap
  // the two elements; left-to-right strings and keys are left as they are.
  assert.equal(describePermission({ id: "network.connect/1", scope: { names: ["\u05D0", "\u05D1", "fx"] } }),
    'network.connect/1 · {"names":[\u2068"\u05D0"\u2069,\u2068"\u05D1"\u2069,"fx"]}');
  // A quote escaped inside a string does not end the isolated token early.
  assert.equal(describePermission({ id: "other.thing/1", scope: { note: '\u05D0"x' } }),
    'other.thing/1 · {"note":\u2068"\u05D0\\"x"\u2069}');
});

test("the review shows which entry runs a contribution and how it is configured", () => {
  const manifest = { contributions: [{ id: "symbols", kind: "symbol-provider/2", entryId: "worker", configuration: { exchange: "keyed-fx" } }] };
  assert.equal(describeContribution({ id: "symbols", kind: "symbol-provider/2", entryId: "worker" }, manifest),
    'symbol-provider/2 · symbols → worker · {"exchange":"keyed-fx"}');
  const other = { contributions: [{ ...manifest.contributions[0]!, configuration: { exchange: "mock-fx" } }] };
  assert.notEqual(describeContribution(manifest.contributions[0]!, manifest), describeContribution(other.contributions[0]!, other));
});
