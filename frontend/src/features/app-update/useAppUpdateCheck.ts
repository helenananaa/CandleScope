import { useEffect, useSyncExternalStore } from "react";
import { APP_VERSION } from "../../shared/appVersion.js";
import { createUpdateCenter } from "./updateCenter.js";
import { updateCheckPreferences } from "./updateCheckPreferences.js";
import { fetchNewestAppRelease } from "./updateCheckService.js";
import { startUpdateChecks } from "./updateCheckScheduler.js";

// The installer and the privileged host must agree with the version used for comparisons.
export const updateVersion = globalThis.window?.candlescopeDesktop?.installedVersion || APP_VERSION;
export const updates = createUpdateCenter(updateVersion, updateCheckPreferences, fetchNewestAppRelease);

export function updateChecksSupported(): boolean {
  return Boolean(globalThis.window?.candlescopeDesktop);
}

export function useAppUpdateCheck(active: boolean): void {
  useEffect(() => {
    if (!active) return;
    const api = window.candlescopeDesktop;
    const disconnect = updates.connect(api?.updateCommand && api.onUpdateState
      ? { updateCommand: api.updateCommand, onUpdateState: api.onUpdateState } : undefined);
    const stop = startUpdateChecks({
      currentVersion: updateVersion,
      preferences: updateCheckPreferences,
      fetchRelease: (signal) => fetchNewestAppRelease(signal),
      showNotice: (release) => { void updates.offer(release, true); },
      log: (message, error) => console.warn(`[update-check] ${message}`, error),
    });
    return () => { stop(); disconnect(); };
  }, [active]);
}

export function useUpdateSnapshot() {
  return useSyncExternalStore(updates.subscribe, updates.get, updates.get);
}
