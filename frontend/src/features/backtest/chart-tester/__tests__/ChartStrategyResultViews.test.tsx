import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { hostOverview } from "../hostOverview.js";
import ChartStrategyTesterPanel from "../ChartStrategyTesterPanel.js";
import { StrategyDraftStore, createMemoryStrategyDraftAdapter } from "../StrategyDraftStore.js";
import { createChartStrategyTesterState } from "../chartStrategyTesterState.js";
import { t } from "../../../../i18n/index.js";
import type { RecentRunCompareV1, TradeExplanationV1 } from "../../backtestTypes.js";
import type { ChartStrategyResultBundle } from "../chartStrategyResultCache.js";
import {
  ChartStrategyResultContextBar,
  ChartStrategyResultOverview,
  TradeExplanationPopover,
  ChartStrategyTradeList,
} from "../ChartStrategyResultViews.js";

test("the chart dock shares a curve but respects host account metrics and time units", () => {
  const { report, chart } = structuredClone(result);
  report.equity_curve = [{ event_time_ms: 10000, equity: "100" }, { event_time_ms: 20000, equity: "110" }];
  chart.bars = [10, 20].map(time => ({ time, open: time, high: time, low: time, close: time, volume: 100 }));
  report.metrics = { ...report.metrics, realized_net_pnl: "6.75", trade_count: 3, winning_trade_count: 2, win_rate: "0.6667" };
  const metric = (value: string | null = null) => ({ value, reason: null });
  report.performance = {
    metrics_version: "v2", metrics_hash: "test", returns: {}, risk: { max_drawdown: metric("0.18") },
    trading: { trade_count: 3, win_rate: metric("0.6667"), profit_factor: metric("1.4"), expectancy: metric(), average_mae: metric(), average_mfe: metric() },
    execution: { fees: metric("0.6"), funding: metric(), slippage: metric(), turnover: metric(), exposure_time: metric(),
      rejected_order_count: 0, partial_order_count: 0, unfilled_order_count: 0 },
    quality: {}, reconciliation: { passed: true, checks: {} }, equity_daily: [], drawdown_daily: [], monthly_returns: [],
  };
  const data = hostOverview(report, chart)!;
  assert.equal(data.equityChange, 10);
  assert.equal(data.netProfit, 6.75);
  assert.equal(data.closedCount, 3);
  assert.equal(data.maxDrawdownPercent, 18);
  assert.equal(data.profitFactor, 1.4);
  assert.deepEqual(data.benchmark, [{ time: 10, value: 0 }, { time: 20, value: 100 }]);
  const html = renderToStaticMarkup(<ChartStrategyResultOverview result={{ ...result, chart, report }} docked stale={false} onOpenTrades={() => undefined} />);
  assert.match(html, /native-report-front/);
  assert.match(html, /18%/);
  assert.doesNotMatch(html, /chart-strategy-result-metrics|NaN/);
});

const result: ChartStrategyResultBundle = {
  cacheKey: "bt_result_12345678|sha256:report|sha256:chart",
  run: {
    run_id: "bt_result_12345678",
    state: "COMPLETED",
    fidelity_mode: "BAR_APPROX",
    source_event_kind: "BAR",
    config_hash: "sha256:config",
  },
  config: {
    start_time_ms: 1_700_000_000_000,
    end_time_ms: 1_700_003_600_000,
    chart_range_mode: "ALL_AVAILABLE",
    fee_source: "BINANCE_SPOT_V1",
    taker_fee_bps: "10",
    maker_fee_bps: "10",
    slippage_bps: "2",
  },
  reportHash: "sha256:report",
  chartHash: "sha256:chart",
  report: {
    schemaVersion: "1",
    runId: "bt_result_12345678",
    fidelity_mode: "BAR_APPROX",
    source_event_kind: "BAR",
    report_label: "快速估算",
    hashes: { report: "sha256:report" },
    metrics: {
      fill_count: 0,
      ambiguity_count: 0,
      rejected_order_count: 0,
      trade_count: 0,
      winning_trade_count: 0,
      win_rate: "0%",
      realized_net_pnl: "0",
    },
    credibility: {
      level: "LOCAL_RESEARCH",
      sample_role: "IN_SAMPLE",
      profit_guarantee: false,
      open_positions_excluded_from_trade_metrics: true,
    },
    unmodeled: [],
    suitable_for: [],
    not_suitable_for: [],
    fills: [],
    trades: [],
  },
  chart: {
    run_id: "bt_result_12345678",
    chart_hash: "sha256:chart",
    symbol: "BTCUSDT",
    interval: "1m",
    bars: [],
    fills: [],
    equity_curve: [],
    truncated: false,
  },
};

