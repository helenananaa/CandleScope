import { t } from "../../i18n/index.js";
import type { PackageOverview } from "./publicProtocol.js";

type Input = Partial<Pick<PackageOverview, "requires" | "optional" | "dependencies" | "services">>;

export function PackageRequirements({ requires, optional, dependencies, services }: Input) {
  const pairs = (values?: Record<string, string>) => Object.entries(values ?? {}).map(([k, v]) => k + "@" + v);
  const required = pairs(requires);
  const extras = pairs(optional);
  const packages = pairs(dependencies);
  const peers = services?.map(s => s.provider + (s.beforeVersion
    ? " ≥ " + s.version + " · < " + s.beforeVersion : "@" + s.version)) ?? [];
  if (!required.length && !extras.length && !packages.length && !peers.length) return null;
  return <dl className="extension-realms extension-access" data-package-requirements="">
    {required.length > 0 && <div><dt>{t("unified.requirement.api")} · {t("plugin.market.required")}</dt><dd dir="ltr">{required.join(" · ")}</dd></div>}
    {extras.length > 0 && <div><dt>{t("unified.requirement.api")} · {t("settings.diag.optional")}</dt><dd dir="ltr">{extras.join(" · ")}</dd></div>}
    {packages.length > 0 && <div><dt>{t("unified.requirement.dependencies")}</dt><dd dir="ltr">{packages.join(" · ")}</dd></div>}
    {peers.length > 0 && <div><dt>{t("unified.requirement.dependencies")} · {t("settings.diag.optional")}</dt>
      <dd dir="ltr">{peers.join(" · ")}</dd></div>}
  </dl>;
}
