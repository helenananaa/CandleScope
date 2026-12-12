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

test("the review shows each permission with its whole scope, whatever its shape", () => {
  assert.equal(describePermission("chart.compute/1"), "chart.compute/1");
  assert.equal(describePermission({ id: "network.connect/1", scope: { ports: [443], domains: ["fx.example.com", "api.example.com"] } }),
    'network.connect/1 · domains: ["fx.example.com","api.example.com"]; ports: [443]');
  // The approval digest tells these apart, so the review does too.
  const shown = [[443], ["443"], "443"].map((ports) => describePermission({ id: "network.connect/1", scope: { ports } }));
  assert.deepEqual(shown, ["network.connect/1 · ports: [443]", 'network.connect/1 · ports: ["443"]', 'network.connect/1 · ports: "443"']);
  assert.equal(describePermission({ id: "secrets.use/1", scope: { credentials: [{ id: "apiKey", domain: "fx.example.com" }], domains: [] } }),
    'secrets.use/1 · credentials: [{"id":"apiKey","domain":"fx.example.com"}]; domains: []');
  // Plugin input of an unexpected shape is shown, never read as a known one.
  assert.equal(describePermission({ id: "secrets.use/1", scope: { credentials: [null], level: { max: 2 } } }),
    'secrets.use/1 · credentials: [null]; level: {"max":2}');
  assert.equal(describePermission({ id: "other.thing/1", scope: {} }), "other.thing/1");
});
