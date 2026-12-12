import assert from "node:assert/strict";
import test from "node:test";
import { approval, describePermission } from "../unifiedApproval.js";

const digest = `sha256:${"a".repeat(64)}`;

test("a package that asks for capabilities is approved with their digest", () => {
  // ADR-PLUGIN-001 P3: the store refuses an approval that does not name them.
  assert.equal(approval({ packageSha256: digest, manifest: { trust: "full-trust" } }), `full-trust:${digest}`);
  const capabilities = { sha256: `sha256:${"b".repeat(64)}`, permissions: [], contributions: [] };
  assert.equal(approval({ packageSha256: digest, manifest: { trust: "restricted" }, capabilities }),
    `restricted:${digest}:capabilities:sha256:${"b".repeat(64)}`);
});

test("the review names where each permission reaches", () => {
  assert.equal(describePermission("chart.compute/1"), "chart.compute/1");
  assert.equal(describePermission({ id: "network.connect/1", scope: { domains: ["fx.example.com", "api.example.com"] } }),
    "network.connect/1 · fx.example.com, api.example.com");
  assert.equal(describePermission({ id: "secrets.use/1", scope: { credentials: [{ id: "apiKey", domain: "fx.example.com" }] } }),
    "secrets.use/1 · apiKey → fx.example.com");
  assert.equal(describePermission({ id: "other.thing/1", scope: { level: 2 } }), 'other.thing/1 · {"level":2}');
});
