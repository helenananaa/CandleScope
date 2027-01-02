import { useEffect, useMemo, useState } from "react";
import { useLocale } from "../../i18n/useLocale.js";
import { parseIntervalSeconds } from "../../utils/intervals.js";
import type { SeriesWindowView } from "../market-data/window/seriesWindowView.js";
import type { KlineBar } from "../market-data/marketDataTypes.js";
import type { IndicatorDefinition } from "./indicatorTypes.js";
import type { IndicatorRuntime } from "./indicatorRuntimeContract.js";
import { buildIndicatorPaneData } from "./indicatorPaneProjection.js";
import { studyOptions, studySpec } from "./studyCatalog.js";
import { projectStudy } from "./studyProjection.js";
import type { StudyBar } from "./studyCalculation.js";
import type { StudyBatch, StudyResult, StudyTask } from "./studyWorker.js";
import { useStudyMarket, type MarketReader } from "./useStudyMarket.js";
import { useExtensionStudies } from "./useExtensionStudies.js";
import type { IndicatorLayoutPort } from "./indicatorLibrary.js";
import { contractStudyDormancy, type StudyMarketSupport } from "./marketStudySettings.js";

type View = IndicatorRuntime["view"];
export interface StudyContext {
  liveExtensions?: boolean;
  replayClock?: import("./replayExtensionStudies.js").ReplayStudyClock | "hidden" | null | undefined;
  marketSupport?: StudyMarketSupport | undefined;
  market?: MarketReader;
  getRange?: (() => unknown) | undefined;
  scope: string;
  bars: readonly KlineBar[];
  source?: SeriesWindowView | null;
  provided: boolean;
  symbol: string;
  marketType: string;
  exchange: string;
  interval: string;
  visibleThroughSeconds?: number | null;
  revision: unknown;
  chartDerived?: boolean;
}
interface Publication {
  scope: string;
  rows: StudyBar[];
  results: StudyResult[];
  input: StudyBatch;
}

function samePrefix(previous: StudyBar[], next: StudyBar[]) {
  return (
    previous === next ||
    (previous.length <= next.length &&
      previous.every((a, i) => {
        const b = next[i]!;
        return (
          a.time === b.time &&
          a.sourceTime === b.sourceTime &&
          a.high === b.high &&
          a.low === b.low &&
          a.close === b.close &&
          a.open === b.open &&
          a.closed === b.closed &&
          Object.is(a.volume, b.volume) &&
          a.delta === b.delta
        );
      }))
  );
}

export function studyBars(rows: readonly KlineBar[], through?: number | null): StudyBar[] {
  const result: StudyBar[] = [];
  for (const bar of rows) {
    if (through != null && Number(bar.time) > through) continue;
    const close = Number(bar.close);
    if (!Number.isFinite(close)) continue;
    const volume = bar.volume ?? NaN;
    const incomplete = bar.open == null || bar.high == null || bar.low == null || bar.volume == null || bar.is_closed == null;
    const delta =
      bar.order_flow?.volume_delta_base ?? (bar.taker_buy_base == null ? NaN : 2 * bar.taker_buy_base - volume);
    result.push({
      time: Number(bar.time),
      open: bar.open ?? close,
      high: bar.high ?? close,
      low: bar.low ?? close,
      close,
      volume,
      closed: bar.is_closed !== false,
      ...(incomplete ? { missingFields: ["open", "high", "low", "volume", "closed"].filter(
        k => (k === "closed" ? bar.is_closed : bar[k]) == null) } : {}),
      ...(Number.isFinite(delta) ? { delta } : {}),
      ...(typeof bar.sourceTime === "number" ? { sourceTime: bar.sourceTime } : {}),
    });
  }
  return result;
}

