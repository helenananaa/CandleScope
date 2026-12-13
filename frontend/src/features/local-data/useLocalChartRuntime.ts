import { describeError } from "../../i18n/serverErrors.js";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../i18n/index.js";
import { SeriesDataFeed } from "../market-data/feed/seriesDataFeed.js";
import type { FeedResult, AppliedKlineResult } from "../market-data/klineContracts.js";
import type { EpochSeconds, MarketSeries } from "../market-data/marketDataTypes.js";
import { SeriesWindowStore } from "../market-data/window/seriesWindowStore.js";
import { parseIntervalSeconds } from "../../utils/intervals.js";
import { localAnalysisBarTime } from "./localAnalysisMarkerSource.js";
import { LocalKlineApi } from "./localDataApi.js";
import type { LocalDatasetManifest } from "./localDataTypes.js";
import type { ChartDataCommitMeta } from "../market-data/useChartDataRuntime.js";


export interface LocalChartRuntime {
  seriesStore: SeriesWindowStore;
  loading: boolean;
  loadingMore: boolean;
  error: string | null;
  hasMoreLeft: boolean;
  loadMoreLeft(oldestLoadedTime?: EpochSeconds | null): Promise<void>;
  restoreLatestWindow(): Promise<boolean>;
  focusTime(time: number): Promise<number | null>;
  retry(): void;
}

function resultHasMore(result: FeedResult | AppliedKlineResult): boolean {
  return result.has_more === true;
}

export function buildLocalChartDataMeta(
  seriesStore: SeriesWindowStore,
  status: "loading" | "ready",
  observedVersion = Number(seriesStore.version),
): ChartDataCommitMeta {
  const description = seriesStore.describe();
  return {
    version: observedVersion,
    status,
    source: "local_dataset",
    seriesKey: seriesStore.seriesKey,
    bars: description.bars,
    firstTime: description.firstTime,
    lastTime: description.lastTime,
    coverage: {
      from: description.coverage.firstTime,
      to: description.coverage.lastTime,
      bars: description.coverage.bars,
    },
    committedAt: null,
    optimistic: false,
    historyComplete: true,
    dataRevision: seriesStore.seriesKey,
  };
}

