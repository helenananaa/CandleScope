import { createContext, useContext, useState } from "react";
import { defaultDockLayout, type StrategyDockLayout } from "./strategyDockModel.js";

export type LayoutState = readonly [StrategyDockLayout, (next: StrategyDockLayout) => void];
export const StrategyDockLayoutContext = createContext<LayoutState | null>(null);

export function useStrategyDockLayout(): LayoutState {
  const shared = useContext(StrategyDockLayoutContext);
  const standalone = useState(defaultDockLayout);
  return shared ?? standalone;
}
