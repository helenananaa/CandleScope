import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { t } from "../../../i18n/index.js";
import { UpdateCard } from "../AppUpdate.js";
import type { UpdateState } from "../updateCenter.js";

function render(state: UpdateState) {
  return renderToStaticMarkup(React.createElement(UpdateCard, { floating: true, state: { version: "1.3.0", ...state } }));
}

test("a verified download offers both install times and escapes the summary", () => {
  const html = render({ phase: "ready", notes: ["<a href='bad'>Not markup</a>"] });
  assert.ok(html.includes(t("appUpdate.restart")) && html.includes(t("appUpdate.exit")));
  assert.ok(html.includes(t("appUpdate.skip")) && html.includes(t("appUpdate.later")));
  assert.match(html, /&lt;a href=/);
  assert.doesNotMatch(html, /<a href=/);
});

test("manual and unverified cards can link to the release but never start installation", () => {
  for (const phase of ["manual", "unverified"] as const) {
    const html = render({ phase });
    assert.ok(html.includes(t("appUpdate.view")));
    for (const label of ["appUpdate.download", "appUpdate.restart", "appUpdate.exit"] as const) {
      assert.ok(!html.includes(">" + t(label) + "<"));
    }
  }
});

test("download progress reports the actual delta size, with cancellation available", () => {
  const html = render({ phase: "downloading", kind: "delta", received: 1048576, total: 4194304 });
  assert.match(html, /<progress .*value="25"/);
  assert.match(html, /1.0 MB \/ 4.0 MB/);
  assert.ok(html.includes(t("common.cancel")));
  assert.ok(html.includes(t("appUpdate.delta")));
});
