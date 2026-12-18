import { useCallback, useMemo, useSyncExternalStore } from "react";
import {
  canonicalizeIntervalValue,
  intervalWithAnchor,
  intervalSemanticSignature,
  parseIntervalSeconds,
} from "../../utils/intervals.js";
import type {
  AddCustomIntervalOptions,
  AddCustomIntervalResult,
  CustomIntervalRecord,
  CustomIntervalsRuntime,
} from "./chartSessionTypes.js";

const LEGACY_CUSTOM_INTERVALS_KEY = "candlescope-custom-intervals";
const CUSTOM_INTERVAL_RECORDS_KEY = "candlescope-custom-intervals-v2";

function now(): number {
  return Date.now();
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function finiteNumber(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function normalizeRecord(
  item: unknown,
  index = 0,
  timestamp = now(),
): CustomIntervalRecord | null {
  const source = isRecord(item) ? item : null;
  const rawValue = typeof item === "string" ? item : source?.value;
  const value = canonicalizeIntervalValue(rawValue);
  const seconds = parseIntervalSeconds(value);
  if (!value || !seconds) return null;

  return {
    value,
    ...(typeof source?.anchorTimeMs === "number" && Number.isFinite(new Date(source.anchorTimeMs).getTime())
      && intervalWithAnchor(value, source.anchorTimeMs) === value
      ? { anchorTimeMs: source.anchorTimeMs } : {}),
    createdAt: finiteNumber(source?.createdAt, timestamp),
    lastUsedAt: finiteNumber(source?.lastUsedAt, 0),
    usageCount: finiteNumber(source?.usageCount, 0),
    pinned: Boolean(source?.pinned),
    order: finiteNumber(source?.order, index),
  };
}

export function sanitizeCustomIntervalRecords(raw: unknown): CustomIntervalRecord[] {
  if (!Array.isArray(raw)) return [];
  const timestamp = now();
  const recordsBySignature = new Map<string, CustomIntervalRecord>();

  raw.forEach((item, index) => {
    const record = normalizeRecord(item, index, timestamp);
    if (!record) return;
    const signature = intervalSemanticSignature(record.value);
    const existing = recordsBySignature.get(signature);
    if (!existing) {
      recordsBySignature.set(signature, record);
      return;
    }
    recordsBySignature.set(signature, {
      ...existing,
      value: record.value,
      createdAt: Math.min(existing.createdAt, record.createdAt),
      lastUsedAt: Math.max(existing.lastUsedAt, record.lastUsedAt),
      usageCount: existing.usageCount + record.usageCount,
      pinned: existing.pinned || record.pinned,
      order: Math.min(existing.order, record.order),
    });
  });

  return [...recordsBySignature.values()]
    .sort((a, b) => a.order - b.order || a.value.localeCompare(b.value));
}

const listeners = new Set<() => void>();
let snapshot: CustomIntervalRecord[] | undefined;
let stored: string | null | undefined;

function parseRecords(raw: string | null): CustomIntervalRecord[] | null {
  if (raw === null) return null;
  try {
    const value: unknown = JSON.parse(raw);
    return Array.isArray(value) ? sanitizeCustomIntervalRecords(value) : null;
  } catch {
    return null;
  }
}

function readRecords(): CustomIntervalRecord[] {
  try {
    const raw = localStorage.getItem(CUSTOM_INTERVAL_RECORDS_KEY);
    if (snapshot && stored === raw) return snapshot;
    snapshot = parseRecords(raw) ?? parseRecords(localStorage.getItem(LEGACY_CUSTOM_INTERVALS_KEY)) ?? [];
    stored = raw;
  } catch {
    // Storage may be disabled; all charts still share the in-memory edits.
    snapshot ??= [];
  }
  return snapshot;
}

function getSnapshot() {
  return snapshot ?? readRecords();
}

function subscribe(listener: () => void) {
  readRecords();
  listeners.add(listener);
  const refresh = (event: StorageEvent) => {
    if (event.key === null || event.key === CUSTOM_INTERVAL_RECORDS_KEY) {
      readRecords();
      listener();
    }
  };
  window.addEventListener("storage", refresh);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", refresh);
  };
}

function saveAndSetRecords(nextRecords: readonly CustomIntervalRecord[]) {
  const clean = sanitizeCustomIntervalRecords(nextRecords);
  snapshot = clean;
  try {
    const raw = JSON.stringify(clean);
    localStorage.setItem(CUSTOM_INTERVAL_RECORDS_KEY, raw);
    stored = raw;
    localStorage.setItem(LEGACY_CUSTOM_INTERVALS_KEY, JSON.stringify(clean.map(record => record.value)));
  } catch {
    // Retain the session snapshot until the persisted value actually changes.
  }
  for (const listener of listeners) listener();
  return clean;
}

export function useCustomIntervals(): CustomIntervalsRuntime {
  // Commands read synchronously too: two cells can edit before React renders.
  const records = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const values = useMemo(() => records.map((record) => record.value), [records]);

  const addCustomInterval = useCallback((
    interval: unknown,
    options: AddCustomIntervalOptions = {},
  ): AddCustomIntervalResult => {
    const value = canonicalizeIntervalValue(interval);
    const seconds = parseIntervalSeconds(value);
    if (!value || !seconds) return { ok: false, reason: "invalid" };

    const records = readRecords();
    const existing = records.find((record) => record.value === value);
    const timestamp = now();
    if (existing) {
      const next = records.map((record) => (
        record.value === value
          ? {
              ...record,
              pinned: options.pinned ?? record.pinned,
              lastUsedAt: options.markUsed ? timestamp : record.lastUsedAt,
              usageCount: options.markUsed ? record.usageCount + 1 : record.usageCount,
            }
          : record
      ));
      saveAndSetRecords(next);
      return { ok: true, added: false, value, record: next.find((record) => record.value === value) };
    }

    const maxOrder = records.reduce((max, record) => Math.max(max, record.order), -1);
    const record = {
      value,
      ...(options.anchorTimeMs !== undefined && Number.isFinite(new Date(options.anchorTimeMs).getTime())
        && intervalWithAnchor(value, options.anchorTimeMs) === value
        ? { anchorTimeMs: options.anchorTimeMs } : {}),
      createdAt: timestamp,
      lastUsedAt: options.markUsed ? timestamp : 0,
      usageCount: options.markUsed ? 1 : 0,
      pinned: Boolean(options.pinned),
      order: maxOrder + 1,
    };
    const next = saveAndSetRecords([...records, record]);
    return { ok: true, added: true, value, record: next.find((item) => item.value === value) };
  }, []);

  const markIntervalUsed = useCallback((interval: unknown): void => {
    const value = canonicalizeIntervalValue(interval);
    const records = readRecords();
    if (!value || !records.some((record) => record.value === value)) return;
    const timestamp = now();
    saveAndSetRecords(records.map((record) => (
      record.value === value
        ? { ...record, lastUsedAt: timestamp, usageCount: record.usageCount + 1 }
        : record
    )));
  }, []);

  const removeCustomInterval = useCallback((interval: unknown): CustomIntervalRecord | null => {
    const value = canonicalizeIntervalValue(interval);
    const records = readRecords();
    const removed = records.find((record) => record.value === value) || null;
    if (!removed) return null;
    saveAndSetRecords(records.filter((record) => record.value !== value));
    return removed;
  }, []);

  const restoreCustomInterval = useCallback((record: unknown): CustomIntervalRecord | null => {
    const records = readRecords();
    const normalized = normalizeRecord(record, records.length);
    if (!normalized) return null;
    const next = records.some((item) => item.value === normalized.value)
      ? records.map((item) => (item.value === normalized.value ? normalized : item))
      : [...records, normalized];
    saveAndSetRecords(next);
    return normalized;
  }, []);

  const togglePinCustomInterval = useCallback((
    interval: unknown,
  ): CustomIntervalRecord | undefined | null => {
    const value = canonicalizeIntervalValue(interval);
    const records = readRecords();
    const target = records.find((record) => record.value === value);
    if (!target) return null;
    const next = records.map((record) => (
      record.value === value ? { ...record, pinned: !record.pinned } : record
    ));
    saveAndSetRecords(next);
    return next.find((record) => record.value === value);
  }, []);

  const clearCustomIntervals = useCallback((): CustomIntervalRecord[] => {
    const removed = readRecords();
    saveAndSetRecords([]);
    return removed;
  }, []);

  return {
    customIntervalRecords: records,
    savedCustomIntervals: values,
    addCustomInterval,
    markIntervalUsed,
    removeCustomInterval,
    restoreCustomInterval,
    togglePinCustomInterval,
    clearCustomIntervals,
  };
}
