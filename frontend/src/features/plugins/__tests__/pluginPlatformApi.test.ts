import assert from "node:assert/strict";
import test from "node:test";
import {
  preparePluginMarketplaceRelease,
  rollbackPluginMarketplaceMigration,
  setMarketplaceSession,
  importMarketplaceFile,
} from "../pluginPlatformApi.js";

test("marketplace changes go through the guarded session with a fresh user action each", async () => {
  const sessionToken = "p4-session-token-0123456789abcdefghij";
  const csrfToken = "p4-csrf-token-0123456789abcdefghijklm";
  const calls: Array<{ url: string; options: RequestInit }> = [];
  const file = new Blob(['{"canonical":true}']);
  const digest = "sha256:" + "d".repeat(64);
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      __CANDLESCOPE_PLUGIN_MANAGEMENT_V1__: {
        apiBase: "http://127.0.0.1:8000/api/v2/plugins",
        sessionToken,
        csrfToken,
      },
    },
  });
  globalThis.fetch = (async (input: string | URL | Request, options: RequestInit = {}) => {
    calls.push({ url: String(input), options });
    return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  try {
    await preparePluginMarketplaceRelease("candlescope.example", "1.2.0");
    await rollbackPluginMarketplaceMigration("candlescope.example", {
      version: "1.0.0",
      migrationGeneration: 3,
      registryRevision: 7,
    });
    await setMarketplaceSession("e".repeat(32), false);
    await importMarketplaceFile({ marketplaceId: "demo.public" }, file);
    await importMarketplaceFile({ pluginId: "demo.board", version: "0.1.0", sha256: digest }, file);
    await assert.rejects(importMarketplaceFile({ marketplaceId: "../unexpected" }, file));
    await assert.rejects(importMarketplaceFile({ pluginId: "demo.board", version: "0.1.0", sha256: "" }, file));
  } finally {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as { window?: Window }).window;
    else Object.defineProperty(globalThis, "window", { configurable: true, value: originalWindow });
  }

  assert.equal(calls.length, 5);
  assert.equal(calls[0]!.url, "http://127.0.0.1:8000/api/v2/plugins/manage/marketplace/candlescope.example/prepare");
  assert.equal(calls[1]!.url, "http://127.0.0.1:8000/api/v2/plugins/manage/marketplace/candlescope.example/rollback-migration");
  assert.deepEqual(JSON.parse(String(calls[0]!.options.body)), { version: "1.2.0" });
  assert.deepEqual(JSON.parse(String(calls[1]!.options.body)), { migrationGeneration: 3, registryRevision: 7 });
  const headers = calls.map((call) => call.options.headers as Record<string, string>);
  assert.deepEqual(JSON.parse(String(calls[2]!.options.body)), { accessId: "e".repeat(32), enabled: false });
  assert.ok(calls[3]?.url.endsWith("/manage/marketplace/demo.public/index"));
  assert.ok(calls[4]?.url.endsWith("/manage/marketplace/demo.board/0.1.0/artifact"));
  assert.equal(calls[3]?.options.body, file);
  assert.equal(calls[4]?.options.body, file);
  assert.equal(headers[3]?.["Content-Type"], "application/json");
  assert.equal(headers[4]?.["X-CandleScope-Bundle-SHA256"], digest);
  assert.equal(new Set(headers.map(h => h["X-CandleScope-User-Action"])).size, 5);
  for (const item of headers) {
    assert.equal(item["X-CandleScope-Plugin-Session"], sessionToken);
    assert.equal(item["X-CandleScope-CSRF"], csrfToken);
  }
  assert.match(headers[0]!["X-CandleScope-User-Action"] ?? "", /^marketplace-prepare-/);
  assert.match(headers[1]!["X-CandleScope-User-Action"] ?? "", /^marketplace-rollback-/);
  assert.equal(calls.every((call) => call.options.credentials === "omit"), true);
});
