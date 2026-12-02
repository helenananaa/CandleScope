/** ADR-DATA-002 D2j: choosing files and symbols for a batch Parquet import. */
import { eventSymbolKey } from "../local-data/localAnalysisCsv.js";
import { LocalDataApiError } from "../local-data/localDataApi.js";
import type { LocalParquetBatchJob, LocalParquetBatchSymbol, LocalParquetColumns } from "../local-data/localDataTypes.js";

export interface ParquetBatchFile {
  file: File;
  /** The path inside the chosen folder, or the file name. */
  name: string;
}

/** The chosen .parquet files in path order; a folder pick brings its other files along, which are left out. */
export function parquetBatchFiles(files: readonly File[]): ParquetBatchFile[] {
  return files
    .map((file) => ({ file, name: file.webkitRelativePath || file.name }))
    .filter(({ name }) => /\.parquet$/i.test(name))
    .sort((left, right) => left.name.localeCompare(right.name));
}

/**
 * The scanned symbols a pasted list names. A name the scan lists (case ignored) is taken as it is; otherwise
 * it matches as event files match symbols, so an A-share code may put its exchange first or last (600519.SH
 * finds SH600519). An alias that fits more than one scanned symbol is left unmatched rather than guessed.
 * Spaces separate names too, except where the text between line breaks and commas is itself a scanned name.
 */
export function matchBatchSymbols(text: string, symbols: readonly LocalParquetBatchSymbol[]): {
  symbols: string[];
  unknown: string[];
} {
  const exact = new Map(symbols.map((item) => [item.symbol.trim().toUpperCase(), item.symbol]));
  const byKey = new Map<string, string[]>();
  for (const item of symbols) {
    const key = eventSymbolKey(item.symbol);
    byKey.set(key, [...(byKey.get(key) ?? []), item.symbol]);
  }
  const found = new Set<string>();
  const unknown: string[] = [];
  const entries = text.split(/[\r\n\t,;，；、]+/)
    .flatMap((part) => (exact.has(part.trim().toUpperCase()) ? [part.trim()] : part.split(/\s+/)));
  for (const entry of entries) {
    if (!entry) continue;
    const aliased = byKey.get(eventSymbolKey(entry)) ?? [];
    const symbol = exact.get(entry.toUpperCase()) ?? (aliased.length === 1 ? aliased[0] : undefined);
    if (symbol === undefined) unknown.push(entry);
    else found.add(symbol);
  }
  return { symbols: [...found].sort(), unknown };
}

/** Integer times are text in the scan and compare as numbers; dates and instants compare as they are written. */
function timeBefore(left: string, right: string): boolean {
  return /^-?\d+$/.test(left) && /^-?\d+$/.test(right) ? Number(left) < Number(right) : left < right;
}

/** The first and last times across the scanned symbols, as the scan reports them. */
export function batchTimeSpan(symbols: readonly LocalParquetBatchSymbol[]): { first: string | null; last: string | null } {
  let first: string | null = null;
  let last: string | null = null;
  for (const item of symbols) {
    if (item.first !== null && (first === null || timeBefore(item.first, first))) first = item.first;
    if (item.last !== null && (last === null || timeBefore(last, item.last))) last = item.last;
  }
  return { first, last };
}

/**
 * The newest revision of the dataset a page shows, when the import is what replaced the one it shows. A page
 * already on an older revision, such as a saved run's, stays there.
 */
export function revisedByBatch<T extends { dataset_id: string; data_epoch: string }>(
  shown: { datasetId: string; dataEpoch: string },
  before: readonly { dataset_id: string; data_epoch: string }[],
  after: readonly T[],
): T | null {
  const wasNewest = before.some((item) => item.dataset_id === shown.datasetId && item.data_epoch === shown.dataEpoch);
  const now = after.find((item) => item.dataset_id === shown.datasetId);
  return wasNewest && now !== undefined && now.data_epoch !== shown.dataEpoch ? now : null;
}

/** Whether a failed status request is worth repeating: the network or the server failed, not the request itself. */
export function batchPollFailedBriefly(reason: unknown): boolean {
  return !(reason instanceof LocalDataApiError) || reason.status === 0 || reason.status >= 500;
}

export function formatBatchBytes(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
}

/** What the form asks for besides the columns; one set applies to every symbol. */
export interface ParquetBatchDraft {
  mode: "all" | "list";
  symbolText: string;
  startDate: string;
  endDate: string;
  calendarId: string;
  quoteAsset: string;
  interval: string;
  timezone: string;
  timestampUnit: "auto" | "s" | "ms" | "iso";
}

export const DEFAULT_PARQUET_BATCH_DRAFT: ParquetBatchDraft = {
  mode: "all", symbolText: "", startDate: "", endDate: "", calendarId: "", quoteAsset: "",
  interval: "1d", timezone: "UTC", timestampUnit: "auto",
};

/** An uploaded batch the page keeps while the library drawer is closed or redrawn. */
export interface KeptParquetBatch {
  batchId: string;
  files: number;
  bytes: number;
  columns: LocalParquetColumns | null;
  draft: ParquetBatchDraft;
  /** The latest import job; its result stays on show until the batch is discarded or replaced. */
  jobId: string | null;
  /** Whether the library has been refreshed for that job's datasets. */
  reported: boolean;
  /** An import request the backend has not answered yet; null when it failed. */
  starting: Promise<LocalParquetBatchJob | null> | null;
}

let kept: KeptParquetBatch | null = null;

/**
 * The page's uploaded batch. The library drawer unmounts when it closes and when the page swaps layouts (an
 * import into an empty library does), so the form keeps its batch here instead of discarding it; the backend
 * still drops an idle batch after an hour.
 */
export function keptParquetBatch(): KeptParquetBatch | null {
  return kept;
}

export function keepParquetBatch(next: KeptParquetBatch | null): void {
  kept = next;
}
