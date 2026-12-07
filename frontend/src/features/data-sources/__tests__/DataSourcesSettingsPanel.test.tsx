import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import DataSourcesSettingsPanel, { DataSourceSection } from "../DataSourcesSettingsPanel.js";
import { everyKeyInUse, keysInUse, type DataSourceField, type DataSourceStatus, type DataSourcesStatus } from "../dataSourcesApi.js";
import { setLocale } from "../../../i18n/index.js";

function source(field: Partial<DataSourceField>): DataSourceStatus {
  return {
    id: "twelvedata", name: "Twelve Data", signupUrl: "https://twelvedata.com/pricing",
    fields: [{ id: "apiKey", saved: false, savedHint: null, savedAtMs: null, savedError: null,
      environmentVariable: "INGESTION_TWELVE_DATA_API_KEY", environmentSet: false, active: null, activeHint: null, ...field }],
  };
}

function render(value: DataSourceStatus, vaultAvailable = true) {
  setLocale("en");
  return renderToStaticMarkup(<DataSourceSection source={value} vaultAvailable={vaultAvailable} mutate={(change) => change()} />);
}

test("a saved key shows only its masked hint, with replace, test and remove", () => {
  const html = render(source({ saved: true, savedHint: "WXYZ", savedAtMs: 1_700_000_000_000, active: "saved", activeHint: "WXYZ" }));
  assert.match(html, /Using saved key/);
  assert.match(html, /••••WXYZ/);
  assert.match(html, /Replace/);
  assert.match(html, /Test connection/);
  assert.match(html, /Remove key/);
  assert.match(html, /type="password"/);
  assert.doesNotMatch(html, /value="[^"]+"/, "the key field starts empty");
});

test("the environment variable is named when it supplies the key, and nothing can be removed", () => {
  const html = render(source({ environmentSet: true, active: "environment", activeHint: "ENVK" }));
  assert.match(html, /Using environment variable/);
  assert.match(html, /INGESTION_TWELVE_DATA_API_KEY/);
  assert.match(html, /Set ••••ENVK/);
  assert.match(html, /Once you save a key here/);
  assert.doesNotMatch(html, /Remove key/);
});

test("a saved key that shadows the environment says which one is used", () => {
  const html = render(source({ saved: true, savedHint: "WXYZ", savedAtMs: 1, environmentSet: true, active: "saved", activeHint: "WXYZ" }));
  assert.match(html, /uses the one saved here/);
  assert.match(html, /Set ••••</, "the environment key's hint is not shown while the saved key is used");
});

test("no key: save only, testing is disabled", () => {
  const html = render(source({}));
  assert.match(html, /No key/);
  assert.match(html, /Paste your Twelve Data API key/);
  assert.match(html, /<button type="button" class="[^"]*" disabled="">Test connection/);
});

