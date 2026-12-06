import { t } from "../../i18n/index.js";
import {
  LOCAL_ANALYSIS_KIND_COLORS,
  type LocalAnalysisEventDraft,
  type LocalAnalysisEventKind,
} from "./localAnalysisTypes.js";

export const MAX_EVENT_CSV_BYTES = 16 * 1024 * 1024;
/** A file may hold events for many symbols; the event store limits how many one dataset keeps. */
export const MAX_EVENT_CSV_ROWS = 200_000;
/** The backend resolves at most this many event times per request (each request checks the revision once). */
const RESOLVE_BATCH_ROWS = 50_000;
const PREVIEW_ROWS = 3;

export type EventCsvTimestampUnit = "auto" | "s" | "ms" | "iso";

export interface EventCsvRow {
  rowNumber: number;
  /** Cells in header order; a short row leaves the rest empty. */
  cells: readonly string[];
}

/**
 * A checked event file. Rows stay in the text and are read again when the file is prepared,
 * so a file with many symbols keeps only the rows of the dataset's symbol.
 */
export interface EventCsvDocument {
  headers: readonly string[];
  rowCount: number;
  preview: readonly EventCsvRow[];
  text: string;
}

export interface EventCsvMapping {
  time: string | null;
  symbol: string | null;
  price: string | null;
  kind: string | null;
  label: string | null;
  note: string | null;
  color: string | null;
}

export interface PreparedEventCsvRow {
  rowNumber: number;
  inputTimeMs: number;
  draft: LocalAnalysisEventDraft;
  /** The row's cells; the kept columns are built only for rows that match a candle (``eventCsvExtra``). */
  cells: readonly string[];
  /** The kind as written when it is not a known kind. */
  originalKind: string | null;
}

export interface EventCsvRejection {
  rowNumber: number;
  reason: string;
}

export interface PreparedEventCsv {
  accepted: readonly PreparedEventCsvRow[];
  rejected: readonly EventCsvRejection[];
  /** Rows for other symbols, left out when a symbol column is mapped. */
  otherSymbols: number;
}

const HEADER_ALIASES: Readonly<Record<keyof EventCsvMapping, readonly string[]>> = {
  // Date-only headers come last, so a file that also has an event time keeps its intraday time.
  time: ["time", "timestamp", "datetime", "date", "event_time", "时间", "开单时间", "trade_date", "日期", "交易日期"],
  // "code" and "代码" alone are often metadata (an event code), so they are not taken as a symbol.
  symbol: ["symbol", "ticker", "ts_code", "股票代码", "证券代码", "品种"],
  price: ["price", "entry_price", "open_price", "成交价", "价格", "开仓价"],
  kind: ["kind", "type", "event", "event_type", "类型", "事件类型"],
  label: ["label", "title", "name", "标题", "名称", "信号"],
  note: ["note", "comment", "remarks", "description", "备注", "说明"],
  color: ["color", "colour", "颜色"],
};

const KIND_ALIASES: Readonly<Record<string, LocalAnalysisEventKind>> = {
  note: "note",
  notes: "note",
  remark: "note",
  备注: "note",
  signal: "signal",
  信号: "signal",
  entry: "entry",
  enter: "entry",
  open: "entry",
  buy: "entry",
  开仓: "entry",
  入场: "entry",
  exit: "exit",
  close: "exit",
  sell: "exit",
  平仓: "exit",
  出场: "exit",
  custom: "custom",
  自定义: "custom",
};

