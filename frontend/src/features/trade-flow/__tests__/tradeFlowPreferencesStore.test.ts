import assert from "node:assert/strict";
import test from "node:test";
import { act } from "react";
import { mountMarketRuntime } from "../../../test/marketRuntimeProbe.js";
import {
  useTradeFlowPreferences,
  DEFAULT_TRADE_FLOW_PREFERENCES,
  loadTradeFlowPreferences,
} from "../tradeFlowPreferencesStore.js";

test("legacy TradeFlow workspace migrates both chart indicators", () => {
  const storage = {
    getItem: () => JSON.stringify({
      enabled: true,
      dockView: "profile",
      sideFilter: "buy",
      minNotional: 12_345,
      largeTradeNotional: 0,
    }),
    setItem() {},
  };
  const preferences = loadTradeFlowPreferences(storage);
  assert.equal(preferences.dockView, "profile");
  assert.deepEqual(preferences.indicators, {
    cvd: { added: true, visible: true },
    delta: { added: true, visible: true },
  });
  assert.equal(preferences.sideFilter, "buy");
  assert.equal(preferences.minNotional, DEFAULT_TRADE_FLOW_PREFERENCES.minNotional);
  assert.equal(preferences.largeTradeNotional, 0);
});

test("TradeFlow v2 keeps right rail and chart indicator selections independent", () => {
  const storage = {
    getItem: () => JSON.stringify({
      dockView: "order-book",
      indicators: {
        cvd: { added: true, visible: false },
        delta: { added: false, visible: true },
      },
      sideFilter: "all",
      minNotional: 0,
      largeTradeNotional: 100_000,
    }),
    setItem() {},
  };

  const preferences = loadTradeFlowPreferences(storage);
  assert.equal(preferences.dockView, "order-book");
  assert.deepEqual(preferences.indicators, {
    cvd: { added: true, visible: false },
    delta: { added: false, visible: false },
  });
});

test("two cells merge preference edits against the same live value", async t => {
  const saved = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  let raw: string | null = null;
  const storage = { getItem: () => raw, setItem: (_key: string, value: string) => { raw = value; } };
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage });
  t.after(() => {
    if (saved) Object.defineProperty(globalThis, "localStorage", saved);
    else Reflect.deleteProperty(globalThis, "localStorage");
  });
  const cells = await mountMarketRuntime(t, () => [useTradeFlowPreferences(), useTradeFlowPreferences()] as const);
  await act(async () => {
    cells.read()[0].actions.setSideFilter("sell");
    cells.read()[1].actions.setMinNotional(10000);
  });
  const expected = { ...DEFAULT_TRADE_FLOW_PREFERENCES, sideFilter: "sell", minNotional: 10000 };
  assert.deepEqual(loadTradeFlowPreferences(storage), expected);
  for (const cell of cells.read()) assert.deepEqual(cell.preferences, expected);
});
