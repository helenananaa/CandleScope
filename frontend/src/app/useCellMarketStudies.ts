import { useCallback, useEffect, useMemo, useState } from "react";
import type { ChartCellState } from "../features/chart-workspace/chartWorkspaceTypes.js";
import type {
  MarketStudyControl,
  MarketStudyEdit,
  SelectedMarketStudy,
} from "../features/indicators/marketStudySettings.js";
import { marketMetricSelectionStore } from "../features/advanced-market-data/marketMetricSelectionStore.js";
import { loadTradeFlowPreferences } from "../features/trade-flow/tradeFlowPreferencesStore.js";
import { TRADE_FLOW_INDICATOR_DEFINITIONS } from "../features/trade-flow/tradeFlowTypes.js";

export function readLegacyMarketStudies(): SelectedMarketStudy[] {
  const metrics = marketMetricSelectionStore.getSnapshot();
  const flow = loadTradeFlowPreferences().indicators;
  return [
    ...metrics.filter((item) => item.added).map(({ id, visible }) => ({ id, visible })),
    ...TRADE_FLOW_INDICATOR_DEFINITIONS.flatMap(({ id, key }) =>
      flow[key].added ? [{ id, visible: flow[key].visible }] : [],
    ),
  ];
}

export function useCellMarketStudies(
  cell: ChartCellState,
  onChange: (id: ChartCellState["id"], edit: MarketStudyEdit) => void,
): MarketStudyControl {
  const [legacy] = useState(readLegacyMarketStudies);
  const edit = useCallback((action: MarketStudyEdit) => onChange(cell.id, action), [cell.id, onChange]);
  useEffect(() => {
    if (cell.marketStudies === undefined && legacy.length) edit({ kind: "initialize", items: legacy });
  }, [cell.marketStudies, edit, legacy]);
  const items = cell.marketStudies ?? legacy;
  return useMemo(() => ({ items, edit }), [items, edit]);
}
