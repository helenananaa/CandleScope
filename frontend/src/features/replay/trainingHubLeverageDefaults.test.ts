import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  createTrainingRunDraft,
  defaultTrainingMaxLeverage,
  patchTrainingRunDraft,
  withUntouchedLeverageDefault,
} from "./trainingHubModel.js";
import { applyTrainingPreset } from "./trainingPresets.js";

const spotLaunch = {
  source: "LIVE_PAGE",
  exchange: "binance",
  market_type: "spot",
  symbol: "BTCUSDT",
  display_interval: "1m",
} as unknown as Parameters<typeof createTrainingRunDraft>[1];

test("cash-market training setups start at 1x and derivatives at 3x", () => {
  for (const marketType of ["spot", "stock", "etf", "index", "forex", "commodity", " Spot "]) {
    assert.equal(defaultTrainingMaxLeverage(marketType), "1", marketType);
  }
  for (const marketType of ["futures", "swap", "swap.linear", "perpetual", "perpetual.linear", "option"]) {
    assert.equal(defaultTrainingMaxLeverage(marketType), "3", marketType);
  }
  const stockLaunch = { ...spotLaunch, exchange: "twelvedata", market_type: "stock", symbol: "AAPL:NASDAQ" } as typeof spotLaunch;
  assert.equal(createTrainingRunDraft(undefined, stockLaunch).maxLeverage, "1");
  assert.equal(createTrainingRunDraft().marketType, "futures");
  assert.equal(createTrainingRunDraft().maxLeverage, "3");
  assert.equal(createTrainingRunDraft(undefined, spotLaunch).maxLeverage, "1");
});

test("presets keep the market's default leverage", () => {
  const futures = createTrainingRunDraft();
  const spot = { ...futures, marketType: "spot", maxLeverage: "7" };
  for (const mode of ["practice", "challenge"] as const) {
    assert.equal(applyTrainingPreset(futures, mode).maxLeverage, "3");
    assert.equal(applyTrainingPreset(spot, mode).maxLeverage, "1");
  }
});

test("a market switch moves only an unedited default leverage", () => {
  const futures = createTrainingRunDraft();
  const spot = patchTrainingRunDraft(futures, { marketType: "spot" });
  assert.equal(spot.maxLeverage, "1");
  assert.equal(patchTrainingRunDraft(spot, { marketType: "futures" }).maxLeverage, "3");
  assert.equal(patchTrainingRunDraft(futures, { marketType: "spot", maxLeverage: "3" }).maxLeverage, "3");
  const edited = patchTrainingRunDraft(futures, { maxLeverage: "5" });
  assert.equal(patchTrainingRunDraft(edited, { marketType: "spot" }).maxLeverage, "5");
  assert.equal(patchTrainingRunDraft(spot, { symbol: "ETHUSDT" }).maxLeverage, "1");
  assert.equal(patchTrainingRunDraft(futures, { exchange: "twelvedata", marketType: "stock" }).maxLeverage, "1");
});

test("a leverage the user chose survives switching away and back", () => {
  const chosen = patchTrainingRunDraft(createTrainingRunDraft(), { maxLeverage: "1" });
  assert.equal(chosen.maxLeverageEdited, true);
  const spot = patchTrainingRunDraft(chosen, { marketType: "spot" });
  assert.equal(patchTrainingRunDraft(spot, { marketType: "futures" }).maxLeverage, "1");
  // A preset sets the market default again, which then follows market switches.
  const preset = applyTrainingPreset(spot, "practice");
  assert.equal(preset.maxLeverageEdited, false);
  assert.equal(patchTrainingRunDraft(preset, { marketType: "futures" }).maxLeverage, "3");
});

test("a leverage kept for a pending submission gives way on the next edit or when it finishes", () => {
  // readHubDraft keeps a pre-flag 3x spot draft at 3x while its submission is pending.
  const kept = { ...createTrainingRunDraft(undefined, spotLaunch), maxLeverage: "3", maxLeverageEdited: false };
  assert.equal(patchTrainingRunDraft(kept, { name: "edited" }).maxLeverage, "1");
  assert.equal(withUntouchedLeverageDefault(kept).maxLeverage, "1");
  const chosen = { ...kept, maxLeverageEdited: true };
  assert.equal(withUntouchedLeverageDefault(chosen), chosen);
  const hub = readFileSync(new URL("./useTrainingHub.ts", import.meta.url), "utf8");
  assert.match(hub, /this\.automaticSubmission = null;\s*\/\/[^\n]*\n\s*this\.draft = withUntouchedLeverageDefault\(draft\);\s*this\.persistDraft\(\);/);
});

test("browser auto-setup switches the market through the same leverage rule", () => {
  // The web build's automatic setup moves a seeded futures draft to spot.
  const hub = readFileSync(new URL("./useTrainingHub.ts", import.meta.url), "utf8");
  assert.match(hub, /browserHost\(\) && this\.canPrepare\(this\.draft\)\) \{[\s\S]{0,80}this\.draft = patchTrainingRunDraft\(this\.draft, \{ exchange:/);
  const seeded = createTrainingRunDraft();
  assert.equal(patchTrainingRunDraft(seeded, { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" }).maxLeverage, "1");
});
