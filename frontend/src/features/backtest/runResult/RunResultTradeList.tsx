import { Fragment, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Icon } from "../../../components/icons/Icon.js";
import { Button, Checkbox, IconButton, Popover, SegmentedControl } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { command } from "../../app-control/commandRegistry.js";
import { number, object } from "../../app-control/commandSchema.js";
import { useControlCommands } from "../../app-control/useControlCommands.js";
import type { TradeExplanationSelection } from "../chart-tester/ChartStrategyResultViews.js";
import {
  CHART_STRATEGY_TRADE_ROW_HEIGHT, TRADE_DETAIL_ROWS, formatChartStrategyNumber, signedClass, tradeTimeFormatter,
} from "../chart-tester/chartStrategyResultModel.js";
import { useTradeViewport } from "../chart-tester/useTradeViewport.js";
import type { StrategyTradeFocus } from "../chart-tester/strategyTradeReview.js";
import type { TradeExplanationV1 } from "../backtestTypes.js";
import { formatReportPercent } from "../native/nativeReportAnalytics.js";
import { runResultTradeFocus } from "./runResultViewModel.js";
import type { ReportNavigation } from "./useReportNavigation.js";
import type { RunResult, RunResultTrade } from "./runResult.js";
import {
  exportTradeRows, matchedTradeFill, orderTrades, recentTrades, tradeDuration, tradeQuantity, tradeRow,
  type TradeFilter, type TradeOrder, type TradeRow, type TradeSort,
} from "./tradeReviewModel.js";

const HEADER_HEIGHT = 32;
const ROW_HEIGHT = CHART_STRATEGY_TRADE_ROW_HEIGHT;
const COLUMN_STORAGE = "candlescope.trade-review.columns.v1";
const columnNames = ["time", "duration", "prices", "qty", "fees", "return"] as const;
type Column = typeof columnNames[number];

function loadColumns(): Partial<Record<Column, boolean>> {
  try {
    const saved = JSON.parse(localStorage.getItem(COLUMN_STORAGE) ?? "{}") as Record<string, unknown>;
    return Object.fromEntries(columnNames.filter(key => typeof saved[key] === "boolean").map(key => [key, saved[key]]));
  } catch { return {}; }
}

function TradeLegs({ result, trade, locale, precision, onLocate, detailRows, utc }: {
  utc: boolean;
  detailRows: number;
  result: RunResult; trade: RunResultTrade; locale: string; precision?: number | undefined; onLocate(time: number): void;
}) {
  const formatEvent = tradeTimeFormatter(locale, result.fidelity === "AGG_TRADE_EXECUTION" ? undefined : result.interval,
    false, utc ? "UTC" : undefined);
  return <div className="trade-legs" data-compact={detailRows < TRADE_DETAIL_ROWS} style={{ height: detailRows * ROW_HEIGHT }}>
    <div className="trade-leg trade-leg-head">
      <span>{t("chartTester.result.trade")}</span><span>{t("trade.time")}{utc && " UTC"}</span>
      <span>{t("local.kind.signal")}</span><span>{t("trade.price")}</span>
      <span>{t("trade.qty")}</span><span>{t("chartTester.result.fees")}</span>
    </div>
    {(["entry", "exit"] as const).map(leg => {
      const buy = (leg === "entry") === (trade.side === "LONG");
      const fill = matchedTradeFill(result.fills ?? [], trade, leg);
      const signal = fill?.tag || fill?.order_id || "—";
      const at = trade[`${leg}_time_ms`], price = trade[`${leg}_price`];
      const anchor = trade[`${leg}_bar_time_ms`] ?? at;
      return <div key={leg} className="trade-leg">
        <span><Button size="sm" variant="ghost" onClick={() => onLocate(anchor)} title={t("strategyPanel.locate")}>
          {t(buy ? "replay.paper.buy" : "replay.paper.sell")} · {t(leg === "entry" ? "chartTester.result.entry" : "chartTester.result.exit")}
          <Icon name="external" size={12} />
        </Button></span>
        <span title={new Date(at).toISOString()}>{formatEvent(at)}</span>
        <span title={signal}>{signal}</span>
        <span title={price}>{formatChartStrategyNumber(price, "price", precision)}</span>
        <span title={trade.qty}>{tradeQuantity(trade.qty, locale)}</span>
        <span title={fill?.fee ?? "—"}>{fill?.fee == null ? "—" : formatChartStrategyNumber(fill.fee)}</span>
      </div>;
    })}
  </div>;
}

