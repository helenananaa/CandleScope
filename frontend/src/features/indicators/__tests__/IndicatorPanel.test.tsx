import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import IndicatorEditor from "../IndicatorEditor.js";
import IndicatorPanel from "../IndicatorPanel.js";
import type { IndicatorPreset } from "../indicatorTypes.js";

function preset(id: string, name: string, description: string, paneTarget: string): IndicatorPreset {
  return {
    id, name, description, paneTarget, engineName: id.toUpperCase(), script: "", params: {}, category: "trend",
    paramSchema: [], outputs: [], is_builtin: true, isPreset: true, defaultEnabled: false,
  };
}

const presets = [
  preset("ma", "简单移动平均线 (SMA)", "Simple Moving Average", "main"),
  preset("rsi", "相对强弱指标 (RSI)", "Relative Strength Index", "new"),
];

function panel() {
  return renderToStaticMarkup(<IndicatorPanel isOpen onClose={() => undefined}
    staticCatalog={{ presets, resolvePresetForChart: (item) => item as IndicatorPreset }}
    activeIndicators={[{ ...presets[0]!, visible: true }]}
    onAddIndicator={() => undefined} onRemoveIndicator={() => undefined} onToggleVisibility={() => undefined}
    onUpdateParams={() => undefined} onUpdateScript={() => undefined} computing={false} />);
}

test("unavailable market data can be added, and a dormant selection can also be removed",()=>{
  for(const added of [false,true]){
    const html=renderToStaticMarkup(<IndicatorPanel isOpen onClose={()=>undefined}
      staticCatalog={{presets,resolvePresetForChart:item=>item as IndicatorPreset}}
      activeIndicators={[]} onAddIndicator={()=>undefined} onRemoveIndicator={()=>undefined}
      onToggleVisibility={()=>undefined} onUpdateParams={()=>undefined} onUpdateScript={()=>undefined}
      marketStudies={[{id:"market:funding-rate", name:"资金费率",supported:false,unsupportedReason:"仅合约市场支持",added,visible:added}]}
      onAddMarketStudy={()=>undefined} onRemoveMarketStudy={()=>undefined}
      studyDormancy={{OI_DELTA:"仅合约市场支持"}} computing={false} />);
    for(const id of ['data-market-study-id="market:funding-rate"','data-indicator-id="study-oi_delta"']){
      const row=html.split(id)[1]!.split("</li>")[0]!;
      assert.match(row,/休眠/);
      assert.match(row,/仅合约市场支持/);
      const button=row.match(/<button[^>]*indicator-add-btn[^>]*>/)?.[0];
      assert.ok(button);
      assert.doesNotMatch(button,/disabled/);
    }
  }
});

test("the indicator drawer has kit tabs, a kit create button and the shared resize handle", () => {
  const html = panel();
  assert.equal((html.match(/role="tab"/g) ?? []).length, 2);
  assert.match(html, /role="tab"[^>]*aria-selected="true"[^>]*>.*?指标库/s);
  assert.match(html, /<button[^>]*class="ui-btn[^"]*indicator-tab-create"/);
  assert.match(html, /class="right-drawer-resize-handle"/);
  assert.equal(html.match(/style="[^"]*"/g)?.join(" "), 'style="width:400px"', "only the drawer width is inline");
});

test("a library row allows favoriting and adding more instances of a builtin", () => {
  const html = panel();
  assert.match(html, /<span class="indicator-row-desc">Simple Moving Average · 主图<\/span>/);
  assert.match(html, /<span class="indicator-row-desc">Relative Strength Index · 副图<\/span>/);
  assert.doesNotMatch(html, /内置|indicator-badge-/, "no 内置 or pane pills");
  const row = (id: string) => html.split('data-indicator-id="' + id + '"')[1]!.split("</li>")[0]!;
  assert.match(row("ma"), /data-active="true".*?×1.*?aria-label="再添加一个"/s);
  assert.match(row("ma"), /indicator-favorite.*?aria-label="收藏".*?aria-pressed="false"/s);
  assert.doesNotMatch(row("ma"), /从图表移除/);
  assert.match(row("rsi"), /aria-label="添加到图表"/);
  assert.match(row("study-kdj"), /随机指标 \(KDJ\)/);
});

function editor(readOnly: boolean) {
  return renderToStaticMarkup(<IndicatorEditor readOnly={readOnly}
    indicator={{ id: null, name: "My Indicator", script: "//@version=6\nindicator(\"x\")", language: "pine", params: {} }}
    onSave={() => undefined} onBack={() => undefined} onPreview={() => undefined} onForkBuiltin={() => undefined}
    onToggleVisibility={() => undefined} />);
}

test("the editor toolbar holds its actions and a close button, with no inline styles", () => {
  const html = editor(false);
  assert.match(html, /class="indicator-editor-toolbar"/);
  assert.match(html, /class="ui-btn[^"]*indicator-editor-run"/);
  assert.match(html, /class="ui-btn ui-btn-primary[^"]*indicator-editor-save"/);
  assert.match(html, /aria-label="关闭编辑器"/);
  assert.doesNotMatch(html, /style="/);
  assert.match(html, /class="indicator-editor-console"[^>]*role="status"/);
});

test("advanced inputs are closed kit disclosures with labelled monospace text areas", () => {
  const html = editor(false);
  assert.match(html, /<div class="indicator-editor-advanced"><details class="ui-disclosure">/);
  assert.doesNotMatch(html, /<details[^>]*open/);
  assert.match(html, /<label class="ui-field-label" for="([^"]+)">运行输入（JSON）<\/label><textarea class="ui-input ui-textarea indicator-editor-json"[^>]*id="\1"/);
  assert.match(html, /<label class="ui-check">.*?将收盘确认的 Pine 提醒发送到通知中心/s);
  assert.doesNotMatch(html, /text-transform|PINE SCRIPT/);
});

test("a built-in indicator opens read-only with 复制为自定义 as its one action", () => {
  const html = editor(true);
  assert.match(html, /<button[^>]*class="ui-btn ui-btn-primary[^"]*"[^>]*>复制为自定义<\/button>/);
  assert.doesNotMatch(html, /indicator-editor-run/);
  assert.match(html, /<input class="ui-input" readOnly=""/);
  assert.match(html, /aria-label="关闭编辑器"/);
});

test("an empty Pine input schema overrides saved inputs without exposing host settings", () => {
  const html = renderToStaticMarkup(<IndicatorPanel isOpen initialTab="active" onClose={() => undefined}
    activeIndicators={[{ id: "pine", language: "pine", script: "plot(close)", name: "Current",
      paramSchema: [{ key: "period", type: "int", default: 10 }], params: { __pineAlerts: true } }]}
    paramSchemas={{ pine: [] }} onAddIndicator={() => undefined} onRemoveIndicator={() => undefined}
    onToggleVisibility={() => undefined} onUpdateParams={() => undefined} onUpdateScript={() => undefined}
    computing={false} />);
  assert.match(html, /Current/);
  assert.doesNotMatch(html, /indicator-param-row|__pineAlerts/);
});