function explanation(): TradeExplanationV1 {
  const fixture = JSON.parse(readFileSync(resolve(
    process.cwd(),
    "../backend/tests/fixtures/backtest/trade_explanation_v1_jcs.json",
  ), "utf8")) as { payload: TradeExplanationV1 };
  return fixture.payload;
}

test("rejected orders show funding reasons in summary and empty trade list", () => {
  const rejected = structuredClone(result);
  rejected.report.metrics.rejected_order_count = 3;
  rejected.report.rejected_orders = [{ reason: "SPOT_INSUFFICIENT_CASH" }, { reason: "SPOT_INSUFFICIENT_BASE" }, { reason: "OTHER" }];
  const summary = renderToStaticMarkup(<ChartStrategyResultOverview result={rejected} stale={false} onOpenTrades={() => {}} />);
  const empty = renderToStaticMarkup(<ChartStrategyTradeList result={rejected} locale="en-US" onLocateTrade={() => {}} />);
  for (const html of [summary, empty]) {
    assert.match(html, /chart-strategy-rejections/);
    assert.match(html, /3/);
    assert.doesNotMatch(html, /SPOT_INSUFFICIENT/);
  }
  const normal = renderToStaticMarkup(<ChartStrategyTradeList result={result} locale="en-US" onLocateTrade={() => {}} />);
  assert.doesNotMatch(normal, /chart-strategy-rejections/);
});

test("A-share runs name their market rules and explain lot refusals (ADR-DATA-002 D2h)", () => {
  const aShare = structuredClone(result);
  aShare.config = { ...aShare.config, market_rules: "CN_A_SHARE_V1" };
  aShare.report.metrics.rejected_order_count = 3;
  // A step mismatch, and a STAR order below the 200-share minimum.
  aShare.report.rejected_orders = [{ reason: "ORDER_REJECTED_RULES", reason_code: "QTY_STEP_MISMATCH" }, { reason: "MIN_QTY" },
    { reason: "ORDER_REJECTED_RISK", reason_code: "SIZING_BELOW_QUANTITY_STEP" }];
  const context = renderToStaticMarkup(<ChartStrategyResultContextBar result={aShare} locale="en-US" stale={false} />);
  assert.match(context, /data-testid="chart-strategy-market-rules"/);
  assert.match(context, /100/);
  const overview = renderToStaticMarkup(<ChartStrategyResultOverview result={aShare} stale={false} onOpenTrades={() => {}} />);
  assert.match(overview, /其中 3 笔不是整手/);
  const plain = renderToStaticMarkup(<ChartStrategyResultContextBar result={result} locale="en-US" stale={false} />);
  assert.doesNotMatch(plain, /chart-strategy-market-rules/);
  // Other runs refuse quantity steps too, but those are not share lots.
  const stepped = structuredClone(aShare);
  stepped.config = { ...stepped.config, market_rules: undefined };
  const steppedOverview = renderToStaticMarkup(<ChartStrategyResultOverview result={stepped} stale={false} onOpenTrades={() => {}} />);
  assert.doesNotMatch(steppedOverview, /不是整手/);
});

test("the overview lists the stock's suspensions in the run range", () => {
  const suspended = structuredClone(result);
  suspended.report.data_quality = {
    suspensions: [
      { first_session_ms: Date.UTC(2006, 1, 24), last_session_ms: Date.UTC(2006, 3, 17), sessions: 36 },
      { first_session_ms: Date.UTC(2006, 5, 1), last_session_ms: Date.UTC(2006, 5, 1), sessions: 1 },
    ],
  };
  const html = renderToStaticMarkup(<ChartStrategyResultOverview result={suspended} stale={false} onOpenTrades={() => {}} />);
  assert.match(html, /chart-strategy-suspensions/);
  assert.match(html, /2006-02-24 – 2006-04-17, 2006-06-01/);
  assert.match(html, /37/);
  const normal = renderToStaticMarkup(<ChartStrategyResultOverview result={result} stale={false} onOpenTrades={() => {}} />);
  assert.doesNotMatch(normal, /chart-strategy-suspensions/);
});

