import assert from "node:assert/strict";
import test from "node:test";
import {
  contractStudyDormancy,
  editSelectedStudies,
  MARKET_PANE_IDS,
  selectedPreference,
  type SelectedMarketStudy,
} from "../marketStudySettings.js";
import { capturePaneArrangement } from "../../../components/singleChartPaneLayout.js";
import { parseLibrary, templateLayout } from "../indicatorLibrary.js";

test("re-saving on spot preserves known dormant positions and relative heights without restoring removals", () => {
  const live = { order: ["main", "trade-flow-delta"], heights: [400, 200] };
  const saved = {
    order: ["main", "advanced-funding", "trade-flow-delta", "separate-study-lsr", "removed"],
    heights: [210, 65, 90, 85, 100],
  };
  const captured = capturePaneArrangement(live, saved);
  const entries = [{ id: "study-lsr", engine: "LSR", visible: true, params: {} }];
  assert.deepEqual(templateLayout(captured, entries, [
    { id: "market:funding-rate", visible: true },
    { id: "trade-flow:delta", visible: true },
  ]), {
    order: ["main", "advanced-funding", "trade-flow-delta", "separate-study-lsr"],
    heights: [400, 130, 200, 170],
  });
  assert.deepEqual(live.heights, [400, 200]);
  assert.equal(capturePaneArrangement(live, null), live);
});

test("dormancy follows each instrument's supported histories rather than hiding a saved selection", () => {
  const live = { supported: true, history: true, reason: null };
  const support = { funding_rate: live, open_interest: live };
  assert.deepEqual(Object.keys(contractStudyDormancy("binance", "spot", false, support, true)).sort(), [
    "FUNDING_HEAT",
    "LSR",
    "OI_DELTA",
  ]);
  assert.deepEqual(contractStudyDormancy("binance", "futures", false, support, true), {});
  assert.deepEqual(Object.keys(contractStudyDormancy("okx", "swap", false, support, true)), ["LSR"]);
  assert.ok(
    contractStudyDormancy(
      "binance",
      "futures",
      false,
      { ...support, open_interest: { ...live, history: false } },
      false,
    ).OI_DELTA,
  );
  assert.ok(contractStudyDormancy("binance", "futures", true, support, false).FUNDING_HEAT);
  assert.equal(
    contractStudyDormancy(
      "okx",
      "swap",
      false,
      { ...support, funding_rate: { supported: false, reason: "Unsupported" } },
      false,
    ).FUNDING_HEAT,
    "Unsupported",
  );
  const id = "market:funding-rate";
  const added = editSelectedStudies([], { kind: "add", id });
  const hidden = editSelectedStudies(added, { kind: "toggle", id });
  assert.deepEqual(selectedPreference(hidden, id), { added: true, visible: false });
  assert.deepEqual(editSelectedStudies(hidden, { kind: "add", id }), hidden);
  assert.deepEqual(editSelectedStudies(hidden, { kind: "remove", id }), []);
});

test("market-only templates keep dormant and hidden intent, validate ids, and restore only relevant panes", () => {
  const marketStudies = Object.keys(MARKET_PANE_IDS).map((id, i) => ({
    id,
    visible: i !== 1,
  })) as SelectedMarketStudy[];
  const layout = templateLayout(
    {
      order: [
        "advanced-open-interest",
        "trade-flow-cvd",
        "main",
        "advanced-funding",
        "trade-flow-delta",
        "other",
        "advanced-liquidations",
      ],
      heights: [150, 90, 440, 110, 135, 81, 91],
    },
    [],
    marketStudies,
  );
  assert.deepEqual(layout, {
    order: ["trade-flow-cvd", "main", "advanced-funding", "trade-flow-delta", "advanced-liquidations"],
    heights: [90, 440, 110, 135, 91],
  });
  const market = { name: "M", entries: [], marketStudies, layout };
  const legacy = {
    name: "legacy",
    entries: [{ id: "ema", engine: "EMA", params: { period: 20 }, visible: true }],
    layout: null,
  };
  const templates = parseLibrary(
    JSON.stringify({
      templates: [
        market,
        legacy,
        { ...market, marketStudies: [] },
        { ...market, marketStudies: [marketStudies[0], marketStudies[0]] },
        { ...market, marketStudies: [{ id: "not-a-market-study", visible: true }] },
        { ...market, marketStudies: [{ id: "market:funding-rate", visible: 1 }] },
      ],
    }),
  ).templates;
  assert.equal(templates[1]?.marketStudies, undefined);
  assert.deepEqual(templates, [market, legacy]);
});
