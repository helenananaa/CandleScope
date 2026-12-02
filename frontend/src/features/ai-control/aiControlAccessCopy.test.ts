import test from "node:test";
import assert from "node:assert/strict";
import { aiControlAccessCopy } from "./aiControlAccessCopy.js";
import type { AiControlMode, AiControlStatus } from "./aiControlTypes.js";
import { en } from "../../i18n/catalogs/en.js";
import { zhCN } from "../../i18n/catalogs/zh-CN.js";

function status(mode: AiControlMode, workflowEnabled: boolean | null): AiControlStatus {
  return { mode, endpoint: null, token: null, views: [], audit: [],
    workflow: workflowEnabled === null ? null : { enabled: workflowEnabled, adapterAvailable: true, scopes: [], config: null } };
}

test("badge names the granted access, including desktop workflow tools", () => {
  assert.equal(aiControlAccessCopy(null, false).access, "aiControl.off");
  assert.equal(aiControlAccessCopy(status("off", false), true).access, "aiControl.off");
  assert.equal(aiControlAccessCopy(status("read", null), false).access, "aiControl.read");
  assert.equal(aiControlAccessCopy(status("read", false), true).access, "aiControl.read");
  assert.equal(aiControlAccessCopy(status("read", true), false).access, "aiControl.readWorkflows");
  assert.equal(aiControlAccessCopy(status("control", false), false).access, "aiControl.control");
  assert.equal(aiControlAccessCopy(status("control", true), false).access, "aiControl.controlWorkflows");
});

test("scope and Control consent cover workflow tools when granted or selected", () => {
  assert.deepEqual(aiControlAccessCopy(status("control", false), false),
    { access: "aiControl.control", scopeReach: "aiControl.scopeChartsOnly", grant: "aiControl.grant" });
  assert.deepEqual(aiControlAccessCopy(status("off", false), true),
    { access: "aiControl.off", scopeReach: "aiControl.scopeWorkflows", grant: "aiControl.grantWorkflows" });
  // Unticked but still granted until Read/Control is chosen again: keep describing the wider reach.
  assert.equal(aiControlAccessCopy(status("read", true), false).scopeReach, "aiControl.scopeWorkflows");
});

test("chart-tool scope no longer denies orders and files on its own", () => {
  for (const catalog of [en, zhCN]) {
    assert.ok(!catalog["aiControl.scope"].includes(catalog["aiControl.scopeChartsOnly"]));
    assert.notEqual(catalog["aiControl.controlWorkflows"], catalog["aiControl.control"]);
  }
  assert.doesNotMatch(en["aiControl.scope"], /orders, scripts or files/);
  assert.doesNotMatch(zhCN["aiControl.scope"], /不提供下单/);
  assert.match(en["aiControl.scopeWorkflows"], /simulated orders/);
  assert.match(zhCN["aiControl.scopeWorkflows"], /模拟订单/);
});
