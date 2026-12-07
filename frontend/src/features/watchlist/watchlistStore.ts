import { useCallback, useMemo, useState } from "react";
import type { SetStateAction } from "react";
import { parseSymbolKey, symbolKey } from "../../utils/symbolKey";
import type { WatchlistGroup } from "./watchlistTypes.js";
import { MARKET_RAIL_MAX_WIDTH } from "../../shared/marketRailLayout.js";
import {
  isLegacyKlineSeriesIdentity,
  resolveKlineSeriesIdentity,
  type KlineSeriesIdentityInput,
  type ResolvedKlineSeriesIdentity,
} from "../market-data/klineSeriesIdentity.js";
import type { SymbolSelection } from "../symbol-search/useSymbolSearchRuntime.js";

export const WATCHLISTS_KEY = "candlescope-watchlists";
/**
 * Series identity of watched symbols (ADR-DATA-002), keyed by symbol key.
 * Kept beside the lists, not in them: the lists keep their format, an entry
 * without a record is the exchange's own series, and moving a symbol between
 * lists keeps its series. Only identities other than the exchange's own are
 * recorded.
 */
export const WATCHLIST_SERIES_IDENTITIES_KEY = "candlescope-watchlist-series-identities";
export const SIDEBAR_WIDTH_KEY = "candlescope-sidebar-width";
export const SIDEBAR_COLLAPSED_KEY = "candlescope-sidebar-collapsed";
export const COLLAPSED_LISTS_KEY = "candlescope-collapsed-lists";

export const DEFAULT_WATCHLIST_WIDTH = 320;
export const MIN_WATCHLIST_WIDTH = 260;
export const MAX_WATCHLIST_WIDTH = MARKET_RAIL_MAX_WIDTH;

export const WATCHLIST_COLORS = [
  "#3b82f6", "#8b5cf6", "#06b6d4", "#22c55e", "#f59e0b",
  "#ef4444", "#ec4899", "#14b8a6", "#f97316", "#6366f1",
] as const;

let nextWatchlistId = Date.now();

export function createWatchlistId(): string {
  return `wl_${nextWatchlistId++}`;
}

export function clampWatchlistWidth(width: unknown): number {
  const parsed = Number(width);
  const normalized = Number.isFinite(parsed) ? parsed : DEFAULT_WATCHLIST_WIDTH;
  return Math.max(MIN_WATCHLIST_WIDTH, Math.min(MAX_WATCHLIST_WIDTH, normalized));
}

