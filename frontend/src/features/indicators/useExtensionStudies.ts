import { candleWindows } from "../plugins/windowIndicator.js";
import { markChartReferences } from "../plugins/studyViewPreferences.js";
import { retryActions } from "./extensionRetry.js";
import { useEffect, useMemo, useSyncExternalStore } from "react";
import { t, type LocaleId } from "../../i18n/index.js";
import { serviceStatus } from "../plugins/serviceLinks.js";
import {
  computeBars, computeClose, currentCatalog, extensionError, extensionMessage, fetchSeries, releaseOutputs, useExtensionCatalog,
  type Market, type SeriesRead,
} from "../plugins/extensionCatalog.js";
import type { BarInput, InputRow, LayerSamples } from "../plugins/indicatorLayers.js";
import { alignObservations, projectExtension, projectLayers, resolveExtension, type LayerPoints } from "./extensionIndicators.js";
import type { IndicatorDefinition, IndicatorFill, IndicatorMarker, IndicatorValuePoint } from "./indicatorTypes.js";
import type { StudyBar } from "./studyCalculation.js";
import type { StudyContext } from "./useChartStudies.js";
import { useReleasePages } from "./replayExtensionStudies.js";

type Binding = NonNullable<ReturnType<typeof resolveExtension>>;
type Slot = { item: IndicatorDefinition; binding: Binding | null };
type Calculation = { rows: StudyBar[]; values: (number | null)[]; outputs?: LayerSamples };
type Value = { series?: SeriesRead; calculation?: Calculation; error?: string };

// Style preferences are never sent to a plugin or used to invalidate numeric results.
function parameters(item: IndicatorDefinition, binding: Binding) {
  if (!binding.indicator.configuration.layers) return item.params ?? {};
  return Object.fromEntries((binding.indicator.configuration.parameters ?? []).map(p =>
    [p.key, Object.hasOwn(item.params ?? {}, p.key) ? item.params?.[p.key] : p.default]));
}

export function chartFields(rows: StudyBar[], input: BarInput): InputRow[] {
  return rows.map(bar => Object.fromEntries(input.fields.map(k => [k, k === "timeMs" ? bar.time * 1000 : bar[k]])));
}
function requestKey({ item, binding }: Slot): string | null {
  if (!binding || item.visible === false || binding.input.type === "candles") return null;
  // All projections of a source consume the same response. Computations have
  // their own parameters and can be edited independently.
  const entry = binding.source ?? binding.indicator;
  return JSON.stringify([entry.kind, entry.pluginId, entry.id, entry.instanceId, entry.credentialRevision,
    binding.source ? null : [item.id, parameters(item, binding)]]);
}

