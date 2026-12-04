import assert from "node:assert/strict";
import test from "node:test";
import type { ExternalProviderIdentity, StrategyRevisionRecord } from "../../backtest/backtestApi.js";
import { CN_A_SHARE_CALENDAR_ID } from "../../local-data/localTradingCalendars.js";
import { StrategyDataManager, type StrategyDataApi } from "../../market-data/manager/strategyDataManager.js";
import { setLocale } from "../../../i18n/index.js";
import { changedDecisions, decisionLabel, externalDecisions } from "../externalDecisions.js";
import { defaultExternalParameters } from "../externalModelDefaults.js";

const DAY = 86_400_000;

function step(cursor: number, kind: string, payload: Record<string, unknown>) {
  return { cursor, operation: "step", payload: { observation: { event_time_ms: cursor * DAY - 1 } }, reply: { decision: { kind, payload } } };
}

test("decisions come from the calls that gave one, and only changes are listed", () => {
  setLocale("en");
  const decisions = externalDecisions([
    { cursor: 1, operation: "prepare", payload: {}, reply: {} },
    { cursor: 2, operation: "warmup", payload: { observation: { event_time_ms: 2 * DAY - 1 } }, reply: { model_state: {} } },
    step(3, "TARGET_POSITION", { targetExposure: "0" }),
    step(4, "TARGET_POSITION", { targetExposure: "100", reasonCode: "ENTER" }),
    step(5, "TARGET_POSITION", { targetExposure: "100", reasonCode: "HOLD" }),
    step(6, "TARGET_POSITION", { targetExposure: "0", reasonCode: "EXIT" }),
    { cursor: 7, operation: "step", payload: { observation: { event_time_ms: 7 * DAY - 1 } }, reply: { error_code: "PROVIDER_TIMEOUT" } },
    { cursor: 8, operation: "step", payload: { observation: { event_time_ms: 8 * DAY - 1 } }, reply: null },
  ]);
  assert.deepEqual(decisions.map(decisionLabel), ["Position 0", "Position 100", "Position 100", "Position 0"]);
  assert.deepEqual(changedDecisions(decisions).map((row) => [row.cursor, row.timeMs, row.reason]),
    [[3, 3 * DAY - 1, ""], [4, 4 * DAY - 1, "ENTER"], [6, 6 * DAY - 1, "EXIT"]]);
});

test("signals and orders are read too", () => {
  setLocale("en");
  assert.deepEqual(externalDecisions([
    step(1, "SIGNAL", { direction: "LONG", score: "0.7" }),
    step(2, "SIGNAL", { direction: "FLAT" }),
    step(3, "ORDER_INTENT", { side: "BUY", type: "LIMIT", qty: "100", limit_price: "9.5" }),
    step(4, "ORDER_INTENT", { intents: [{ side: "SELL", type: "MARKET", qty: "1" }, { side: "BUY", type: "MARKET", qty: "2" }] }),
  ]).map(decisionLabel), ["Long", "Exit", "BUY 100 LIMIT 9.5", "SELL 1 MARKET; BUY 2 MARKET"]);
});

test("an order placed again is listed again", () => {
  const order = { side: "BUY", type: "LIMIT", qty: "100", limit_price: "9.5" };
  const decisions = externalDecisions([step(1, "ORDER_INTENT", order), step(2, "ORDER_INTENT", order),
    step(3, "ORDER_INTENT", { ...order, tif: "IOC", reduce_only: true, oco_group: "exit" })]);
  assert.deepEqual(changedDecisions(decisions).map(decisionLabel),
    ["BUY 100 LIMIT 9.5", "BUY 100 LIMIT 9.5", "BUY 100 LIMIT 9.5 IOC reduce_only oco:exit"]);
});

test("recorded calls are read page by page, up to the limit, and then from where that stopped", async () => {
  const asked: number[] = [];
  const manager = new StrategyDataManager({ externalProviders: {
    async trace(_runId: string, after: number) {
      asked.push(after);
      return { items: [{ cursor: after + 1 }, { cursor: after + 2 }], next_after: after + 2, has_more: after < 4 };
    },
  } } as unknown as StrategyDataApi);
  const all = await manager.loadExternalCalls("bt_1");
  assert.deepEqual([all.items.length, all.more, asked], [6, false, [0, 2, 4]]);
  const first = await manager.loadExternalCalls("bt_1", 0, 3);
  assert.deepEqual([first.items.map((row) => row.cursor), first.after, first.more], [[1, 2, 3, 4], 4, true]);
  const rest = await manager.loadExternalCalls("bt_1", first.after, 3);
  assert.deepEqual([rest.items.map((row) => row.cursor), rest.more], [[5, 6], false]);
});

test("the example model starts with whole lots on A-shares, and other models with nothing", () => {
  const model = (provider_id: string, provider_revision = "2"): Pick<StrategyRevisionRecord, "external_provider"> =>
    ({ external_provider: { provider_id, provider_revision } as ExternalProviderIdentity });
  const aShare = { calendar_id: CN_A_SHARE_CALENDAR_ID, symbol: "000001.SZ" };
  assert.equal(defaultExternalParameters(model("example.rolling_mean"), aShare), '{"quantity": "200"}');
  assert.equal(defaultExternalParameters(model("example.rolling_mean"), { ...aShare, symbol: "688001.SH" }), '{"quantity": "200"}');
  assert.equal(defaultExternalParameters(model("example.rolling_mean", "1"), aShare), "{}", "the first revision takes at most 1");
  assert.equal(defaultExternalParameters(model("example.rolling_mean"), { symbol: "BTCUSDT" }), "{}");
  assert.equal(defaultExternalParameters(model("my.model"), aShare), "{}");
  assert.equal(defaultExternalParameters(undefined, aShare), "{}");
});