function comparison(directComparisonAllowed: boolean): RecentRunCompareV1 {
  return {
    schema: "RUN_COMPARE_RECENT_V1",
    currentRunId: result.run.run_id,
    baselineRunId: "bt_baseline_12345678",
    comparison: {
      schema: "RUN_COMPARE_V3",
      directComparisonAllowed,
      incompatibleFields: directComparisonAllowed ? [] : ["fidelity_mode"],
      comparisonContext: { leftHash: "sha256:left", rightHash: directComparisonAllowed ? "sha256:left" : "sha256:right" },
      precisionExplanation: null,
      parameterDiff: {},
      tradeDiff: {
        netPnl: { left: "10", right: "12", delta: "2" },
        maxDrawdown: { left: "-4", right: "-3", delta: "1" },
        tradeCount: { left: 3, right: 4, delta: "1" },
      },
      costDiff: {},
      fingerprintDiff: {
        version: "TRADE_FINGERPRINT_V2",
        available: directComparisonAllowed,
        addedCount: directComparisonAllowed ? 2 : null,
        removedCount: directComparisonAllowed ? 1 : null,
        unchangedCount: directComparisonAllowed ? 2 : null,
        added: [],
        removed: [],
      },
      left: { runId: "bt_baseline_12345678", hashes: {}, equity: [], equityDaily: [], drawdownDaily: [], metrics: {} },
      right: { runId: result.run.run_id, hashes: {}, equity: [], equityDaily: [], drawdownDaily: [], metrics: {} },
    },
  };
}

test("result context is completed-Run authoritative and never claims all history", () => {
  const html = renderToStaticMarkup(
    <ChartStrategyResultContextBar result={result} locale="zh-CN" stale={false} />,
  );
  assert.match(html, /BTCUSDT · 1m/);
  assert.match(html, /全部本地可用数据/);
  assert.doesNotMatch(html, /全部历史/);
  assert.match(html, /BINANCE_SPOT_V1/);
  assert.match(html, /strategy\.html\?mode=precise&amp;run=bt_result_12345678/);
  assert.match(html, /data-result-cache-key="bt_result_12345678\|sha256:report\|sha256:chart"/);
});

test("stale and zero-trade result states remain explicit and explainable", () => {
  const context = renderToStaticMarkup(
    <ChartStrategyResultContextBar result={result} locale="zh-CN" stale />,
  );
  const overview = renderToStaticMarkup(
    <ChartStrategyResultOverview result={result} stale onOpenTrades={() => undefined} />,
  );
  assert.match(context, /结果已过期/);
  assert.match(overview, /需要重新运行/);
  assert.match(overview, /本次运行没有形成完整交易/);
  assert.match(overview, /这不是加载失败/);
});

test("trade explanation renders bounded decision-time and Host evidence", () => {
  const evidence = explanation();
  const html = renderToStaticMarkup(
    <TradeExplanationPopover
      selection={{ id: "fill-1", title: "Trade trade-1", items: [{ label: "Entry", explanation: evidence }] }}
      onClose={() => undefined}
    />,
  );
  assert.match(html, /data-testid="trade-explanation-popover"/);
  assert.match(html, /COMPLETE/);
  assert.match(html, /fast &gt; slow/);
  // The execution state is named, not shown as its code.
  assert.match(html, /已成交/);
  assert.doesNotMatch(html, /FILLED/);
  assert.match(html, new RegExp(evidence.evidenceHash));
});

test("ordinary overview exposes directional deltas only for exact compatible Runs", () => {
  const compatible = renderToStaticMarkup(
    <ChartStrategyResultOverview
      result={result}
      stale={false}
      comparison={comparison(true)}
      onOpenTrades={() => undefined}
    />,
  );
  assert.match(compatible, /data-testid="chart-strategy-run-comparison"/);
  assert.match(compatible, /\+2 \/ −1/);
  assert.match(compatible, /strategy\.html\?mode=precise&amp;run=bt_result_12345678&amp;compare=bt_baseline_12345678/);

  const incompatible = renderToStaticMarkup(
    <ChartStrategyResultOverview
      result={result}
      stale={false}
      comparison={comparison(false)}
      onOpenTrades={() => undefined}
    />,
  );
  assert.match(incompatible, /运行条件不一致，不显示方向性结论/);
  assert.doesNotMatch(incompatible, /chart-strategy-run-comparison-grid/);
  assert.doesNotMatch(incompatible, /新增 2/);
});

test("drawdown card explains absent reports, insufficient samples and genuine zero", () => {
  const render = (risk?: Record<string, unknown>) => {
    const copy = structuredClone(result);
    if (risk) copy.report.performance = { risk } as NonNullable<typeof copy.report.performance>;
    return renderToStaticMarkup(<ChartStrategyResultOverview result={copy} stale={false} onOpenTrades={() => undefined} />);
  };
  assert.match(render(), /报告未提供该指标/);
  assert.match(render({ max_drawdown: { value: null, reason: "INSUFFICIENT_EQUITY_SAMPLES" } }), /权益采样不足，无法统计/);
  assert.match(render({ max_drawdown: { value: null, reason: "UNSUPPORTED" } }), /报告标记该指标不可用/);
  const zero = render({ max_drawdown: { value: "0", reason: null } });
  assert.match(zero, /按报告权益采样统计/);
  assert.match(zero, /0\.00%/);
});


