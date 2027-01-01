import { computeIndicatorRangeBatch } from "../../services/indicatorApi.js";
import { createLiveBuiltinCompute } from "./builtinIncrementalCompute.js";
import { buildSeriesWindowKey } from "../market-data/window/seriesWindowKey.js";
import type { MarketSeries, KlineBar } from "../market-data/marketDataTypes.js";
import type { SharedMarketCache } from "../market-data/manager/sharedMarketCache.js";
import type { ForegroundPreloadGate } from "../market-data/foregroundPreloadGate.js";
import { klineSeriesIdentityKey } from "../market-data/klineSeriesIdentity.js";
import { routeIndicatorComputeBatch } from "./frontendScriptBatch.js";
import { awaitIndicatorComputations } from "./indicatorComputeSettlement.js";
import type { IndicatorComputeBatchExecutor } from "./indicatorComputeController.js";
import { createIndicatorCacheInputSource } from "./indicatorInputBinding.js";
import { IndicatorResultManager } from "./indicatorResultManager.js";
import { IndicatorInputRanges } from "./indicatorInputRanges.js";
import { createIndicatorBatchKey, IndicatorRequestBroker, indicatorRequestKey } from "./indicatorRequestBroker.js";
import type { IndicatorComputeRequest, IndicatorPayloadEnvelope, IndicatorRangeRequest, IndicatorRangeBatchResponse } from "./indicatorTypes.js";
import type { SharedIndicatorStreamCoordinator } from "./sharedIndicatorStreamCoordinator.js";

export interface IndicatorDataManagerOptions {
  cache: SharedMarketCache;
  gate: ForegroundPreloadGate;
  streams?: SharedIndicatorStreamCoordinator | null;
  /** Replaces the whole compute route, browser scripts included. */
  compute?: IndicatorComputeBatchExecutor;
  /** The backend behind the default route; defaults to HTTP compute. */
  backendCompute?: IndicatorComputeBatchExecutor;
  range?: (options: { requests: IndicatorRangeRequest[]; signal: AbortSignal }) => Promise<IndicatorRangeBatchResponse>;
  coalesceMs?: number;
}

/** An explicit recompute must reach the server even when the browser could
 * advance the builtin locally. The flag never goes on the wire. */
type ManagedComputeRequest = IndicatorComputeRequest & { forceBuiltinValidation?: boolean };

interface BatchInput {
  seriesKey: string;
  replayContext: IndicatorComputeRequest["replayContext"];
  group: string;
  current(): boolean;
  clone(request: ManagedComputeRequest): ManagedComputeRequest;
}

/** One workspace entrance for live indicator IO. The transport does not inherit
 * a chart's request scope, generation, client IDs or cancellation controller. */
export class IndicatorDataManager {
  readonly inputSource;
  readonly results: IndicatorResultManager;
  readonly inputs: IndicatorInputRanges;
  readonly streams: SharedIndicatorStreamCoordinator | null;
  private readonly scope = `indicator-flow:${crypto.randomUUID()}`;
  private nextRequest = 0;
  private disposed = false;
  private readonly ranges: IndicatorRequestBroker<IndicatorRangeRequest, IndicatorPayloadEnvelope>;
  private readonly computes: IndicatorRequestBroker<ManagedComputeRequest, IndicatorPayloadEnvelope>;
  /** Per workspace, so local builtin state ends with the workspace. */
  private readonly builtins: IndicatorComputeBatchExecutor;

  constructor(readonly options: IndicatorDataManagerOptions) {
    this.builtins = createLiveBuiltinCompute(options.backendCompute);
    this.inputSource = createIndicatorCacheInputSource(options.cache);
    this.inputs = new IndicatorInputRanges(options.cache);
    this.results = new IndicatorResultManager(this.inputSource);
    this.streams = options.streams ?? null;
    this.ranges = new IndicatorRequestBroker({
      ...(options.coalesceMs === undefined ? {} : { coalesceMs: options.coalesceMs }),
      send: async (requests, signal) => {
        const physical = requests.map(request => ({ ...request, clientId: this.id(),
          requestScope: this.scope, requestGeneration: 1 }));
        const response = await (options.range ?? computeIndicatorRangeBatch)({ requests: physical, signal });
        if (response.results.length !== physical.length || response.results.some((item, index) => item.clientId !== physical[index]!.clientId)) {
          throw new Error("Indicator range response identity mismatch");
        }
        return response.results.map(item => item.payload);
      },
    });
    this.computes = new IndicatorRequestBroker({
      ...(options.coalesceMs === undefined ? {} : { coalesceMs: options.coalesceMs }),
      send: async (requests, signal, publish) => {
        // The broker's group proves exact OHLCV equality; the wire API also
        // requires all jobs to reference the same owned input array.
        const ohlcv = requests[0]!.ohlcv;
        const jobs = requests.map(({ forceBuiltinValidation: _force, ...request }) => {
          void _force;
          const id = this.id(); return { clientId: id, jobKey: id, request: { ...request, ohlcv } };
        });
        const indexes = new Map(jobs.map((job, index) => [job.jobKey, index]));
        const response = await (options.compute ?? (input => routeIndicatorComputeBatch(input, this.builtins)))({
          jobs, signal, force: requests.some(request => request.forceBuiltinValidation === true), onResults: results => {
            for (const item of results) {
              const index = indexes.get(item.jobKey);
              if (index === undefined || item.clientId !== jobs[index]!.clientId) throw new Error("Indicator compute response identity mismatch");
              publish(index, item.payload);
            }
          },
        });
        const results = new Map(response.results.map(item => [item.jobKey, item]));
        if (response.results.length !== jobs.length || results.size !== jobs.length
          || jobs.some(job => results.get(job.jobKey)?.clientId !== job.clientId)) throw new Error("Indicator compute response identity mismatch");
        return jobs.map(job => results.get(job.jobKey)!.payload);
      },
    });
  }

