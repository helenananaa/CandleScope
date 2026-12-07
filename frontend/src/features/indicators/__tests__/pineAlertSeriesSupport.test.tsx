import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { buildLazySurfaceViewModel } from "../../../app/view-models/lazySurfaceViewModel.js";
import { structuralMock } from "../../../test/testHelpers.js";
import IndicatorEditor from "../IndicatorEditor.js";
import type { IndicatorRuntime } from "../indicatorRuntimeContract.js";
import { useIndicatorRuntime, type UseIndicatorRuntimeOptions } from "../useIndicatorRuntime.js";

type LazyContext = Parameters<typeof buildLazySurfaceViewModel>[0];

const GATE_INVERSE_5M = {
  exchange: "gate",
  marketType: "swap.inverse",
  symbol: "BTC/USD:BTC",
  interval: "5m",
  seriesIdentity: { volumeSemantics: "contract_count" },
} as const;
const BINANCE_SPOT_5M = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "5m" } as const;

/** One server render runs the runtime's hooks without effects: enough to read its status. */
function Probe({ options, onStatus }: {
  options: UseIndicatorRuntimeOptions;
  onStatus(status: IndicatorRuntime["status"]): void;
}) {
  onStatus(useIndicatorRuntime({ ...options, chartData: [], indicatorPersistence: {
    controlled: true, load: () => [], save: () => undefined } }).status);
  return null;
}

function runtimeStatus(options: UseIndicatorRuntimeOptions): IndicatorRuntime["status"] {
  const seen: Array<IndicatorRuntime["status"]> = [];
  renderToStaticMarkup(<Probe options={options} onStatus={(status) => seen.push(status)} />);
  assert.equal(seen.length, 1);
  return seen[0]!;
}

/** The live chart's path: runtime status → app-shell lazy surface → indicator drawer props. */
function panelPineAlertsSupported(status: IndicatorRuntime["status"]): boolean | undefined {
  return buildLazySurfaceViewModel(structuralMock<LazyContext>({
    advancedMarketActions: {}, advancedMarketView: { marketStudies: [] }, alertsActions: {}, alertsView: {},
    chartSettings: {}, displayData: null, indicatorActions: {}, indicatorComputing: status.computing,
    indicatorRealtimeMode: status.realtimeMode, indicatorRealtimeSupported: status.realtimeSupported,
    indicatorView: { activeIndicators: [], paramSchemas: {}, isPanelOpen: true }, marketStatus: {}, marketView: {},
    sessionView: { symbol: "BTCUSDT", exchange: "binance", marketType: "spot", interval: "5m" },
    settingsActions: {}, settingsView: {}, tradeFlowActions: {},
    tradeFlowView: { supported: true, supportMessage: null, preferences: { indicators: {
      cvd: { added: false, visible: false }, delta: { added: false, visible: false } } } },
    watchlistView: { watchlists: [] },
  })).indicatorPanel.pineAlertsSupported;
}

function pineAlertCheckbox(pineAlertsSupported: boolean | undefined): string {
  const html = renderToStaticMarkup(<IndicatorEditor
    indicator={{ id: "pine-1", name: "Cross", script: "//@version=6\nindicator(\"x\")", language: "pine",
      params: { __pineAlerts: true } }}
    {...(pineAlertsSupported === undefined ? {} : { pineAlertsSupported })}
    onSave={() => undefined} onBack={() => undefined} onPreview={() => undefined}
    onToggleVisibility={() => undefined} />);
  const match = html.match(/<label class="ui-check">(?:(?!<\/label>).)*?将收盘确认的 Pine 提醒发送到通知中心.*?<\/label>/s);
  assert.ok(match, "the Pine alert checkbox renders");
  return match[0];
}

test("on a Gate inverse 5m chart the Pine alert toggle is off, locked and says why", () => {
  const status = runtimeStatus(GATE_INVERSE_5M);
  assert.equal(status.realtimeSupported, false, "the backend refuses live indicators on this series");
  assert.equal(status.realtimeMode, "historical-only");
  const checkbox = pineAlertCheckbox(panelPineAlertsSupported(status));
  assert.match(checkbox, /<input type="checkbox"[^>]*disabled=""/);
  assert.doesNotMatch(checkbox, /checked=""/, "a saved choice does not look armed here");
  assert.match(checkbox, /此图表不支持：指标不会实时更新，因此 Pine 提醒无法生效。/);
  assert.doesNotMatch(checkbox, /需要图表保持订阅/);
});

test("on the exchange's own series the saved Pine alert toggle stays on and editable", () => {
  const status = runtimeStatus(BINANCE_SPOT_5M);
  assert.equal(status.realtimeSupported, true);
  const checkbox = pineAlertCheckbox(panelPineAlertsSupported(status));
  assert.match(checkbox, /<input type="checkbox"[^>]*checked=""/);
  assert.doesNotMatch(checkbox, /disabled=""/);
  assert.match(checkbox, /需要图表保持订阅/);
  assert.equal(pineAlertCheckbox(undefined), checkbox, "surfaces that do not say keep the toggle as before");
});
