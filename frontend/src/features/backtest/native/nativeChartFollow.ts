import type { ChartSession } from "../../chart-session/chartSessionTypes.js";
import { preparationRequest, waitForPreparation, type PreparationJob } from "../../data-preparation/api.js";
import { isLegacyKlineSeriesIdentity, klineSeriesIdentityField, klineSeriesIdentityKey } from "../../market-data/klineSeriesIdentity.js";
import type { StrategyDataManager } from "../../market-data/manager/strategyDataManager.js";
import type { ChartContextResolution } from "../backtestApi.js";
import { fixedIntervalMs, followInputKey, type FollowRange, type ScriptFollowBase } from "../follow/scriptFollow.js";
import { FOLLOW_OF_HEADER, nativeApi, nativeTerminal, nativeTimeframe, type NativeExecutionMode, type NativeRun } from "./nativeBacktestApi.js";
import { freezeAdvancedInputs, restoreAdvancedInputs, type AdvancedInputs } from "./nativeInputs.js";
import { restorePreparationContexts, type NativePreparationContext } from "./nativePreparationInputs.js";

export type ChartRangeMode = "loaded" | "manual";
type Bindings = { rangeMode?: ChartRangeMode } & (
  | { route: "chart"; advanced: Pick<AdvancedInputs, "contexts" | "magnifier"> }
  | { route: "prepare"; contexts: NativePreparationContext[]; executionKeys: string[] });

/** Only store the bindings the immutable run lacks, never another source or uploaded account data. */
export function followBindings(session: ChartSession, baseId: string, bindings: Bindings): string {
  return JSON.stringify({ baseId, series: klineSeriesIdentityKey(session.exchange, session), ...bindings });
}

function readBindings(raw: string | undefined, session: ChartSession, baseId: string): Bindings | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Record<string, unknown>;
    if (value.baseId !== baseId || value.series !== klineSeriesIdentityKey(session.exchange, session)) return null;
    if (value.rangeMode === "manual") return null;
    const tracking = value.rangeMode === "loaded" ? { rangeMode: "loaded" as const } : {};
    if (value.route === "chart" && value.advanced && typeof value.advanced === "object"
      && "contexts" in value.advanced && Array.isArray(value.advanced.contexts) && "magnifier" in value.advanced) {
      const advanced = restoreAdvancedInputs(value.advanced, true);
      if (value.advanced.magnifier && !advanced.magnifier) return null;
      return { ...tracking, route: "chart", advanced };
    }
    if (value.route === "prepare" && Array.isArray(value.contexts) && Array.isArray(value.executionKeys)
      && value.executionKeys.every((key: unknown) => typeof key === "string")) {
      const contexts = restorePreparationContexts(value.contexts);
      if (contexts.length === value.contexts.length) return { ...tracking, route: "prepare", contexts, executionKeys: value.executionKeys as string[] };
    }
  } catch { /* An unreadable binding cannot be reconstructed from the current editor. */ }
  return null;
}

/** Rebuild from the shown run's frozen inputs, including on a cold chart mount.
 * The follow header always identifies the user's run, never the latest rebuild. */
export function nativeChartFollow(run: NativeRun, baseId: string, session: ChartSession, mode: NativeExecutionMode,
  manager: Pick<StrategyDataManager, "createNativeRun" | "followNativeRun">, raw?: string): ScriptFollowBase<NativeRun> | null {
  const bindings = readBindings(raw, session, baseId);
  // Calendar ranges use actual boundaries from the window, never a fixed-duration increment.
  const intervalMs = fixedIntervalMs(session.interval) ?? (bindings?.rangeMode === "loaded" ? 0 : null);
  const config = run.config;
  if (intervalMs === null || !config || config.language !== "pine" || (run.execution_mode ?? "NATIVE") !== mode
    || config.exchange !== session.exchange || config.market_type !== session.marketType || config.interval !== session.interval
    || config.context?.symbol !== `${session.exchange.toUpperCase()}:${session.symbol}`
    || config.context.timeframe !== nativeTimeframe(session.interval)) return null;
  const { start_time_ms: startMs, end_time_ms: coveredEndMs } = config;
  if (startMs == null || coveredEndMs == null || !Number.isSafeInteger(startMs) || !Number.isSafeInteger(coveredEndMs)
    || startMs < 0 || coveredEndMs <= startMs) return null;
  // Older charts lack the extra bindings. Only a simple default series is unambiguous.
  if (!bindings && (raw || config.contexts?.length || config.magnifier || !isLegacyKlineSeriesIdentity(session.exchange, session))) return null;
  if (bindings?.route === "chart" && (bindings.advanced.contexts.length !== (config.contexts?.length ?? 0)
    || Boolean(bindings.advanced.magnifier) !== Boolean(config.magnifier))) return null;
  const market = { exchange: session.exchange, market_type: session.marketType };
  const chartContext = (range: FollowRange) => ({ ...market, symbol: session.symbol, interval: session.interval,
    range_mode: "CUSTOM", ...range, fidelity_preference: "FAST", ...klineSeriesIdentityField(session.exchange, session) });
  const context = config.context;
  return {
    startMs, coveredEndMs, intervalMs, loadedRange: bindings?.rangeMode === "loaded",
    async rebuild(range, signal) {
      let created: NativeRun | undefined;
      if (bindings?.route === "prepare") {
        const execution = Object.fromEntries(Object.entries(config).filter(([key]) => bindings.executionKeys.includes(key)));
        const submission = {
          language: config.language, source: config.source, parameters: config.parameters,
          libraries: config.libraries, host_inputs: config.host_inputs, context: chartContext(range),
          ...(config.signal_chart ? { signal_chart: config.signal_chart } : {}),
          ...(config.currency_rates ? { currency_rates: config.currency_rates } : {}),
          ...(context.metadata ? { chart_metadata: context.metadata } : {}),
          ...(mode === "CANDLESCOPE" ? { execution } : {}),
          contexts: bindings.contexts.map(row => ({ ...row, binding_symbol: row.binding_symbol.trim() || undefined })),
        };
        const job = await preparationRequest<PreparationJob>("/native-strategy", {
          method: "POST", headers: { "Content-Type": "application/json", [FOLLOW_OF_HEADER]: baseId }, signal,
          body: JSON.stringify({ ...submission, idempotency_key: await followInputKey({ route: "/native-strategy", ...submission }) }),
        });
        created = (await waitForPreparation(job, () => undefined, signal)).result?.native_run;
      } else {
        const resolved = await nativeApi<ChartContextResolution>("/chart-context/resolve", chartContext(range), undefined, signal);
        if (resolved.status !== "READY") return null;
        const extra = bindings ? await freezeAdvancedInputs({ ...bindings.advanced, libraries: "{}" }, "pine", { ...range, ...market }) : null;
        const payload = { ...config, ...range, dataset_id: resolved.dataset_id, data_epoch: resolved.data_epoch,
          snapshot_hash: resolved.snapshot_hash, ...(extra ? { contexts: extra.contexts, magnifier: extra.magnifier } : {}) };
        created = await manager.createNativeRun(mode, payload, await followInputKey({ mode, ...payload }), signal, { followOf: baseId });
      }
      if (!created) return null;
      const result = nativeTerminal(created.state) ? created : await manager.followNativeRun(created, () => undefined, signal);
      if (result.state !== "COMPLETED") throw new Error(result.error?.message ?? result.state);
      return result;
    },
    extendable: value => value.follow?.extendable === true,
  };
}
