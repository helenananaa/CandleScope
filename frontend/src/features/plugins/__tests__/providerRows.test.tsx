import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { ProviderRows } from "../PluginManagementSections.js";
import type { PluginMarketDataProviderConfiguration, PluginProviderContribution } from "../pluginPlatformTypes.js";
import { setLocale } from "../../../i18n/index.js";

function market(kind: "market-data-provider/1" | "market-data-provider/2",
  extra: Partial<PluginMarketDataProviderConfiguration> = {}): PluginProviderContribution {
  return {
    pluginId: "acme.fx", id: "acme.fx/market", localId: "market", title: "Acme FX", entrypointId: "main", available: true,
    kind,
    configuration: {
      exchange: "acme-fx", dataPlane: "candlescope.stream/1",
      channels: [{ kind: "kline", marketTypes: ["forex"], history: true, realtime: false, intervals: ["1m"],
        delivery: "append", finality: "explicit", corrections: false, maxPageSize: 500, maxBatch: 1,
        pollIntervalMs: 1_000, ratePerMinute: 60, maxConcurrent: 1 }],
      sourceQuality: { quality: "best-effort", finality: "explicit", timestamp: "provider" },
      ...extra,
    },
  };
}

function render(providers: PluginProviderContribution[]) {
  setLocale("en");
  return renderToStaticMarkup(<ProviderRows providers={providers} />);
}

test("a provider that uses the user's keys names them, its limits and where to add them", () => {
  const html = render([market("market-data-provider/2", {
    credentials: [{ id: "apiKey", label: "API key", domains: ["fx.example.com"], inject: { header: "x-api-key" } }],
    quotas: { ratePerMinute: 120, realtimeSymbols: 2 },
  })]);
  assert.match(html, /Uses your keys: API key\. Add them in Settings → Data sources\./);
  assert.match(html, /CandleScope sends up to 120 requests per minute to load history or start live data · 2 live symbols at once/);
  assert.match(html, /never sees them/);
  assert.doesNotMatch(html, /no account, secrets or trading access/);
});

test("a keyless provider keeps the public-data hint and shows no key or limit lines", () => {
  const html = render([market("market-data-provider/1")]);
  assert.match(html, /public data · no account, secrets or trading access/);
  assert.doesNotMatch(html, /Uses your keys|requests per minute|live symbols at once/);
});

test("a keyed provider whose plugin is off says to turn it on before adding keys", () => {
  setLocale("en");
  const html = renderToStaticMarkup(<ProviderRows active={false} providers={[market("market-data-provider/2", {
    credentials: [{ id: "apiKey", label: "API key", domains: ["fx.example.com"], inject: { header: "x-api-key" } }],
  })]} />);
  assert.match(html, /Uses your keys: API key\. Turn the plugin on, then add them in Settings → Data sources\./);
});
