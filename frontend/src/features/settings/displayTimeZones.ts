import { t, type LocaleId } from "../../i18n/index.js";
import { formatZoneOffset, isValidTimeZone, localTimeZone } from "../../utils/zonedDateTimeInput.js";

const common = {
  UTC: "settings.appearance.timezoneUtc",
  "America/New_York": "settings.appearance.timezoneNewYork",
  "Europe/London": "settings.appearance.timezoneLondon",
  "Asia/Shanghai": "settings.appearance.timezoneShanghai",
  "Asia/Tokyo": "settings.appearance.timezoneTokyo",
  "Asia/Singapore": "settings.appearance.timezoneSingapore",
  "Asia/Hong_Kong": "settings.appearance.timezoneHongKong",
} as const;

export const commonTimeZones = Object.keys(common);
let otherZones: string[] | undefined;

export function otherTimeZones(): readonly string[] {
  return otherZones ??= Intl.supportedValuesOf("timeZone").filter(zone => !Object.hasOwn(common, zone));
}

export function displayTimeZoneLabel(zone: string, locale?: LocaleId): string {
  if (zone === "Local") return t("settings.appearance.timezoneLocal", undefined, locale);
  if (Object.hasOwn(common, zone)) return t(common[zone as keyof typeof common], undefined, locale);
  return zone.replaceAll("_", " ");
}

/** Resolve Local only at display time so the saved preference keeps following the device. */
export function resolveDisplayTimeZone(zone: string | undefined): string {
  return zone && zone !== "Local" && isValidTimeZone(zone) ? zone : localTimeZone();
}

/** Use the offset in effect at this instant, including fractional hours and DST. */
export function compactZoneOffset(timeMs: number, zone: string): string {
  return formatZoneOffset(timeMs, zone).replace(/([+−])0/, "$1").replace(/:00$/, "");
}
