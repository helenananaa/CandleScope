import { name, record } from "./extensionValidation.js";

export const utc = (value: number) => new Date(value).toISOString().slice(0, 19).replace("T", " ") + " UTC";
export const timeLeft = (end: number, now: number) => {
  const s = Math.max(0, Math.ceil((end - now) / 1000));
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
};

export type Section = "funds" | "positions" | "fills";
export type Side = "buy" | "sell";
export type Actor = {
  pluginId: string; id: string; instanceId: string; generation: number; publisherId: string;
  publisherKeyId: string; version: string; packageSha256: string; ticketId: string | null;
};
export type Offer = { id: string; configuration: {
  title: string; account: string; sides: Side[]; assets: { base: string; quantity: string }[]; maxNotional: string;
} };
export type Grant = {
  account: string; grantId: string; sections: Section[]; readUntilMs: number;
  armId: string | null; armedUntilMs: number | null;
};
export type Card = { actor: Actor; title: string; sections: Section[]; ticket: Offer | null; grant: Grant | null };
export type Control = { change: string; stopped: boolean; controlRevision: number };
export type Overview = Control & {
  nowMs: number; restartRequired: boolean; cards: Card[]; accounts: { id: string; name: string; quote: string }[];
  limits: { perOrder: string; minimum: string; remaining: string; daily: string };
};
export type Funds = { balance: string; equity: string; available: string; usedMargin: string; unrealizedPnl: string };
export type Holding = { exchange: string; marketType: string; symbol: string; direction: string; openQty: string;
  avgEntryPrice: string | null; markPrice: string | null; markAtMs: number | null; markSource: string; unrealizedPnl: string | null };
export type Fill = { exchange: string; marketType: string; symbol: string; side: Side; price: string;
  quantity: string; fee: string; feeCurrency: string; timeMs: number };
export type Snapshot = {
  account: string; grantId: string; quote: string; asOfMs: number; cursor: { epoch: string; sequence: number };
  valuation?: "unknown" | "stale" | "current"; funds?: Funds; positionCount?: number; positions?: Holding[]; fills?: Fill[];
};
export type Draft = { base: string; side: Side; quantity: string; price: string };
export type Review = {
  reviewId: string; actor: Actor; digest: string; accountId: string; cursor: Snapshot["cursor"];
  createdMs: number; expiresMs: number; quote: "USDT";
  terms: Draft & { fee: string; feeRate: string; net: string; notional: string;
    availableBefore: string; availableAfter: string; holdingAfter: string; remainingAfter: string };
};
export type Activity = { number: number; event: string; createdMs: number; finishedMs: number | null;
  orderId: string | null; pluginId: string | null; review: Review | null };
export type Page = { records: Activity[]; next: number | null };

function check(ok: unknown): asserts ok {
  if (!ok) throw new Error("PRACTICE_INVALID");
}
const token = (s: unknown) => typeof s === "string" && /^[0-9a-f]{32}$/.test(s);
const sha = (s: unknown) => typeof s === "string" && /^sha256:[0-9a-f]{64}$/.test(s);
const integer = (n: unknown): n is number => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
const time = (n: unknown): n is number => integer(n) && n <= 8_640_000_000_000_000;
const amount = (s: unknown): s is string => typeof s === "string" && /^-?(?:0|[1-9]\d{0,47})(?:\.\d{1,64})?$/.test(s);
const text = (s: unknown): s is string => typeof s === "string" && s.length > 0 && s.length <= 160 && !/[\p{Cc}\p{Cf}]/u.test(s);
const asset = (s: unknown) => typeof s === "string" && /^[A-Z][A-Z0-9]{1,9}$/.test(s) && s !== "USDT";
const account = (s: unknown) => typeof s === "string" && /^acc_[0-9a-f]{20}$/.test(s);
const listed = (a: unknown, options: string[]): a is string[] => Array.isArray(a) && a.length > 0
  && JSON.stringify(a) === JSON.stringify(options.filter(o => a.includes(o)));
const sided = (s: unknown) => s === "buy" || s === "sell";
const cursor = (c: unknown) => record(c) && token(c.epoch) && integer(c.sequence);
const items = (a: unknown, max: number): a is Record<string, unknown>[] =>
  Array.isArray(a) && a.length <= max && a.every(record);
const only = (value: Record<string, unknown>, keys: string[]) => Object.keys(value).every(k => keys.includes(k));

export const validInput = (s: unknown): s is string => typeof s === "string"
  && /^(?:0|[1-9]\d{0,7})(?:\.\d{1,8})?$/.test(s) && /[1-9]/.test(s);

function actor(a: unknown): a is Actor {
  return record(a) && name(a.pluginId) && name(a.id) && token(a.instanceId) && integer(a.generation) && a.generation > 0
    && name(a.publisherId) && typeof a.publisherKeyId === "string" && /^hybrid1:[0-9a-f]{64}$/.test(a.publisherKeyId)
    && text(a.version) && sha(a.packageSha256) && (a.ticketId === null || name(a.ticketId));
}

