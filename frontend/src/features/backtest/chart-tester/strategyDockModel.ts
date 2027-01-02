export interface StrategyDockLayout {
  height: number | null;
  collapsed: boolean;
  maximized: boolean;
}

export const defaultDockLayout: StrategyDockLayout = { height: null, collapsed: false, maximized: false };

function workspaceKey(workspaceId: string) {
  return `candlescope.strategy-dock.v2.${workspaceId}`;
}

/** On first open, inherit only the active chart's old dock. Leave its other preferences intact. */
export function loadDockLayout(workspaceId: string, cellId: string): StrategyDockLayout {
  try {
    const raw = localStorage.getItem(workspaceKey(workspaceId))
      ?? localStorage.getItem(`candlescope.strategy-dock.v1.${workspaceId}\u0000${cellId}`);
    const parsed: unknown = JSON.parse(raw ?? "null");
    if (!parsed || typeof parsed !== "object") return defaultDockLayout;
    const value = parsed as Record<string, unknown>;
    return {
      height: typeof value.height === "number" && Number.isFinite(value.height) ? value.height : null,
      collapsed: value.collapsed === true,
      maximized: false,
    };
  } catch { return defaultDockLayout; }
}

export function saveDockLayout(workspaceId: string, height: number | null, collapsed: boolean) {
  try {
    localStorage.setItem(workspaceKey(workspaceId), JSON.stringify({ height, collapsed }));
  } catch { /* The live workspace layout still works without storage. */ }
}

export function strategyDockHeight(requested: number, available: number, maximized = false): number {
  const space = Math.max(36, Number.isFinite(available) ? available : 600);
  if (maximized) return space;
  const maximum = Math.max(36, space - Math.min(240, space * 0.55));
  const minimum = Math.min(260, maximum);
  return Math.round(Math.max(minimum, Math.min(maximum, Number.isFinite(requested) ? requested : 280)));
}
