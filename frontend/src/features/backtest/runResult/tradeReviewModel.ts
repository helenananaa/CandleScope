import type { RunResultFill, RunResultTrade } from "./runResult.js";

export type TradeFilter = "all" | "won" | "lost";
export type TradeOrder = "number" | "entry" | "exit" | "duration" | "entryPrice" | "exitPrice" | "qty" | "fees" | "net" | "return";
export type TradeSort = { by: TradeOrder; descending: boolean };
export const recentTrades: TradeSort = { by: "exit", descending: true };

export interface TradeRow {
  trade: RunResultTrade;
  /** 1-based index in the original report, independent of the current view. */
  number: number;
  duration: number | null;
  net: number | null;
  returnPercent: number | null;
}

/** A display ratio on the matched opening quantity. Never infer missing P&L from prices. */
export function tradeRow(trade: RunResultTrade, index: number): TradeRow {
  const net = trade.net_pnl == null ? null : Number(trade.net_pnl);
  const cost = Number(trade.entry_price) * Math.abs(Number(trade.qty));
  const ratio = net != null && cost > 0 && Number.isFinite(cost) ? net / cost * 100 : NaN;
  const elapsed = trade.exit_time_ms - trade.entry_time_ms;
  return { trade, number: index + 1, duration: elapsed >= 0 ? elapsed : null,
    net: net != null && Number.isFinite(net) ? net : null, returnPercent: Number.isFinite(ratio) ? ratio : null };
}

function sortValue(row: TradeRow, key: TradeOrder): number | null {
  switch (key) {
    case "number": case "duration": case "net": return row[key];
    case "entry": return row.trade.entry_time_ms;
    case "exit": return row.trade.exit_time_ms;
    case "qty": return Number(row.trade.qty);
    case "fees": return row.trade.fees == null ? null : Number(row.trade.fees);
    case "entryPrice": return Number(row.trade.entry_price);
    case "exitPrice": return Number(row.trade.exit_price);
    case "return": return row.returnPercent;
  }
}

export function orderTrades(rows: readonly TradeRow[], filter: TradeFilter, sort: TradeSort): TradeRow[] {
  const visible = rows.filter(({ net }) => filter === "all" || (net != null && (filter === "won" ? net > 0 : net < 0)));
  return visible.sort((a, b) => {
    const left = sortValue(a, sort.by), right = sortValue(b, sort.by);
    if (left === null || right === null) return left === right ? a.number - b.number : left === null ? 1 : -1;
    return (left - right || a.number - b.number) * (sort.descending ? -1 : 1);
  });
}

/** A FIFO slice need not equal a single fill. Only show a fill's tag/fee on a unique, exact match. */
export function matchedTradeFill(fills: readonly RunResultFill[], trade: RunResultTrade, leg: "entry" | "exit") {
  const side = (leg === "entry") === (trade.side === "LONG") ? "BUY" : "SELL";
  let match: RunResultFill | null = null;
  for (const fill of fills) {
    if (fill.side !== side || fill.time_ms !== trade[`${leg}_time_ms`]
      || fill.price !== trade[`${leg}_price`] || fill.qty !== trade.qty) continue;
    if (match) return null;
    match = fill;
  }
  return match;
}

const displayFormats = new Map<string, Intl.NumberFormat>();
function displayFormat(key: string, locale: string, options: Intl.NumberFormatOptions) {
  const id = locale + ":" + key;
  let format = displayFormats.get(id);
  if (!format) {
    format = new Intl.NumberFormat(locale, options);
    displayFormats.set(id, format);
  }
  return format;
}

export function tradeFee(raw: string | number | null | undefined, locale: string) {
  if (raw == null || (typeof raw === "string" && !raw.trim()) || !Number.isFinite(Number(raw))) return "—";
  const value = Number(raw);
  if (value !== 0 && Math.abs(value) < .00001) return tradeQuantity(String(raw), locale);
  return displayFormat("fee", locale, { minimumFractionDigits: 2, maximumFractionDigits: 6 }).format(value);
}

export function tradeQuantity(qty: string, locale: string) {
  const value = Number(qty);
  if (!Number.isFinite(value)) return qty;
  const tiny = value !== 0 && Math.abs(value) < 0.00001;
  return displayFormat(tiny ? "tiny" : "qty", locale, { notation: tiny ? "scientific" : "standard", maximumSignificantDigits: 6 }).format(value);
}

export function tradeDuration(ms: number | null, locale: string) {
  if (ms === null) return "—";
  const units = [[86400000, "day"], [3600000, "hour"], [60000, "minute"], [1000, "second"], [1, "millisecond"]] as const;
  let left = ms;
  const parts: string[] = [];
  for (const [step, unit] of units) {
    const value = Math.floor(left / step);
    if (value || (!ms && unit === "second")) {
      parts.push(displayFormat(unit, locale, { style: "unit", unit, unitDisplay: "narrow" }).format(value));
      if (parts.length === 2 || !ms) break;
    }
    left %= step;
  }
  return parts.join(" ");
}

/** Export the visible order. Only typed numeric values and fixed enum strings enter the file. */
export function tradeReviewCsv(rows: readonly TradeRow[]) {
  const hasLegs = rows.some(({ trade }) => trade.entry_fee != null || trade.exit_fee != null);
  const lines = ["trade,side,entry_utc,exit_utc,entry_price,exit_price,qty,fees,net_pnl,return_on_entry_percent"
    + (hasLegs ? ",entry_fee,exit_fee" : "")];
  for (const { trade, number, returnPercent } of rows) {
    lines.push([number, trade.side, new Date(trade.entry_time_ms).toISOString(), new Date(trade.exit_time_ms).toISOString(),
      trade.entry_price, trade.exit_price, trade.qty, trade.fees, trade.net_pnl, returnPercent?.toFixed(8),
      ...(hasLegs ? [trade.entry_fee, trade.exit_fee] : [])].join(","));
  }
  return lines.join("\r\n") + "\r\n";
}

export function exportTradeRows(rows: readonly TradeRow[]) {
  const url = URL.createObjectURL(new Blob(["\uFEFF", tradeReviewCsv(rows)], { type: "text/csv;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "CandleScope-trades.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
