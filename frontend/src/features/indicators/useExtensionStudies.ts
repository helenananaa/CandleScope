import { useEffect, useMemo, useSyncExternalStore } from "react";
import { t, type LocaleId } from "../../i18n/index.js";
import { serviceStatus } from "../plugins/serviceLinks.js";
import {
  computeClose, extensionError, extensionMessage, fetchSeries, releaseForMarket, useExtensionCatalog,
  type Market, type SeriesRead,
} from "../plugins/extensionCatalog.js";
import { alignObservations, projectExtension, resolveExtension } from "./extensionIndicators.js";
import type { IndicatorDefinition, IndicatorValuePoint } from "./indicatorTypes.js";
import type { StudyBar } from "./studyCalculation.js";
import type { StudyContext } from "./useChartStudies.js";
import { useReleasePages } from "./replayExtensionStudies.js";

type Binding = NonNullable<ReturnType<typeof resolveExtension>>;
type Slot = { item: IndicatorDefinition; binding: Binding | null };
type Value = { series?: SeriesRead; calculation?: { rows: StudyBar[]; values: (number | null)[] }; error?: string };
function requestKey({ item, binding }: Slot): string | null {
  if (!binding || item.visible === false) return null;
  // All projections of a source consume the same response. Computations have
  // their own parameters and can be edited independently.
  const entry = binding.source ?? binding.indicator;
  return JSON.stringify([entry.kind, entry.pluginId, entry.id, entry.instanceId, entry.credentialRevision,
    binding.source ? null : [item.id, item.params]]);
}

function startStudy(
  item: IndicatorDefinition, binding: Binding, market: Market, publish: (value: Value) => void,
  read: typeof fetchSeries, compute: typeof computeClose,
) {
  const { indicator, input, source } = binding;
  const controller = new AbortController();
  const { signal } = controller;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let update: ((rows: StudyBar[]) => void) | undefined;
  if (input.type === "close") {
    // One request and one replaceable tail. A tick never aborts slow work.
    let busy = false, failed = false;
    let queued: StudyBar[] | undefined;
    const run = async () => {
      busy = true;
      while (queued && !signal.aborted && !failed) {
        const rows = queued.slice(-input.window);
        queued = undefined;
        try {
          const values = await compute(indicator, rows.map(bar => bar.close), item.params ?? {}, signal);
          if (!signal.aborted) publish({ calculation: { rows, values } });
        } catch (error) {
          failed = true;
          queued = undefined;
          if (!signal.aborted) publish({ error: extensionError(error) });
        }
      }
      busy = false;
    };
    update = bars => {
      if (failed || signal.aborted) return;
      queued = bars;
      if (!busy) void run();
    };
  } else if (source) {
    const load = async () => {
      try {
        const series = await read(source, market, signal);
        if (signal.aborted) return;
        publish({ series });
        // Opening a second pane near expiry must not restart a full TTL.
        const ttl = source.configuration.cacheTtlSeconds * 1000;
        const remaining = Math.min(ttl, Math.max(1000, series.observedAtMs + ttl - Date.now()));
        if (!signal.aborted) timer = setTimeout(() => void load(), remaining);
      } catch (error) {
        if (!signal.aborted) publish({ error: extensionError(error) });
      }
    };
    void load();
  }
  return { update, dispose() { controller.abort(); clearTimeout(timer); } };
}

/** One chart context. Preserve a running read and its last publication when
 * adding a sibling pane, toggling one of several consumers or editing a study. */
export function watchStudies(market: Market, read = fetchSeries, compute = computeClose) {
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
            read, compute);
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

function currentPoints(rows: StudyBar[], calculation: NonNullable<Value["calculation"]>) {
  const points: IndicatorValuePoint[] = [];
  // On a replace or correction, the remaining calculated suffix can depend
  // on the old value. Do not paint it against the new candles.
  const start = rows.findIndex(bar => bar.time === calculation.rows[0]?.time);
  if (start < 0) return points;
  for (let i = 0; i < calculation.rows.length; i++) {
    const bar = calculation.rows[i]!;
    const current = rows[start + i];
    if (!current || bar.time !== current.time || bar.close !== current.close) break;
    const value = calculation.values[i];
    if (value != null) points.push({ time: bar.time, value });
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
  const ready = enabled && rows.length > 0;
  const slots = useMemo(() => items.map(item =>
    ({ item, binding: resolveExtension(item, catalog.items) })), [items, catalog.items]);
  // A context change must fence old publications during render, before cleanup runs.
  const contextKey = useMemo(() => ({ scope, interval, ready, market: { exchange, marketType, symbol } }),
    [scope, interval, ready, exchange, marketType, symbol]);
  const owner = useMemo(() => watchStudies(contextKey.market), [contextKey]);
  const values = useSyncExternalStore(owner.subscribe, owner.snapshot, owner.snapshot);
  const pins = useMemo(() => !replay ? [] : slots.flatMap(({ item, binding }) => {
    const approved = item.visible !== false && binding?.source
      ? releaseForMarket(binding.indicator, binding.source, contextKey.market) : null;
    return approved ? [approved.pin] : [];
  }), [slots, replay, contextKey]);
  const clock = context.replayClock;
  const hidden = clock === "hidden";
  const historical = useReleasePages(contextKey.market, pins, replay && !hidden ? clock ?? null : null,
    rows, JSON.stringify([scope, interval]));
  useEffect(() => () => owner.dispose(), [owner]);
  useEffect(() => {
    if (ready) owner.update(slots, rows);
  }, [owner, ready, slots, rows]);

  return useMemo(() => {
    const statuses = new Map<string, string>();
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
      if (replay) {
        if (hidden) return projectExtension(item, undefined, [], t("unified.history.hidden", {}, locale), rows);
        if (!source?.archive) return projectExtension(item, undefined, [], t("unified.series.liveOnly", {}, locale), rows);
        const pin = releaseForMarket(indicator, source, contextKey.market)?.pin;
        if (!pin) {
          return projectExtension(item, undefined, [], t(!indicator.history ? "unified.history.required" : "indicator.unsupported", {}, locale), rows);
        }
        const page = historical(pin);
        const points = page?.values.flatMap((value, i) =>
          value === null ? [] : [{ time: rows[i]!.time, value }]) ?? [];
        const error = page?.error ? extensionMessage(page.error, source.configuration.title, locale) : null;
        if (!error && (!page || page.values.length < rows.length)) statuses.set(item.id, t("indicator.computing", {}, locale));
        else if (!error && !points.length) statuses.set(item.id, t("unified.series.empty", {}, locale));
        return projectExtension(item, indicator, points, error, rows);
      }
      const error = result?.error
        ? extensionMessage(result.error, (source ?? indicator).configuration.title, locale) : null;
      const points = input.type === "series" && result?.series
        ? alignObservations(rows, result.series.observations, input)
        : result?.calculation ? currentPoints(rows, result.calculation) : [];
      if (!result) statuses.set(item.id, t("indicator.computing", {}, locale));
      else if (!error && !points.length) statuses.set(item.id, t("unified.series.empty", {}, locale));
      else if (source?.configuration.timing === "period-end")
        statuses.set(item.id, t("unified.series.periodEnd", {}, locale));
      return projectExtension(item, indicator, points, error, rows);
    });
    return { projected, statuses };
  }, [catalog, enabled, items, slots, values, rows, locale, replay, hidden, historical, contextKey]);
}