  range = (request: IndicatorRangeRequest, speculative = false): Promise<IndicatorPayloadEnvelope> => {
    const series = this.series(request);
    const closed = this.options.cache.read(series, { finalOnly: true }).rows.at(-1);
    const version = this.inputSource.capture(series, Math.min(request.end, Number(closed?.time ?? request.end)));
    const { clientId: _clientId, customId: _customId, signal, requestScope: _scope,
      requestGeneration: _generation, reason: _reason, ...semantic } = request;
    void _clientId; void _customId; void _scope; void _generation; void _reason;
    const promise = this.ranges.request({
      key: indicatorRequestKey({ ...semantic, ...(!request.script?.trim() && request.customId ? { customId: request.customId } : {}),
        seriesIdentity: klineSeriesIdentityKey(series.exchange, series) }),
      group: String(buildSeriesWindowKey(series)), request: { ...semantic, clientId: "pending",
        ...(request.customId === undefined ? {} : { customId: request.customId }) },
      signal, speculative, current: () => version.isCurrent(),
    });
    return this.foreground(promise, speculative);
  };

  compute: IndicatorComputeBatchExecutor = options => this.computeDemand(options);

  computeDemand(options: Parameters<IndicatorComputeBatchExecutor>[0], speculative = false): ReturnType<IndicatorComputeBatchExecutor> {
    const batchKey = createIndicatorBatchKey();
    const inputs = new WeakMap<IndicatorComputeRequest["ohlcv"], BatchInput>();
    const results = options.jobs.map(job => {
      const request = job.request, series = this.series(request);
      const seriesKey = String(buildSeriesWindowKey(series));
      const { ohlcv, replayContext } = request;
      let input = inputs.get(ohlcv);
      if (!input || input.seriesKey !== seriesKey || input.replayContext !== replayContext) {
        // One version check and one owned array per shared input. Revalidate
        // at every broker boundary and clone each job's own parameters.
        const inputCurrent = this.computeInputCurrent(series, ohlcv as KlineBar[]);
        let owned: IndicatorComputeRequest["ohlcv"] | undefined;
        input = {
          seriesKey, replayContext,
          group: batchKey({ series: seriesKey, ohlcv, replayContext }),
          current: () => !this.disposed && inputCurrent(),
          clone: ({ ohlcv: rows, ...metadata }) => ({
            ...structuredClone(metadata), ohlcv: owned ??= structuredClone(rows),
          }),
        };
        inputs.set(ohlcv, input);
      }
      const { current, group } = input;
      // Only the default live executor guarantees parsed builtin point records.
      const liveBuiltin = !this.options.compute && !this.options.backendCompute
        && request.mode === "builtin" && request.language === undefined && request.script === undefined
        && request.replayContext === undefined && request.chartInput === undefined;
      const ticket = this.results.captureCompute(request);
      const cached = options.force ? null : this.results.reuseCompute(ticket);
      return (cached ? Promise.resolve(cached) : this.computes.request({
        key: batchKey({ ...request, seriesIdentity: klineSeriesIdentityKey(series.exchange, series) }),
        group, request: { ...request, forceBuiltinValidation: options.force === true }, signal: options.signal, speculative,
        current,
      }, input.clone)).then(payload => {
        if (options.signal?.aborted || !current()) throw new DOMException("Indicator input changed", "AbortError");
        payload = cached ?? this.results.publishCompute(ticket, payload, liveBuiltin ? "live-builtin" : "standard");
        const result = { clientId: job.clientId, jobKey: job.jobKey, payload };
        options.onResults?.([result]); return result;
      });
    });
    return this.foreground(awaitIndicatorComputations(results).then(results => ({ ok: true, results })), speculative);
  }

  diagnostics() { return { range: this.ranges.diagnostics(), compute: this.computes.diagnostics(), inputs: this.inputs.diagnostics(), results: this.results.diagnostics() }; }
  dispose(): void { this.disposed = true; this.ranges.dispose(); this.computes.dispose(); this.inputs.dispose(); this.results.dispose(); }
  private id(): string { return `${this.scope}:${++this.nextRequest}`; }
  private computeInputCurrent(series: MarketSeries, rows: KlineBar[]): () => boolean {
    const last = rows.at(-1);
    if (last?.is_closed !== false) {
      const version = this.inputSource.captureProvided(series, rows);
      return () => version?.isCurrent() === true;
    }
    // Live JS intentionally holds one forming sample while it computes. Tick
    // updates may not starve that preview; closed input, finality, corrections
    // and disconnects remain strict. The result cache separately requires an
    // exact full-input stamp and never certifies a superseded forming sample.
    const closed = rows.slice(0, -1);
    const lastTime = Number(last.time);
    const version = closed.length ? this.inputSource.captureProvided(series, closed)
      : this.inputSource.capture(series, lastTime - 1, lastTime);
    return () => version?.isCurrent() === true
      && this.options.cache.read(series, { from: lastTime, to: lastTime }).rows[0]?.is_closed === false;
  }
  private series(request: Pick<IndicatorComputeRequest, "exchange" | "marketType" | "symbol" | "interval" | "seriesIdentity">): MarketSeries {
    return { ...request.seriesIdentity, exchange: request.exchange || "binance", marketType: request.marketType || "spot",
      symbol: request.symbol || "", interval: request.interval || "" };
  }
  private foreground<T>(promise: Promise<T>, speculative: boolean): Promise<T> {
    if (speculative) return promise;
    // Join first: preempting the warm consumer cannot cancel this demand.
    const lease = this.options.gate.enterForeground(this.id());
    return promise.finally(() => lease.release());
  }
}
