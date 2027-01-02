import { useLayoutEffect, useMemo, useSyncExternalStore } from "react";
import type { Presentation } from "./presentationCatalog.js";
import { getStrategyStorage, type StrategyStorage } from "../../shared/strategyStorage.js";
import { readViewOptions, writeViewOptions } from "./studyViewPreferences.js";

export const MAX_OPEN = 8;
type Stored = { scope: string; keys: string[] };
function read(storage: StrategyStorage | null): Stored[] {
  return readViewOptions(storage, "panels").filter((r): r is Stored =>
    Object.keys(r).length === 2 && typeof r.scope === "string" && r.scope.length <= 512 && Array.isArray(r.keys)
    && r.keys.length <= MAX_OPEN && r.keys.every((key: unknown) => typeof key === "string" && /^sha256:[0-9a-f]{64}$/.test(key)));
}

export function presentationPreferences(scope: string, storage = getStrategyStorage()) {
  // Persist only inert view references. An approved archive, identity token,
  // live fetch or auto-refresh decision never comes from saved settings.
  let state = { keys: new Set(read(storage).find(r => r.scope === scope)?.keys ?? []), armed: new Set<string>() };
  const listeners = new Set<() => void>();
  return {
    snapshot: () => state,
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    reconcile(views: Presentation[]) {
      // A hidden chart, unavailable catalog or replaced provider ends this
      // session's fetch. Restoring the view alone must not spend quota.
      if (!state.armed.size) return;
      const live = new Set(views.flatMap(v => v.view === "heatmap" ? [heatKey(v)] : []));
      const armed = new Set([...state.armed].filter(k => live.has(k)));
      if (armed.size === state.armed.size) return;
      state = { ...state, armed };
      listeners.forEach(notify => notify());
    },
    set(view: Presentation, open: boolean, current: Presentation[]) {
      const active = new Set(current.map(item => item.viewKey));
      const keys = new Set([...state.keys].filter(key => active.has(key)));
      const armed = new Set(state.armed);
      if (open) {
        if (!keys.has(view.viewKey) && keys.size >= MAX_OPEN) return;
        keys.add(view.viewKey);
        if (view.view === "heatmap") armed.add(heatKey(view));
      } else {
        keys.delete(view.viewKey);
        if (view.view === "heatmap") armed.delete(heatKey(view));
      }
      state = { keys, armed };
      const records = read(storage).filter(row => row.scope !== scope);
      if (keys.size) records.push({ scope, keys: [...keys] });
      writeViewOptions(storage, "panels", records);
      listeners.forEach(notify => notify());
    },
  };
}

export const heatKey = (item: Extract<Presentation, { view: "heatmap" }>) =>
  [item.viewKey, item.source.instanceId, item.source.credentialRevision].join("/");

export function usePresentationPreferences(scope: string, views: Presentation[]) {
  const prefs = useMemo(() => presentationPreferences(scope), [scope]);
  useLayoutEffect(() => prefs.reconcile(views), [prefs, views]);
  return { ...useSyncExternalStore(prefs.subscribe, prefs.snapshot, prefs.snapshot), set: prefs.set };
}
