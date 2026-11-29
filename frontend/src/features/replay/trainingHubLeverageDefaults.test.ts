import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  createTrainingRunDraft,
  defaultTrainingMaxLeverage,
  patchTrainingRunDraft,
} from "./trainingHubModel.js";
import { applyTrainingPreset } from "./trainingPresets.js";

const spotLaunch = {
  source: "LIVE_PAGE",
  exchange: "binance",
  market_type: "spot",
  symbol: "BTCUSDT",
  display_interval: "1m",
} as unknown as Parameters<typeof createTrainingRunDraft>[1];

test("spot training setups start at 1x and other markets at 3x", () => {
  assert.equal(defaultTrainingMaxLeverage("spot"), "1");
  assert.equal(defaultTrainingMaxLeverage("futures"), "3");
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
});

test("browser auto-setup switches the market through the same leverage rule", () => {
  // The web build's automatic setup moves a seeded futures draft to spot.
  const hub = readFileSync(new URL("./useTrainingHub.ts", import.meta.url), "utf8");
  assert.match(hub, /browserHost\(\) && this\.canPrepare\(this\.draft\)\) \{[\s\S]{0,80}this\.draft = patchTrainingRunDraft\(this\.draft, \{ exchange:/);
  const seeded = createTrainingRunDraft();
  assert.equal(patchTrainingRunDraft(seeded, { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" }).maxLeverage, "1");
});
