import { useState } from "react";
import type { RunResult } from "../features/backtest/runResult/runResult.js";
import { RunResultTradeList } from "../features/backtest/runResult/RunResultViews.js";
import { NativeStrategyReport } from "../features/backtest/native/NativeStrategyReport.js";
import type { NativeRun } from "../features/backtest/native/nativeBacktestApi.js";
import { useReportNavigation } from "../features/backtest/runResult/useReportNavigation.js";

export function StrategyReportFixture({ result, id, width, height, refresh, onLocate }: {
  result: RunResult; id: string; width: number; height: number; refresh?: "pending" | "ready"; onLocate?: (time: number) => void;
}) {
  const [tab, navigate] = useState<"overview" | "trades">("overview");
  const run: NativeRun = {
    run_id: refresh ? id + "-live" : id, state: "COMPLETED", created_at_ms: 0, execution_mode: onLocate ? "CANDLESCOPE" : "NATIVE",
    runtime_identity: { engine: { package: "fixture", version: "test", code_sha256: "fixture" } },
    result: {
      account_authority: "test", fill_model: "test", report_hash: id, diagnostics: onLocate
        ? [{ reason: "SPOT_INSUFFICIENT_CASH", event_time_ms: 123456, intent: { side: "BUY", qty: "1" } }] : [], graphics: [], bars: [], raw_output: {},
      equity: result.equity.map(p => ({ time: p.time_ms / 1000, value: Number(p.equity) })),
      trades: [], orders: [],
    },
  };
  const nav = useReportNavigation(run.run_id, navigate, id);
  return <div className="native-strategy-panel native-strategy-docked" style={{ width, height }}>
    <div className="native-dock-scroll">
      <div className="native-dock-report" data-view={tab}>
        {tab === "overview"
          ? <NativeStrategyReport key={run.run_id} run={run} view="overview" navigation={nav} onLocate={onLocate}
            shared={refresh === "pending" ? undefined : result} />
          : <div className="chart-strategy-trade-report">
            <RunResultTradeList key={nav.slice ? "filtered" : "all"} result={result} locale="en" navigation={nav} onLocateTrade={() => undefined} />
          </div>}
      </div>
    </div>
  </div>;
}