function card(c: Record<string, unknown>, ids: Set<unknown>) {
  if (!actor(c.actor) || !text(c.title) || !listed(c.sections, ["funds", "positions", "fills"])) return false;
  const g = c.grant;
  if (g !== null && (!record(g) || !ids.has(g.account) || !token(g.grantId) || !listed(g.sections, c.sections)
    || !time(g.readUntilMs) || !(g.armId === null && g.armedUntilMs === null
      || token(g.armId) && g.account === "rehearsal" && time(g.armedUntilMs) && g.armedUntilMs <= g.readUntilMs
        && g.sections.includes("funds") && g.sections.includes("positions") && c.ticket !== null))) return false;
  if (c.ticket === null) return c.actor.ticketId === null;
  if (!record(c.ticket) || !name(c.ticket.id) || c.actor.ticketId !== c.ticket.id || c.ticket.kind !== "practice-ticket/1")
    return false;
  const cfg = c.ticket.configuration;
  return record(cfg) && text(cfg.title) && cfg.account === c.actor.id && listed(cfg.sides, ["buy", "sell"])
    && items(cfg.assets, 8) && cfg.assets.length > 0 && new Set(cfg.assets.map(a => a.base)).size === cfg.assets.length
    && cfg.assets.every(a => asset(a.base) && validInput(a.quantity)) && validInput(cfg.maxNotional)
    && units(cfg.maxNotional) >= unit && units(cfg.maxNotional) <= 1000n * unit
    && c.sections.includes("funds") && c.sections.includes("positions");
}

export function control(v: unknown): Control {
  check(record(v) && sha(v.change) && typeof v.stopped === "boolean" && integer(v.controlRevision) && v.controlRevision > 0);
  return v as Control;
}

export function overview(v: unknown): Overview {
  control(v);
  check(record(v) && time(v.nowMs) && items(v.accounts, 1024) && items(v.cards, 512)
    && typeof v.restartRequired === "boolean" && (!v.restartRequired || v.stopped)
    && record(v.limits) && v.limits.daily === "5000" && v.limits.minimum === "1" && v.limits.perOrder === "1000"
    && amount(v.limits.remaining) && units(v.limits.remaining) <= 5000n * unit);
  const ids = new Set(v.accounts.map(a => a.id));
  check(ids.size === v.accounts.length && ids.has("rehearsal") && v.accounts.every(a =>
    text(a.quote) && (a.id === "rehearsal" ? a.quote === "USDT" : account(a.id) && text(a.name))));
  check(v.cards.every(c => card(c, ids)));
  const cards = v.cards as unknown as Card[];
  const now = v.nowMs;
  check(new Set(cards.map(c => c.actor.pluginId)).size === cards.length && cards.every(({ grant: g }) =>
    !g || (now < g.readUntilMs && g.readUntilMs - now <= 900_000
      && (!g.armId || (!v.stopped && g.armedUntilMs! > now && g.armedUntilMs! - now <= 300_000)))));
  return v as Overview;
}

export function projection(v: unknown, g: Grant, quote: string): Snapshot {
  check(record(v) && v.account === g.account && v.grantId === g.grantId && cursor(v.cursor)
    && time(v.asOfMs) && v.asOfMs < g.readUntilMs && v.quote === quote
    && only(v, ["account", "grantId", "cursor", "asOfMs", "quote", "valuation", "positionCount", ...g.sections])
    && ("positionCount" in v) === g.sections.includes("positions")
    && ("valuation" in v) === (g.sections.includes("funds") || g.sections.includes("positions")));
  for (const k of ["funds", "positions", "fills"] as const) check((k in v) === g.sections.includes(k));
  if (v.funds || v.positions) check(v.valuation === "unknown" || v.valuation === "stale" || v.valuation === "current");
  if ("funds" in v) {
    const f = v.funds;
    const fields = ["balance", "equity", "available", "usedMargin", "unrealizedPnl"];
    check(record(f) && only(f, fields) && fields.every(k => amount(f[k])));
  }
  if ("positions" in v) check(items(v.positions, 32) && integer(v.positionCount) && v.positionCount >= v.positions.length
    && v.positions.every(p => only(p, ["exchange", "marketType", "symbol", "direction", "openQty", "avgEntryPrice",
      "markPrice", "markAtMs", "markSource", "unrealizedPnl"]) && text(p.exchange) && text(p.marketType)
      && text(p.symbol) && (p.direction === "short" || p.direction === "long")
      && amount(p.openQty) && (p.avgEntryPrice === null || amount(p.avgEntryPrice))
      && (p.markPrice === null || amount(p.markPrice)) && (p.markAtMs === null || time(p.markAtMs))
      && text(p.markSource) && (p.unrealizedPnl === null || amount(p.unrealizedPnl))));
  if ("fills" in v) check(items(v.fills, 20) && v.fills.every(f =>
    only(f, ["symbol", "exchange", "marketType", "side", "price", "quantity", "fee", "feeCurrency", "timeMs"])
    && text(f.symbol) && text(f.exchange) && text(f.marketType) && sided(f.side) && amount(f.price)
    && amount(f.quantity) && amount(f.fee) && text(f.feeCurrency) && time(f.timeMs)));
  return v as Snapshot;
}

