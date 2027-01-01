import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ApiError } from "../../../services/api.js";
import { catalogWarmingUp } from "../native/useCatalogPreview.js";
import { t } from "../../../i18n/index.js";
import { StrategyConditionsEditor } from "../chart-tester/StrategyConditionsEditor.js";
import { accountChanges, advancedSettingsChanged, catalogPreview, defaultConditions, developerChanges, resetRules, ruleCount,
  withCatalogTick, withoutOrderTick } from "../native/conditionModel.js";
import { defaultWorkbenchAccount } from "../native/workbenchAccountInputs.js";
import { emptyAdvancedInputs, freezeAdvancedInputs, restoreAdvancedInputs } from "../native/nativeInputs.js";
import { defaultExecutionDraft, executionSettingsChanged, restoreExecutionDraft } from "../native/nativeExecutionSettings.js";
import { defaultSma, readSma, smaSource } from "../native/nativeQuickSettings.js";
import { NativeBasics } from "../native/NativeBasics.js";
import { NativeParameterForm } from "../native/NativeQuickControls.js";
import { bpsToPercent, percentToBps } from "./costUnits.js";

test("cost inputs convert percentage points exactly once without changing draft units", () => {
  for (const [percent, bps] of [["0", "0"], ["0.035", "3.5"], ["0.07", "7"], ["0.012", "1.2"],
    ["0.1", "10"], ["10", "1000"], ["0.000000001", "0.0000001"], ["1.000000000000000001", "100.0000000000000001"]] as const) {
    assert.equal(percentToBps(percent), bps);
    assert.equal(bpsToPercent(bps), percent);
  }
  assert.equal(percentToBps("1e-5"), "0.001");
  assert.equal(bpsToPercent("2.5000"), "0.025");
  assert.equal(percentToBps(".035"), "3.5");
  assert.equal(percentToBps("-1"), "-100");
  for (const input of ["", " ", "NaN", ".", "1e999999999", "Infinity", "0.01%"]) {
    assert.equal(percentToBps(input), "");
  }
});

test("new drafts follow the price grid and old explicit order ticks survive until reset", () => {
  const draft = defaultExecutionDraft();
  assert.equal(draft.hostSettings.price_tick, undefined);
  assert.equal(executionSettingsChanged({ host_settings: { ...draft.hostSettings, price_tick: null } }, draft, true), false);
  const prior = { ...draft, hostSettings: { ...draft.hostSettings, price_tick: .01 } };
  const restored = restoreExecutionDraft(JSON.stringify(prior));
  assert.equal(restored.hostSettings.price_tick, .01);
  assert.equal(executionSettingsChanged({ host_settings: restored.hostSettings }, draft, true), true);
  assert.deepEqual(withoutOrderTick(restored.hostSettings), draft.hostSettings);
  assert.equal(restored.hostSettings.price_tick, .01);
});

test("only retry a catalog lookup for a matching in-flight market refresh", () => {
  const issue = { code: "symbol_catalog_unavailable", url: "/symbols/exchange-info", status: 503,
    detail: JSON.stringify({ markets: { "binance:spot": { refreshing: true } } }) };
  assert.ok(catalogWarmingUp(new ApiError(issue), "binance", "spot"));
  assert.equal(catalogWarmingUp(new ApiError(issue), "binance", "futures"), false);
  for (const change of [{ status: 429 }, { detail: "offline" }, { code: "provider_rate_limited" },
    { detail: JSON.stringify({ markets: { "binance:spot": { refreshing: false } } }) }]) {
    assert.equal(catalogWarmingUp(new ApiError({ ...issue, ...change }), "binance", "spot"), false);
  }
});

test("rule preview matches market, venue and symbol and does not turn the preview into an override", () => {
  const ref = { symbol: "LINKUSDT", exchange: "binance", marketType: "spot" };
  const row = { ...ref, priceTickSize: "0.0001", quantityStep: "0.0500", minQuantity: "0.5", quoteAsset: "USDT", contractMultiplier: "1" };
  const wrong = [{ ...row, symbol: "XLINKUSDT" }, { ...row, exchange: "okx" }, { ...row, marketType: "futures" }];
  const actual = catalogPreview({ symbols: [...wrong, row] }, ref);
  assert.deepEqual(actual, { priceTickSize: "0.0001", quantityPrecision: "2", quantityStep: "0.0500", minContract: "0.5",
    currency: "USDT", pointValue: "1" });
  for (const symbols of [wrong, [row, row], [{ ...row, priceTickSize: "0" }]]) {
    assert.equal(catalogPreview({ symbols }, ref), null);
  }
  const empty = emptyAdvancedInputs();
  assert.equal(withCatalogTick(empty, actual), empty);
  const manual = { ...empty, currency: "CNY" };
  assert.deepEqual(withCatalogTick(manual, actual), { ...manual, priceTickSize: "0.0001" });
  assert.equal(ruleCount(manual), 1);
  assert.equal(withCatalogTick({ ...manual, priceTickSize: ".5" }, actual).priceTickSize, ".5");
  assert.deepEqual(resetRules(manual), empty);
});

