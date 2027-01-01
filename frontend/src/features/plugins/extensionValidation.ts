type ReleaseLedger = {
  asset: string; authority: string; basis: "publication" | "observation"; tier: "public"; license: "redistributable";
  count: number; startMs: number; throughMs: number; firstEvidence: string; lastEvidence: string;
};
export type ReleaseArchive = { sha256: string; approved: boolean; remembered?: boolean; sharedFrom?: string; assets: ReleaseLedger[] };

export const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === "object" && !Array.isArray(value);
export const name = (value: unknown): value is string =>
  typeof value === "string" && /^[a-z0-9][a-z0-9._-]{0,127}$/.test(value);
export const positive = (value: unknown, limit: number) =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0 && value <= limit;

function validLedger(value: unknown): value is ReleaseLedger {
  return record(value) && value.tier === "public" && value.license === "redistributable"
    && (value.basis === "publication" || value.basis === "observation")
    && [value.authority, value.firstEvidence, value.lastEvidence, value.asset].every(v =>
      typeof v === "string" && !!v && [...v].length <= 160)
    && positive(value.count, 4096)
    && typeof value.startMs === "number" && Number.isSafeInteger(value.startMs) && value.startMs >= 0
    && typeof value.throughMs === "number" && Number.isSafeInteger(value.throughMs)
    && value.throughMs >= value.startMs && value.throughMs <= 8_640_000_000_000_000;
}

export function validArchive(value: unknown): value is ReleaseArchive {
  return record(value) && typeof value.sha256 === "string" && /^[a-f0-9]{64}$/.test(value.sha256)
    && (value.sharedFrom === undefined || (name(value.sharedFrom) && value.remembered === undefined))
    && typeof value.approved === "boolean"
    && (value.remembered === undefined || (typeof value.remembered === "boolean" && (!value.remembered || value.approved)))
    && Array.isArray(value.assets)
    && value.assets.length > 0 && value.assets.length <= 128 && value.assets.every(validLedger)
    && new Set(value.assets.map(ledger => ledger.asset)).size === value.assets.length;
}
