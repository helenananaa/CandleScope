import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NativeMarginNotice, NativeStrategyReport } from "../NativeStrategyReport.js";
import { t } from "../../../../i18n/index.js";
import type { NativeRun } from "../nativeBacktestApi.js";

function report(values: number[], tradeCount = 0, view: "overview" | "trades" = "overview", stale = false, annotation = false) {
  const run: NativeRun = {
    execution_mode: "CANDLESCOPE", run_id: "layout-test", state: "COMPLETED", created_at_ms: 0,
    runtime_identity: { engine: { package: "test", version: "1", code_sha256: "test" } },
    result: { account_authority: "test", fill_model: "test", report_hash: "test", trades: Array.from({ length: tradeCount }, (_, index) => ({ id: `trade-${index}`, entryTime: 1700000000 + index * 3600, profit: index - 20 })), orders: [],
      bars: [], graphics: [], raw_output: {}, diagnostics: [],
      equity: values.map((value, time) => ({ time, value })) },
  };
  if (annotation) run.result!.trades = [{time: 0, qty: "7", pine_comment: "开仓 <script>", pine_alert_message: "literal {{strategy.order.id}}", pine_alert_enabled: false, pine_fill_role: "entry"}];
  return renderToStaticMarkup(<NativeStrategyReport run={run} view={view} stale={stale} />);
}

test("the standalone Pine report shows closed fees per row and all charged fills in its overview", () => {
  const run: NativeRun = {
    execution_mode: "NATIVE", run_id: "fees", state: "COMPLETED", created_at_ms: 0,
    runtime_identity: { engine: { package: "pine-compat-runtime", version: "0.4.0", code_sha256: "test" } },
    result: { account_authority: "pine-compat-runtime", fill_model: "ohlcv", report_hash: "hash",
      trades: [{ id: "L", entryTime: 1, exitTime: 2, entryPrice: 20, exitPrice: 5, qty: 2, profit: -30.0175 }],
      orders: [], bars: [], graphics: [], raw_output: {}, equity: [], diagnostics: [] },
    commission: { basis: "strategy.commission.percent", rate: "0.035", total: "0.028", closed_total: "0.0175",
      fills: ["0.014", "0.0035", "0.0105"], trades: [{ fees: "0.0175", entry_fee: "0.014", exit_fee: "0.0035" }] },
  };
  const rows = renderToStaticMarkup(<NativeStrategyReport run={run} view="trades" />);
  assert.ok(rows.includes(t("chartTester.result.fees")));
  assert.match(rows, /<td title="0.0175">0[.,]0175<\/td>/);
  const overview = renderToStaticMarkup(<NativeStrategyReport run={run} view="overview" />);
  assert.match(overview, /<strong>0[.,]028<\/strong>/);
  const legacy = renderToStaticMarkup(<NativeStrategyReport run={{ ...run, commission: null }} view="trades" />);
  assert.doesNotMatch(legacy, /<td title="0.0175">/);
});

test("native margin rejections are visible outside diagnostics, even with partial fills", () => {
  const rejection = { code: "E_STRATEGY_MARGIN", message: "margin" };
  const run: NativeRun = {
    execution_mode: "NATIVE", run_id: "sma", state: "COMPLETED", created_at_ms: 0,
    runtime_identity: { engine: { package: "pine-compat-runtime", version: "0.4.0", code_sha256: "test" } },
    result: { account_authority: "pine-compat-runtime", fill_model: "ohlcv", report_hash: "hash",
      trades: [], orders: [], bars: [], graphics: [], raw_output: {}, equity: [],
      diagnostics: Array.from({ length: 76 }, () => rejection) },
  };
  for (const view of ["overview", "trades", "all"] as const) {
    const html = renderToStaticMarkup(<NativeStrategyReport run={run} view={view} />);
    const warning = t("native.marginRejections", { count: 76 });
    assert.equal(html.split(warning).length, 2);
    assert.ok(html.indexOf(warning) < html.indexOf("native-report-diagnostics"));
    assert.match(html, /E_STRATEGY_MARGIN/);
  }
  const notice = () => renderToStaticMarkup(<NativeMarginNotice run={run} />);
  run.result!.trades = [{ id: "L", profit: 5 }];
  run.result!.diagnostics = [rejection, null, { code: "OTHER" }, rejection];
  assert.ok(notice().includes(t("native.marginRejections", { count: 2 })));
  run.result!.diagnostics = [{ message: "E_STRATEGY_MARGIN" }];
  assert.equal(notice(), "");
  run.result!.diagnostics = [];
  assert.equal(notice(), "");
});

test("Host fill annotations render as escaped text and remain visible when alerts are disabled", () => {
  const html = report([100, 99],1,"trades",false,true);
  assert.match(html,/开仓 &lt;script&gt;/);
  assert.match(html,/literal \{\{strategy.order.id\}\}/);
  assert.match(html,/<td>false<\/td>/);
  assert.doesNotMatch(html,/<script>/);
});
test("a report from a previous dataset revision remains readable with a visible stale status", () => {
  const current = report([100, 200, 150, 190]);
  const previous = report([100, 200, 150, 190], 0, "overview", true);
  assert.doesNotMatch(current, /role="status"/);
  assert.match(previous, /role="status"/);
  assert.match(previous, /data-tone="warning"/);
  assert.match(previous, /25%/);
});
test("report drawdown uses successive peaks, not the first or last equity", () => {
  assert.match(report([100, 200, 150, 190]), /25%/);
  assert.doesNotMatch(report([100, 200, 150, 190]), /NaN|Infinity/);
});
test("missing equity samples render unavailable instead of a false zero drawdown", () => {
  assert.match(report([]), /<strong>—<\/strong>/);
  assert.match(report([100]), /<strong>—<\/strong>/);
});

test("long trade reports bound rendered rows and jump input to the actual result", () => {
  const html = report([100, 110], 121, "trades");
  assert.equal((html.match(/data-selected="false"/g) ?? []).length, 50);
  assert.match(html, /<input(?=[^>]*name="trade")(?=[^>]*min="1")(?=[^>]*max="121")[^>]*>/);
  assert.match(html, /trade-49/);
  assert.doesNotMatch(html, /trade-50/);
  assert.match(html, /class="native-trade-pages"/);
});
test("empty trade results disable the jump form and both trade navigation actions", () => {
  const html = report([], 0, "trades");
  assert.match(html, /<input(?=[^>]*name="trade")(?=[^>]*disabled="")[^>]*>/);
  assert.match(html, /type="submit"[^>]*disabled=""/);
  assert.doesNotMatch(html, /data-selected="false"/);
});
test("the overview lists the stock's suspensions recorded on the run", () => {
  const run: NativeRun = {
    execution_mode: "NATIVE", run_id: "suspended", state: "COMPLETED", created_at_ms: 0,
    runtime_identity: { engine: { package: "test", version: "1", code_sha256: "test" } },
    suspensions: [{ first_session_ms: Date.UTC(2006, 1, 24), last_session_ms: Date.UTC(2006, 3, 14), sessions: 36 }],
    result: { account_authority: "test", fill_model: "test", report_hash: "test", trades: [], orders: [],
      bars: [], graphics: [], raw_output: {}, diagnostics: [], equity: [{ time: 0, value: 100 }, { time: 1, value: 101 }] },
  };
  const html = renderToStaticMarkup(<NativeStrategyReport run={run} view="overview" />);
  assert.match(html, /chart-strategy-suspensions/);
  assert.match(html, /2006-02-24 – 2006-04-14/);
  assert.doesNotMatch(report([100, 101]), /chart-strategy-suspensions/);
});