/** The file's records, header first, as their cells and 1-based record number. */
function* csvRecords(text: string): Generator<{ recordNumber: number; cells: string[] }> {
  let cells: string[] = [];
  let field = "";
  let quoted = false;
  let quoteClosed = false;
  let recordNumber = 0;
  for (let index = 0; index < text.length; index += 1) {
    const character = text[index];
    if (quoted) {
      if (character === "\"") {
        if (text[index + 1] === "\"") {
          field += "\"";
          index += 1;
        } else {
          quoted = false;
          quoteClosed = true;
        }
      } else {
        field += character;
      }
      continue;
    }
    if (quoteClosed) {
      if (character === ",") {
        cells.push(field);
        field = "";
        quoteClosed = false;
      } else if (character === "\n" || character === "\r") {
        recordNumber += 1;
        yield { recordNumber, cells: [...cells, field] };
        cells = [];
        field = "";
        quoteClosed = false;
        if (character === "\r" && text[index + 1] === "\n") index += 1;
      } else {
        throw new Error(t("local.err.quoteAfter"));
      }
    } else if (character === "\"") {
      if (field.length > 0) throw new Error(t("local.err.unquotedQuote"));
      quoted = true;
    } else if (character === ",") {
      cells.push(field);
      field = "";
    } else if (character === "\n" || character === "\r") {
      recordNumber += 1;
      yield { recordNumber, cells: [...cells, field] };
      cells = [];
      field = "";
      if (character === "\r" && text[index + 1] === "\n") index += 1;
    } else {
      field += character;
    }
  }
  if (quoted) throw new Error(t("local.err.unclosedQuote"));
  if (field.length > 0 || cells.length > 0 || quoteClosed) yield { recordNumber: recordNumber + 1, cells: [...cells, field] };
}

/** The data rows after the header, skipping blank ones; checks each row's width and field lengths. */
function* csvRows(text: string, width: number): Generator<EventCsvRow> {
  for (const { recordNumber, cells } of csvRecords(text)) {
    if (recordNumber === 1 || cells.every((value) => value.trim().length === 0)) continue;
    if (cells.length > width) throw new Error(t("local.err.rowOverflow", { row: recordNumber }));
    if (cells.some((value) => value.length > 8_000)) throw new Error(t("local.err.fieldTooLong", { row: recordNumber }));
    yield { rowNumber: recordNumber, cells };
  }
}

export function parseEventCsvText(input: string): EventCsvDocument {
  const text = input.startsWith("\uFEFF") ? input.slice(1) : input;
  const first = csvRecords(text).next();
  if (first.done) throw new Error(t("local.err.empty"));
  const headers = first.value.cells.map((header) => header.trim());
  if (headers.length > 100) throw new Error(t("local.err.maxCols"));
  if (headers.some((header) => header.length === 0)) throw new Error(t("local.err.emptyHeader"));
  const normalized = headers.map((header) => header.toLocaleLowerCase());
  if (new Set(normalized).size !== normalized.length) {
    throw new Error(t("local.err.dupHeader"));
  }

  const preview: EventCsvRow[] = [];
  let rowCount = 0;
  for (const row of csvRows(text, headers.length)) {
    rowCount += 1;
    if (rowCount > MAX_EVENT_CSV_ROWS) throw new Error(t("local.err.maxRows", { count: MAX_EVENT_CSV_ROWS }));
    if (preview.length < PREVIEW_ROWS) preview.push(Object.freeze(row));
  }
  if (rowCount === 0) throw new Error(t("local.err.noData"));
  return { headers: Object.freeze(headers), rowCount, preview: Object.freeze(preview), text };
}

export function suggestEventCsvMapping(headers: readonly string[]): EventCsvMapping {
  const byName = new Map(headers.map((header) => [header.toLocaleLowerCase(), header]));
  const mapping = {} as EventCsvMapping;
  for (const key of Object.keys(HEADER_ALIASES) as (keyof EventCsvMapping)[]) {
    mapping[key] = HEADER_ALIASES[key]
      .map((alias) => byName.get(alias.toLocaleLowerCase()))
      .find((header) => header !== undefined) ?? null;
  }
  return mapping;
}

/**
 * A symbol's matching key. Case and surrounding spaces are ignored. An A-share code may name its exchange
 * first or last, with or without a separator: 600519.SH, sh600519 and SH600519 are one key. Other symbols
 * keep their separators, so USDT/USD and USD/TUSD stay apart; a bare code matches only itself.
 */