function startStudy(
  item: IndicatorDefinition, binding: Binding, market: Market, publish: (value: Value) => void,
  read: typeof fetchSeries, compute: typeof computeClose, calculateBars: typeof computeBars,
) {
  const { indicator, input, source } = binding;
  const controller = new AbortController();
  const { signal } = controller;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let update: ((rows: StudyBar[]) => void) | undefined;
  let retry: (() => void) | undefined;
  let retries = 0;
  const later = (code: string, start: () => void) => {
    if (signal.aborted || retries >= 2 || source?.configuration.paging ||
        !["BUSY", "TIMEOUT", "SERVICE_UNAVAILABLE"].includes(code)) return false;
    timer = setTimeout(() => {
      timer = undefined;
      if (!signal.aborted) start();
    }, 500 * 2 ** retries++);
    return true;
  };
  if (input.type === "close" || input.type === "bars") {
    const params = parameters(item, binding);
    // One request and one replaceable tail. A tick never aborts slow work.
    let busy = false, failed = false;
    let queued: StudyBar[] | undefined;
    const run = async () => {
      busy = true;
      while (queued && !signal.aborted && !failed) {
        const batch = queued;
        let rows = batch.slice(-input.window).map(row => ({ ...row }));
        queued = undefined;
        if (input.type === "bars") {
          const fields = input.fields;
          // Never send fallback OHLC, guessed finality or a missing volume.
          // Resume from a clean suffix, with the normal warmup, when data returns.
          let missing = rows.length - 1;
          while (missing >= 0 && !rows[missing]!.missingFields?.some(k => fields.some(f => f === k))) missing--;
          if (missing >= 0) rows = rows.slice(missing + 1);
          if (!rows.length) {
            publish({ error: "INVALID_DATA" });
            continue;
          }
        }
        try {
          const calculation = input.type === "bars"
            ? await calculateBars(indicator, chartFields(rows, input), params, signal)
              .then(outputs => ({ rows, values: outputs.value!, outputs }))
            : { rows, values: await compute(indicator, rows.map(bar => bar.close), params, signal) };
          retries = 0;
          if (!signal.aborted) publish({ calculation });
        } catch (error) {
          if (signal.aborted) break;
          const code = extensionError(error);
          queued ??= batch;
          failed = !later(code, () => void run());
          publish({ error: code });
          break;
        }
      }
      busy = false;
    };
    update = bars => {
      if (signal.aborted) return;
      queued = bars;
      if (!busy && !failed && !timer) void run();
    };
    retry = () => {
      if (busy || signal.aborted) return;
      clearTimeout(timer);
      timer = undefined;
      retries = 0;
      failed = false;
      void run();
    };
  } else if (source) {
    let busy = false;
    const load = async () => {
      if (signal.aborted || busy) return;
      busy = true;
      try {
        const series = await read(source, market, signal);
        if (signal.aborted) return;
        retries = 0;
        publish({ series });
        // Opening a second pane near expiry must not restart a full TTL.
        const ttl = source.configuration.cacheTtlSeconds * 1000;
        const remaining = Math.min(ttl, Math.max(1000, series.observedAtMs + ttl - Date.now()));
        if (!signal.aborted) timer = setTimeout(() => void load(), remaining);
      } catch (error) {
        if (!signal.aborted) {
          const code = extensionError(error);
          later(code, () => void load());
          publish({ error: code });
        }
      } finally {
        busy = false;
      }
    };
    retry = () => {
      clearTimeout(timer);
      retries = 0;
      void load();
    };
    void load();
  }
  return { update, retry, dispose() { controller.abort(); clearTimeout(timer); } };
}

/** One chart context. Preserve a running read and its last publication when
 * adding a sibling pane, toggling one of several consumers or editing a study. */
export function watchStudies(market: Market, read = fetchSeries, compute = computeClose, calculateBars = computeBars) {
  const jobs = new Map<string, ReturnType<typeof startStudy>>();
  const listeners = new Set<() => void>();
  let previous: StudyBar[] | undefined;
  let values = new Map<string, Value>();
  function publish(next: Map<string, Value>) {
    values = next;
    for (const listener of listeners) listener();
  }
  return {
    snapshot: () => values,
    retry(key: string) {
      if (values.get(key)?.error) jobs.get(key)?.retry?.();
    },
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    update(slots: Slot[], rows: StudyBar[]) {
      const wanted = new Map<string, Slot>();
      for (const slot of slots) {
        const key = requestKey(slot);
        if (key) wanted.set(key, slot);
      }
      let retained: Map<string, Value> | undefined;
      for (const [key, job] of jobs) {
        if (wanted.has(key)) continue;
        job.dispose();
        jobs.delete(key);
        if (values.has(key)) (retained ??= new Map(values)).delete(key);
      }
      if (retained) publish(retained);
      for (const [key, { item, binding }] of wanted) {
        const job = jobs.get(key);
        if (job) {
          if (rows !== previous) job.update?.(rows);
        } else if (binding) {
          const started = startStudy(item, binding, market, value => publish(new Map(values).set(key, value)),
            read, compute, calculateBars);
          jobs.set(key, started);
          started.update?.(rows);
        }
      }
      previous = jobs.size ? rows : undefined;
    },
    dispose() {
      for (const job of jobs.values()) job.dispose();
      jobs.clear();
      previous = undefined;
      values = new Map();
    },
  };
}