test("integrated overview preserves raw signed values, localized report labels and zero-trade win rates", () => {
  const copy = structuredClone(result);
  copy.report.report_label = "APPROXIMATE";
  copy.report.metrics.realized_net_pnl = "-1234.5678";
  copy.report.metrics.win_rate = "0.5";
  const render = () => renderToStaticMarkup(<ChartStrategyResultOverview result={copy} stale={false} onOpenTrades={() => undefined} />);
  const zero = render();
  assert.match(zero, /title="-1234.5678" class="negative">-1,234.57 USDT/);
  assert.doesNotMatch(zero, /APPROXIMATE|>50%<\/strong>/);
  copy.report.metrics.trade_count = 2;
  assert.match(render(), />50%<\/strong>/);
});

test("trade prices use the bars' precision, sides are translated and only profit cards are signed", () => {
  const copy = structuredClone(result);
  copy.chart.bars = [{ time: 1_700_000_000, open: 9.23, high: 9.3, low: 9.1, close: 9.25, volume: 1 }];
  copy.report.metrics.trade_count = 1;
  copy.report.metrics.win_rate = "1";
  copy.report.metrics.realized_net_pnl = "5630.87";
  copy.report.trades = [{ trade_id: "trade-1", side: "LONG", entry_time_ms: 1_700_000_000_000, exit_time_ms: 1_700_003_000_000,
    entry_price: "9.230923", exit_price: "10.648935", net_pnl: "5630.87", fees: "41.18" }];
  const overview = renderToStaticMarkup(<ChartStrategyResultOverview result={copy} stale={false} onOpenTrades={() => undefined} />);
  assert.ok(overview.includes(t("chartTester.result.latestTrade", { side: t("report.long"), price: "10.65" })));
  assert.doesNotMatch(overview, /LONG/);
  assert.match(overview, /title="5630.87" class="positive">/);
  assert.match(overview, /<strong title="1">1<\/strong>/);
  assert.doesNotMatch(overview, /class="positive">100/);
  const list = renderToStaticMarkup(<ChartStrategyTradeList result={copy} locale="en-US" onLocateTrade={() => {}} />);
  assert.match(list, />9\.23<small>/);
  assert.match(list, />10\.65<small>/);
  assert.ok(list.includes(`<span>${t("report.long")}</span>`));
  // Without bars the price keeps its digits rather than guessing a precision.
  const bare = renderToStaticMarkup(<ChartStrategyTradeList result={{ ...copy, chart: { ...copy.chart, bars: [] } }} locale="en-US" onLocateTrade={() => {}} />);
  assert.match(bare, />9\.230923<small>/);
});

test("an old host trade can only be located on its own chart market and interval", () => {
  const completed = structuredClone(result);
  Object.assign(completed.config, { symbol: "BTCUSDT", interval: "1m", exchange: "binance", market_type: "spot" });
  completed.report.trades = [{ trade_id: "trade-1", side: "LONG", entry_time_ms: 1_700_000_000_000,
    exit_time_ms: 1_700_003_000_000, entry_price: "9", exit_price: "10", net_pnl: "1", fees: "0" }];
  const render = (symbol: string, interval = "1m", marketType = "spot") => renderToStaticMarkup(
    <ChartStrategyTesterPanel cellScope="fixture" session={{ exchange: "binance", marketType, symbol, interval }}
      attachment={{ schemaVersion: 1, strategyDraftId: "draft-original", strategyRevisionId: null, displayName: "A",
        language: "python", parameters: {}, rangeMode: "ALL_AVAILABLE", customRange: null, fidelityPreference: "FAST",
        quickPresetId: "CRYPTO_SPOT_STANDARD_V1", autoRun: false }}
      draftStore={new StrategyDraftStore(createMemoryStrategyDraftAdapter())}
      runState={createChartStrategyTesterState(null, "fixture")} resolution={null} result={completed}
      sourceDiagnostics={[]} pendingDataDraftRevision={null} onAttachmentChange={() => undefined}
      onEntryStateChange={() => undefined} onRunRequest={() => undefined} onPrepareData={() => undefined}
      onStopObserving={() => undefined} onResumeObserving={() => undefined} onSourceDirty={() => undefined}
      onClose={() => undefined} />);
  assert.match(render("BTCUSDT"), /chart-strategy-trade-row/);
  assert.doesNotMatch(render("ETHUSDT"), /chart-strategy-trade-row/);
  assert.doesNotMatch(render("BTCUSDT", "5m"), /chart-strategy-trade-row/);
  assert.doesNotMatch(render("BTCUSDT", "1m", "futures"), /chart-strategy-trade-row/);
});
