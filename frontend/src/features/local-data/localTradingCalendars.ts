import { t } from "../../i18n/index.js";

/**
 * ADR-DATA-002 D2e: trading calendars an imported CSV can declare. Each one
 * labels daily bars at 00:00 UTC on the trading date, so its imports use the
 * listed interval and UTC.
 */
export const CN_A_SHARE_CALENDAR_ID = "cn.a-share.exchange-date.utc";
/** ADR-DATA-002 D2h: A-share market rules start on 1991-10-10, the first day both exchanges charged the same stamp duty. */
export const CN_A_SHARE_RULES_START_MS = Date.UTC(1991, 9, 10);

// Stock codes by exchange; funds, bonds and indices trade under other rules (backend `listing_board`).
// Shanghai indices also use 000 codes (000001 is the composite), so 000 stocks need the SZ marker.
const A_SHARE_STOCK_CODES: ReadonlyArray<readonly [string, readonly string[]]> = [
  ["SH", ["600", "601", "603", "605", "688", "689"]],
  ["SZ", ["001", "002", "003", "300", "301", "302"]],
  ["BJ", ["43", "83", "87", "920"]],
];

/** Whether a symbol names an A-share stock (SH600519, 600519.SH, 300750). */
export function isAShareStockSymbol(symbol: string): boolean {
  const match = /^(SH|SZ|BJ)?[._-]?(\d{6})(?:[._-]?(SH|SZ|BJ))?$/.exec(symbol.trim().toUpperCase());
  if (!match) return false;
  const exchange = match[1] ?? match[3];
  const code = match[2]!;
  if (code.startsWith("000")) return exchange === "SZ";
  return A_SHARE_STOCK_CODES.some(([venue, prefixes]) =>
    (exchange === undefined || exchange === venue) && prefixes.some((prefix) => code.startsWith(prefix)));
}

/** ADR-DATA-002 D2h: A-share market rules apply to stocks on the A-share calendar priced in yuan or undeclared. */
export function aShareRulesApply(calendarId: string | null | undefined, quoteAsset: string | null | undefined,
  symbol: string): boolean {
  return calendarId === CN_A_SHARE_CALENDAR_ID && (quoteAsset == null || quoteAsset === "CNY")
    && isAShareStockSymbol(symbol);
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
