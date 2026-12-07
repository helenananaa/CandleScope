/** Parses the K-line WebSocket messages shared by the batch stream. */
import {
  ApiPayloadError,
  isJsonRecord,
  parseKlineBar,
  type JsonRecord,
} from "../../../services/apiPayloadParsers.js";
import type {
  KlineStreamBackfillMessage,
  KlineStreamControlMessage,
  KlineStreamDataMessage,
  KlineStreamIntervalFailure,
  KlineStreamStatusMessage,
} from "../klineContracts.js";
import { toEpochSeconds, type KlineBar } from "../marketDataTypes.js";
import type { IntervalString } from "../../../utils/intervals.js";

const PERMANENT_SUBSCRIPTION_FAILURE_CODES = new Set([
  "invalid_interval",
  "unknown_exchange",
  "kline_channel_unavailable",
  "purpose_unsupported",
  "no_native_intervals",
  "no_exact_base",
  "series_identity_unsupported",
  "invalid_series_identity",
  "unsupported",
]);

export type ParsedStreamMessage =
  | { kind: "status"; message: KlineStreamStatusMessage }
  | { kind: "control"; message: KlineStreamControlMessage }
  | { kind: "backfill"; message: KlineStreamBackfillMessage }
  | { kind: "kline"; message: KlineStreamDataMessage }
  | { kind: "ignored" };

function expectRecord(value: unknown, path: string): JsonRecord {
  if (!isJsonRecord(value)) throw new ApiPayloadError(path, "expected an object");
  return value;
}

function expectNonEmptyString(value: unknown, path: string): string {
  if (typeof value !== "string" || !value.trim()) {
    throw new ApiPayloadError(path, "expected a non-empty string");
  }
  return value;
}

function parseOptionalString(value: unknown, path: string): string | undefined {
  if (value == null) return undefined;
  return expectNonEmptyString(value, path);
}

function parseOptionalMetadataString(value: unknown, path: string): string | undefined {
  if (value == null) return undefined;
  if (typeof value !== "string") throw new ApiPayloadError(path, "expected a string");
  return value;
}

function parseOptionalIntervalList(
  value: unknown,
  path: string,
): IntervalString[] | undefined {
  if (value == null) return undefined;
  if (!Array.isArray(value)) throw new ApiPayloadError(path, "expected an array");
  return value.map((interval, index) => (
    expectNonEmptyString(interval, `${path}[${index}]`)
  ));
}

function parseOptionalFailures(
  value: unknown,
  path: string,
): KlineStreamControlMessage["failed"] {
  if (value == null) return undefined;
  if (!Array.isArray(value)) throw new ApiPayloadError(path, "expected an array");
  return value.map((failure, index) => {
    const record = expectRecord(failure, `${path}[${index}]`);
    const parsed: KlineStreamIntervalFailure = {
      ...record,
      interval: expectNonEmptyString(record.interval, `${path}[${index}].interval`),
    };
    const code = parseOptionalMetadataString(record.code, `${path}[${index}].code`);
    const message = parseOptionalMetadataString(record.message, `${path}[${index}].message`);
    const error = parseOptionalMetadataString(record.error, `${path}[${index}].error`);
    if (code !== undefined) parsed.code = code;
    if (message !== undefined) parsed.message = message;
    if (error !== undefined) parsed.error = error;
    return parsed;
  });
}

function parseControlMessage(
  record: JsonRecord,
  type: KlineStreamControlMessage["type"],
): KlineStreamControlMessage {
  const message: KlineStreamControlMessage = { ...record, type };
  const requestId = parseOptionalString(record.request_id, "websocket.request_id");
  const requestedIntervals = parseOptionalIntervalList(
    record.requested_intervals,
    "websocket.requested_intervals",
  );
  const intervals = parseOptionalIntervalList(record.intervals, "websocket.intervals");
  const activeIntervals = parseOptionalIntervalList(
    record.active_intervals,
    "websocket.active_intervals",
  );
  const failed = parseOptionalFailures(record.failed, "websocket.failed");
  if (requestId !== undefined) message.request_id = requestId;
  if (requestedIntervals !== undefined) message.requested_intervals = requestedIntervals;
  if (intervals !== undefined) message.intervals = intervals;
  if (activeIntervals !== undefined) message.active_intervals = activeIntervals;
  if (failed !== undefined) message.failed = failed;
  return message;
}

export function isPermanentSubscriptionFailure(
  failure: KlineStreamIntervalFailure | undefined,
): boolean {
  const code = typeof failure?.code === "string"
    ? failure.code.trim().toLowerCase()
    : "";
  return PERMANENT_SUBSCRIPTION_FAILURE_CODES.has(code);
}

function parseBackfillMessage(record: JsonRecord): KlineStreamBackfillMessage {
  const detail = expectRecord(record.detail, "websocket.detail");
  return {
    ...record,
    type: "backfill_completed",
    exchange: expectNonEmptyString(record.exchange, "websocket.exchange"),
    market_type: expectNonEmptyString(record.market_type, "websocket.market_type"),
    symbol: expectNonEmptyString(record.symbol, "websocket.symbol"),
    interval: expectNonEmptyString(record.interval, "websocket.interval"),
    detail,
  };
}

function parseKlineMessage(record: JsonRecord): KlineStreamDataMessage {
  const interval = expectNonEmptyString(record.interval, "websocket.interval");
  const transportBar = parseKlineBar(record.data, "websocket.data");
  const time = toEpochSeconds(transportBar.time);
  if (time === null) throw new ApiPayloadError("websocket.data.time", "expected unix seconds");
  const data: KlineBar = { ...transportBar, time };
  return { ...record, type: "kline", interval, data };
}

export function parseKlineStreamMessage(value: unknown): ParsedStreamMessage {
  const record = expectRecord(value, "websocket");
  const type = expectNonEmptyString(record.type, "websocket.type");

  if (type === "stream_status") {
    return { kind: "status", message: { ...record, type } };
  }
  if (
    type === "subscribed" ||
    type === "unsubscribed" ||
    type === "connected" ||
    type === "warning" ||
    type === "error"
  ) {
    return { kind: "control", message: parseControlMessage(record, type) };
  }
  if (type === "backfill_completed") {
    return { kind: "backfill", message: parseBackfillMessage(record) };
  }
  if (type === "kline") {
    return { kind: "kline", message: parseKlineMessage(record) };
  }
  throw new ApiPayloadError("websocket.type", `unsupported message type ${JSON.stringify(type)}`);
}
