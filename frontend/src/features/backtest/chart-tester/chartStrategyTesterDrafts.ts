import { CHART_STRATEGY_TEMPLATES } from "./chartStrategyTesterUiModel.js";
import { getStrategyStorage } from "../../../shared/strategyStorage.js";
import {
  StrategyDraftStore,
  createLocalStorageStrategyDraftAdapter,
  createMemoryStrategyDraftAdapter,
  type StrategyDraftCursor,
  type StrategyDraftLanguage,
  type StrategyDraftRecord,
  type StrategyDraftView,
} from "./StrategyDraftStore.js";
import { createBackendStrategyDraftAdapter, createStrategyDraftClient } from "./strategyDraftBackend.js";

let browserStore: StrategyDraftStore | null = null;

/** Drafts live in the backend (ADR-BACKTEST-015 P3a); browser/desktop drafts are imported once and kept. */
export function getChartStrategyDraftStore(): StrategyDraftStore {
  if (browserStore) return browserStore;
  let adapter = createMemoryStrategyDraftAdapter();
  if (typeof window !== "undefined") {
    let storage = null;
    try {
      storage = getStrategyStorage();
    } catch {
      // Some embedded/private browser contexts expose localStorage but reject access.
    }
    adapter = createBackendStrategyDraftAdapter(createStrategyDraftClient(),
      storage ? { adapter: createLocalStorageStrategyDraftAdapter(storage), storage } : null);
  }
  browserStore = new StrategyDraftStore(adapter);
  return browserStore;
}

export function createChartStrategyDraftId(randomValue?: string): string {
  const entropy = randomValue
    ?? globalThis.crypto?.randomUUID?.()
    ?? `${Date.now()}-${Math.random()}`;
  const normalized = entropy.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 152);
  return `draft-${normalized.padEnd(8, "0")}`;
}

export function strategyDraftContentRevision(source: string): number {
  let hash = 0x811c9dc5;
  for (let index = 0; index < source.length; index += 1) {
    hash ^= source.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

export function createChartStrategyDraftEditor(
  store: StrategyDraftStore,
  id: string,
  publish: (view: StrategyDraftView, source: string, cursor: StrategyDraftCursor | null) => void,
  unsavedSource?: string,
) {
  let view = store.snapshot(id);
  let localSource = unsavedSource ?? null;
  let cursor = view.record?.cursor ?? null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let pending: { source: string; operation: Promise<StrategyDraftRecord> } | null = null;
  let closed = false;
  const source = () => localSource ?? view.record?.source ?? "";
  const notify = () => { if (!closed) publish(view, source(), cursor); };

  function flush(language?: StrategyDraftLanguage) {
    clearTimeout(timer);
    if (localSource === null || (!language && pending?.source === localSource)) {
      return language ? store.update(id, { language }) : pending?.operation ?? null;
    }
    const submitted = localSource;
    const operation = store.update(id, { source: submitted, cursor, ...(language ? { language } : {}) });
    pending = { source: submitted, operation };
    // A store notification can be for an older save or another editor's save.
    void operation.then(() => {
      if (pending?.operation !== operation) return;
      pending = null;
      if (localSource === submitted) {
        localSource = null;
        notify();
      }
    }, () => { if (pending?.operation === operation) pending = null; });
    return operation;
  }
  const unsubscribe = store.subscribe((changedId, next) => {
    if (changedId !== id) return;
    if (!view.record && next.record) cursor = next.record.cursor;
    view = next;
    notify();
  });
  notify();
  void store.load(id);
  return {
    get source() { return source(); },
    get cursor() { return cursor; },
    edit(next: string) {
      if (next === source()) return false;
      localSource = !pending && view.saveState === "SAVED" && next === view.record?.source ? null : next;
      clearTimeout(timer);
      if (localSource !== null) timer = setTimeout(() => { void flush()?.catch(() => undefined); }, 550);
      notify();
      return true;
    },
    setCursor(next: StrategyDraftCursor) { cursor = next; },
    flush,
    /** Also writes the text of a failed save that an earlier editor left in the store. */
    retry() { return flush() ?? (view.saveState === "ERROR" && view.record ? store.update(id, { cursor }) : null); },
    close() { closed = true; unsubscribe(); void flush()?.catch(() => undefined); },
  };
}

/** Preserve an existing Python program when entering from the strategy language menu. */
export async function openPythonStrategyDraft(store: StrategyDraftStore, draftId: string | null) {
  const existing = draftId ? (await store.load(draftId)).record : null;
  if (existing?.language === "python") return existing;
  const template = CHART_STRATEGY_TEMPLATES.find((item) => item.id === "PYTHON_SMA")!;
  return store.save({ id: createChartStrategyDraftId(), displayName: template.displayName, language: "python", source: template.source, cursor: { line: 1, column: 1 } });
}