export function currentPoints(rows: StudyBar[], calculation: Calculation, input: Binding["input"]) {
  const samples = Object.entries(calculation.outputs ?? { value: calculation.values });
  const points: LayerPoints = Object.fromEntries(samples.map(([id]) => [id, [] as IndicatorValuePoint[]]));
  // On a replace or correction, the remaining calculated suffix can depend
  // on the old value. Do not paint it against the new candles.
  const start = rows.findIndex(bar => bar.time === calculation.rows[0]?.time);
  if (start < 0) return points;
  for (let i = 0; i < calculation.rows.length; i++) {
    const bar = calculation.rows[i]!;
    const current = rows[start + i];
    if (!current || bar.time !== current.time || (input.type === "bars"
      ? input.fields.some(k => current.missingFields?.includes(k) || (k !== "timeMs" && bar[k] !== current[k]))
      : bar.close !== current.close)) break;
    for (const [id, values] of samples) {
      const value = values[i];
      if (value != null) points[id]!.push({ time: bar.time, value });
    }
  }
  return points;
}

export function useExtensionStudies(
  items: IndicatorDefinition[], rows: StudyBar[], context: StudyContext, locale: LocaleId,
) {
  const { exchange, marketType, symbol, interval, scope } = context;
  const enabled = context.liveExtensions === true && !context.provided && items.length > 0;
  const replay = context.provided && context.replayClock !== undefined && items.length > 0;
  const catalog = useExtensionCatalog(enabled || replay);
  const references = items.flatMap(item => item.extension?.contract === "indicator/1"
    ? [item.extension.pluginId + ":" + item.extension.id] : []).sort().join("|");
  useEffect(() => markChartReferences(references ? references.split("|") : []), [references]);
  const ready = enabled && rows.length > 0;
  const slots = useMemo(() => items.map(item =>
    ({ item, binding: resolveExtension(item, catalog.items) })), [items, catalog.items]);
  // A context change must fence old publications during render, before cleanup runs.
  const contextKey = useMemo(() => ({ scope, interval, ready, market: { exchange, marketType, symbol } }),
    [scope, interval, ready, exchange, marketType, symbol]);
  const owner = useMemo(() => watchStudies(contextKey.market), [contextKey]);
  const windows = useMemo(candleWindows, []);
  const values = useSyncExternalStore(owner.subscribe, owner.snapshot, owner.snapshot);
  const projections = useMemo(() => slots.map(({ item, binding }) =>
    replay && item.visible !== false && binding?.source
      ? releaseOutputs(binding.indicator, binding.source, contextKey.market, catalog.items) : []),
    [slots, replay, contextKey, catalog.items]);
  const pins = useMemo(() => projections.flatMap(group => group.map(([, pin]) => pin)), [projections]);
  const clock = context.replayClock;
  const hidden = clock === "hidden";
  const historical = useReleasePages(contextKey.market, pins, replay && !hidden ? clock ?? null : null,
    rows, JSON.stringify([scope, interval]));
  useEffect(() => () => owner.dispose(), [owner]);
  useEffect(() => {
    if (ready) owner.update(currentCatalog(catalog) ? slots : [], rows);
  }, [owner, ready, slots, rows, catalog]);

  return useMemo(() => {
    const statuses = new Map<string, string>();
    const markers: IndicatorMarker[] = [], fills: IndicatorFill[] = [];
    const projected = items.map((item, index) => {
      const slot = slots[index]!;
      const { binding } = slot;
      const key = requestKey(slot);
      const result = key ? values.get(key) : undefined;
      if (!binding) {
        const link = catalog.services.find(s => !s.approved && s.pluginId === item.extension?.pluginId
          && s.indicators.some(id => id === item.extension?.id));
        if (link && enabled) {
          const pin = link.request.provider + "@" + link.request.version;
          return projectExtension(item, undefined, [], pin + " · " + t(serviceStatus(link), {}, locale), rows);
        }
        const reason = t(!enabled && !replay ? "unified.series.liveOnly"
          : catalog.state === "loading" ? "indicator.loading"
          : catalog.state === "unavailable" ? "plugin.unavailable" : "unified.series.inactive", {}, locale);
        return projectExtension(item, undefined, [], reason, rows);
      }
      const { indicator, input, source } = binding;
      if (input.type === "candles") {
        if (hidden || (!enabled && !replay)) return projectExtension(item, undefined, [],
          t(hidden ? "unified.history.hidden" : "indicator.unsupported", {}, locale), rows);
        const cutoff = clock?.cursorMs ?? Infinity;
        const data = item.visible === false ? [] : windows(input, rows, cutoff);
        if (!data.length && item.visible !== false) statuses.set(item.id, t("unified.series.empty", {}, locale));
        return projectExtension(item, indicator, data, null, rows);
      }
      if (replay) {
        if (hidden) return projectExtension(item, undefined, [], t("unified.history.hidden", {}, locale), rows);
        if (!source?.archive) return projectExtension(item, undefined, [], t("unified.series.liveOnly", {}, locale), rows);
        const group = projections[index]!;
        if (!group.length) {
          return projectExtension(item, undefined, [], t(!source.archive.approved ? "unified.history.required" : "indicator.unsupported", {}, locale), rows);
        }
        const pages = group.map(([key, pin]) => ({ key, page: historical(pin) }));
        const failed = pages.find(row => row.page?.error)?.page?.error;
        const error = failed ? extensionMessage(failed, source.configuration.title, locale) : null;
        // Publish only the prefix shared by every member of the group.
        const length = Math.min(...pages.map(({ page }) => page?.values.length ?? 0));
        const points: LayerPoints = {};
        for (const { key, page } of pages) {
          points[key] = page?.values.slice(0, length).flatMap((value, i) =>
            value === null ? [] : [{ time: rows[i]!.time, value }]) ?? [];
        }
        if (!error && length < rows.length) statuses.set(item.id, t("indicator.computing", {}, locale));
        else if (!error && !Object.values(points).some(line => line.length)) statuses.set(item.id, t("unified.series.empty", {}, locale));
        if (!indicator.configuration.layers) return projectExtension(item, indicator, points.value ?? [], error, rows);
        const display = projectLayers(item, indicator, points, error, rows);
        fills.push(...display.fills);
        return display.projected;
      }
      const error = result?.error
        ? extensionMessage(result.error, (source ?? indicator).configuration.title, locale) : null;
      const points: LayerPoints = result?.calculation ? currentPoints(rows, result.calculation, input) : {};
      if (input.type === "series" && result?.series) {
        points.value = alignObservations(rows, result.series.observations, input);
        for (const p of indicator.configuration.layers?.plots ?? [])
          points[p.id] = alignObservations(rows, result.series.observations, { ...input, field: p.field! });
      }
      if (!result) statuses.set(item.id, t("indicator.computing", {}, locale));
      else if (!error && !Object.values(points).some(group => group.length)) statuses.set(item.id, t("unified.series.empty", {}, locale));
      else if (source?.configuration.timing === "period-end")
        statuses.set(item.id, t("unified.series.periodEnd", {}, locale));
      if (!indicator.configuration.layers) return projectExtension(item, indicator, points.value ?? [], error, rows);
      const display = projectLayers(item, indicator, points, error, rows);
      markers.push(...display.markers);
      fills.push(...display.fills);
      return display.projected;
    });
    for (const [index, indicator] of projected.entries()) {
      if (indicator.error && enabled) {
        const key = requestKey(slots[index]!);
        if (key) retryActions.set(indicator, () => owner.retry(key));
      }
    }
    return { projected, statuses, markers, fills };
  }, [catalog, enabled, items, slots, values, rows, locale, replay, hidden, historical, owner, projections, clock, windows]);
}
