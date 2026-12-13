import { isFrontendScript } from "./frontendScriptContract.js";
import { computeFrontendScript, FRONTEND_SCRIPT_CONCURRENCY } from "./frontendScriptRuntime.js";
import { awaitIndicatorComputations } from "./indicatorComputeSettlement.js";
import type { IndicatorComputeBatchExecutor } from "./indicatorComputeController.js";
import type { IndicatorComputeBatchItem } from "./indicatorTypes.js";

/** Intercept before either the live backend executor or replay executor. */
export async function routeIndicatorComputeBatch(
  options: Parameters<IndicatorComputeBatchExecutor>[0],
  hosted: IndicatorComputeBatchExecutor,
  frontend = computeFrontendScript,
) {
  const browserJobs = options.jobs.filter(job => isFrontendScript(job.request));
  const hostedJobs = options.jobs.filter(job => !isFrontendScript(job.request));
  // Pull work as hosts drain. Other charts can enter the shared FIFO between
  // jobs, and a cancelled batch never enqueues its remaining scripts.
  const remaining = browserJobs.values();
  const run = async () => {
    const results: IndicatorComputeBatchItem[] = [];
    for (const job of remaining) {
      const payload = await frontend(job.request, options.signal);
      const result = { clientId: job.clientId, jobKey: job.jobKey, payload };
      options.onResults?.([result]);
      results.push(result);
    }
    return results;
  };
  const browser = awaitIndicatorComputations(Array.from({
    length: Math.min(browserJobs.length, FRONTEND_SCRIPT_CONCURRENCY),
  }, run));
  const server = hostedJobs.length ? hosted({ ...options, jobs: hostedJobs })
    : Promise.resolve({ ok: true, results: [] as IndicatorComputeBatchItem[] });
  const [local, remote] = await awaitIndicatorComputations([browser, server] as const);
  const results = [...local.flat(), ...remote.results];
  const byKey = new Map(results.map(item => [item.jobKey, item]));
  if (results.length !== options.jobs.length || byKey.size !== options.jobs.length
    || options.jobs.some(job => byKey.get(job.jobKey)?.clientId !== job.clientId)) {
    throw new Error("Indicator compute response identity mismatch");
  }
  return { ok: true, results: options.jobs.map(job => byKey.get(job.jobKey)!) };
}
