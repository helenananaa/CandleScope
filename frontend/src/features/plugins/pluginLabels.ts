import { t, type MessageKey } from "../../i18n/index.js";

/**
 * Display names for codes the plugin platform sends: release channels and runtime verification.
 * A code without a name of its own is shown as sent, so a new value stays visible.
 */
function named(keys: Readonly<Record<string, MessageKey>>, value: string | null | undefined): string {
  if (!value) return "—";
  const key = keys[value];
  return key ? t(key) : value;
}

export const RELEASE_CHANNELS = ["internal", "opted-in-local", "preview", "stable"] as const;
const CHANNEL_KEYS: Readonly<Record<string, MessageKey>> = {
  internal: "plugin.channel.internal",
  "opted-in-local": "plugin.channel.optedInLocal",
  preview: "plugin.channel.preview",
  stable: "plugin.channel.stable",
};
export const releaseChannelLabel = (channel: string | null | undefined) => named(CHANNEL_KEYS, channel);

/** The channels in rollout order, as "Internal → Local opt-in → Preview → Stable". */
export function releaseChannelOrder(): string {
  return RELEASE_CHANNELS.map(releaseChannelLabel).join(" → ");
}

const VERIFICATION_KEYS: Readonly<Record<string, MessageKey>> = {
  verified: "plugin.verification.verified",
  missing: "plugin.verification.missing",
  corrupt: "plugin.verification.corrupt",
  revoked: "plugin.decision.revoked",
  probed: "plugin.verification.probed",
};
export const runtimeVerificationLabel = (status: string | null | undefined) => named(VERIFICATION_KEYS, status);