function useStudyBatch(scope: string, batch: StudyBatch | null) {
  const [publication, setPublication] = useState<Publication | null>(null);
  const [runner] = useState(() => ({
    worker: null as Worker | null,
    busy: false,
    next: null as StudyBatch | null,
    previous: null as Publication | null,
  }));
  const enabled = batch !== null;
  useEffect(() => {
    if (!enabled) return;
    return () => {
      runner.worker?.terminate();
      runner.worker = null;
      runner.busy = false;
      runner.next = null;
      runner.previous = null;
    };
  }, [enabled, scope, runner]);
  useEffect(() => {
    if (!batch) {
      setPublication(null);
      return;
    }
    // Bound work to one running and one latest input. Old workers are
    // terminated on a market switch. An old replay frame cannot publish
    // into a different boundary even if a response is already queued.
    runner.next = batch;
    const launch = () => {
      if (runner.busy || !runner.next) return;
      const input = runner.next;
      runner.next = null;
      runner.busy = true;
      const prior = runner.previous;
      const reused: StudyResult[] = [];
      const tasks = input.tasks.filter((task) => {
        if (!prior || prior.rows !== input.rows || prior.input.interval !== input.interval) return true;
        const match = prior.input.tasks.find((t) => t.id === task.id);
        const result = prior.results.find((r) => r.id === task.id);
        if (
          !result ||
          result.error ||
          match?.code !== task.code ||
          JSON.stringify(match.params) !== JSON.stringify(task.params)
        )
          return true;
        reused.push(result);
        return false;
      });
      const finish = (results: StudyResult[]) => {
        runner.busy = false;
        runner.previous = { scope, rows: input.rows, results: reused.concat(results), input };
        setPublication(runner.previous);
        launch();
      };
      if (!tasks.length) {
        finish([]);
        return;
      }
      const failed = () => {
        runner.worker?.terminate();
        runner.worker = null;
        finish(tasks.map((task) => ({ id: task.id, plots: [], error: "Indicator worker unavailable" })));
      };
      try {
        const worker = (runner.worker ??= new Worker(new URL("./studyWorker.ts", import.meta.url), {
          type: "module",
        }));
        worker.onmessage = (event: MessageEvent<StudyResult[]>) => {
          if (worker === runner.worker) finish(event.data);
        };
        worker.onerror = () => {
          if (worker === runner.worker) failed();
        };
        worker.postMessage({ ...input, tasks });
      } catch {
        failed();
      }
    };
    launch();
  }, [batch, scope, runner]);
  return publication?.scope === scope && enabled ? publication : null;
}

