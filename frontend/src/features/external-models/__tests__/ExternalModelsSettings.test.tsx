import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import ExternalModelsSettings, { ExternalModelsSection } from "../ExternalModelsSettings.js";
import type { ExternalModelsStatus } from "../externalModelsApi.js";
import { setLocale } from "../../../i18n/index.js";

function render(status: Partial<ExternalModelsStatus> | null, options: { busy?: boolean; failure?: "load" | "save" } = {}) {
  setLocale("en");
  return renderToStaticMarkup(<ExternalModelsSection
    status={status && { schemaVersion: 1, active: false, saved: false, environmentVariable: "BACKTEST_EXTERNAL_PROVIDER_ENABLED",
      environmentSet: false, restartRequired: false, startupFailed: false, ...status }}
    busy={options.busy ?? false} failure={options.failure ?? null} onChange={() => undefined} />);
}

test("off by default, with what the switch allows", () => {
  const html = render({});
  assert.match(html, /role="switch" aria-checked="false"/);
  assert.match(html, /A program on this computer can connect with a private connection file and send trading decisions/);
  assert.match(html, /CandleScope keeps control of data, orders and accounts/);
  assert.doesNotMatch(html, /disabled=""|Quit CandleScope|environment variable/);
});

test("turning it on says that a restart is needed", () => {
  const html = render({ saved: true, restartRequired: true });
  assert.match(html, /aria-checked="true"/);
  assert.match(html, /Saved\. Quit CandleScope and open it again to turn connections on\./);
  assert.doesNotMatch(html, /create a connection/);
});

test("after the restart it is on and says where connections are made", () => {
  const html = render({ active: true, saved: true });
  assert.match(html, /aria-checked="true"/);
  assert.match(html, /In Strategy research, choose imported data and open “External strategy \/ model”/);
  assert.doesNotMatch(html, /Quit CandleScope/);
});

test("turning it off says that connections stay on until the restart", () => {
  const html = render({ active: true, restartRequired: true });
  assert.match(html, /aria-checked="false"/);
  assert.match(html, /Connections stay on until you quit CandleScope and open it again/);
});

test("a start that couldn't turn connections on says so, until the switch is turned off", () => {
  const html = render({ saved: true, restartRequired: true, startupFailed: true });
  assert.match(html, /couldn&#x27;t be turned on/);
  assert.doesNotMatch(html, /disabled=""|Saved\. Quit/);
  assert.doesNotMatch(render({ startupFailed: true }), /couldn&#x27;t be turned on/);
});

test("the environment variable locks the switch and shows what it decides", () => {
  const on = render({ active: true, environmentSet: true });
  assert.match(on, /aria-checked="true"[^>]*disabled=""/);
  assert.match(on, /BACKTEST_EXTERNAL_PROVIDER_ENABLED keeps connections on/);
  const off = render({ saved: true, environmentSet: true });
  assert.match(off, /aria-checked="false"[^>]*disabled=""/);
  assert.match(off, /BACKTEST_EXTERNAL_PROVIDER_ENABLED keeps connections off/);
});

test("the switch waits while loading or saving, and failures are shown", () => {
  assert.match(render(null), /aria-checked="false"[^>]*disabled=""/);
  assert.match(render({}, { busy: true }), /disabled=""/);
  assert.match(render(null, { failure: "load" }), /Couldn&#x27;t read this setting/);
  const failed = render({}, { failure: "save" });
  assert.match(failed, /Couldn&#x27;t save this setting/);
  assert.doesNotMatch(failed, /disabled=""/);
});

test("nothing is shown outside the desktop app", () => {
  assert.equal(renderToStaticMarkup(<ExternalModelsSettings />), "");
});
