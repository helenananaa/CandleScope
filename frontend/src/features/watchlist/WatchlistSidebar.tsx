import { watchlistDisplayName } from "./watchlistDisplayName.js";
import { sortWatchlists, type WatchlistSortColumn, type WatchlistSortDirection } from "./watchlistSort.js";
import { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { t, translateExchangeName, translateMarketType } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { markPerfOnce } from "../../runtime/performance/perfMarks";
import { parseSymbolKey } from "../../utils/symbolKey";
import type {
  CSSProperties,
  DragEvent as ReactDragEvent,
  KeyboardEvent as ReactKeyboardEvent,
  MouseEvent as ReactMouseEvent,
  ReactNode,
  SetStateAction,
} from "react";
import type { SymbolSelection } from "../symbol-search/useSymbolSearchRuntime.js";
import type { WatchlistRuntime } from "./useWatchlistRuntime.js";
import { watchlistChanges, type WatchlistPriceStore } from "./watchlistPriceStore.js";
import { watchlistQuoteColors } from "./watchlistQuoteColors.js";
import type { SubscriptionTier, WatchlistGroup } from "./watchlistTypes.js";
import {
  createWatchlistId,
  WATCHLIST_COLORS,
  watchlistSymbolSelection,
  type WatchlistSeriesIdentities,
} from "./watchlistStore";
import { Icon } from "../../components/icons/Icon.js";
import { Button, IconButton, isContextMenuKey, MenuItemButton, moveMenuFocus, OptionButton, useAnchoredPopup } from "../../components/ui/index.js";

/** Fixed decimals per magnitude, so a live value keeps its width as it ticks */
function decimalsFor(value: number): number {
  const abs = Math.abs(value);
  if (abs >= 100) return 2;
  if (abs >= 1) return 4;
  if (abs >= 0.01) return 6;
  return 8;
}

function formatPrice(p: number): string {
  return p.toFixed(decimalsFor(p));
}

function changeCell(value: number | undefined, decimals: number, suffix = "") {
  if (value === undefined || !Number.isFinite(value)) return { text: "—", tone: "wl-col-empty" };
  const digits = value.toFixed(decimals);
  // Decide the sign after rounding, independently for each column. Avoid a
  // green zero, a red "-0.00%", or a negative percentage prefixed with "+".
  if (Number(digits) === 0) return { text: (0).toFixed(decimals) + suffix, tone: "wl-val-flat" };
  return value > 0
    ? { text: "+" + digits + suffix, tone: "wl-val-up" }
    : { text: digits + suffix, tone: "wl-val-down" };
}

const TIER_OPTIONS: ReadonlyArray<{
  value: SubscriptionTier;
  labelKey: "watchlist.tier.none.label" | "watchlist.tier.price.label" | "watchlist.tier.full.label";
  descKey: "watchlist.tier.none.desc" | "watchlist.tier.price.desc" | "watchlist.tier.full.desc";
  titleKey: "watchlist.tier.none.title" | "watchlist.tier.price.title" | "watchlist.tier.full.title";
}> = [
  { value: "none", labelKey: "watchlist.tier.none.label", descKey: "watchlist.tier.none.desc", titleKey: "watchlist.tier.none.title" },
  { value: "price", labelKey: "watchlist.tier.price.label", descKey: "watchlist.tier.price.desc", titleKey: "watchlist.tier.price.title" },
  { value: "full", labelKey: "watchlist.tier.full.label", descKey: "watchlist.tier.full.desc", titleKey: "watchlist.tier.full.title" },
];

const EMPTY_COLLAPSED_LISTS: string[] = [];
const noopAction = (...args: unknown[]): void => {
  void args;
};

type WatchlistLayout = WatchlistRuntime["view"]["layout"];
type WatchlistActions = WatchlistRuntime["actions"];
type SubscriptionResourceSummaries = WatchlistRuntime["view"]["subscriptionResourceSummaries"];
type DragType = "list" | "symbol";
type DropPosition = "above" | "below";
type DropTarget =
  | { type: "list"; listId: string; position: DropPosition }
  | { type: "symbol"; listId: string; index: number; position: DropPosition }
  | { type: "list-header"; listId: string };
type WatchlistContextMenu =
  | { type: "list"; x: number; y: number; listId: string }
  | { type?: "symbol"; x: number; y: number; symbol: string; listId: string };
type PriceFlashDirection = "up" | "down";

/** Where a context menu opens: at the pointer, or under the element when the keyboard opened it
 * (a menu key's contextmenu event has no pointer position). */
function menuPoint(e: ReactMouseEvent<HTMLElement>): { x: number; y: number } {
  if (e.clientX === 0 && e.clientY === 0) return menuPointBelow(e.currentTarget);
  return { x: e.clientX, y: e.clientY };
}
function menuPointBelow(element: HTMLElement): { x: number; y: number } {
  const rect = element.getBoundingClientRect();
  return { x: Math.round(rect.left + 12), y: Math.round(rect.bottom) };
}
type WatchlistCssVars = CSSProperties & Record<`--${string}`, string | number>;

function watchlistColorStyle(color: string): WatchlistCssVars {
  return { "--wl-color": color || "#3b82f6" };
}



const emptyUnsubscribe = (): void => {};

interface WatchlistSymbolLiveColumnsProps {
  compositeKey: string;
  symbol: string;
  marketType: string;
  exchange: string;
  priceStore: WatchlistPriceStore | undefined;
  tierKnown: boolean;
  subscriptionTier: SubscriptionTier | undefined;
  fullTierTitle: string | undefined;
}

const WatchlistSymbolLiveColumns = memo(function WatchlistSymbolLiveColumns({
  compositeKey,
  symbol,
  marketType,
  exchange,
  priceStore,
  tierKnown,
  subscriptionTier,
  fullTierTitle,
}: WatchlistSymbolLiveColumnsProps) {
  const subscribe = useCallback((listener: () => void) => (
    priceStore?.subscribeSymbol(compositeKey, listener) ?? emptyUnsubscribe
  ), [compositeKey, priceStore]);
  const getSnapshot = useCallback(
    () => priceStore?.getSymbolSnapshot(compositeKey),
    [compositeKey, priceStore],
  );
  useLocale();
  const tick = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const price = tick?.price;
  const tier = tierKnown ? (subscriptionTier ?? "none") : (tick ? "price" : "none");
  const hasPrice = typeof price === "number" && Number.isFinite(price) && tier !== "none";
  // An offline quote stays visible, but cannot trigger or carry over a flash.
  const stale = hasPrice && tick?.stale === true;
  const livePrice = hasPrice && !stale ? price : undefined;
  const previousPriceRef = useRef<number | undefined>(undefined);
  const [flashDirection, setFlashDirection] = useState<PriceFlashDirection | undefined>();

  useEffect(() => {
    const previousPrice = previousPriceRef.current;
    previousPriceRef.current = livePrice;
    if (previousPrice === undefined || livePrice === previousPrice) return;
    const publishTimer = setTimeout(() => {
      setFlashDirection(livePrice === undefined ? undefined : livePrice > previousPrice ? "up" : "down");
    }, 0);
    const clearTimer = livePrice === undefined ? undefined : setTimeout(() => setFlashDirection(undefined), 1_200);
    return () => {
      clearTimeout(publishTimer);
      clearTimeout(clearTimer);
    };
  }, [livePrice]);

  const tierDot = tier === "full" ? "wl-tier-full" : tier === "price" ? "wl-tier-price" : "";
  const tierTitle = tier === "full"
    ? fullTierTitle || t("watchlist.tier.full.title")
    : t("watchlist.tier.price.title");
  const staleTitle = stale ? t("watchlist.priceStale") : undefined;
  const priceTone = !hasPrice ? "wl-col-empty" : stale ? "wl-stale" : flashDirection ? `wl-flash-${flashDirection}` : "";
  const changes = hasPrice && tick ? watchlistChanges(tick) : undefined;
  const amount = changeCell(changes?.change, hasPrice ? decimalsFor(price) : 0);
  const percent = changeCell(changes?.changePct, 2, "%");
  const tone = (cell: ReturnType<typeof changeCell>) =>
    stale && cell.tone !== "wl-col-empty" ? "wl-stale" : cell.tone;

  return (
    <>
      {tierDot && <span className={`wl-tier-dot ${stale ? "wl-tier-offline" : tierDot}`} title={staleTitle ?? tierTitle}/>}
      <span className="wl-sym-name">
        <span className="wl-sym-text" title={symbol}>{symbol}</span>
        {marketType === "futures" && <span className="wl-market-badge futures">{translateMarketType("futures")}</span>}
        <span className={`wl-exchange-badge ${exchange}`}>
          {translateExchangeName(exchange)}
        </span>
      </span>
      <span className={`wl-col-price ${priceTone}`}
        title={staleTitle} aria-label={stale ? `${formatPrice(price)} · ${staleTitle}` : undefined}
        data-price-stale={stale ? "true" : undefined}>
        {hasPrice ? formatPrice(price) : "—"}
      </span>
      <span className={`wl-col-change ${tone(amount)}`} title={staleTitle ?? amount.text}>
        {amount.text}
      </span>
      <span className={`wl-col-changepct ${tone(percent)}`} title={staleTitle ?? percent.text}>
        {percent.text}
      </span>
    </>
  );
});

export interface WatchlistSidebarProps {
  currentSymbol: string;
  currentMarketType?: string | null;
  currentExchange?: string;
  onSelectSymbol(selection: SymbolSelection): void;
  watchlists?: WatchlistGroup[];
  /** The series each symbol was saved with; a symbol without one opens the exchange's own series. */
  seriesIdentities?: WatchlistSeriesIdentities;
  onWatchlistsChange?: (watchlists: WatchlistGroup[]) => void;
  layout?: WatchlistLayout;
  actions?: Partial<WatchlistActions>;
  priceStore?: WatchlistPriceStore;
  subscriptionTiers?: Record<string, SubscriptionTier>;
  subscriptionResourceSummaries?: SubscriptionResourceSummaries;
  onTierChange?: (symbol: string, tier: SubscriptionTier) => void;
  upColor?: string;
  downColor?: string;
  /** Accordion style: collapse this view without affecting sibling views. */
  onRequestClose?: () => void;
}

// ═══════════════════════════════════════════════════════════════
//  WatchlistSidebar — accordion layout with DnD + table-style price display
// ═══════════════════════════════════════════════════════════════
export default function WatchlistSidebar({
  currentSymbol, currentMarketType, currentExchange = "binance", onSelectSymbol,
  watchlists = [], seriesIdentities, onWatchlistsChange,
  layout,
  actions,
  priceStore, subscriptionTiers, subscriptionResourceSummaries, onTierChange,
  onRequestClose, upColor, downColor,
}: WatchlistSidebarProps) {
  useLocale();
  const quoteColors = useMemo<WatchlistCssVars>(() => watchlistQuoteColors(upColor, downColor), [upColor, downColor]);
  const setWatchlists = useCallback((updater: SetStateAction<WatchlistGroup[]>) => {
    if (actions?.setWatchlists) {
      actions.setWatchlists(updater);
      return;
    }
    if (onWatchlistsChange) {
      onWatchlistsChange(typeof updater === "function" ? updater(watchlists) : updater);
    }
  }, [actions, onWatchlistsChange, watchlists]);

  const [lastSort, setLastSort] = useState<{ column: WatchlistSortColumn; direction: WatchlistSortDirection } | null>(null);
  const sortBy = (column: WatchlistSortColumn) => {
    const direction = lastSort?.column === column && lastSort.direction === "asc" ? "desc" : "asc";
    const snapshot = priceStore?.getSnapshot() ?? {};
    setWatchlists((groups) => sortWatchlists(groups, column, direction, snapshot, subscriptionTiers));
    setLastSort({ column, direction });
  };
  // Number columns are narrow: they show a short name ("Chg %", "Изм. %"); the full name is the
  // button's title and accessible name.
  const sortHeader = (column: WatchlistSortColumn, label: string, shortLabel: string, className: string) => {
    const direction = lastSort?.column === column && lastSort.direction === "asc" ? "desc" : "asc";
    const description = `${label} · ${t(direction === "asc" ? "watchlist.sortAscending" : "watchlist.sortDescending")}`;
    return <Button variant="ghost" size="sm" className={className} title={description} aria-label={description} onClick={() => sortBy(column)}>
      {shortLabel}<span className="wl-sort-icon" aria-hidden="true"><Icon name={lastSort?.column === column ? (lastSort.direction === "asc" ? "chevron-up" : "chevron-down") : "sort"} size={11} /></span>
    </Button>;
  };

  // When managed by the rail accordion, this panel is only mounted while expanded.
  const managedByActivityBar = typeof onRequestClose === "function";
  const sidebarCollapsed = managedByActivityBar ? false : (layout?.sidebarCollapsed ?? false);
  const collapsedLists = layout?.collapsedLists ?? EMPTY_COLLAPSED_LISTS;
  const setSidebarCollapsed = actions?.setSidebarCollapsed ?? noopAction;
  const setCollapsedLists = actions?.setCollapsedLists ?? noopAction;
  const handleCloseOrCollapse = useCallback(() => {
    if (onRequestClose) {
      onRequestClose();
      return;
    }
    setSidebarCollapsed((prev: boolean) => !prev);
  }, [onRequestClose, setSidebarCollapsed]);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingName, setEditingName] = useState("");
  const [creatingNew, setCreatingNew] = useState(false);
  const [newName, setNewName] = useState("");
  const [contextMenu, setContextMenu] = useState<WatchlistContextMenu | null>(null);
  // The control focus goes back to when the menu closes (the row or list it was opened on).
  const contextTriggerRef = useRef<HTMLElement | null>(null);
  const contextMenuRef = useRef<HTMLDivElement | null>(null);
  const closeContextMenu = useCallback(() => setContextMenu(null), []);
  useAnchoredPopup({ open: contextMenu !== null, onClose: closeContextMenu, popupRef: contextMenuRef, triggerRef: contextTriggerRef });

  // ── DnD state ──
  const [dragType, setDragType] = useState<DragType | null>(null);
  const [dragListId, setDragListId] = useState<string | null>(null);
  const [dragSymbol, setDragSymbol] = useState<string | null>(null);
  const [dragSourceListId, setDragSourceListId] = useState<string | null>(null);
  const [dropTarget, setDropTarget] = useState<DropTarget | null>(null);

  useEffect(() => {
    markPerfOnce("lazy.watchlist.ready");
  }, []);

  const editInputRef = useRef<HTMLInputElement | null>(null);
  const newInputRef = useRef<HTMLInputElement | null>(null);

  // ── Collapse / Expand lists ──
  const toggleListCollapse = useCallback((id: string) => {
    setCollapsedLists((prev) => {
      const next = prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id];
      return next;
    });
  }, [setCollapsedLists]);

  const isListCollapsed = useCallback((id: string) => collapsedLists.includes(id), [collapsedLists]);

  // ── CRUD ──
  const addWatchlist = useCallback(() => {
    setCreatingNew(true);
    setNewName("");
    setTimeout(() => newInputRef.current?.focus(), 60);
  }, []);

  const confirmNewWatchlist = useCallback(() => {
    const name = newName.trim() || t("watchlist.defaultName", { n: watchlists.length + 1 });
    const colorIdx = watchlists.length % WATCHLIST_COLORS.length;
    const newWl: WatchlistGroup = {
      id: createWatchlistId(),
      name,
      symbols: [],
      color: WATCHLIST_COLORS[colorIdx] ?? WATCHLIST_COLORS[0],
    };
    setWatchlists((prev) => [...prev, newWl]);
    setCreatingNew(false);
    setNewName("");
  }, [newName, watchlists.length, setWatchlists]);

  const cancelNew = useCallback(() => {
    setCreatingNew(false);
    setNewName("");
  }, []);

  const deleteWatchlist = useCallback((id: string) => {
    if (watchlists.length <= 1) return;
    setWatchlists((prev) => prev.filter((w) => w.id !== id));
    setCollapsedLists((prev) => prev.filter((x) => x !== id));
  }, [setCollapsedLists, watchlists.length, setWatchlists]);

  const renameWatchlist = useCallback((id: string) => {
    const wl = watchlists.find((w) => w.id === id);
    if (!wl) return;
    setEditingId(id);
    setEditingName(watchlistDisplayName(wl));
    setTimeout(() => editInputRef.current?.focus(), 60);
  }, [watchlists]);

  const confirmRename = useCallback(() => {
    if (!editingId) return;
    const name = editingName.trim();
    if (name) {
      setWatchlists((prev) => prev.map((w) => w.id === editingId ? { ...w, name } : w));
    }
    setEditingId(null);
  }, [editingId, editingName, setWatchlists]);

  const removeSymbol = useCallback((wlId: string, sym: string) => {
    setWatchlists((prev) =>
      prev.map((w) => w.id === wlId ? { ...w, symbols: w.symbols.filter((s) => s !== sym) } : w)
    );
  }, [setWatchlists]);

  // ═══════════════════════════════════════════════════════════
  //  DRAG & DROP — Lists reorder + Symbols reorder/cross-move
  // ═══════════════════════════════════════════════════════════

  // -- List DnD --
  const handleListDragStart = useCallback((e: ReactDragEvent<HTMLDivElement>, listId: string) => {
    setDragType("list");
    setDragListId(listId);
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", listId);
    const target = e.currentTarget;
    requestAnimationFrame(() => {
      target.style.opacity = "0.4";
    });
  }, []);

  const handleListDragEnd = useCallback((e: ReactDragEvent<HTMLDivElement>) => {
    e.currentTarget.style.opacity = "";
    setDragType(null);
    setDragListId(null);
    setDropTarget(null);
  }, []);

  const handleListDragOver = useCallback((e: ReactDragEvent<HTMLDivElement>, targetListId: string) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    if (dragType !== "list") return;
    if (targetListId === dragListId) {
      setDropTarget(null);
      return;
    }
    const rect = e.currentTarget.getBoundingClientRect();
    const y = e.clientY - rect.top;
    const position = y < rect.height / 2 ? "above" : "below";
    setDropTarget({ type: "list", listId: targetListId, position });
  }, [dragType, dragListId]);

  const handleListDrop = useCallback((e: ReactDragEvent<HTMLDivElement>, targetListId: string) => {
    e.preventDefault();
    if (dragType !== "list" || !dragListId || dragListId === targetListId) return;
    setWatchlists((prev) => {
      const fromIdx = prev.findIndex((w) => w.id === dragListId);
      const toIdx = prev.findIndex((w) => w.id === targetListId);
      if (fromIdx === -1 || toIdx === -1) return prev;
      const next = [...prev];
      const [moved] = next.splice(fromIdx, 1);
      if (!moved) return prev;
      const insertIdx = next.findIndex((w) => w.id === targetListId);
      const pos = dropTarget?.type === "list" && dropTarget.position === "above"
        ? insertIdx
        : insertIdx + 1;
      next.splice(pos, 0, moved);
      return next;
    });
    setDragType(null);
    setDragListId(null);
    setDropTarget(null);
  }, [dragType, dragListId, dropTarget, setWatchlists]);

  // -- Symbol DnD --
  const handleSymbolDragStart = useCallback((
    e: ReactDragEvent<HTMLDivElement>,
    sym: string,
    listId: string,
  ) => {
    e.stopPropagation();
    setLastSort(null);
    setDragType("symbol");
    setDragSymbol(sym);
    setDragSourceListId(listId);
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", sym);
    const target = e.currentTarget;
    requestAnimationFrame(() => {
      target.style.opacity = "0.4";
    });
  }, []);

  const handleSymbolDragEnd = useCallback((e: ReactDragEvent<HTMLDivElement>) => {
    e.currentTarget.style.opacity = "";
    setDragType(null);
    setDragSymbol(null);
    setDragSourceListId(null);
    setDropTarget(null);
  }, []);

  const handleSymbolDragOver = useCallback((
    e: ReactDragEvent<HTMLDivElement>,
    listId: string,
    index: number,
  ) => {
    e.preventDefault();
    e.stopPropagation();
    if (dragType !== "symbol") return;
    e.dataTransfer.dropEffect = "move";
    const rect = e.currentTarget.getBoundingClientRect();
    const y = e.clientY - rect.top;
    const position = y < rect.height / 2 ? "above" : "below";
    setDropTarget({ type: "symbol", listId, index, position });
  }, [dragType]);

  const handleListHeaderDragOver = useCallback((e: ReactDragEvent<HTMLDivElement>, listId: string) => {
    e.preventDefault();
    if (dragType === "symbol") {
      e.dataTransfer.dropEffect = "move";
      setDropTarget({ type: "list-header", listId });
    }
  }, [dragType]);

  const handleSymbolDrop = useCallback((
    e: ReactDragEvent<HTMLDivElement>,
    targetListId: string,
    targetIndex: number,
  ) => {
    e.preventDefault();
    e.stopPropagation();
    if (dragType !== "symbol" || !dragSymbol) return;

    setWatchlists((prev) => {
      return prev.map((wl) => {
        if (wl.id === dragSourceListId && wl.id === targetListId) {
          const syms = [...wl.symbols];
          const fromIdx = syms.indexOf(dragSymbol);
          if (fromIdx === -1) return wl;
          syms.splice(fromIdx, 1);
          let insertAt = targetIndex;
          if (dropTarget?.type === "symbol" && dropTarget.position === "below") insertAt += 1;
          if (fromIdx < insertAt) insertAt -= 1;
          insertAt = Math.max(0, Math.min(syms.length, insertAt));
          syms.splice(insertAt, 0, dragSymbol);
          return { ...wl, symbols: syms };
        }
        if (wl.id === dragSourceListId) {
          return { ...wl, symbols: wl.symbols.filter((s) => s !== dragSymbol) };
        }
        if (wl.id === targetListId) {
          if (wl.symbols.includes(dragSymbol)) return wl;
          const syms = [...wl.symbols];
          let insertAt = targetIndex;
          if (dropTarget?.type === "symbol" && dropTarget.position === "below") insertAt += 1;
          insertAt = Math.max(0, Math.min(syms.length, insertAt));
          syms.splice(insertAt, 0, dragSymbol);
          return { ...wl, symbols: syms };
        }
        return wl;
      });
    });

    setDragType(null);
    setDragSymbol(null);
    setDragSourceListId(null);
    setDropTarget(null);
  }, [dragType, dragSymbol, dragSourceListId, dropTarget, setWatchlists]);

  const handleListHeaderDrop = useCallback((e: ReactDragEvent<HTMLDivElement>, targetListId: string) => {
    e.preventDefault();
    if (dragType !== "symbol" || !dragSymbol) return;

    setWatchlists((prev) => {
      return prev.map((wl) => {
        if (wl.id === dragSourceListId && wl.id !== targetListId) {
          return { ...wl, symbols: wl.symbols.filter((s) => s !== dragSymbol) };
        }
        if (wl.id === targetListId) {
          if (wl.symbols.includes(dragSymbol)) return wl;
          return { ...wl, symbols: [...wl.symbols, dragSymbol] };
        }
        return wl;
      });
    });

    setCollapsedLists((prev) => prev.filter((x) => x !== targetListId));

    setDragType(null);
    setDragSymbol(null);
    setDragSourceListId(null);
    setDropTarget(null);
  }, [dragType, dragSymbol, dragSourceListId, setCollapsedLists, setWatchlists]);

  // ── Context menu ──
  const handleContextMenu = useCallback((
    e: ReactMouseEvent<HTMLDivElement>,
    sym: string,
    listId: string,
  ) => {
    e.preventDefault();
    e.stopPropagation();
    e.nativeEvent.stopImmediatePropagation();
    contextTriggerRef.current = e.currentTarget.querySelector<HTMLElement>(".wl-sym-select");
    setContextMenu({ ...menuPoint(e), symbol: sym, listId });
  }, []);
  // Shift+F10 or the menu key on a focused row opens the same menu under it.
  const handleRowKeyDown = useCallback((e: ReactKeyboardEvent<HTMLButtonElement>, sym: string, listId: string) => {
    if (!isContextMenuKey(e)) return;
    e.preventDefault();
    contextTriggerRef.current = e.currentTarget;
    setContextMenu({ ...menuPointBelow(e.currentTarget), symbol: sym, listId });
  }, []);

  const handleListContextMenu = useCallback((e: ReactMouseEvent<HTMLDivElement>, listId: string) => {
    e.preventDefault();
    e.stopPropagation();
    e.nativeEvent.stopImmediatePropagation();
    contextTriggerRef.current = e.currentTarget.querySelector<HTMLElement>(".wl-list-toggle");
    setContextMenu({ ...menuPoint(e), type: "list", listId });
  }, []);
  const handleListKeyDown = useCallback((e: ReactKeyboardEvent<HTMLButtonElement>, listId: string) => {
    if (!isContextMenuKey(e)) return;
    e.preventDefault();
    e.stopPropagation();
    contextTriggerRef.current = e.currentTarget;
    setContextMenu({ ...menuPointBelow(e.currentTarget), type: "list", listId });
  }, []);

  useEffect(() => {
    if (!contextMenu) return;
    const dismiss = (e: MouseEvent) => {
      if (e.target instanceof Element && e.target.closest(".wl-context-menu")) return;
      setContextMenu(null);
    };
    const timer = setTimeout(() => {
      window.addEventListener("click", dismiss);
      window.addEventListener("contextmenu", dismiss);
    }, 0);
    return () => {
      clearTimeout(timer);
      window.removeEventListener("click", dismiss);
      window.removeEventListener("contextmenu", dismiss);
    };
  }, [contextMenu]);

  // ── Toggle sidebar collapse ──
  const toggleSidebarCollapse = handleCloseOrCollapse;

  // ── isDrop target helpers ──
  const isListDropTarget = (id: string, pos: DropPosition): boolean =>
    dropTarget?.type === "list" && dropTarget.listId === id && dropTarget.position === pos;
  const isSymbolDropTarget = (listId: string, idx: number, pos: DropPosition): boolean =>
    dropTarget?.type === "symbol" && dropTarget.listId === listId && dropTarget.index === idx && dropTarget.position === pos;
  const isListHeaderDropTarget = (listId: string): boolean =>
    dropTarget?.type === "list-header" && dropTarget.listId === listId;

  // ── Render helper for price columns ──
  const renderSymbolRow = (compositeKey: string, wl: WatchlistGroup, idx: number): ReactNode => {
    const { symbol: sym, marketType: mt, exchange: ex } = parseSymbolKey(compositeKey);
    const isActive = (
      sym === currentSymbol
      && mt === (currentMarketType || "spot")
      && ex === (currentExchange || "binance")
    );
    const isDragged = dragType === "symbol" && dragSymbol === compositeKey && dragSourceListId === wl.id;
    const tierKnown = Object.prototype.hasOwnProperty.call(subscriptionTiers || {}, compositeKey);

    return (
      <div key={compositeKey} className="wl-sym-wrapper">
        {isSymbolDropTarget(wl.id, idx, "above") && <div className="wl-drop-bar"/>}
        <div
          className={`wl-sym-row ${isActive ? "active" : ""} ${isDragged ? "dragging" : ""}`}
          draggable
          onDragStart={(e) => handleSymbolDragStart(e, compositeKey, wl.id)}
          onDragEnd={handleSymbolDragEnd}
          onDragOver={(e) => handleSymbolDragOver(e, wl.id, idx)}
          onDrop={(e) => handleSymbolDrop(e, wl.id, idx)}
          onDragLeave={() => {
            if (dropTarget?.type === "symbol" && dropTarget.listId === wl.id && dropTarget.index === idx) setDropTarget(null);
          }}
          onClick={() => onSelectSymbol(watchlistSymbolSelection(compositeKey, seriesIdentities))}
          onContextMenu={(e) => handleContextMenu(e, compositeKey, wl.id)}
        >
          {/* Drag grip */}
          <span className="wl-sym-grip">
            <svg width="8" height="8" viewBox="0 0 10 10" fill="currentColor">
              <circle cx="3" cy="3" r="1"/><circle cx="7" cy="3" r="1"/>
              <circle cx="3" cy="7" r="1"/><circle cx="7" cy="7" r="1"/>
            </svg>
          </span>

          {/* The row's keyboard control: Enter opens the market (the click reaches the row),
            * Shift+F10 or the menu key opens the row menu. */}
          <OptionButton variant="row" className="wl-sym-select" aria-current={isActive ? "true" : undefined}
            onKeyDown={(e) => handleRowKeyDown(e, compositeKey, wl.id)}>
            <WatchlistSymbolLiveColumns
              compositeKey={compositeKey}
              symbol={sym}
              marketType={mt}
              exchange={ex}
              priceStore={priceStore}
              tierKnown={tierKnown}
              subscriptionTier={subscriptionTiers?.[compositeKey]}
              fullTierTitle={subscriptionResourceSummaries?.[compositeKey]?.tooltip}
            />
          </OptionButton>

          {/* Delete button */}
          <IconButton size="sm" variant="danger" className="wl-sym-del" onClick={(e) => { e.stopPropagation(); removeSymbol(wl.id, compositeKey); }} label={t("watchlist.remove")}
            icon={<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round">
              <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
            </svg>} />
        </div>
        {isSymbolDropTarget(wl.id, idx, "below") && <div className="wl-drop-bar"/>}
      </div>
    );
  };

  return (
    <>
      <div
        className={`watchlist-pane ${sidebarCollapsed ? "collapsed" : ""}`}
        style={quoteColors}
      >
        {/* ── Header ── */}
        <div className="wl-header">
          <IconButton size="sm" className="wl-collapse-btn" onClick={toggleSidebarCollapse}
            label={managedByActivityBar ? t("watchlist.collapseManaged") : (sidebarCollapsed ? t("watchlist.expand") : t("watchlist.collapse"))}
            icon={sidebarCollapsed ? (
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><polyline points="15 18 9 12 15 6"/></svg>
            ) : (
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><polyline points="9 18 15 12 9 6"/></svg>
            )} />
          {!sidebarCollapsed && (
            <>
              <span className="wl-header-title">{t("watchlist.title")}</span>
              <IconButton size="sm" onClick={addWatchlist} label={t("watchlist.newList")}
                icon={<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round">
                  <line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>
                </svg>} />
            </>
          )}
        </div>

        {/* ── Column header row (table header) ── */}
        {!sidebarCollapsed && (
          <div className="wl-table-header">
            {sortHeader("symbol", t("watchlist.symbol"), t("watchlist.symbolShort"), "wl-th-name")}
            {sortHeader("price", t("watchlist.last"), t("watchlist.lastShort"), "wl-th-price")}
            {sortHeader("change", t("watchlist.change"), t("watchlist.changeShort"), "wl-th-change")}
            {sortHeader("changePct", t("watchlist.changePct"), t("watchlist.changePctShort"), "wl-th-changepct")}
            <span className="wl-th-actions"></span>
          </div>
        )}

        {/* ── Collapsed view ── */}
        {sidebarCollapsed && (
          <div className="wl-collapsed-icons">
            <IconButton label={t("watchlist.expand")} onClick={toggleSidebarCollapse}
              icon={<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>
              </svg>} />
            {watchlists.map((wl) => (
              <OptionButton variant="row" key={wl.id} className="wl-collapsed-tab"
                style={watchlistColorStyle(wl.color)}
                onClick={() => setSidebarCollapsed(false)}
                title={`${watchlistDisplayName(wl)} (${wl.symbols.length})`}>
                <span className="wl-collapsed-dot"/>
                <span className="wl-collapsed-count">{wl.symbols.length}</span>
              </OptionButton>
            ))}
          </div>
        )}

        {/* ── Expanded: all lists accordion ── */}
        {!sidebarCollapsed && (
          <div className="wl-accordion-scroll">
            {watchlists.map((wl) => {
              const isCollapsed = isListCollapsed(wl.id);
              const isDraggedList = dragType === "list" && dragListId === wl.id;

              return (
                <div
                  key={wl.id}
                  className={`wl-list-block ${isDraggedList ? "dragging" : ""}`}
                >
                  {/* Drop indicator above */}
                  {isListDropTarget(wl.id, "above") && <div className="wl-drop-bar wl-drop-bar-list"/>}

                  {/* ── List header (draggable) ── */}
                  <div
                    className={`wl-list-header ${isListHeaderDropTarget(wl.id) ? "drop-highlight" : ""}`}
                    style={watchlistColorStyle(wl.color)}
                    draggable
                    onDragStart={(e) => handleListDragStart(e, wl.id)}
                    onDragEnd={handleListDragEnd}
                    onDragOver={(e) => {
                      handleListDragOver(e, wl.id);
                      handleListHeaderDragOver(e, wl.id);
                    }}
                    onDrop={(e) => {
                      if (dragType === "list") handleListDrop(e, wl.id);
                      else if (dragType === "symbol") handleListHeaderDrop(e, wl.id);
                    }}
                    onDragLeave={() => {
                      if (dropTarget?.listId === wl.id) setDropTarget(null);
                    }}
                    onContextMenu={(e) => handleListContextMenu(e, wl.id)}
                  >
                    {/* Drag grip */}
                    <span className="wl-list-grip" title={t("watchlist.dragSort")}>
                      <svg width="10" height="10" viewBox="0 0 10 10" fill="currentColor">
                        <circle cx="3" cy="2" r="1"/><circle cx="7" cy="2" r="1"/>
                        <circle cx="3" cy="5" r="1"/><circle cx="7" cy="5" r="1"/>
                        <circle cx="3" cy="8" r="1"/><circle cx="7" cy="8" r="1"/>
                      </svg>
                    </span>

                    {/* Collapse toggle */}
                    <IconButton
                      size="sm"
                      className="wl-list-toggle"
                      aria-expanded={!isCollapsed}
                      onKeyDown={(e) => handleListKeyDown(e, wl.id)}
                      onClick={(e) => { e.stopPropagation(); toggleListCollapse(wl.id); }}
                      label={isCollapsed ? t("watchlist.expandList") : t("watchlist.collapseList")}
                      icon={<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round">
                        {isCollapsed
                          ? <polyline points="9 18 15 12 9 6"/>
                          : <polyline points="6 9 12 15 18 9"/>}
                      </svg>}
                    />

                    {/* Name or edit input */}
                    {editingId === wl.id ? (
                      <input
                        ref={editInputRef}
                        className="wl-list-name-input"
                        value={editingName}
                        onChange={(e) => setEditingName(e.target.value)}
                        onBlur={confirmRename}
                        onKeyDown={(e) => { if (e.key === "Enter") confirmRename(); if (e.key === "Escape") setEditingId(null); }}
                        onClick={(e) => e.stopPropagation()}
                      />
                    ) : (
                      <span className="wl-list-name" onDoubleClick={() => renameWatchlist(wl.id)}>
                        <span className="wl-list-dot" />
                        {watchlistDisplayName(wl)}
                      </span>
                    )}

                    <span className="wl-list-count">{wl.symbols.length}</span>
                  </div>

                  {/* ── List body (symbols) ── */}
                  <div className={`wl-list-body ${isCollapsed ? "collapsed" : ""}`}>
                    {!isCollapsed && wl.symbols.length === 0 && (
                      <div className="wl-list-empty"
                        onDragOver={(e) => { e.preventDefault(); if (dragType === "symbol") setDropTarget({ type: "list-header", listId: wl.id }); }}
                        onDrop={(e) => handleListHeaderDrop(e, wl.id)}
                      >
                        <span className="wl-list-empty-text">{t("watchlist.emptyDrop")}</span>
                      </div>
                    )}
                    {!isCollapsed && wl.symbols.map((sym, idx) => renderSymbolRow(sym, wl, idx))}
                  </div>

                  {/* Drop indicator below */}
                  {isListDropTarget(wl.id, "below") && <div className="wl-drop-bar wl-drop-bar-list"/>}
                </div>
              );
            })}

            {/* ── New watchlist input ── */}
            {creatingNew && (
              <div className="wl-list-block">
                <div className="wl-list-header wl-list-header-new" style={watchlistColorStyle(WATCHLIST_COLORS[watchlists.length % WATCHLIST_COLORS.length] ?? WATCHLIST_COLORS[0])}>
                  <span className="wl-list-dot"/>
                  <input
                    ref={newInputRef}
                    className="wl-list-name-input"
                    placeholder={t("watchlist.namePlaceholder")}
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    onBlur={() => { if (newName.trim()) confirmNewWatchlist(); else cancelNew(); }}
                    onKeyDown={(e) => { if (e.key === "Enter") confirmNewWatchlist(); if (e.key === "Escape") cancelNew(); }}
                  />
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* ── Context menu ── */}
      {contextMenu && (
        <div ref={contextMenuRef} className="wl-context-menu" style={{ left: contextMenu.x, top: contextMenu.y }} role="menu"
          aria-label={contextMenu.type === "list" ? (watchlists.find((w) => w.id === contextMenu.listId)?.name || t("watchlist.list")) : parseSymbolKey(contextMenu.symbol).symbol}
          onKeyDown={(e) => { moveMenuFocus(e, contextMenuRef.current); }}
          onClick={(e) => e.stopPropagation()}>
          {contextMenu.type === "list" ? (
            <>
              <div className="wl-ctx-header">{watchlists.find((w) => w.id === contextMenu.listId)?.name || t("watchlist.list")}</div>
              <MenuItemButton role="menuitem" onClick={() => { renameWatchlist(contextMenu.listId); setContextMenu(null); }}
                icon={<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.12 2.12 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>}>
                {t("watchlist.rename")}
              </MenuItemButton>
              {watchlists.length > 1 && (
                <MenuItemButton role="menuitem" tone="danger" onClick={() => { deleteWatchlist(contextMenu.listId); setContextMenu(null); }}
                  icon={<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>}>
                  {t("watchlist.deleteList")}
                </MenuItemButton>
              )}
            </>
          ) : (() => {
              const { symbol: ctxSym } = parseSymbolKey(contextMenu.symbol);
              const ctxCompositeKey = contextMenu.symbol;
              const fullSummary = subscriptionResourceSummaries?.[ctxCompositeKey];
              return (
            <>
              <div className="wl-ctx-header">{ctxSym}</div>
              {/* Tier selection */}
              {onTierChange && (
                <>
                  <div className="wl-ctx-sub-header">{t("watchlist.subscription")}</div>
                  {TIER_OPTIONS.map((opt) => {
                    const currentTier = subscriptionTiers?.[ctxCompositeKey] || "none";
                    const desc = opt.value === "full" && fullSummary ? fullSummary.shortText : t(opt.descKey);
                    const title = opt.value === "full" && fullSummary ? fullSummary.tooltip : t(opt.titleKey);
                    return (
                      <MenuItemButton role="menuitemradio" aria-checked={currentTier === opt.value} key={opt.value}
                        title={title}
                        onClick={() => { onTierChange(ctxCompositeKey, opt.value); setContextMenu(null); }}
                        icon={<span className={`wl-tier-dot ${opt.value === "full" ? "wl-tier-full" : opt.value === "price" ? "wl-tier-price" : ""}`}/>}
                        hint={desc}>
                        {t(opt.labelKey)}
                      </MenuItemButton>
                    );
                  })}
                  <div className="wl-ctx-divider"/>
                </>
              )}
              {/* Move to other lists */}
              {watchlists.filter((w) => w.id !== contextMenu.listId).map((wl) => (
                <MenuItemButton role="menuitem" key={wl.id} icon={<span className="wl-ctx-dot" style={{ background: wl.color }}/>} onClick={() => {
                  setWatchlists((prev) => prev.map((w) => {
                    if (w.id === contextMenu.listId) return { ...w, symbols: w.symbols.filter((s) => s !== contextMenu.symbol) };
                    if (w.id === wl.id && !w.symbols.includes(contextMenu.symbol)) return { ...w, symbols: [...w.symbols, contextMenu.symbol] };
                    return w;
                  }));
                  setContextMenu(null);
                }}>
                  {t("watchlist.moveTo", { name: watchlistDisplayName(wl) })}
                </MenuItemButton>
              ))}
              <div className="wl-ctx-divider"/>
              <MenuItemButton role="menuitem" tone="danger" onClick={() => { removeSymbol(contextMenu.listId, contextMenu.symbol); setContextMenu(null); }}
                icon={<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
                  <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
                </svg>}>
                {t("watchlist.remove")}
              </MenuItemButton>
            </>
              );
          })()}
        </div>
      )}
    </>
  );
}