export function eventSymbolKey(value: string): string {
  const key = value.trim().toUpperCase();
  const match = /^(?:(SH|SS|SZ|BJ)[._\- ]?(\d{6})|(\d{6})[._\- ]?(SH|SS|SZ|BJ))$/.exec(key);
  if (match === null) return key;
  const exchange = match[1] ?? match[4]!;
  return `${exchange === "SS" ? "SH" : exchange}${match[2] ?? match[3]!}`;
}

/** A plain date (2024-01-02) is a UTC calendar date: a daily bar's open on a trading calendar. */
function parseDate(year: string, month: string, day: string): number {
  const ms = Date.UTC(Number(year), Number(month) - 1, Number(day));
  if (new Date(ms).toISOString().slice(0, 10) !== `${year}-${month}-${day}`) throw new Error(t("local.err.isoInvalid"));
  if (ms <= 0) throw new Error(t("local.err.timeNotPositive"));
  return ms;
}

function parseTimestamp(value: string, unit: EventCsvTimestampUnit): number {
  const text = value.trim();
  if (!text) throw new Error(t("local.err.timeEmpty"));
  const isoDate = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text);
  if (isoDate && unit !== "s" && unit !== "ms") return parseDate(isoDate[1]!, isoDate[2]!, isoDate[3]!);
  const numeric = /^[+-]?\d+(?:\.\d+)?$/.test(text) ? Number(text) : null;
  if (unit !== "iso" && numeric !== null) {
    if (!Number.isFinite(numeric) || numeric <= 0) throw new Error(t("local.err.timeNotPositive"));
    const milliseconds = unit === "ms" || (unit === "auto" && numeric >= 100_000_000_000)
      ? numeric
      : numeric * 1_000;
    const rounded = Math.round(milliseconds);
    if (!Number.isSafeInteger(rounded)) throw new Error(t("local.err.timeUnsafe"));
    return rounded;
  }
  if (unit === "s" || unit === "ms") {
    throw new Error(t("local.err.timeNotUnix", {
      unit: t(unit === "s" ? "local.err.unitS" : "local.err.unitMs"),
    }));
  }
  if (!/(?:z|[+-]\d{2}(?::?\d{2})?)$/i.test(text)) {
    throw new Error(t("local.err.isoNeedTz"));
  }
  const parsed = Date.parse(text);
  if (!Number.isFinite(parsed) || parsed <= 0) throw new Error(t("local.err.isoInvalid"));
  return parsed;
}

function resolveKind(value: string, fallback: LocalAnalysisEventKind): {
  kind: LocalAnalysisEventKind;
  original: string | null;
} {
  const normalized = value.trim().toLocaleLowerCase();
  if (!normalized) return { kind: fallback, original: null };
  const kind = KIND_ALIASES[normalized];
  return kind === undefined
    ? { kind: "custom", original: value.trim() }
    : { kind, original: null };
}

