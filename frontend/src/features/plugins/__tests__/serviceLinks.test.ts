import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { serviceLinks, serviceStatus, type ServiceLink } from "../serviceLinks.js";
import { fetchSeries, type SeriesEntry } from "../extensionCatalog.js";
import { PluginPlatformApiError } from "../pluginPlatformApi.js";

const party = (pluginId: string) => ({
  pluginId, generation: 1, version: "0.1.0", publisherId: "sample.studio",
  packageSha256: "sha256:" + "3".repeat(64), publisherKeyId: "hybrid1:" + "2".repeat(64),
});
const binding = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", asset: "BTC" };
const link: ServiceLink = {
  pluginId: "sample.board", id: "rate", approved: false, reason: null, reviewId: "a".repeat(32),
  indicators: ["plot"], consumer: party("sample.board"), provider: party("sample.rates"),
  request: { title: "Rates", provider: "sample.rates", version: "0.1.0", service: "funding",
    mode: "live", field: "rate", unit: "%", bindings: [binding] },
};

test("only a complete unambiguous live offer can be reviewed", () => {
  assert.deepEqual(serviceLinks([link]), [link]);
  const other = { ...link, id: "other" };
  assert.deepEqual(serviceLinks([link, link, other]), [other]);
  for (const change of [
    { reviewId: "bad" }, { request: { ...link.request, mode: "replay" } },
    { consumer: link.provider }, { provider: null }, { provider: party("wrong") },
    { request: { ...link.request, bindings: [{}] } }, { indicators: ["plot", "plot"] },
    { provider: { ...link.provider, version: "0.2.0" } },
    { approved: true, reason: "SERVICE_SCOPE" }, { reason: "other" },
    { consumer: { ...link.consumer, publisherKeyId: null } },
  ]) assert.deepEqual(serviceLinks([{ ...link, ...change }, other]), [other]);
});

test("service status distinguishes missing, scope, version and a pending user decision", () => {
  assert.equal(serviceStatus(link), "unified.service.required");
  assert.equal(serviceStatus({ ...link, reason: "SERVICE_UNAVAILABLE" }), "unified.service.unavailable");
  assert.equal(serviceStatus({ ...link, reason: "SERVICE_SCOPE" }), "unified.service.scope");
  assert.equal(serviceStatus({ ...link, reason: "SERVICE_VERSION" }), "unified.service.version");
  assert.equal(serviceStatus({ ...link, approved: true }), "unified.service.active");
});

test("an out-of-scope symbol never starts a desktop HTTP read", async () => {
  const source: SeriesEntry = { pluginId: link.pluginId, id: link.id, instanceId: "a",
    credentialRevision: "grant", modes: ["live"], kind: "series-provider/1",
    configuration: { title: "Rates", timing: "published", fields: [{ id: "rate", unit: "%" }],
      bindings: [binding], cacheTtlSeconds: 60 } };
  const signal = new AbortController().signal;
  await assert.rejects(fetchSeries(source, { ...binding, symbol: "XRPUSDT" }, signal),
    (error: unknown) => error instanceof PluginPlatformApiError && error.code === "NO_COVERAGE");
});

test("the service version contract matches the author SDK", async () => {
  const { acceptsVersion } = await import("../serviceLinks.js");
  const path = new URL("../../../../../examples/plugin-contracts/service-versions.json", import.meta.url);
  const cases = JSON.parse(readFileSync(path, "utf8")) as {
    request: Record<string, unknown>; accept?: string[]; reject?: string[]; invalid?: boolean;
  }[];
  for (const row of cases) {
    assert.equal(acceptsVersion(row.request), !row.invalid, JSON.stringify(row));
    for (const v of row.accept ?? []) assert.ok(acceptsVersion(row.request, v), v);
    for (const v of row.reject ?? []) assert.ok(!acceptsVersion(row.request, v), v);
  }
});
