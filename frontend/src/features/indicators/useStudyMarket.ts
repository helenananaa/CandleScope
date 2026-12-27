import { useCallback, useEffect, useMemo, useState } from "react";
import { parseIntervalSeconds } from "../../utils/intervals.js";
import type { IndicatorDefinition } from "./indicatorTypes.js";
import type { StudyBar } from "./studyCalculation.js";
import { studySpec } from "./studyCatalog.js";
import type { StudyContext } from "./useChartStudies.js";
import type { StudyResult } from "./studyWorker.js";
import { blank } from "./studyMath.js";

export interface MarketSample {
  time: number;
  value: number;
}
export function alignMarketSamples(
  rows: readonly StudyBar[],
  samples: MarketSample[],
  code: string,
  intervalSeconds: number,
  sampleSeconds = intervalSeconds,
) {
  const ordered = [
    ...new Map(
      samples.filter((s) => Number.isFinite(s.time) && Number.isFinite(s.value)).map((s) => [s.time, s]),
    ).values(),
  ].sort((a, b) => a.time - b.time);
  const values = blank(rows.length);
  let cursor = 0,
    previous: MarketSample | undefined;
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i]!,
      start = row.time * 1000;
    const end = Math.min(start + intervalSeconds * 1000, (rows[i + 1]?.time ?? Infinity) * 1000);
    let last: number | undefined,
      delta = 0,
      seen = false;
    while (cursor < ordered.length && ordered[cursor]!.time < end) {
      const sample = ordered[cursor++]!;
      if (sample.time >= start) {
        if (previous && sample.time - previous.time <= sampleSeconds * 1000 * 1.5) {
          delta += sample.value - previous.value;
          seen = true;
        }
        last = sample.value;
      }
      previous = sample;
    }
    if (code === "OI_DELTA") {
      if (seen) values[i] = delta;
    } else if (last !== undefined) values[i] = code === "FUNDING_HEAT" ? last * 100 : last;
  }
  return values;
}

export type MarketReader = {
  resolveOpenInterestPeriod(interval: string): string;
  readMarket(
    code: string,
    identity: { exchange: string; marketType: string; symbol: string },
    period: string,
    startMs: number,
    endMs: number,
    signal: AbortSignal,
    publish?: (page: MarketSample[]) => void,
  ): Promise<MarketSample[]>;
};