export function prepareEventCsv(
  document: EventCsvDocument,
  mapping: EventCsvMapping,
  timestampUnit: EventCsvTimestampUnit,
  defaultKind: LocalAnalysisEventKind,
  datasetSymbol: string,
): PreparedEventCsv {
  if (mapping.time === null || !document.headers.includes(mapping.time)) {
    throw new Error(t("local.err.needTimeCol"));
  }
  const selected = Object.values(mapping).filter((value): value is string => value !== null);
  if (new Set(selected).size !== selected.length) throw new Error(t("local.err.dupMapping"));
  // A mapped column that is not in the file would quietly turn its field off, such as the symbol filter.
  const absent = selected.find((column) => !document.headers.includes(column));
  if (absent !== undefined) throw new Error(t("local.err.mappedColumnMissing", { column: absent }));
  const accepted: PreparedEventCsvRow[] = [];
  const rejected: EventCsvRejection[] = [];
  const column = (header: string | null) => (header === null ? -1 : document.headers.indexOf(header));
  const cell = (row: EventCsvRow, index: number) => (index < 0 ? "" : row.cells[index] ?? "");
  const symbolIndex = column(mapping.symbol);
  const timeIndex = column(mapping.time);
  const kindIndex = column(mapping.kind);
  const priceIndex = column(mapping.price);
  const labelIndex = column(mapping.label);
  const noteIndex = column(mapping.note);
  const colorIndex = column(mapping.color);
  const datasetKey = eventSymbolKey(datasetSymbol);
  let otherSymbols = 0;

  for (const row of csvRows(document.text, document.headers.length)) {
    if (symbolIndex >= 0) {
      const symbol = cell(row, symbolIndex).trim();
      if (!symbol) {
        rejected.push({ rowNumber: row.rowNumber, reason: t("local.err.symbolEmpty") });
        continue;
      }
      if (eventSymbolKey(symbol) !== datasetKey) {
        otherSymbols += 1;
        continue;
      }
    }
    try {
      const resolvedKind = resolveKind(cell(row, kindIndex), defaultKind);
      const rawPrice = cell(row, priceIndex);
      const price = rawPrice.trim() === "" ? null : Number(rawPrice);
      if (price !== null && !Number.isFinite(price)) throw new Error(t("local.err.priceNaN"));
      const label = cell(row, labelIndex).trim();
      const note = cell(row, noteIndex).trim();
      if (label.length > 160) throw new Error(t("local.err.labelLong"));
      if (note.length > 8_000) throw new Error(t("local.err.noteLong"));
      const color = cell(row, colorIndex).trim() || LOCAL_ANALYSIS_KIND_COLORS[resolvedKind.kind];
      if (!/^#[0-9a-f]{6}$/i.test(color)) throw new Error(t("local.err.colorHex"));
      const inputTimeMs = parseTimestamp(cell(row, timeIndex), timestampUnit);
      accepted.push({
        rowNumber: row.rowNumber,
        inputTimeMs,
        draft: { time: 1, price, kind: resolvedKind.kind, label, note, color },
        cells: row.cells,
        originalKind: resolvedKind.original,
      });
    } catch (reason) {
      rejected.push({
        rowNumber: row.rowNumber,
        reason: reason instanceof Error ? reason.message : t("local.err.rowParse"),
      });
    }
  }
  return { accepted: Object.freeze(accepted), rejected: Object.freeze(rejected), otherSymbols };
}

/** An accepted row's kept columns: every unmapped column as it was, the row number and the original time. */
export function eventCsvExtra(
  document: Pick<EventCsvDocument, "headers">,
  mapping: EventCsvMapping,
  row: PreparedEventCsvRow,
): Readonly<Record<string, unknown>> {
  const mapped = new Set(Object.values(mapping).filter((value): value is string => value !== null));
  const extra: Record<string, unknown> = {
    csv_row: row.rowNumber,
    original_time: mapping.time === null ? "" : row.cells[document.headers.indexOf(mapping.time)] ?? "",
  };
  document.headers.forEach((header, index) => {
    if (!mapped.has(header)) extra[header] = row.cells[index] ?? "";
  });
  if (row.originalKind !== null) extra.original_kind = row.originalKind;
  return Object.freeze(extra);
}

/** Accepted rows in groups the backend resolves in one request. */
export function eventResolveBatches<T>(rows: readonly T[]): T[][] {
  const batches: T[][] = [];
  for (let index = 0; index < rows.length; index += RESOLVE_BATCH_ROWS) {
    batches.push(rows.slice(index, index + RESOLVE_BATCH_ROWS));
  }
  return batches;
}

export async function sha256EventCsv(bytes: ArrayBuffer): Promise<string> {
  if (bytes.byteLength > MAX_EVENT_CSV_BYTES) {
    throw new Error(t("local.err.tooLarge", { mb: MAX_EVENT_CSV_BYTES / 1024 / 1024 }));
  }
  if (typeof crypto === "undefined" || crypto.subtle === undefined) {
    throw new Error(t("local.err.noSha"));
  }
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (value) => value.toString(16).padStart(2, "0")).join("");
}
