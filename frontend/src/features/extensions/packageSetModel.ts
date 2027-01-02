import { t } from "../../i18n/index.js";
import { stageUnifiedPackage, unifiedManagementRequest } from "../plugins/pluginPlatformApi.js";
import { record } from "../plugins/extensionValidation.js";
import { PROFILE, readOptions } from "../plugins/portableViews.js";
import type { Review } from "./PackageConsent.js";

export type SetLock = { schema: "candlescope.plugin-set/1"; artifacts: { pluginId: string; version: string; sha256: string }[] };
export type PackagePlan = {
  revision: number; lock: SetLock; reviews: Review[]; options?: ReturnType<typeof readOptions>;
  links: { consumer: string; id: string; provider: string; version: string | null; reason: string | null }[];
};
export function releasePlan(plan: { reviews: Review[] } | null) {
  for (const row of plan?.reviews ?? []) {
    if (row.lease) void unifiedManagementRequest("/archives", { release: row.lease }).catch(() => undefined);
  }
}

export async function stageSet(files: File[]): Promise<PackagePlan> {
  const locks = files.filter(file => file.name.toLowerCase().endsWith(".json"));
  const archives = files.filter(file => file.name.toLowerCase().endsWith(".cspkg"));
  if (locks.length > 1 || archives.length > 16 || archives.length + locks.length !== files.length
      || !files.length || (locks[0]?.size ?? 0) > 384 * 1024) throw Error(t("unified.set.help"));
  let lock = locks[0] ? await locks[0].text() : null;
  let options;
  if (lock !== null) {
    const raw: unknown = JSON.parse(lock);
    if (record(raw) && raw.schema === PROFILE) {
      if (!record(raw.lock) || Object.keys(raw).length !== 3) throw Error(t("unified.set.help"));
      lock = JSON.stringify(raw.lock);
      options = readOptions(raw.options);
    }
  }
  const reviews: Review[] = [];
  try {
    for (const file of archives) reviews.push(await stageUnifiedPackage(file) as Review);
    const digests = reviews.map(r => r.packageSha256);
    const plan = await unifiedManagementRequest("/sets", { action: "plan", lock, digests }) as PackagePlan;
    return options ? { ...plan, options } : plan;
  } finally {
    // A successful plan owns independent leases. Release each upload even on partial failure.
    releasePlan({ reviews });
  }
}