export function useChartStudies(base: View, definitions: IndicatorDefinition[], context: StudyContext) {
  const { bars, scope, interval, source, revision, visibleThroughSeconds, provided } = context;
  const locale = useLocale();
  const zh = locale.startsWith("zh");
  const [indicatorLayout] = useState<IndicatorLayoutPort>(() => ({ current: null }));
  const items = useMemo(() => definitions.filter((item) => studySpec(item)), [definitions]);
  const plugins = useMemo(() => definitions.filter(item => item.kind === "plugin"), [definitions]);
  const [cache] = useState(
    () =>
      new WeakMap<
        IndicatorDefinition,
        { result: StudyResult; rows: readonly StudyBar[]; zh: boolean; value: ReturnType<typeof projectStudy> }
      >(),
  );
  const { exchange, marketType, marketSupport } = context;
  const studyDormancy = useMemo(
    () => contractStudyDormancy(exchange, marketType, provided, marketSupport, zh),
    [exchange, marketType, provided, marketSupport, zh],
  );
  const availableItems = useMemo(
    () => items.filter((item) => !studyDormancy[item.engineName!]),
    [items, studyDormancy],
  );
  const enabled = availableItems.some((item) => item.visible !== false)
    || ((context.liveExtensions === true || !!context.replayClock) && plugins.some(item => item.visible !== false));
  const signature = JSON.stringify(
    items.flatMap((item) => {
      const spec = studySpec(item)!;
      if (item.visible === false || spec.display === "overlay" || spec.category === "contract-data") return [];
      return [{ id: item.id, code: spec.code, params: studyOptions(spec, item.params) }];
    }),
  );
  const tasks = useMemo(() => JSON.parse(signature) as StudyTask[], [signature]);
  const [generation, refresh] = useState(0);
  useEffect(() => {
    if (!source || !enabled) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const unsubscribe = source.subscribe((delta) => {
      if (timer !== undefined && delta.type === "tick") return;
      clearTimeout(timer);
      timer = setTimeout(
        () => {
          timer = undefined;
          refresh((n) => n + 1);
        },
        delta.type === "tick" ? 180 : 0,
      );
    });
    return () => {
      unsubscribe();
      clearTimeout(timer);
    };
  }, [source, enabled]);
  const input = source ?? bars;
  const version = source ? generation : revision;
  const rows = useMemo(() => {
    void version;
    void scope;
    if (!enabled) return [];
    return studyBars("snapshot" in input ? input.snapshot() : input, visibleThroughSeconds);
  }, [enabled, scope, input, visibleThroughSeconds, version]);
  const seconds = parseIntervalSeconds(interval) ?? 60;
  const batch = useMemo(
    () => (!tasks.length || !rows.length ? null : { tasks, rows, interval: seconds }),
    [tasks, rows, seconds],
  );
  const result = useStudyBatch(scope, batch);
  // An updated candle invalidates the batch on every tick. A previous
  // publication means this is a background refresh, even on a slow worker.
  const waitingForFirstResult = batch !== null && result === null;
  const [slowStart, setSlowStart] = useState<string | null>(null);
  useEffect(() => {
    if (!waitingForFirstResult) {
      setSlowStart(null);
      return;
    }
    const timer = setTimeout(() => setSlowStart(scope), 300);
    return () => clearTimeout(timer);
  }, [waitingForFirstResult, scope]);
  const { results: markets, ensure } = useStudyMarket(context, availableItems, rows, zh);
  const extensions = useExtensionStudies(plugins, rows, context, locale);
  const view = useMemo(() => {
    if (!items.length && !plugins.length) return { ...base, indicatorLayout, studyDormancy };
    const pending = result?.input !== batch;
    const safe =
      result &&
      (!pending ||
        (provided ? samePrefix(result.rows, rows) : result.rows.at(-1)!.time <= (rows.at(-1)?.time ?? 0)));
    const projected = items.map((item) => {
      const spec = studySpec(item)!;
      const market = spec.category === "contract-data";
      const dormantReason = studyDormancy[spec.code];
      if (dormantReason)
        return {
          indicator: { ...item, lines: [], dormantReason, error: null },
          markers: [],
          fills: [],
          bgcolors: [],
        };
      let response = market
        ? markets.get(spec.code)
        : safe
          ? result.results.find((row) => row.id === item.id)
          : undefined;
      if (item.visible !== false && rows.length) {
        let error = "";
        if (
          ["VWAP", "VWMA", "OBV", "MFI", "CMF", "ADL", "RVOL", "SVP", "VRVP"].includes(spec.code) &&
          !rows.some((r) => r.volume > 0)
        )
          error = zh ? "当前数据没有可用成交量" : "No volume in the current data";
        if (
          spec.code === "DIVERGENCE" &&
          item.params?.oscillator === "CVD" &&
          !rows.some((row) => row.delta != null)
        )
          error = zh ? "缺少主动买卖量，无法计算 CVD 背离" : "Taker volume is unavailable for CVD divergence";
        if (spec.code === "FOOTPRINT" && context.chartDerived)
          error = zh ? "足迹需要实时逐笔成交，此图没有接入成交源" : "Footprint requires a live trade feed";
        if (error) response = { id: item.id, plots: [], error };
      }
      const timestamps = !market && safe ? result.rows : rows;
      const cached = cache.get(item);
      if (cached && cached.result === response && cached.rows === timestamps && cached.zh === zh)
        return cached.value;
      const value = projectStudy(item, response, timestamps, zh);
      if (response) cache.set(item, { result: response, rows: timestamps, zh, value });
      return value;
    });
    const extras = [...projected.map((row) => row.indicator), ...extensions.projected];
    const byId = new Map([...base.activeIndicators, ...extras].map((item) => [item.id, item]));
    const combined = definitions.map((item) => byId.get(item.id) ?? item);
    const extra = buildIndicatorPaneData(extras);
    for (const pane of extra.subPanes) {
      const owner = byId.get(pane.owner?.id ?? "");
      if (owner?.error) pane.statusText = owner.error;
      else if (owner?.kind === "plugin") pane.statusText = extensions.statuses.get(owner.id) ?? null;
      else if (owner && studySpec(owner)?.category === "contract-data" && !markets.has(owner.engineName!)) {
        pane.statusText = zh ? "正在加载合约数据…" : "Loading derivative data…";
      }
    }
    const order = new Map(definitions.map((item, i) => [item.id, i]));
    const panes = [...base.subPanes, ...extra.subPanes].sort(
      (a, b) => (order.get(a.owner?.id ?? "") ?? 0) - (order.get(b.owner?.id ?? "") ?? 0),
    );
    return {
      ...base,
      indicatorLayout,
      studyDormancy,
      activeIndicators: combined,
      mainOverlayLines: [...base.mainOverlayLines, ...extra.mainOverlayLines],
      subPanes: panes,
      markers: [...base.markers, ...projected.flatMap((p) => p.markers), ...extensions.markers],
      fills: [...base.fills, ...projected.flatMap((p) => p.fills), ...extensions.fills],
      bgcolors: [...base.bgcolors, ...projected.flatMap((p) => p.bgcolors)],
      studyOverlays: extras.filter(
        (item) => item.visible !== false && !item.error && studySpec(item)?.display === "overlay",
      ),
    };
  }, [
    items,
    plugins,
    extensions,
    definitions,
    base,
    batch,
    result,
    provided,
    markets,
    rows,
    zh,
    context.chartDerived,
    studyDormancy,
    indicatorLayout,
    cache,
  ]);
  return {
    view,
    ensure,
    computing: !!batch && result?.input !== batch,
    showComputing: waitingForFirstResult && slowStart === scope,
  };
}
