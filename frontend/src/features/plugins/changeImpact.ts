import { t } from "../../i18n/index.js";
import { record } from "./extensionValidation.js";

export type ChangeImpact = Partial<Record<"alerts" | "alertLabels" | "services" | "dependents" | "archives" | "views", string[]>>;
const kinds = ["alerts", "services", "dependents", "archives", "views"] as const;

export function readImpact(value: unknown): ChangeImpact {
  if (!record(value) || Object.keys(value).some(k => k !== "alertLabels" && !kinds.some(v => v === k)))
    throw new Error("Invalid plugin impact");
  const result: ChangeImpact = {};
  for (const k of kinds) {
    const values = value[k];
    if (values === undefined) continue;
    if (!Array.isArray(values) || values.length > 16384 ||
        !values.every(v => typeof v === "string" && v.length <= 512)) throw new Error("Invalid plugin reference");
    if (values.length) result[k] = values as string[];
  }
  if (value.alertLabels !== undefined) {
    if (!Array.isArray(value.alertLabels) || value.alertLabels.length !== result.alerts?.length ||
      !value.alertLabels.every(v => typeof v === "string" && v.length <= 512)) throw new Error("Invalid alert labels");
    result.alertLabels = value.alertLabels as string[];
  }
  return result;
}

export function describeImpact(impact?: ChangeImpact) {
  const labels = { alerts: t("alert.fallbackName"), services: t("unified.service.title"),
    archives: t("unified.history.title"), views: t("workspace.tab.layout"), dependents: t("pc.installed") };
  const rows = kinds.flatMap(k => {
    const names = impact?.[k];
    if (!names?.length) return [];
    const rows = names.map((id, i) => {
      const label = k === "alerts" && impact?.alertLabels?.[i];
      return label && label !== id ? label + " (" + id + ")" : id;
    });
    return [labels[k] + " (" + rows.length + ") · " + rows.join(", ")];
  });
  return rows.length ? [t("unified.impact"), ...rows].join("\n") : "";
}