export function useLocalChartRuntime(
  manifest: LocalDatasetManifest,
  interval: string = manifest.interval,
): LocalChartRuntime {
  const lifetime = useRef<AbortSignal | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [hasMoreLeft, setHasMoreLeft] = useState(true);
  const series = useMemo<MarketSeries>(() => ({
    exchange: "local",
    marketType: manifest.dataset_id,
    symbol: manifest.symbol,
    interval,
  }), [interval, manifest.dataset_id, manifest.symbol]);
  const seriesStore = useMemo(() => new SeriesWindowStore({
    intervalSeconds: parseIntervalSeconds(interval),
    seriesKey: `local:${manifest.dataset_id}:${manifest.data_epoch}:${interval}`,
  }), [interval, manifest.data_epoch, manifest.dataset_id]);
  const feed = useMemo(() => new SeriesDataFeed({
    api: new LocalKlineApi(manifest.dataset_id, manifest.data_epoch),
    getActiveSeries: () => series,
    isActiveSeries: (candidate) => (
      candidate.exchange === series.exchange
      && candidate.marketType === series.marketType
      && candidate.symbol === series.symbol
      && candidate.interval === series.interval
    ),
    commitMergedChartData: (_symbol, _interval, rows) => {
      seriesStore.applyRange(rows, { source: "local_dataset" });
    },
    commitPatchedChartData: (_symbol, _interval, rows) => {
      seriesStore.applyRange(rows, { source: "local_dataset" });
    },
  }), [manifest.dataset_id, manifest.data_epoch, series, seriesStore]);

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller.signal;
    feed.beginEpoch(series);
    seriesStore.clear({ source: "local_dataset_switch" });
    setLoading(true);
    setLoadingMore(false);
    setError(null);
    void feed.getHistory(series, {
      countBack: 2_000,
      commit: "active",
      signal: controller.signal,
      source: "local-initial",
    }).then((result) => {
      if (controller.signal.aborted) return;
      setHasMoreLeft(resultHasMore(result));
    }).catch((reason: unknown) => {
      if (controller.signal.aborted) return;
      setError(reason instanceof Error ? describeError(reason, reason.message) : t("local.err.readFailed"));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => {
      controller.abort();
      feed.cancelSeriesRequests(series);
    };
  }, [attempt, feed, series, seriesStore]);

  const loadMoreLeft = useCallback(async (oldestLoadedTime?: EpochSeconds | null) => {
    const signal = lifetime.current;
    if (!signal || signal.aborted || loadingMore || !hasMoreLeft) return;
    const before = oldestLoadedTime ?? seriesStore.first()?.time ?? undefined;
    if (before === undefined) return;
    setLoadingMore(true);
    setError(null);
    try {
      const result = await feed.getBefore(series, {
        before,
        bars: 1_000,
        commit: "active",
        source: "local-before",
        signal,
      });
      if (!signal.aborted && !result.stale) setHasMoreLeft(resultHasMore(result));
    } catch (reason) {
      if (!signal.aborted) setError(reason instanceof Error ? describeError(reason, reason.message) : t("local.err.readOlderFailed"));
    } finally {
      if (!signal.aborted) setLoadingMore(false);
    }
  }, [feed, hasMoreLeft, loadingMore, series, seriesStore]);

  const restoreLatestWindow = useCallback(async (): Promise<boolean> => {
    const signal = lifetime.current;
    if (!signal || signal.aborted || loading || loadingMore || !seriesStore.rightTruncated) return false;
    const version = seriesStore.version;
    setLoadingMore(true);
    setError(null);
    try {
      // Keep the historical window visible until the full tail read succeeds.
      // A normal merge could splice two distant ranges and leave the right fence set.
      const result = await feed.getHistory(series, {
        countBack: 2_000, commit: "none", signal, source: "local-restore-latest",
      });
      if (signal.aborted || result.stale || seriesStore.version !== version || !result.rows.length) return false;
      seriesStore.replace(result.rows, { source: "local_dataset" });
      setHasMoreLeft(resultHasMore(result));
      return true;
    } catch (reason) {
      if (!signal.aborted) setError(reason instanceof Error ? describeError(reason, reason.message) : t("local.err.readFailed"));
      return false;
    } finally {
      if (!signal.aborted) setLoadingMore(false);
    }
  }, [feed, loading, loadingMore, series, seriesStore]);

  const focusTime = useCallback(async (time: number): Promise<number | null> => {
    const signal = lifetime.current;
    if (!signal || signal.aborted || !Number.isFinite(time) || time <= 0) return null;
    const loaded = localAnalysisBarTime(seriesStore, time, interval);
    if (loaded !== null) return loaded;
    const intervalSeconds = parseIntervalSeconds(interval) ?? 60;
    const radius = Math.max(intervalSeconds * 120, 3_600);
    setLoadingMore(true);
    setError(null);
    try {
      await feed.getRange(series, {
        startSec: Math.max(1, time - radius) as EpochSeconds,
        endSec: (time + radius) as EpochSeconds,
        repair: "none",
        strict: false,
        commit: "active",
        source: "local-analysis-focus",
        maxPages: 2,
        signal,
      });
      if (signal.aborted) return null;
      const target = localAnalysisBarTime(seriesStore, time, interval);
      if (target === null) setError(t("local.err.markerNotInData"));
      return target;
    } catch (reason) {
      if (!signal.aborted) setError(reason instanceof Error ? describeError(reason, reason.message) : t("local.err.markerLocate"));
      return null;
    } finally {
      if (!signal.aborted) setLoadingMore(false);
    }
  }, [feed, interval, series, seriesStore]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);
  return {
    seriesStore,
    loading,
    loadingMore,
    error,
    hasMoreLeft,
    loadMoreLeft,
    restoreLatestWindow,
    focusTime,
    retry,
  };
}
