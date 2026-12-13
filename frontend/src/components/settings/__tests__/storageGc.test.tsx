import assert from "node:assert/strict";
import test from "node:test";
import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { setLocale } from "../../../i18n/index.js";
import { partialMock } from "../../../test/testHelpers.js";
import CacheDiagnosticsPanel, { type CacheDiagnosticsPanelProps } from "../CacheDiagnosticsPanel.js";

function panel(props: Partial<CacheDiagnosticsPanelProps>) {
  setLocale("zh-CN");
  return renderToStaticMarkup(React.createElement(CacheDiagnosticsPanel, partialMock<CacheDiagnosticsPanelProps>(props)));
}

test("a blocked or failed checkpoint never reports a successful cleanup", () => {
  for (const status of ["blocked", "partial", "stale", "constrained"]) {
    const html = panel({ storageGcResult: { status, deleted_rows: 0, checkpoint_result: { busy: 1 } } });
    assert.doesNotMatch(html, /data-tone="success"|日志已写回数据库/);
    assert.match(html, /日志未写回数据库/);
  }
  const ok = panel({ storageGcResult: { status: "ok", deleted_rows: 1, checkpoint_result: { busy: 0 } } });
  assert.match(ok, /日志已写回数据库/);
  assert.match(ok, /data-tone="success"/);
});

test("all preview targets and irrecoverable history warnings are visible", () => {
  const series = Array.from({ length: 9 }, (_, i) => ({
    key: `upbit:KRW-COIN${i}@1s`, risk_flags: i === 8 ? ["outside-refetch-window"] : [],
  }));
  const html = panel({ storageGcPlan: { plan_id: "preview", series } });
  assert.match(html, /KRW-COIN8/);
  assert.match(html, /无法重新下载/);
});