test("an unreadable saved key asks to save again; the code stays in technical details", () => {
  const html = render(source({ saved: true, savedHint: "WXYZ", savedAtMs: 1, savedError: "CREDENTIAL_NOT_FOUND" }));
  assert.match(html, /Save again/);
  assert.match(html, /couldn&#x27;t be read/);
  assert.match(html, /<details[^>]*>.*CREDENTIAL_NOT_FOUND/);
});

test("without a vault an unreadable key is not asked to be saved again", () => {
  const html = render(source({ saved: true, savedHint: "WXYZ", savedAtMs: 1, savedError: "CREDENTIAL_VAULT_UNAVAILABLE" }), false);
  assert.match(html, /Can&#x27;t read key/);
  assert.match(html, /couldn&#x27;t be read/);
  assert.doesNotMatch(html, /again/i);
});

test("without a vault there is no key field", () => {
  const html = render(source({ environmentSet: true, active: "environment", activeHint: "ENVK" }), false);
  assert.doesNotMatch(html, /type="password"/);
  assert.match(html, /Test connection/);
});

test("outside the desktop app the panel says where to add keys", () => {
  setLocale("en");
  const html = renderToStaticMarkup(<DataSourcesSettingsPanel />);
  assert.match(html, /Add data source keys in the desktop app/);
});

function alpaca(keyId: Partial<DataSourceField>, secretKey: Partial<DataSourceField>): DataSourceStatus {
  const empty = { saved: false, savedHint: null, savedAtMs: null, savedError: null,
    environmentSet: false, active: null, activeHint: null } as const;
  return {
    id: "alpaca", name: "Alpaca", signupUrl: "https://alpaca.markets/data",
    fields: [
      { id: "keyId", environmentVariable: "INGESTION_ALPACA_API_KEY_ID", ...empty, ...keyId },
      { id: "secretKey", environmentVariable: "INGESTION_ALPACA_API_SECRET_KEY", ...empty, ...secretKey },
    ],
  };
}

test("a source with two keys shows a named field for each and one test", () => {
  const html = render(alpaca({}, {}));
  assert.match(html, /alpaca\.markets/);
  assert.match(html, /API key ID/);
  assert.match(html, /Secret key/);
  assert.match(html, /Paste your Alpaca API key ID/);
  assert.match(html, /Paste your Alpaca secret key/);
  assert.match(html, /INGESTION_ALPACA_API_KEY_ID/);
  assert.match(html, /INGESTION_ALPACA_API_SECRET_KEY/);
  assert.equal(html.match(/type="password"/g)?.length, 2);
  assert.equal(html.match(/Test connection/g)?.length, 1);
  assert.match(html, /No key/);
  assert.match(html, /<button type="button" class="[^"]*" disabled="">Test connection/);
});

test("one of two keys in use: a key is still needed and testing waits", () => {
  const html = render(alpaca({ saved: true, savedHint: "ABCD", savedAtMs: 1, active: "saved", activeHint: "ABCD" }, {}));
  assert.match(html, /Key needed/);
  assert.match(html, /••••ABCD/);
  assert.match(html, /<button type="button" class="[^"]*" disabled="">Test connection/);
});

test("both keys in use, one saved and one from the environment", () => {
  const html = render(alpaca(
    { saved: true, savedHint: "ABCD", savedAtMs: 1, active: "saved", activeHint: "ABCD" },
    { environmentSet: true, active: "environment", activeHint: "ENVK" },
  ));
  assert.match(html, /Using saved and environment keys/);
  assert.doesNotMatch(html, /<button type="button" class="[^"]*" disabled="">Test connection/);
});

test("a saved key is tested only once every key of its source is in use", () => {
  const status = (value: DataSourceStatus): DataSourcesStatus => ({
    schemaVersion: 1, vaultAvailable: true, error: null, loaded: true, changing: false,
    deletionPending: false, sources: [value], pluginSources: [],
  });
  assert.equal(everyKeyInUse(status(alpaca({ active: "saved" }, {})), "alpaca"), false);
  assert.equal(everyKeyInUse(status(alpaca({ active: "saved" }, { active: "environment" })), "alpaca"), true);
  assert.equal(everyKeyInUse(status(source({ active: "saved" })), "alpaca"), false);
});

test("the keys in use change with a replaced, removed or environment key, not with an unused saved key", () => {
  const base = alpaca({ saved: true, savedHint: "ABCD", savedAtMs: 1, active: "saved", activeHint: "ABCD" },
    { environmentSet: true, active: "environment", activeHint: "ENVK" });
  const same = keysInUse(base);
  assert.equal(keysInUse(alpaca({ saved: true, savedHint: "ABCD", savedAtMs: 1, active: "saved", activeHint: "ABCD" },
    { environmentSet: true, active: "environment", activeHint: "ENVK" })), same);
  assert.notEqual(keysInUse(alpaca({ saved: true, savedHint: "ABCD", savedAtMs: 2, active: "saved", activeHint: "ABCD" },
    { environmentSet: true, active: "environment", activeHint: "ENVK" })), same, "replaced");
  assert.notEqual(keysInUse(alpaca({ environmentSet: true, active: "environment", activeHint: "WXYZ" },
    { environmentSet: true, active: "environment", activeHint: "ENVK" })), same, "removed, the environment takes over");
  assert.equal(keysInUse(alpaca({ saved: true, savedHint: "ABCD", savedAtMs: 1, active: "saved", activeHint: "ABCD" },
    { saved: true, savedHint: "OLD1", savedAtMs: 9, savedError: "CREDENTIAL_NOT_FOUND", environmentSet: true,
      active: "environment", activeHint: "ENVK" })), same, "an unreadable saved key is not in use");
});
