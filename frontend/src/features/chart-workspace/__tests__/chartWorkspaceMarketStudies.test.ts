import test from "node:test";
import assert from "node:assert/strict";
import {
  applyChartLinkGroupPolicyUpdate,
  applyMarketStudyEdit,
  assignCellLinkGroup,
  cloneChartLinkSettings,
  mergeLinkedIndicators,
} from "../chartWorkspaceLinkModel.js";
import { createDefaultChartWorkspace, normalizeChartWorkspace } from "../chartWorkspaceStorage.js";
import {
  DEFAULT_CHART_LINK_GROUP_ID as root,
  DEFAULT_CHART_LINK_GROUP_SETTINGS as defaults,
} from "../chartWorkspaceTypes.js";
import { MARKET_PANE_IDS, type SelectedMarketStudy } from "../../indicators/marketStudySettings.js";

const funding: SelectedMarketStudy = { id: "market:funding-rate", visible: true };
const cvd: SelectedMarketStudy = { id: "trade-flow:cvd", visible: true };
const layout = { order: ["trade-flow-cvd", "main", "advanced-funding"], heights: [115, 390, 100] };

test("legacy choices initialize once per cell, and removal persists even with legacy defaults present", () => {
  const document = createDefaultChartWorkspace();
  let next = applyMarketStudyEdit(document, "cell-1", { kind: "initialize", items: [funding, cvd] });
  assert.equal(next.cells["cell-2"], document.cells["cell-2"]);
  next = applyMarketStudyEdit(next, "cell-1", { kind: "replace", items: [] });
  const saved = normalizeChartWorkspace(JSON.parse(JSON.stringify(next)));
  assert.deepEqual(saved.cells["cell-1"]!.marketStudies, []);
  assert.equal(applyMarketStudyEdit(saved, "cell-1", { kind: "initialize", items: [funding] }), saved);
});

test("definition, visibility, and layout policies for all five market panes are independent", () => {
  let doc = assignCellLinkGroup(createDefaultChartWorkspace(), "cell-4", null);
  const first = doc.cells["cell-1"]!.session;
  const second = doc.cells["cell-2"]!.session;
  assert.notEqual(first.interval, second.interval);
  for (const id of Object.keys(MARKET_PANE_IDS) as SelectedMarketStudy["id"][]) {
    doc = applyMarketStudyEdit(doc, "cell-1", { kind: "add", id });
  }
  assert.equal(doc.cells["cell-1"]!.marketStudies!.length, 5);
  assert.deepEqual(doc.cells["cell-2"]!.marketStudies, doc.cells["cell-1"]!.marketStudies);
  assert.equal(doc.cells["cell-2"]!.session, second);
  assert.equal(doc.cells["cell-4"]!.marketStudies, undefined);
  doc = applyMarketStudyEdit(doc, "cell-1", { kind: "toggle", id: cvd.id });
  doc = applyMarketStudyEdit(doc, "cell-1", { kind: "layout", layout });
  assert.equal(doc.cells["cell-2"]!.marketStudies!.find((s) => s.id === cvd.id)!.visible, true);
  assert.equal(doc.cells["cell-2"]!.indicatorPaneLayout, undefined);
  doc = applyChartLinkGroupPolicyUpdate(doc, root, "peers", {
    indicators: { definitions: false, visual: true, paneLayout: true },
  });
  assert.deepEqual(doc.cells["cell-2"]!.indicatorPaneLayout, layout);
  assert.equal(doc.cells["cell-2"]!.marketStudies!.find((s) => s.id === cvd.id)!.visible, false);
  doc = applyMarketStudyEdit(doc, "cell-2", { kind: "toggle", id: cvd.id });
  assert.equal(doc.cells["cell-1"]!.marketStudies!.find((s) => s.id === cvd.id)!.visible, true);
  doc = applyMarketStudyEdit(doc, "cell-2", { kind: "remove", id: funding.id });
  assert.equal(doc.cells["cell-1"]!.marketStudies!.length, 5);
  assert.equal(doc.cells["cell-2"]!.marketStudies!.length, 4);
  doc = applyMarketStudyEdit(doc, "cell-2", { kind: "layout", layout: { ...layout, heights: [95, 400, 110] } });
  assert.deepEqual(doc.cells["cell-3"]!.indicatorPaneLayout?.heights, [95, 400, 110]);
  assert.equal(doc.cells["cell-4"]!.indicatorPaneLayout, undefined);
  doc = applyChartLinkGroupPolicyUpdate(doc, root, "peers", { indicators: { definitions: true } });
  doc = assignCellLinkGroup(doc, "cell-4", root);
  const persisted = normalizeChartWorkspace(JSON.parse(JSON.stringify(doc)));
  assert.deepEqual(persisted.cells["cell-4"]!.marketStudies, persisted.cells["cell-1"]!.marketStudies);
  assert.equal(persisted.cells["cell-4"]!.marketStudies!.length, 5);
  assert.deepEqual(persisted.cells["cell-4"]!.indicatorPaneLayout, persisted.cells["cell-1"]!.indicatorPaneLayout);
  const removed = applyMarketStudyEdit(persisted, "cell-4", { kind: "remove", id: cvd.id });
  assert.ok(removed.cells["cell-1"]!.marketStudies!.every((s) => s.id !== cvd.id));
});

test("market choices respect parent direction and a disabled intermediary policy", () => {
  const doc = createDefaultChartWorkspace();
  doc.linkGroups.child = {
    id: "child",
    parentId: root,
    name: "Child",
    color: "#123456",
    peerPolicy: cloneChartLinkSettings(defaults),
    receiveFromParent: cloneChartLinkSettings(defaults),
  };
  doc.cells["cell-3"]!.linkGroupId = "child";
  doc.cells["cell-4"]!.linkGroupId = "child";
  let next = applyMarketStudyEdit(doc, "cell-1", { kind: "add", id: funding.id });
  assert.deepEqual(next.cells["cell-3"]!.marketStudies, [funding]);
  next = applyMarketStudyEdit(next, "cell-3", { kind: "add", id: cvd.id });
  assert.deepEqual(next.cells["cell-4"]!.marketStudies, [funding, cvd]);
  assert.deepEqual(next.cells["cell-1"]!.marketStudies, [funding]);
  next = applyChartLinkGroupPolicyUpdate(next, "child", "parent", { indicators: { definitions: false } });
  next = applyMarketStudyEdit(next, "cell-1", { kind: "replace", items: [] });
  assert.deepEqual(next.cells["cell-4"]!.marketStudies, [funding, cvd]);
});

test("color parameters obey the visual switch independently of calculation parameters", () => {
  const base = { id: "study-funding_heat", engineName: "FUNDING_HEAT", kind: "builtin" as const };
  const a = { ...base, params: { saturation: 0.1, plotColor0: "#112233" }, visible: true };
  const b = { ...base, params: { saturation: 0.3, plotColor0: "#445566" }, visible: false };
  for (const parameters of [true, false])
    for (const visual of [true, false]) {
      const next = mergeLinkedIndicators([a], [b], { ...defaults.indicators, parameters, visual })[0]!;
      assert.deepEqual(next.params, {
        saturation: parameters ? 0.3 : 0.1,
        plotColor0: visual ? "#445566" : "#112233",
      });
      assert.equal(next.visible, !visual);
    }
});
