export interface LocalDatasetManifest {
  schema_version: number;
  dataset_id: string;
  data_epoch: string;
  name: string;
  source: "local_dataset" | "host_chart_snapshot" | "user_market_trades";
  market_trade_input?: {
    schema_version: 1;
    kind: "MARKET_TRADE" | "MARKET_AGG_TRADE";
    timestamp_unit: "s" | "ms";
    timezone: "UTC";
    coverage_start_ms: number;
    coverage_end_ms_exclusive: number;
    sequence_policy: "CONTIGUOUS_SOURCE_SEQUENCE";
    row_count: number;
  };
  symbol: string;
  instrument?: { base_asset: string; quote_asset: string; volume_unit: "base_asset" };
  /** ADR-DATA-002 D2e: the trading calendar the bars follow; absent means continuous time. */
  calendar_id?: string;
  interval: string;
  alignment?: "fixed_epoch" | "weekly_monday" | "calendar_month";
  alignment_offset_ms?: number;
  volume_available: boolean;
  timezone: string;
  timestamp_semantics: "bar_open";
  rows: number;
  first_open_ms: number;
  last_open_ms: number;
  all_rows_final: boolean;
  excluded_range_count: number;
  sqlite_sha256: string;
  imported_at: string;
  archived?: boolean;
  revision_count?: number;
}

export interface LocalImportInput {
  baseAsset?: string;
  quoteAsset?: string;
  columns?: Partial<Record<"time" | "open" | "high" | "low" | "close" | "volume", string>>;
  file: File;
  name: string;
  symbol: string;
  interval: string;
  timezone: string;
  timestampUnit: "auto" | "s" | "ms" | "iso";
  volumeRequired: boolean;
  datasetId?: string;
  calendarId?: string;
}

export interface LocalMarketTradeImportInput {
  file: File;
  name: string;
  symbol: string;
  baseAsset: string;
  quoteAsset: string;
  timestampUnit: "s" | "ms";
  coverageStartMs: number;
  coverageEndMs: number;
  tradeKind: "MARKET_TRADE" | "MARKET_AGG_TRADE";
  datasetId?: string;
}

export type LocalImportJobStatus = "queued" | "running" | "completed" | "failed" | "cancelled";

export interface LocalImportJob {
  job_id: string;
  kind: "csv_import";
  status: LocalImportJobStatus;
  stage: string;
  processed_rows: number;
  total_rows: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  dataset: LocalDatasetManifest | null;
  error: { code: string; message: string } | null;
  cancel_requested: boolean;
}

/** ADR-DATA-002 D2j: the column roles of a long Parquet table. */
export const LOCAL_PARQUET_COLUMN_ROLES = ["symbol", "time", "open", "high", "low", "close", "volume", "quote_volume"] as const;
export type LocalParquetColumnRole = typeof LOCAL_PARQUET_COLUMN_ROLES[number];
export type LocalParquetColumns = Record<LocalParquetColumnRole, string | null>;

export interface LocalParquetBatch {
  batch_id: string;
  files: number;
  bytes: number;
}

export interface LocalParquetBatchSymbol {
  symbol: string;
  rows: number;
  first: string | null;
  last: string | null;
}

export interface LocalParquetBatchScan {
  files: number;
  bytes: number;
  columns: { name: string; type: string }[];
  suggested: LocalParquetColumns;
  mapping: LocalParquetColumns;
  /** Null until symbol and time columns are chosen. */
  symbols: LocalParquetBatchSymbol[] | null;
  rows: number | null;
  rows_without_symbol: number | null;
  /** Why the guessed symbol or time column does not fit; the user then picks them. */
  mapping_error?: string | null;
}

export interface LocalParquetBatchImportInput {
  columns: LocalParquetColumns;
  /** Null imports every symbol in the files. */
  symbols: string[] | null;
  start_date?: string;
  end_date?: string;
  interval: string;
  timezone: string;
  timestamp_unit: "auto" | "s" | "ms" | "iso";
  calendar_id?: string;
  quote_asset?: string;
}

export interface LocalParquetBatchSummary {
  symbols: number;
  processed: number;
  rows: number;
  created: number;
  revised: number;
  unchanged: number;
  empty: number;
  failed: number;
  failures: { symbol: string; code: string; message: string }[];
  cancelled: boolean;
}

export interface LocalParquetBatchJob extends Omit<LocalImportJob, "kind"> {
  kind: "parquet_batch_import";
  batch: LocalParquetBatchSummary | null;
}

export interface LocalDatasetRevision extends LocalDatasetManifest {
  current: boolean;
  quality_status: string;
}

export interface LocalRevisionDetails {
  manifest: LocalDatasetManifest;
  quality: {
    status: string;
    rows: number;
    excluded_ranges: Array<{ start_ms: number; end_ms: number; reason: string; missing_bars: number }>;
    duplicates: number;
    out_of_order: number;
    invalid_rows: number;
    volume_available: boolean;
    missing_volume_rows: number;
  };
  receipt: Record<string, unknown>;
}

export interface LocalRevisionComparison {
  dataset_id: string;
  left_epoch: string;
  right_epoch: string;
  added: number;
  removed: number;
  changed: number;
  unchanged: number;
  first_changed_ms: number | null;
  last_changed_ms: number | null;
}

export interface LocalTrashEntry {
  trash_id: string;
  dataset_id: string;
  name: string;
  deleted_at: string;
}

export interface LocalDatasetListResponse {
  datasets: LocalDatasetManifest[];
  count: number;
}

export type LocalEventTimeResolutionMode = "exact" | "containing";

export interface LocalEventTimeResolution {
  input_index: number;
  input_time_ms: number;
  matched: boolean;
  bar_open_ms?: number;
  bar_close_ms?: number;
  delta_ms?: number;
}

export interface LocalEventTimeResolutionResponse {
  dataset_id: string;
  data_epoch: string;
  mode: LocalEventTimeResolutionMode;
  matched: number;
  rejected: number;
  results: LocalEventTimeResolution[];
}

/** Backend shared-registry name; validation remains server-authoritative. */
export type LocalIndicatorName = string;
