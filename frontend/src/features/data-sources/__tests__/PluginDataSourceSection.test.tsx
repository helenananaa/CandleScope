import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { PluginDataSourceSection } from "../PluginDataSourceSection.js";
import type { PluginDataSourceField, PluginDataSourceStatus } from "../dataSourcesApi.js";
import { setLocale } from "../../../i18n/index.js";

function field(overrides: Partial<PluginDataSourceField> = {}): PluginDataSourceField {
  return { id: "apiKey", label: "API key", declared: true, saved: false, savedHint: null, savedAtMs: null,
    savedError: null, active: null, activeHint: null, ...overrides };
}

function source(overrides: Partial<PluginDataSourceStatus> = {}): PluginDataSourceStatus {
  return { id: "acme.fx:acme-fx", pluginId: "acme.fx", exchange: "acme-fx", name: "Acme FX", registered: true,
    quotas: { ratePerMinute: 1_200, realtimeSymbols: 2 }, fields: [field()], ...overrides };
}

function render(value: PluginDataSourceStatus, vaultAvailable = true) {
  setLocale("en");
  return renderToStaticMarkup(<PluginDataSourceSection source={value} vaultAvailable={vaultAvailable} mutate={(change) => change()} />);
}

test("a provider that needs a key names its plugin and limits and offers an empty key field", () => {
  const html = render(source());
  assert.match(html, /Acme FX/);
  assert.match(html, /Key needed/);
  assert.match(html, /Plugin: acme\.fx/);
  assert.match(html, /1,200 per minute/);
  assert.match(html, /Up to 2 at once/);
  assert.match(html, /type="password"/);
  assert.match(html, /Paste the key/);
  assert.doesNotMatch(html, /value="[^"]+"/, "the key field starts empty");
  assert.doesNotMatch(html, /Test connection/, "plugin keys cannot be tested from here");
});

test("a saved key shows only its masked hint, with replace and remove", () => {
  const html = render(source({ fields: [field({ saved: true, savedHint: "WXYZ", savedAtMs: 1, active: "saved", activeHint: "WXYZ" })] }));
  assert.match(html, /Using saved key/);
  assert.match(html, /••••WXYZ/);
  assert.match(html, /Replace/);
  assert.match(html, /Remove key/);
});

test("a key the plugin no longer uses can only be removed", () => {
  const html = render(source({ fields: [field({ id: "oldKey", label: null, declared: false, saved: true, savedHint: "OLDK", savedAtMs: 1 })] }));
  assert.match(html, /oldKey/);
  assert.match(html, /no longer uses this key/);
  assert.doesNotMatch(html, /type="password"/);
  assert.match(html, /Remove key/);
});

test("keys no turned-on plugin uses stay removable and say why they are unused", () => {
  const html = render(source({ registered: false, quotas: null, name: "acme-fx",
    fields: [field({ label: null, declared: false, saved: true, savedHint: "WXYZ", savedAtMs: 1 })] }));
  assert.match(html, /Not in use/);
  assert.match(html, /turned off, uninstalled, or updated/);
  assert.doesNotMatch(html, /type="password"/);
  assert.doesNotMatch(html, /per minute/);
  assert.match(html, /Remove key/);
});

test("an unreadable saved key keeps its code in technical details", () => {
  const html = render(source({ fields: [field({ saved: true, savedHint: "WXYZ", savedAtMs: 1, savedError: "CREDENTIAL_NOT_FOUND" })] }));
  assert.match(html, /couldn&#x27;t be read/);
  assert.match(html, /Save the key again/);
  assert.match(html, /<details[^>]*>.*CREDENTIAL_NOT_FOUND/);
});

test("an unreadable key that can only be removed is not asked to be saved again", () => {
  const html = render(source({ registered: false, quotas: null,
    fields: [field({ declared: false, saved: true, savedHint: "WXYZ", savedAtMs: 1, savedError: "CREDENTIAL_NOT_FOUND" })] }));
  assert.match(html, /couldn&#x27;t be read/);
  assert.doesNotMatch(html, /Save the key again/);
  assert.match(html, /Remove key/);
});

test("each key field is labelled by its key's name", () => {
  const html = render(source({ fields: [field(), field({ id: "secret", label: "API secret" })] }));
  const labels = [...html.matchAll(/<label class="ui-field-label" for="([^"]+)">([^<]+)</g)];
  assert.deepEqual(labels.map((match) => match[2]), ["API key", "API secret"]);
  for (const [, id] of labels) assert.match(html, new RegExp(`<input[^>]* id="${id}"`));
});

test("without a vault there is no key field", () => {
  assert.doesNotMatch(render(source(), false), /type="password"/);
});

test("without a vault an unreadable key is not asked to be saved again", () => {
  const html = render(source({ fields: [field({ saved: true, savedHint: "WXYZ", savedAtMs: 1, savedError: "CREDENTIAL_VAULT_UNAVAILABLE" })] }), false);
  assert.match(html, /Can&#x27;t read key/);
  assert.doesNotMatch(html, /Save again|Save the key again/);
});

test("each provider section is labelled by its own heading", () => {
  setLocale("en");
  const html = renderToStaticMarkup(<>
    <PluginDataSourceSection source={source({ id: "acme.fx:service-feed", name: "First" })} vaultAvailable mutate={(change) => change()} />
    <PluginDataSourceSection source={source({ id: "acme.fx.service:feed", name: "Second" })} vaultAvailable mutate={(change) => change()} />
  </>);
  const sections = [...html.matchAll(/<section[^>]* aria-labelledby="([^"]+)"/g)].map((match) => match[1]);
  assert.equal(sections.length, 2);
  assert.notEqual(sections[0], sections[1]);
  for (const [id, name] of [[sections[0], "First"], [sections[1], "Second"]]) {
    assert.match(html, new RegExp(`id="${id}">${name}<`));
  }
});
