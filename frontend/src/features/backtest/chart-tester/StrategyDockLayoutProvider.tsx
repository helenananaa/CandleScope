import { useEffect, useMemo, useState, type ReactNode } from "react";
import { defaultDockLayout, loadDockLayout, saveDockLayout, type StrategyDockLayout } from "./strategyDockModel.js";
import { StrategyDockLayoutContext, type LayoutState } from "./useStrategyDockLayout.js";

/** Keyed by workspace. Only the dock geometry is shared across the cells' React portals. */
export function StrategyDockLayoutProvider({ workspaceId, activeCellId, open, children }: {
  workspaceId: string; activeCellId: string; open: boolean; children: ReactNode;
}) {
  const [layout, setLayout] = useState<StrategyDockLayout | null>(null);
  if (open && !layout) setLayout(loadDockLayout(workspaceId, activeCellId));
  const height = layout?.height;
  const collapsed = layout?.collapsed;
  useEffect(() => {
    if (height !== undefined && collapsed !== undefined) saveDockLayout(workspaceId, height, collapsed);
  }, [workspaceId, height, collapsed]);
  const value = useMemo<LayoutState>(() => [layout ?? defaultDockLayout, setLayout], [layout]);
  return <StrategyDockLayoutContext.Provider value={value}>{children}</StrategyDockLayoutContext.Provider>;
}