export function marketWindow(range: unknown, first: number, last: number, step: number, sampleStep: number) {
  const time = (range as { time?: { from?: number; to?: number } } | null)?.time;
  const visibleStart =
    typeof time?.from === "number" && Number.isFinite(time.from) ? time.from : Math.max(first, last - 499 * step);
  const visibleEnd = typeof time?.to === "number" && Number.isFinite(time.to) ? time.to : last;
  // Round to blocks of samples, so every pixel of panning does not make a
  // different history query. Include a predecessor for the first OI delta.
  const block = sampleStep * 100;
  const from = Math.max(first, Math.floor(visibleStart / block) * block);
  const to = Math.min(last, Math.ceil(visibleEnd / block) * block);
  if (to < from) return null;
  return { startMs: Math.max(0, from - sampleStep) * 1000, endMs: (to + step) * 1000 - 1 };
}
type MarketPage = { samples: MarketSample[]; error?: string };
export function useStudyMarket(
  context: StudyContext,
  items: IndicatorDefinition[],
  rows: StudyBar[],
  zh: boolean,
) {
  const { exchange, marketType, symbol, interval, provided, getRange } = context;
  const step = parseIntervalSeconds(interval) ?? 60;
  const reader = context.market;
  const period = reader?.resolveOpenInterestPeriod(interval) ?? interval;
  const sampleStep = parseIntervalSeconds(period) ?? step;
  const first = rows[0]?.time,
    last = rows.at(-1)?.time;
  const codes = [
    ...new Set(
      items.flatMap((item) =>
        item.visible !== false && studySpec(item)?.category === "contract-data" ? [item.engineName!] : [],
      ),
    ),
  ]
    .sort()
    .join(",");
  const key = JSON.stringify([exchange, marketType, symbol, interval, provided]);
  const [requested, setRequested] = useState<{ key: string; startMs: number; endMs: number } | null>(null);
  const ensure = useCallback(
    (range: unknown) => {
      if (!codes || !reader || provided || marketType === "spot" || first === undefined || last === undefined)
        return;
      const bounds = marketWindow(range, first, last, step, sampleStep);
      if (bounds)
        setRequested((old) =>
          old?.key === key && old.startMs === bounds.startMs && old.endMs === bounds.endMs
            ? old
            : { key, ...bounds },
        );
    },
    [codes, reader, provided, marketType, first, last, step, sampleStep, key],
  );
  useEffect(() => {
    if (codes) ensure(getRange?.());
  }, [ensure, codes, getRange]);
  const bounds =
    requested?.key === key
      ? requested
      : first !== undefined && last !== undefined
        ? marketWindow(null, first, last, step, sampleStep)
        : null;
  const startMs = bounds?.startMs,
    endMs = bounds?.endMs;
  const request = { reader, exchange, marketType, symbol, period, provided, zh, startMs, endMs };
  const oi = useMarketHistory("OI_DELTA", codes.includes("OI_DELTA"), request);
  const ratio = useMarketHistory("LSR", codes.includes("LSR"), request);
  const funding = useMarketHistory("FUNDING_HEAT", codes.includes("FUNDING_HEAT"), request);
  const results = useMemo(() => {
    const results = new Map<string, StudyResult>();
    for (const [code, page] of [
      ["OI_DELTA", oi],
      ["LSR", ratio],
      ["FUNDING_HEAT", funding],
    ] as const) {
      if (!page) continue;
      const values = alignMarketSamples(rows, page.samples, code, step, sampleStep);
      const available = values.some(Number.isFinite);
      const error =
        page.error ?? (available ? null : zh ? "当前区间没有可用的合约采样" : "No observations in this range");
      results.set(code, { id: code, plots: available ? [values] : [], ...(error ? { error } : {}) });
    }
    return results;
  }, [oi, ratio, funding, rows, step, sampleStep, zh]);
  return { results, ensure };
}

interface HistoryRequest {
  reader: MarketReader | undefined;
  exchange: string;
  marketType: string;
  symbol: string;
  period: string;
  provided: boolean;
  zh: boolean;
  startMs: number | undefined;
  endMs: number | undefined;
}

// Each derivative channel owns its own admission, cancellation and partial
// results. Adding funding must not restart or clear an ongoing OI backfill.
function useMarketHistory(code: string, enabled: boolean, request: HistoryRequest): MarketPage | null {
  const { reader, exchange, marketType, symbol, period, provided, zh, startMs, endMs } = request;
  const key = JSON.stringify([exchange, marketType, symbol, period, provided, code]);
  const [data, setData] = useState<(MarketPage & { key: string }) | null>(null);
  useEffect(() => {
    if (!enabled || !reader || provided || startMs === undefined || endMs === undefined) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;
    let covered = false;
    const publish = (samples: MarketSample[], error?: string) => {
      if (signal.aborted) return;
      setData((previous) => {
        const prior = previous?.key === key ? previous.samples : [];
        const merged = new Map(prior.map((sample) => [sample.time, sample]));
        for (const sample of samples) merged.set(sample.time, sample);
        return { key, samples: [...merged.values()].slice(-10000), ...(error ? { error } : {}) };
      });
    };
    const load = async () => {
      const end = Math.min(Date.now(), endMs);
      let retry = false;
      try {
        // After a successful acquisition refresh only the tail. History pages
        // already received remain visible if a later page or refresh fails.
        const start = covered ? Math.max(startMs, end - 86400000 + 1) : startMs;
        const samples =
          start > end
            ? []
            : await reader.readMarket(code, { exchange, marketType, symbol }, period, start, end, signal, publish);
        publish(samples);
        covered = true;
      } catch {
        if (signal.aborted) return;
        retry = true;
        publish([], zh ? "部分行情暂时不可用，稍后重试" : "Some data is temporarily unavailable. Retrying later.");
      }
      if (!signal.aborted && (endMs >= Date.now() || retry)) timer = setTimeout(() => void load(), 60000);
    };
    timer = setTimeout(() => void load(), 300);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [enabled, reader, provided, code, startMs, endMs, exchange, marketType, symbol, period, key, zh]);
  if (!enabled) return null;
  return data?.key === key ? data : null;
}
