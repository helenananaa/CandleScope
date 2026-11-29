import { t } from "../../i18n/index.js";

/**
 * ADR-DATA-002 D2e: trading calendars an imported CSV can declare. Each one
 * labels daily bars at 00:00 UTC on the trading date, so its imports use the
 * listed interval and UTC.
 */
export const CN_A_SHARE_CALENDAR_ID = "cn.a-share.exchange-date.utc";
/** ADR-DATA-002 D2h: A-share market rules start on 1991-10-10, the first day both exchanges charged the same stamp duty. */
export const CN_A_SHARE_RULES_START_MS = Date.UTC(1991, 9, 10);

/** ADR-DATA-002 D2h: A-share market rules apply on the A-share calendar to yuan or undeclared prices. */
export function aShareRulesApply(calendarId: string | null | undefined, quoteAsset: string | null | undefined): boolean {
  return calendarId === CN_A_SHARE_CALENDAR_ID && (quoteAsset == null || quoteAsset === "CNY");
}

export interface LocalImportCalendar {
  id: string;
  interval: "1d";
  timezone: "UTC";
}

export const LOCAL_IMPORT_CALENDARS: readonly LocalImportCalendar[] = [
  { id: CN_A_SHARE_CALENDAR_ID, interval: "1d", timezone: "UTC" },
];

export function findLocalImportCalendar(id: string | null | undefined): LocalImportCalendar | null {
  return LOCAL_IMPORT_CALENDARS.find((calendar) => calendar.id === id) ?? null;
}

export function localCalendarLabel(id: string): string {
  return id === CN_A_SHARE_CALENDAR_ID ? t("local.calendar.cnAShare") : id;
}
