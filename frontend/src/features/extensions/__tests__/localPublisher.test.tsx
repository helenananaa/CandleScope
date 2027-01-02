import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { UnifiedManifest } from "../../../../desktop/unified-entry-lifecycle.mjs";
import { AccessSummary, PublisherReview, PublisherStatus } from "../LocalPublisher.js";
import { accessRows, fingerprintReady, type LocalApproval, type LocalReview } from "../localPublisherModel.js";

const key = "hybrid1:" + "3".repeat(64);
const manifest: UnifiedManifest = {
  schema: "candlescope.unified-plugin/1", id: "example.independent", name: "Test study", version: "1.0.0",
  trust: "restricted", hostApiVersion: 2, entries: [],
  permissions: [{ id: "indicator.input/1", scope: { data: "live-close" } }],
  contributions: [{
    id: "average", kind: "indicator/1", entryId: "study",
    configuration: { input: { type: "close", window: 256 }, title: "Average" },
  }],
};
const review: LocalReview = {
  status: "new", requiresFingerprint: true, previousVersion: null, previousKeyId: null,
  keyChanged: false, scopeChanged: false, rollback: false, periodDays: 30, expiresAtMs: null, decision: "id",
};

test("first review has an empty manual input and only accepts a complete canonical fingerprint", () => {
  for (const bad of [key.slice(1), key.toUpperCase(), key + "\n", " " + key, key + "0", key.slice(0, -1) + "z"]) {
    assert.equal(fingerprintReady(bad), false);
  }
  assert.equal(fingerprintReady(key), true);
  const markup = renderToStaticMarkup(<PublisherReview review={review} publisher="author.sample"
    pluginId={manifest.id} version="1.0.0" disabled={false} fingerprint="" onChange={() => {}} />);
  assert.match(markup, /author.sample/);
  assert.match(markup, /example.independent/);
  assert.match(markup, /value=""/);
  assert.match(markup, /autoComplete="off"/i);
  assert.match(markup, /30/);
  assert.ok(!markup.includes(key));
});

test("the access summary compares close windows and identifies the exact network and credential destinations", () => {
  const next = structuredClone(manifest);
  next.contributions![0]!.configuration.input = { type: "close", window: 2048 };
  const changed = renderToStaticMarkup(<AccessSummary manifest={next} previous={manifest} />);
  assert.match(changed, /256/);
  assert.match(changed, /2048/);
  assert.match(changed, /Average/);
  const rows = accessRows({ ...manifest, permissions: [
    { id: "network.connect/1", scope: { methods: ["GET"], domains: ["quotes.example.com"], ports: [443] } },
    { id: "secrets.use/1", scope: { credentials: [{ id: "apiKey", domain: "quotes.example.com" }] } },
  ] });
  assert.equal(rows.get("network.connect/1"), "GET · quotes.example.com · 443");
  assert.equal(rows.get("secrets.use/1"), "apiKey → quotes.example.com");
});

test("a revoked activation cannot supply its previous key to the new approval dialog", () => {
  const approval: LocalApproval = { publisherId: "example", publisherKeyId: key, status: "revoked", expiresAtMs: 1000 };
  const html = renderToStaticMarkup(<PublisherStatus approval={approval} busy={false} revoke={() => {}} />);
  assert.ok(!html.includes(key));
  assert.ok(!html.includes("<button"));
  const valid = renderToStaticMarkup(<PublisherStatus approval={{ ...approval, status: "active" }}
    busy={false} revoke={() => {}} />);
  assert.ok(valid.includes(key));
  assert.match(valid, /<time/);
});
