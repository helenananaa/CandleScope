import { releaseToOffer, type AvailableRelease } from "./releaseModel.js";
import type { UpdateCheckPreferencesStore } from "./updateCheckPreferences.js";

export type UpdateCommand = "healthy" | "prepare" | "download" | "restart" | "exit" | "unschedule" | "cancel";
export interface UpdateState {
  phase: "idle" | "checking" | "current" | "checkFailed" | "manual" | "unverified" | "available"
    | "downloading" | "verifying" | "ready" | "failed" | "scheduled" | "confirming" | "restarting";
  version?: string;
  notes?: string[];
  instructions?: string;
  mode?: "automatic" | "confirm" | "manual";
  kind?: "delta" | "full" | "verifying";
  size?: number;
  received?: number;
  total?: number;
}

export interface UpdateBridge {
  updateCommand(action: UpdateCommand, version?: string): Promise<UpdateState>;
  onUpdateState(listener: (state: UpdateState) => void): () => void;
}

export const isBusy = (phase: UpdateState["phase"]) =>
  ["checking", "downloading", "verifying", "confirming", "restarting"].includes(phase);

export function createUpdateCenter(
  current: string,
  preferences: UpdateCheckPreferencesStore,
  fetchRelease: (signal: AbortSignal) => Promise<AvailableRelease | null>,
) {
  let bridge: UpdateBridge | undefined;
  let snapshot = { state: { phase: "idle" } as UpdateState, visible: false };
  const listeners = new Set<() => void>();
  let generation = 0;
  let reminder: ReturnType<typeof setTimeout> | undefined;
  let manual: AbortController | undefined;
  let automatic = false;

  function set(state: UpdateState, visible = snapshot.visible) {
    snapshot = { state, visible };
    for (const listener of listeners) listener();
  }

  async function send(action: UpdateCommand, version = snapshot.state.version) {
    const token = generation;
    if (!bridge) return;
    try {
      const result = await bridge.updateCommand(action, version);
      if (token === generation) set(result);
    } catch {
      if (token === generation) set(version ? { phase: "unverified", version } : { phase: "checkFailed" });
    }
  }

  function dismiss(later = false) {
    clearTimeout(reminder);
    set(snapshot.state, false);
    if (later) reminder = setTimeout(() => {
      if (snapshot.state.version && snapshot.state.phase !== "scheduled") set(snapshot.state, true);
    }, 4 * 60 * 60 * 1000);
  }

  async function offer(release: AvailableRelease, background: boolean) {
    if (background && (isBusy(snapshot.state.phase) || snapshot.state.phase === "scheduled"
        || snapshot.state.version === release.version)) return;
    clearTimeout(reminder);
    const token = ++generation;
    automatic = background;
    const version = release.version;
    if (!bridge) {
      set({ phase: "manual", version }, background);
      return;
    }
    set({ phase: "checking", version }, false);
    await send("prepare", version);
    if (token !== generation) return;
    const prefs = preferences.get();
    if (background && (!prefs.enabled || prefs.skippedVersions.includes(version))) {
      set({ phase: "idle" }, false);
      return;
    }
    set(snapshot.state, background);
    if (background && prefs.autoDownload && snapshot.state.phase === "available" && snapshot.state.mode === "automatic") {
      await send("download", version);
    }
  }

  return {
    get: () => snapshot,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    connect(next: UpdateBridge | undefined) {
      bridge = next;
      const disconnect = bridge?.onUpdateState(state => set(state, state.phase !== "idle" && snapshot.visible));
      if (bridge) void send("healthy");
      return () => {
        generation++;
        manual?.abort();
        clearTimeout(reminder);
        disconnect?.();
        bridge = undefined;
      };
    },
    offer,
    async check() {
      if (isBusy(snapshot.state.phase) || snapshot.state.phase === "scheduled") return;
      const token = ++generation;
      manual = new AbortController();
      automatic = false;
      set({ phase: "checking" }, false);
      try {
        // A direct request may rediscover a skipped release, but never downloads without a click.
        const release = releaseToOffer(await fetchRelease(manual.signal), current, []);
        if (token !== generation) return;
        if (release) await offer(release, false);
        else set({ phase: "current" }, false);
      } catch {
        if (token === generation) set({ phase: "checkFailed" }, false);
      }
    },
    async action(action: "download" | "exit" | "restart" | "unschedule") {
      automatic = false;
      await send(action);
    },
    async cancel(skip = false) {
      const { version, phase } = snapshot.state;
      if (phase === "scheduled" || phase === "confirming" || phase === "restarting") return;
      if (skip && version) preferences.skipVersion(version);
      generation++;
      manual?.abort();
      dismiss();
      await send("cancel");
      set({ phase: "idle" }, false);
    },
    setEnabled(value: boolean) {
      preferences.setEnabled(value);
      if (!value && automatic) void this.cancel();
    },
    setAutoDownload(value: boolean) {
      preferences.setAutoDownload(value);
      if (!value && automatic && snapshot.state.phase === "downloading") void this.cancel();
    },
    dismiss,
  };
}