test("developer inputs survive restoration, submission and rule-only reset", async () => {
  const original = { ...emptyAdvancedInputs(), priceTickSize: ".01", hostInputs: '{"chartMetadata":{"timezone":"UTC"}}',
    libraries: '{"lib/1":"source"}' };
  const restored = restoreAdvancedInputs(JSON.parse(JSON.stringify(original)));
  assert.deepEqual(restored, original);
  assert.equal(developerChanges(restored), 2);
  assert.equal(accountChanges(defaultWorkbenchAccount()), 0);
  assert.equal(accountChanges({ ...defaultWorkbenchAccount(), participationEnabled: true }), 1);
  const frozen = await freezeAdvancedInputs(resetRules(restored), "pine",
    { start_time_ms: 0, end_time_ms: 100, exchange: "binance", market_type: "spot" });
  assert.deepEqual(frozen.host_inputs, { chartMetadata: { timezone: "UTC" } });
  assert.deepEqual(frozen.libraries, { "lib/1": "source" });
});

test("auto rules stay current, edits to frozen metadata or developer inputs require another run", () => {
  const config = { language: "pine" as const, parameters: {}, source: "test",
    context: { symbol: "COIN", timeframe: "1", metadata: null },
    host_inputs: { chartMetadata: null, symbolMetadata: {}, executionTimes: null } };
  const draft = emptyAdvancedInputs();
  assert.equal(advancedSettingsChanged(config, draft), false);
  assert.ok(advancedSettingsChanged(config, { ...draft, priceTickSize: "0.1" }));
  assert.ok(advancedSettingsChanged(config, { ...draft, libraries: '{"abc":"script"}' }));
  assert.ok(advancedSettingsChanged(config, { ...draft, hostInputs: '{"executionTimes":[12]}' }));
  assert.ok(advancedSettingsChanged(config, { ...draft, currencyRates: "{" }));
  assert.equal(advancedSettingsChanged({ ...config, context: { ...config.context,
    metadata: { priceTickSize: "0.1", pointValue: null, currency: "USD" } } },
  { ...draft, currency: "USD", priceTickSize: "0.1" }), false);
});

test("reset leaves arbitrary source untouched and keeps signal periods in the built-in example", () => {
  const source = smaSource({ ...defaultSma, capital: 100, fee: 1, size: 50, fast: 13, slow: 21 });
  const custom = source + "// manual";
  assert.equal(defaultConditions(readSma(custom), custom).source, custom);
  assert.deepEqual(readSma(defaultConditions(readSma(source), source).source), { ...defaultSma, fast: 13, slow: 21 });
});

test("both Pine forms and the Python editor express the same stored costs as percentages", () => {
  const host = { ...defaultExecutionDraft().hostSettings, slippage_bps: 1.2, taker_fee_bps: 3.5 };
  const frames = [
    <NativeParameterForm key="quick" host={host} sma={defaultSma} runDisabled={false} apply={() => undefined} />,
    <NativeBasics key="pine" host={host} sma={null} onChange={() => undefined} onInvalid={() => undefined}
      allowLoaded={false} range={null} disabled={false} loaded={null} />,
    <StrategyConditionsEditor key="python" marketType="spot" settings={{ rangeMode: "ALL_AVAILABLE", customRange: null,
      executionOverrides: { initialBalance: "10000", equityPercent: "10", leverage: "1", feeBps: "3.5", slippageBps: "1.2" } }}
      onChange={() => undefined} />,
  ];
  for (const frame of frames) {
    const html = renderToStaticMarkup(frame);
    assert.ok(html.includes(t("strategyPanel.fee")));
    assert.match(html, /value="0\.035"/);
    assert.match(html, /value="0\.012"/);
    assert.doesNotMatch(html, /name="leverage"/);
  }
  const handWritten = renderToStaticMarkup(<NativeBasics sma={null} host={null} onChange={() => undefined}
    onInvalid={() => undefined} allowLoaded={false} range={null} disabled={false} loaded={null} />);
  assert.doesNotMatch(handWritten, /<input/);
});
