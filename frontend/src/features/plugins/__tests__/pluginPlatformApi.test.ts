import assert from "node:assert/strict";
import test from "node:test";
import {
  preparePluginMarketplaceRelease,
  rollbackPluginMarketplaceMigration,
} from "../pluginPlatformApi.js";

test("marketplace changes go through the guarded session with a fresh user action each", async () => {
  const sessionToken = "p4-session-token-0123456789abcdefghij";
  const csrfToken = "p4-csrf-token-0123456789abcdefghijklm";
  const calls: Array<{ url: string; options: RequestInit }> = [];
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
  } finally {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as { window?: Window }).window;
    else Object.defineProperty(globalThis, "window", { configurable: true, value: originalWindow });
  }

  assert.equal(calls.length, 2);
  assert.equal(calls[0]!.url, "http://127.0.0.1:8000/api/v2/plugins/manage/marketplace/candlescope.example/prepare");
  assert.equal(calls[1]!.url, "http://127.0.0.1:8000/api/v2/plugins/manage/marketplace/candlescope.example/rollback-migration");
  assert.deepEqual(JSON.parse(String(calls[0]!.options.body)), { version: "1.2.0" });
  assert.deepEqual(JSON.parse(String(calls[1]!.options.body)), { migrationGeneration: 3, registryRevision: 7 });
  const headers = calls.map((call) => call.options.headers as Record<string, string>);
  for (const item of headers) {
    assert.equal(item["X-CandleScope-Plugin-Session"], sessionToken);
    assert.equal(item["X-CandleScope-CSRF"], csrfToken);
  }
  assert.match(headers[0]!["X-CandleScope-User-Action"] ?? "", /^marketplace-prepare-/);
  assert.match(headers[1]!["X-CandleScope-User-Action"] ?? "", /^marketplace-rollback-/);
  assert.equal(calls.every((call) => call.options.credentials === "omit"), true);
});
