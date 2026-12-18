import { describeError } from "../../i18n/serverErrors.js";
import { useEffect, useState } from "react";
import { useReplayOperations } from "./useReplayOperations.js";
import type { ReplayApiClient } from "./replayApi.js";

export type ReplayEntryCapabilityView =
  | { readonly state: "checking"; readonly href: "/replay.html"; readonly reason: string }
  | { readonly state: "enabled"; readonly href: "/replay.html"; readonly reason: null }
  | { readonly state: "disabled"; readonly href: "/replay.html"; readonly reason: string };

export interface ReplayEntryCapabilityOptions {
  readonly api?: Pick<ReplayApiClient, "capabilities">;
  readonly enabled?: boolean;
}

export function replayEntryCapabilityFromPayload(
  capability: Awaited<ReturnType<ReplayApiClient["capabilities"]>>,
): ReplayEntryCapabilityView {
  if (capability.enabled && capability.available) {
    return { state: "enabled", href: "/replay.html", reason: null };
  }
  const reason = capability.persistence.degraded_reason
    ?? capability.reason
    ?? "Replay capability is unavailable";
  return { state: "disabled", href: "/replay.html", reason };
}

export function useReplayEntryCapability({
  api: suppliedApi,
  enabled = true,
}: ReplayEntryCapabilityOptions = {}): ReplayEntryCapabilityView {
  const { api: managedApi, request } = useReplayOperations(undefined, "capability");
  const [view, setView] = useState<ReplayEntryCapabilityView>({
    state: "checking",
    href: "/replay.html",
    reason: "Checking replay capability…",
  });

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let delay = 1000;
    const check = async () => {
      try {
        const capability = suppliedApi
          ? await request(signal => suppliedApi.capabilities(signal), controller.signal)
          : await managedApi.capabilities(controller.signal);
        if (!controller.signal.aborted) setView(replayEntryCapabilityFromPayload(capability));
      } catch (error) {
        if (controller.signal.aborted) return;
        setView({
          state: "disabled",
          href: "/replay.html",
          reason: error instanceof Error ? describeError(error, error.message) : "Replay capability check failed",
        });
        // Transport failure during startup is not an authoritative disabled response.
        timer = setTimeout(check, delay);
        delay = Math.min(30_000, delay * 2);
      }
    };
    void check();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [enabled, managedApi, request, suppliedApi]);

  return view;
}
