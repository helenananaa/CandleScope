import { useState } from "react";
import type { PerformanceSide } from "./performanceModel.js";
import type { TradeRow } from "./tradeReviewModel.js";

export type ReportScreen = "overview" | "performance" | "diagnostics" | "replay";
export interface AnalysisSelection {
  side: PerformanceSide;
  chart: "monthly" | "distribution" | "drawdowns";
  month: number | null;
  amount: boolean;
  bin: number | null;
}
export interface TradeSlice {
  label: string;
  ids: ReadonlySet<string>;
  focus: string | null;
}

const defaults: AnalysisSelection = { side: "all", chart: "monthly", month: null, amount: false, bin: null };

interface ReportState {
  baseId: string | undefined;
  runId: string | undefined;
  screen: ReportScreen;
  slice: TradeSlice | null;
  selection: AnalysisSelection;
}

// The dock owns this state so switching to the trade table and back retains
// the exact view, even in the host panel where the overview unmounts.
export function useReportNavigation(runId: string | undefined, navigate: (tab: "overview" | "trades") => void, baseId = runId) {
  const initial: ReportState = { runId, baseId, screen: "overview", slice: null, selection: defaults };
  const [state, setState] = useState(initial);
  if (state.runId !== runId || state.baseId !== baseId) {
    // A native rebuild can shift every trade number when history is
    // prepended. Keep the analysis view but never reuse its old trade IDs.
    setState(baseId != null && state.baseId === baseId && (state.screen === "performance" || state.screen === "diagnostics")
      ? { ...initial, screen: state.screen, selection: state.selection } : initial);
  }
  const open = (screen: ReportScreen) => {
    setState(current => ({ ...current, screen, slice: null }));
    navigate("overview");
  };
  const inspect = (rows: readonly TradeRow[], label: string, focus = false) => {
    if (!rows.length) return;
    const slice = { label, ids: new Set(rows.map(row => row.trade.id)), focus: focus ? rows[0]!.trade.id : null };
    setState(current => ({ ...current, screen: "overview", slice }));
    navigate("trades");
  };
  return { ...state, inspect, open,
    leave: () => setState(current => ({ ...current, screen: "overview", slice: null })),
    update: (patch: Partial<AnalysisSelection>) => setState(current => ({
      ...current, selection: { ...current.selection, ...patch },
    })),
  };
}
export type ReportNavigation = ReturnType<typeof useReportNavigation>;