// Verify amounts as fixed point integers. Never round a wire value through Number.
function units(value: string) {
  const [whole, fraction = ""] = value.split(".");
  check(amount(value) && !value.startsWith("-") && fraction.length <= 19);
  return BigInt(whole! + fraction.padEnd(19, "0"));
}
const unit = 10n ** 19n;
function review(v: unknown): v is Review {
  if (!record(v) || v.schema !== "candlescope.practice-review/1" || !actor(v.actor) || !v.actor.ticketId
      || !token(v.reviewId) || !sha(v.digest) || v.quote !== "USDT" || !account(v.accountId) || !cursor(v.cursor)
      || !time(v.expiresMs) || !time(v.createdMs) || v.expiresMs <= v.createdMs || v.expiresMs - v.createdMs > 60000)
    return false;
  const t = v.terms;
  if (!record(t) || !asset(t.base) || !sided(t.side) || !validInput(t.quantity) || !validInput(t.price)
      || !amount(t.net) || !amount(t.notional) || !amount(t.fee) || t.feeRate !== "0.001"
      || !amount(t.availableBefore) || !amount(t.availableAfter) || !amount(t.holdingAfter) || !amount(t.remainingAfter))
    return false;
  const gross = units(t.notional);
  const sign = t.side === "buy" ? 1n : -1n;
  return gross >= unit && gross <= 1000n * unit && gross * unit === units(t.quantity) * units(t.price)
    && gross === units(t.fee) * 1000n && units(t.net) === gross + sign * units(t.fee)
    && units(t.availableAfter) === units(t.availableBefore) - sign * units(t.net)
    && units(t.holdingAfter) >= 0n && units(t.remainingAfter) + gross <= 5000n * unit;
}

export function bindReview(v: unknown, selected: Card, view: Snapshot, draft: Draft): Review {
  check(review(v) && selected.ticket && selected.grant?.armId && view.account === "rehearsal"
    && selected.grant.account === view.account && view.quote === v.quote && view.funds && view.positions
    && units(view.funds.available) === units(v.terms.availableBefore)
    && selected.ticket.configuration.assets.some(a => a.base === draft.base)
    && selected.ticket.configuration.sides.includes(draft.side)
    && selected.grant.grantId === view.grantId && view.cursor.epoch === v.cursor.epoch
    && view.cursor.sequence === v.cursor.sequence && Object.keys(selected.actor).every(k =>
      selected.actor[k as keyof Actor] === v.actor[k as keyof Actor])
    && v.terms.base === draft.base && v.terms.side === draft.side && validInput(draft.price) && validInput(draft.quantity)
    && units(v.terms.price) === units(draft.price) && units(v.terms.quantity) === units(draft.quantity)
    && units(v.terms.notional) <= units(selected.ticket.configuration.maxNotional)
    && v.expiresMs <= selected.grant.armedUntilMs!);
  const position = view.positions.find(p => p.symbol === draft.base + view.quote);
  check(units(v.terms.holdingAfter) === units(position?.openQty ?? "0")
    + (draft.side === "buy" ? 1n : -1n) * units(draft.quantity));
  return v;
}

export function activity(v: unknown): Page {
  check(record(v) && (v.next === null || integer(v.next)) && items(v.records, 20));
  let previous = Number.MAX_SAFE_INTEGER;
  for (const r of v.records) {
    check(integer(r.number) && r.number > 0 && r.number < previous && time(r.createdMs) && (r.finishedMs === null || time(r.finishedMs))
      && (r.pluginId === null || name(r.pluginId)) && text(r.event));
    if (r.review === null) {
      check(["granted", "revoked", "armed", "disarmed", "stopped", "resumed"].includes(r.event) && r.orderId === null);
    } else {
      check(review(r.review) && r.review.actor.pluginId === r.pluginId && r.review.createdMs === r.createdMs
        && ["pending", "filled", "cancelled", "expired", "stale", "replaced", "revoked", "interrupted", "stopped"].includes(r.event));
      check(r.event === "filled" ? r.orderId === "ord_" + r.review.reviewId.slice(0, 20)
        && r.finishedMs !== null && r.finishedMs >= r.createdMs && r.finishedMs < r.review.expiresMs : r.orderId === null);
    }
    previous = r.number;
  }
  check(v.next === null || v.next === previous);
  return v as Page;
}