export function normalizeWatchlistSymbol(item: unknown): string {
  const { symbol, marketType, exchange } = parseSymbolKey(item);
  return symbolKey(symbol, marketType, exchange);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function normalizeWatchlist(watchlist: Record<string, unknown>): WatchlistGroup | null {
  if (typeof watchlist.id !== "string"
    || !watchlist.id.trim()
    || typeof watchlist.name !== "string") return null;
  const symbols = Array.isArray(watchlist.symbols)
    ? watchlist.symbols
        .filter((item): item is string => typeof item === "string" && item.trim().length > 0)
        .map(normalizeWatchlistSymbol)
    : [];
  return {
    id: watchlist.id,
    name: watchlist.name,
    symbols,
    color: typeof watchlist.color === "string" && watchlist.color
      ? watchlist.color
      : WATCHLIST_COLORS[0],
  };
}

export function getDefaultWatchlists(): WatchlistGroup[] {
  return [{ id: "default", name: "Watchlist", symbols: [], color: "#3b82f6" }];
}

/** Liquid Binance spot pairs so a first launch has something to watch. */
export const STARTER_WATCHLIST_SYMBOLS: readonly string[] = Object.freeze([
  "BTCUSDT",
  "ETHUSDT",
  "SOLUSDT",
  "BNBUSDT",
  "XRPUSDT",
  "DOGEUSDT",
  "ADAUSDT",
  "LINKUSDT",
].map((symbol) => symbolKey(symbol, "spot", "binance")));

export function getStarterWatchlists(): WatchlistGroup[] {
  return getDefaultWatchlists().map((list) => ({ ...list, symbols: [...STARTER_WATCHLIST_SYMBOLS] }));
}

export function loadWatchlists(): WatchlistGroup[] {
  try {
    const raw = localStorage.getItem(WATCHLISTS_KEY);
    // Only a first launch is seeded; a list the user emptied stays empty.
    if (raw === null) return getStarterWatchlists();
    if (raw) {
      const parsed: unknown = JSON.parse(raw);
      if (Array.isArray(parsed) && parsed.length > 0) {
        const normalized = parsed
          .filter(isRecord)
          .map(normalizeWatchlist)
          .filter((item): item is WatchlistGroup => item !== null);
        if (normalized.length > 0) return normalized;
      }
    }
  } catch {
    // Ignore malformed user storage and fall back to a clean watchlist.
  }
  return getDefaultWatchlists();
}

export function saveWatchlists(lists: WatchlistGroup[]): void {
  localStorage.setItem(WATCHLISTS_KEY, JSON.stringify(lists));
}

export type WatchlistSeriesIdentities = Readonly<Record<string, ResolvedKlineSeriesIdentity>>;

const EMPTY_SERIES_IDENTITIES: WatchlistSeriesIdentities = Object.freeze({});
const IDENTITY_FIELDS = [
  "providerId", "venue", "assetClass", "seriesVariant", "priceAdjustment", "sessionVariant", "volumeSemantics",
] as const;

const SERIES_DIMENSION_MAX_LENGTH = 64;

/**
 * Read one saved series record. A field it lacks takes its default; anything
 * that is not a record of string fields, or has a field the server would
 * refuse as too long, is not an identity (null).
 */
export function parseWatchlistSeriesIdentity(key: string, value: unknown): ResolvedKlineSeriesIdentity | null {
  if (!isRecord(value)) return null;
  const input: KlineSeriesIdentityInput = {};
  for (const [field, item] of Object.entries(value)) {
    if (!(IDENTITY_FIELDS as readonly string[]).includes(field) || typeof item !== "string") return null;
    input[field as typeof IDENTITY_FIELDS[number]] = item;
  }
  const identity = resolveKlineSeriesIdentity(parseSymbolKey(key).exchange, input);
  // The server refuses a series dimension longer than this, so the row could never open.
  return IDENTITY_FIELDS.every((field) => identity[field].length <= SERIES_DIMENSION_MAX_LENGTH) ? identity : null;
}

export function loadWatchlistSeriesIdentities(): WatchlistSeriesIdentities {
  try {
    const raw = localStorage.getItem(WATCHLIST_SERIES_IDENTITIES_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : null;
    if (!isRecord(parsed)) return EMPTY_SERIES_IDENTITIES;
    const identities: Record<string, ResolvedKlineSeriesIdentity> = {};
    for (const [key, value] of Object.entries(parsed)) {
      const identity = parseWatchlistSeriesIdentity(key, value);
      if (identity && !isLegacyKlineSeriesIdentity(parseSymbolKey(key).exchange, identity)) {
        identities[normalizeWatchlistSymbol(key)] = identity;
      }
    }
    return identities;
  } catch {
    return EMPTY_SERIES_IDENTITIES;
  }
}

export function saveWatchlistSeriesIdentities(identities: WatchlistSeriesIdentities): void {
  localStorage.setItem(WATCHLIST_SERIES_IDENTITIES_KEY, JSON.stringify(identities));
}

/**
 * Record the series a symbol was added with. The exchange's own series needs
 * no record, so adding it clears one; no identity at all (a bare symbol key)
 * keeps what is recorded.
 */
export function rememberWatchlistSeriesIdentity(
  identities: WatchlistSeriesIdentities,
  compositeKey: string,
  identity: KlineSeriesIdentityInput | null | undefined,
): WatchlistSeriesIdentities {
  return rememberWatchlistSeriesIdentities(identities, [[compositeKey, identity]]);
}

/** Record several saved series in one pass (an imported watchlist document). */
export function rememberWatchlistSeriesIdentities(
  identities: WatchlistSeriesIdentities,
  updates: Iterable<readonly [string, KlineSeriesIdentityInput | null | undefined]>,
): WatchlistSeriesIdentities {
  let next: Map<string, ResolvedKlineSeriesIdentity> | null = null;
  for (const [compositeKey, identity] of updates) {
    if (identity === undefined || identity === null) continue;
    const key = normalizeWatchlistSymbol(compositeKey);
    const { exchange } = parseSymbolKey(key);
    if (isLegacyKlineSeriesIdentity(exchange, identity)) {
      if (!(next ? next.has(key) : key in identities)) continue;
      next ??= new Map(Object.entries(identities));
      next.delete(key);
    } else {
      next ??= new Map(Object.entries(identities));
      next.set(key, resolveKlineSeriesIdentity(exchange, identity));
    }
  }
  return next ? Object.fromEntries(next) : identities;
}

/** What a watchlist row opens: its symbol and the series it was saved with. */
export function watchlistSymbolSelection(
  compositeKey: string,
  identities: WatchlistSeriesIdentities | null | undefined,
): SymbolSelection {
  const { symbol, marketType, exchange } = parseSymbolKey(compositeKey);
  const identity = identities?.[normalizeWatchlistSymbol(compositeKey)];
  return { symbol, marketType, exchange, ...resolveKlineSeriesIdentity(exchange, identity) };
}

export function loadSidebarWidth(): number {
  try {
    const width = parseInt(localStorage.getItem(SIDEBAR_WIDTH_KEY) || "", 10)
      || DEFAULT_WATCHLIST_WIDTH;
    return clampWatchlistWidth(width);
  } catch {
    return DEFAULT_WATCHLIST_WIDTH;
  }
}

export function saveSidebarWidth(width: unknown): void {
  localStorage.setItem(SIDEBAR_WIDTH_KEY, String(clampWatchlistWidth(width)));
}

export function loadSidebarCollapsed(): boolean {
  try {
    return localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "true";
  } catch {
    return false;
  }
}

export function saveSidebarCollapsed(collapsed: boolean): void {
  localStorage.setItem(SIDEBAR_COLLAPSED_KEY, String(collapsed));
}

export function loadCollapsedLists(): string[] {
  try {
    const raw = localStorage.getItem(COLLAPSED_LISTS_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed)
      ? parsed.filter((item): item is string => typeof item === "string")
      : [];
  } catch {
    return [];
  }
}

export function saveCollapsedLists(ids: string[]): void {
  localStorage.setItem(COLLAPSED_LISTS_KEY, JSON.stringify(ids));
}

export function useWatchlistStore() {
  const [watchlists, setWatchlistsState] = useState(loadWatchlists);
  const [seriesIdentities, setSeriesIdentitiesState] = useState(loadWatchlistSeriesIdentities);
  const [width, setWidthState] = useState(loadSidebarWidth);
  const [sidebarCollapsed, setSidebarCollapsedState] = useState(loadSidebarCollapsed);
  const [collapsedLists, setCollapsedListsState] = useState(loadCollapsedLists);

  const setWatchlists = useCallback((nextOrUpdater: SetStateAction<WatchlistGroup[]>) => {
    setWatchlistsState((prev) => {
      const next = typeof nextOrUpdater === "function" ? nextOrUpdater(prev) : nextOrUpdater;
      saveWatchlists(next);
      return next;
    });
  }, []);

  const addToWatchlist = useCallback((
    watchlistId: string,
    symbol: string,
    identity?: KlineSeriesIdentityInput | null,
  ) => {
    setSeriesIdentitiesState((prev) => {
      const next = rememberWatchlistSeriesIdentity(prev, symbol, identity);
      if (next !== prev) saveWatchlistSeriesIdentities(next);
      return next;
    });
    setWatchlists((prev) => prev.map((watchlist) => {
      if (watchlist.id === watchlistId && !watchlist.symbols.includes(symbol)) {
        return { ...watchlist, symbols: [...watchlist.symbols, symbol] };
      }
      return watchlist;
    }));
  }, [setWatchlists]);

  /** Record several saved series at once (an imported watchlist document). */
  const rememberSeriesIdentities = useCallback((identities: Readonly<Record<string, KlineSeriesIdentityInput>>) => {
    setSeriesIdentitiesState((prev) => {
      const next = rememberWatchlistSeriesIdentities(prev, Object.entries(identities));
      if (next !== prev) saveWatchlistSeriesIdentities(next);
      return next;
    });
  }, []);

  const setWidth = useCallback((nextOrUpdater: SetStateAction<number>) => {
    setWidthState((prev) => {
      const rawNext = typeof nextOrUpdater === "function" ? nextOrUpdater(prev) : nextOrUpdater;
      const next = clampWatchlistWidth(rawNext);
      saveSidebarWidth(next);
      return next;
    });
  }, []);

  const setSidebarCollapsed = useCallback((nextOrUpdater: SetStateAction<boolean>) => {
    setSidebarCollapsedState((prev) => {
      const next = typeof nextOrUpdater === "function" ? nextOrUpdater(prev) : nextOrUpdater;
      saveSidebarCollapsed(next);
      return next;
    });
  }, []);

  const setCollapsedLists = useCallback((nextOrUpdater: SetStateAction<string[]>) => {
    setCollapsedListsState((prev) => {
      const next = typeof nextOrUpdater === "function" ? nextOrUpdater(prev) : nextOrUpdater;
      saveCollapsedLists(next);
      return next;
    });
  }, []);

  const layout = useMemo(() => ({
    width,
    sidebarCollapsed,
    collapsedLists,
  }), [collapsedLists, sidebarCollapsed, width]);

  const actions = useMemo(() => ({
    setWatchlists,
    addToWatchlist,
    rememberSeriesIdentities,
    setWidth,
    setSidebarCollapsed,
    setCollapsedLists,
  }), [
    addToWatchlist,
    rememberSeriesIdentities,
    setCollapsedLists,
    setSidebarCollapsed,
    setWatchlists,
    setWidth,
  ]);

  return {
    watchlists,
    seriesIdentities,
    layout,
    actions,
  };
}