export interface RunResultTradeListProps {
  navigation?: ReportNavigation;
  result: RunResult;
  locale: string;
  pricePrecision?: number | undefined;
  active?: boolean;
  onLocateTrade(timeMs: number): void;
  onReviewTrade?(trade: StrategyTradeFocus | null): void;
  onSelectExplanation?(selection: TradeExplanationSelection): void;
}

export function RunResultTradeList({
  result, locale, active = true, onLocateTrade, onReviewTrade, onSelectExplanation, pricePrecision, navigation,
}: RunResultTradeListProps) {
  const [filter, setFilter] = useState<TradeFilter>("all");
  const [sort, setSort] = useState<TradeSort>(recentTrades);
  const [preferences, setPreferences] = useState(loadColumns);
  const [columnsOpen, setColumnsOpen] = useState(false);
  const columnsButton = useRef<HTMLButtonElement>(null);
  const slice = navigation?.slice;
  const [selection, setSelection] = useState<{ id: string; expanded: boolean } | null>(
    slice?.focus ? { id: slice.focus, expanded: true } : null);
  const all = useMemo(() => {
    const rows = result.trades.map(tradeRow);
    return slice ? rows.filter(row => slice.ids.has(row.trade.id)) : rows;
  }, [result.trades, slice]);
  const trades = useMemo(() => orderTrades(all, filter, sort), [all, filter, sort]);
  const hasFees = useMemo(() => result.trades.some(trade => trade.fees != null), [result.trades]);
  const columns = { time: true, duration: true, prices: true, qty: true, fees: hasFees, return: true, ...preferences };
  const columnLabels = { time: t("trade.time"), duration: t("report.duration"), prices: t("trade.price"),
    qty: t("trade.qty"), fees: t("chartTester.result.fees"), return: t("strategyPanel.return") };
  const barInterval = result.fidelity === "AGG_TRADE_EXECUTION" ? undefined : result.interval;
  // Results stay in the reader's time zone by default. A calendar or
  // drawdown slice shares its UTC boundary with both the row and its legs.
  const utc = !!slice;
  const formatTime = useMemo(() => {
    const yearOf = (ms: number) => utc ? new Date(ms).getUTCFullYear() : new Date(ms).getFullYear();
    const first = result.trades[0];
    const year = first ? yearOf(first.entry_time_ms) : 0;
    const compact = !first || result.trades.every(trade => yearOf(trade.entry_time_ms) === year
      && yearOf(trade.exit_time_ms) === year);
    return tradeTimeFormatter(locale, barInterval, compact, utc ? "UTC" : undefined);
  }, [result.trades, locale, barInterval, utc]);
  const selectedIndex = useMemo(() => selection ? trades.findIndex(row => row.trade.id === selection.id) : -1, [selection, trades]);
  const selectedTrade = trades[selectedIndex]?.trade;
  const expanded = selection?.expanded ? selectedIndex : -1;
  const { viewportRef, window: view, onScroll, revealTrade, detailRows } = useTradeViewport(trades.length, expanded, HEADER_HEIGHT);
  const focus = useMemo(() => selectedTrade ? runResultTradeFocus(selectedTrade) : null, [selectedTrade]);
  useEffect(() => {
    if (!active) { setColumnsOpen(false); return; }
    onReviewTrade?.(focus);
    return () => onReviewTrade?.(null);
  }, [active, focus, onReviewTrade]);

  const requestFocus = useRef(false);
  const reveal = useRef(false);
  useLayoutEffect(() => {
    if (!reveal.current || selectedIndex < 0) return;
    reveal.current = false;
    revealTrade(selectedIndex);
    if (!requestFocus.current) return;
    requestFocus.current = false;
    const frame = requestAnimationFrame(() => {
      viewportRef.current?.querySelector<HTMLElement>('[aria-selected="true"]')?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [selection, selectedIndex, viewportRef, revealTrade]);

  const select = (index: number, action: "expand" | "review" | "keyboard" = "review") => {
    const trade = trades[index]?.trade;
    if (!trade) return;
    requestFocus.current = action === "keyboard";
    reveal.current = true;
    setSelection({ id: trade.id, expanded: action === "expand" && index !== expanded });
    if (!onReviewTrade && action !== "expand") onLocateTrade(runResultTradeFocus(trade).entryTimeMs);
    if (action === "review" && onSelectExplanation) {
      const items = [
        ...(trade.entry_explanation ? [{ label: t("chartTester.explain.entry"), explanation: trade.entry_explanation as unknown as TradeExplanationV1 }] : []),
        ...(trade.exit_explanation ? [{ label: t("chartTester.explain.exit"), explanation: trade.exit_explanation as unknown as TradeExplanationV1 }] : []),
      ];
      if (items.length) onSelectExplanation({ id: trade.id, title: t("chartTester.explain.tradeTitle", { trade: trade.id }), items });
    }
  };
  const controlId = useId();
  useControlCommands(() => ({ id: `run-result-trades:${controlId}`, title: "Run result trade review",
    context: () => ({ source: result.source, selectedTradeId: selectedTrade?.id, active, sort, filter }),
    snapshot: () => ({ count: trades.length, selectedTradeId: selectedTrade?.id ?? null, selectedIndex, active, sort, filter }), commands: [
      command("rows", "Read a bounded page in displayed order.", object({ offset: number(0, 1e9, true), limit: number(1, 500, true) }),
        ({ offset, limit }) => trades.slice(offset, offset + limit).map(row => row.trade), { readOnly: true }),
      command("select", "Select a displayed round trip and review it on the chart.", object({ index: number(0, 1e9, true) }),
        ({ index }) => { if (!trades[index]) throw new Error("TRADE_UNAVAILABLE"); select(index); }, { available: () => active }),
    ] }));

  const position = result.open_position;
  // Minimums are shared by the header and every row. Below this width only
  // the table scrolls horizontally, keeping the filter/navigation visible.
  const tracks: Array<[number, number]> = [[68, .79], [40, .5], [44, .56]];
  if (columns.time) tracks.push([92, 1.36], [92, 1.36]);
  if (columns.duration) tracks.push([70, .82]);
  if (columns.prices) tracks.push([68, .98], [68, .98]);
  if (columns.qty) tracks.push([72, .96]);
  if (columns.fees) tracks.push([62, .78]);
  tracks.push([74, 1.1]);
  if (columns.return) tracks.push([66, .84]);
  const gridStyle = {
    gridTemplateColumns: tracks.map(([min, fr]) => `minmax(${min}px,${fr}fr)`).join(" "),
  };
  const minWidth = tracks.reduce((total, [min]) => total + min + 5, 10);
  const resetScroll = () => { if (viewportRef.current) viewportRef.current.scrollTop = 0; };
  const updateColumn = (key: Column, checked: boolean) => {
    const next = { ...preferences, [key]: checked };
    setPreferences(next);
    try { localStorage.setItem(COLUMN_STORAGE, JSON.stringify(next)); } catch { /* In-memory preferences still work. */ }
    if (!checked && ({ time: ["entry", "exit"], duration: ["duration"], prices: ["entryPrice", "exitPrice"],
      qty: ["qty"], fees: ["fees"], return: ["return"] })[key].includes(sort.by)) { setSort(recentTrades); resetScroll(); }
  };
  const header = (key: TradeOrder, label: string, title = label) => {
    const sorted = key === sort.by;
    return <span role="columnheader" key={key} data-time={key === "entry" || key === "exit" ? "" : undefined}
      aria-sort={!sorted ? "none" : sort.descending ? "descending" : "ascending"}>
      <Button variant="ghost" size="sm" title={title} onClick={() => {
        setSort({ by: key, descending: !sorted || !sort.descending });
        setSelection(null); resetScroll();
      }}>{label}<Icon name={!sorted ? "sort" : sort.descending ? "chevron-down" : "chevron-up"} size={13} /></Button>
    </span>;
  };
  const price = (raw: string) => <span title={raw}>{formatChartStrategyNumber(raw, "price", pricePrecision)}</span>;
  const time = (ms: number) => {
    const label = formatTime(ms);
    return <span className="trade-review-date" title={new Date(ms).toISOString()}>{label}</span>;
  };
  return <div className="chart-strategy-trades trade-review" data-testid="run-result-trades"
    data-trade-count={all.length} data-authority={result.authority}>
    {slice && <div className="performance-slice">
      <Button size="sm" variant="ghost" icon={<Icon name="chevron-left" size={14} />}
        onClick={() => navigation.open("performance")}>{t("strategyPanel.backPerformance")}</Button>
      <span title={slice.label}>{slice.label}</span><b>UTC</b>
      <Button size="sm" variant="ghost" onClick={navigation.leave}>{t("replay.hub.clearFilters")}</Button>
    </div>}
    <div className="trade-review-tools">
      <SegmentedControl size="sm" value={filter} label={t("strategyReview.navigation")} onChange={value => {
        setFilter(value); setSelection(null); resetScroll();
      }} options={[{ value: "all", label: `${t("trade.all")} ${all.length}` },
        { value: "won", label: t("strategyPanel.win") }, { value: "lost", label: t("strategyPanel.loss") }]} />
      {position && <span className="trade-review-position" title={position.avg_price ?? undefined}>
        {t("replay.shell.position")} <b title={position.qty}>{t(position.side === "LONG" ? "report.long" : "report.short")} {tradeQuantity(position.qty, locale)}</b>
        {position.avg_price && <> @ {formatChartStrategyNumber(position.avg_price, "price", pricePrecision)}</>}
      </span>}
      <div className="strategy-trade-navigation" aria-label={t("strategyReview.navigation")}>
        <IconButton size="sm" label={t("strategyReview.previous")} disabled={selectedIndex <= 0}
          icon={<Icon name="chevron-left" size={15} />} onClick={() => select(selectedIndex - 1)} />
        <span role="status">{selectedIndex < 0 ? t("strategyReview.select") : `${selectedIndex + 1} / ${trades.length}`}</span>
        <IconButton size="sm" label={t("strategyReview.next")} disabled={!trades.length || selectedIndex === trades.length - 1}
          icon={<Icon name="chevron-right" size={15} />} onClick={() => select(selectedIndex + 1)} />
      </div>
      <Button size="sm" variant="ghost" ref={columnsButton} aria-haspopup="dialog" aria-expanded={columnsOpen}
        icon={<Icon name="columns" size={15} />} onClick={() => setColumnsOpen(!columnsOpen)}>{t("strategyPanel.columns")}</Button>
      <Popover open={columnsOpen && active} anchorRef={columnsButton} onClose={() => setColumnsOpen(false)}
        label={t("strategyPanel.columns")} placement="bottom-end">
        <div className="trade-review-columns">
          {columnNames.map(key => <Checkbox key={key} checked={columns[key]} label={columnLabels[key]}
            onChange={event => updateColumn(key, event.target.checked)} />)}
          <Button size="sm" disabled={!trades.length} onClick={() => { exportTradeRows(trades); setColumnsOpen(false); }}>
            {t("replay.integrity.exportCsv")} ({trades.length})
          </Button>
        </div>
      </Popover>
    </div>
    {!trades.length ? <div className="chart-strategy-result-empty" data-testid="run-result-zero-trades">
      <strong>{t(all.length ? "strategyPanel.noMatches" : "chartTester.result.zeroTrades")}</strong>
      {!all.length && <span>{t(result.rejections?.length ? "chartTester.result.rejectedNoTrades" : "chartTester.result.zeroTradesDetail")}</span>}
    </div> : <div ref={viewportRef} className="chart-strategy-trade-viewport" role="grid" aria-label={t("strategyReview.navigation")}
      aria-rowcount={trades.length} onScroll={onScroll}>
      <div className="trade-review-surface" style={{ minWidth }}>
        <div className="trade-review-head" style={{ ...gridStyle, height: HEADER_HEIGHT }}>
          {header("number", t("strategyPanel.number"))}
          <span>{t("chartTester.result.side")}</span><span>{t("strategy.resultSlot")}</span>
          {columns.time && <>{header("entry", t("backtest.openTime"))}{header("exit", t("backtest.closeTime"))}</>}
          {columns.duration && header("duration", t("report.duration"))}
          {columns.prices && <>{header("entryPrice", t("strategyPanel.entryPrice"))}{header("exitPrice", t("strategyPanel.exitPrice"))}</>}
          {columns.qty && header("qty", t("trade.qty"))}
          {columns.fees && header("fees", t("chartTester.result.fees"))}
          {header("net", t("chartTester.result.netPnl"))}
          {columns.return && header("return", t("strategyPanel.return"), t("report.notionalReturn"))}
        </div>
        <div className="chart-strategy-trade-spacer" style={{ height: view.totalHeight }}>
          <div style={{ transform: `translateY(${view.offsetTop}px)` }}>
            {trades.slice(view.start, view.end).map((row, offset) => {
              const { trade, net, returnPercent } = row;
              const index = view.start + offset, selected = selectedIndex === index, open = expanded === index;
              const tone = signedClass(trade.net_pnl ?? "");
              const outcome = net == null ? "—" : t(net > 0 ? "strategyPanel.win" : net < 0 ? "strategyPanel.loss" : "strategyPanel.flat");
              return <Fragment key={trade.id}>
                <div role="row" aria-rowindex={index + 1} aria-selected={selected} aria-expanded={open}
                  className="trade-review-row" tabIndex={selected || (index === view.start && (selectedIndex < view.start || selectedIndex >= view.end)) ? 0 : -1}
                  style={{ ...gridStyle, height: ROW_HEIGHT }}
                  onClick={() => select(index)}
                  onKeyDown={event => {
                    if (event.target !== event.currentTarget) return;
                    const next = { ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: trades.length - 1 }[event.key];
                    if (next !== undefined) { event.preventDefault(); select(Math.max(0, Math.min(trades.length - 1, next)), "keyboard"); }
                    else if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault(); select(index, event.key === "Enter" ? "expand" : "review");
                    }
                  }}>
                  <span className="trade-review-number" title={trade.id}>
                    <IconButton size="sm" aria-expanded={open} label={t(open ? "pane.collapse" : "pane.expand") + " " + row.number}
                      icon={<Icon name={open ? "chevron-down" : "chevron-right"} size={14} />}
                      onClick={event => { event.stopPropagation(); select(index, "expand"); }} />
                    {row.number}
                  </span>
                  <span>{t(trade.side === "LONG" ? "report.long" : "report.short")}</span>
                  <span><b className={`trade-result-tag ${tone}`}>{outcome}</b></span>
                  {columns.time && <>{time(trade.entry_time_ms)}{time(trade.exit_time_ms)}</>}
                  {columns.duration && <span>{tradeDuration(row.duration, locale)}</span>}
                  {columns.prices && <>{price(trade.entry_price)}{price(trade.exit_price)}</>}
                  {columns.qty && <span title={trade.qty}>{tradeQuantity(trade.qty, locale)}</span>}
                  {columns.fees && <span title={trade.fees ?? "—"}>{trade.fees === null ? "—" : formatChartStrategyNumber(trade.fees)}</span>}
                  <span className={tone} title={trade.net_pnl ?? "—"}>
                    {net != null && net > 0 && "+"}{net == null ? "—" : formatChartStrategyNumber(trade.net_pnl)}
                  </span>
                  {columns.return && <span className={tone} title={t("report.notionalReturn")}>
                    {returnPercent != null && returnPercent >= .01 && "+"}{formatReportPercent(returnPercent, locale)}
                  </span>}
                </div>
                {open && <TradeLegs utc={utc} result={result} trade={trade} locale={locale} precision={pricePrecision} onLocate={onLocateTrade} detailRows={detailRows} />}
              </Fragment>;
            })}
          </div>
        </div>
      </div>
    </div>}
  </div>;
}
