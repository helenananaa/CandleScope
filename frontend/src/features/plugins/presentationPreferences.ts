import { useLayoutEffect, useMemo, useSyncExternalStore } from "react";
import type { Presentation } from "./presentationCatalog.js";
import { record } from "./extensionValidation.js";

export const MAX_OPEN = 8;
const KEY = "candlescope:chart-presentations:1";
type Stored = { scope: string; keys: string[] };
function read(): Stored[] {
  try {
    const raw = globalThis.localStorage?.getItem(KEY);
    if (!raw || raw.length > 65536) return [];
    const value: unknown = JSON.parse(raw);
    if (!Array.isArray(value)) return [];
    return (value as unknown[]).slice(-48).filter((r): r is Stored =>
      record(r) && typeof r.scope === "string" && r.scope.length <= 512 && Array.isArray(r.keys)
      && r.keys.length <= MAX_OPEN && r.keys.every((key: unknown) => typeof key === "string" && /^sha256:[0-9a-f]{64}$/.test(key)));
  } catch { return []; }
}

export function presentationPreferences(scope: string) {
  // Persist only inert view references. An approved archive, identity token,
  // live fetch or auto-refresh decision never comes from browser storage.
  let state = { keys: new Set(read().find(r => r.scope === scope)?.keys ?? []), armed: new Set<string>() };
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
      try {
        const records = read().filter(row => row.scope !== scope);
        if (keys.size) records.push({ scope, keys: [...keys] });
        globalThis.localStorage?.setItem(KEY, JSON.stringify(records.slice(-48)));
      } catch { /* A restricted profile still keeps open panels for this session. */ }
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
