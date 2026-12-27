import { applyDrawingCommands } from "./drawingCommands.js";
import type {
  DrawingCommand,
  DrawingCommandApplyResult,
} from "./drawingCommands.js";
import {
  canonicalDrawingValueEquals,
  createDrawingDocument,
} from "./drawingDocument.js";
import type { DrawingDocument } from "./drawingDocument.js";

export type DrawingDocumentStoreListener = (
  snapshot: DrawingDocument,
  previous: DrawingDocument,
) => void;

export interface DrawingDocumentLoadSuccess {
  readonly changed: boolean;
  readonly document: DrawingDocument;
  readonly ok: true;
}

export interface DrawingDocumentLoadFailure {
  readonly changed: false;
  readonly document: DrawingDocument;
  readonly error: string;
  readonly ok: false;
}

export type DrawingDocumentLoadResult = DrawingDocumentLoadSuccess | DrawingDocumentLoadFailure;

export interface DrawingDocumentStore {
  readonly canUndo: boolean;
  readonly canRedo: boolean;
  replayHistory(direction: "undo" | "redo", commit: (commands: readonly DrawingCommand[]) => boolean): boolean;
  readonly dirty: boolean;
  readonly dirtyRevision: number | null;
  acknowledgePersisted(scopeKey: string, documentRevision: number): boolean;
  dispatch(command: DrawingCommand): DrawingCommandApplyResult;
  dispatchMany(commands: readonly DrawingCommand[]): DrawingCommandApplyResult;
  getSnapshot(): DrawingDocument;
  loadDocument(document: DrawingDocument): DrawingDocumentLoadResult;
  requirePersistence(scopeKey: string): boolean;
  subscribe(listener: DrawingDocumentStoreListener): () => void;
}

export interface DrawingDocumentSessionRegistry {
  loadedScopes(): readonly string[];
  getScopeRevision(): number;
  subscribeScopeLoads(listener: () => void): () => void;
  getStore(scopeKey: string): DrawingDocumentStore;
  isLoaded(scopeKey: string): boolean;
  shouldLoadFromPersistence(scopeKey: string, store: DrawingDocumentStore): boolean;
  markLoaded(scopeKey: string, store: DrawingDocumentStore): boolean;
}

function documentsEqual(left: DrawingDocument, right: DrawingDocument): boolean {
  if (left.scopeKey !== right.scopeKey
    || left.schemaVersion !== right.schemaVersion
    || left.documentRevision !== right.documentRevision
    || left.chartIndex !== right.chartIndex
    || !canonicalDrawingValueEquals(left.zOrder, right.zOrder)
    || left.entities.size !== right.entities.size) return false;
  for (const [id, entity] of left.entities) {
    const other = right.entities.get(id);
    if (!other
      || entity.kind !== other.kind
      || entity.geometryRevision !== other.geometryRevision
      || entity.styleRevision !== other.styleRevision
      || !canonicalDrawingValueEquals(entity.geometry, other.geometry)
      || !canonicalDrawingValueEquals(entity.style, other.style)) return false;
  }
  return true;
}

function loadFailure(document: DrawingDocument, error: unknown): DrawingDocumentLoadFailure {
  return Object.freeze({
    changed: false,
    document,
    error: error instanceof Error ? error.message : String(error),
    ok: false,
  });
}

export function createDrawingDocumentStore(
  initial: string | DrawingDocument,
): DrawingDocumentStore {
  let snapshot = typeof initial === "string"
    ? createDrawingDocument({ scopeKey: initial })
    : createDrawingDocument({
        scopeKey: initial.scopeKey,
        documentRevision: initial.documentRevision,
        entities: initial.entities,
        zOrder: initial.zOrder,
        chartIndex: initial.chartIndex,
      });
  let currentDirtyRevision: number | null = null;
  const listeners = new Set<DrawingDocumentStoreListener>();
  const undo: Array<{ before: DrawingDocument; after: DrawingDocument }> = [];
  const redo: typeof undo = [];
  let replaying: "undo" | "redo" | null = null;

  const publish = (next: DrawingDocument): void => {
    const previous = snapshot;
    snapshot = next;
    for (const listener of [...listeners]) {
      try {
        listener(next, previous);
      } catch {
        // Listener failures cannot roll back an already committed document.
      }
    }
  };

  const dispatchMany = (commands: readonly DrawingCommand[]): DrawingCommandApplyResult => {
    const result = applyDrawingCommands(snapshot, commands);
    if (!result.ok || !result.changed) return result;
    if (replaying) {
      const source = replaying === "undo" ? undo : redo;
      const target = replaying === "undo" ? redo : undo;
      const entry = source.pop();
      if (entry) target.push(entry);
    } else {
      undo.push({ before: snapshot, after: result.document });
      if (undo.length > 50) undo.shift();
      redo.length = 0;
    }
    currentDirtyRevision = result.document.documentRevision;
    publish(result.document);
    return result;
  };

  const store: DrawingDocumentStore = {
    get canUndo() { return undo.length > 0; },
    get canRedo() { return redo.length > 0; },
    replayHistory(direction, commit) {
      if (replaying) return false;
      const entry = (direction === "undo" ? undo : redo).at(-1);
      if (!entry) return false;
      const target = direction === "undo" ? entry.before : entry.after;
      const commands: DrawingCommand[] = [];
      const replaced = new Set<string>();
      // Restore exact styles (including removed optional fields), retaining
      // unchanged entities and advancing revisions to invalidate render caches.
      for (const [id, entity] of snapshot.entities) {
        const wanted = target.entities.get(id);
        if (!wanted || wanted.kind !== entity.kind
          || !canonicalDrawingValueEquals(entity.geometry, wanted.geometry)
          || !canonicalDrawingValueEquals(entity.style, wanted.style)) {
          commands.push({ type: "delete", id });
          replaced.add(id);
        }
      }
      for (const [id, entity] of target.entities) {
        const current = snapshot.entities.get(id);
        if (!current || replaced.has(id)) {
          commands.push({ type: "create", entity: { ...entity,
            geometryRevision: Math.max(snapshot.documentRevision, entity.geometryRevision, current?.geometryRevision ?? 0) + 1,
            styleRevision: Math.max(snapshot.documentRevision, entity.styleRevision, current?.styleRevision ?? 0) + 1,
          } });
        }
      }
      commands.push({ type: "reorder", order: target.zOrder, chartIndex: target.chartIndex });
      replaying = direction;
      try { return commit(commands); }
      finally { replaying = null; }
    },
    get dirty() { return currentDirtyRevision !== null; },
    get dirtyRevision() { return currentDirtyRevision; },
    acknowledgePersisted(scopeKey, documentRevision) {
      if (scopeKey !== snapshot.scopeKey
        || documentRevision !== snapshot.documentRevision
        || currentDirtyRevision !== documentRevision) return false;
      currentDirtyRevision = null;
      return true;
    },
    dispatch(command) {
      return dispatchMany([command]);
    },
    dispatchMany,
    getSnapshot() {
      return snapshot;
    },
    loadDocument(document) {
      if (document.scopeKey !== snapshot.scopeKey) {
        return loadFailure(snapshot, "drawing document load scope does not match the store");
      }
      let next: DrawingDocument;
      try {
        // createDrawingDocument copies the map/z-order boundary while sharing
        // only module-authenticated, deeply immutable canonical entities. A
        // large freehand restore therefore cannot trigger a second full deep
        // clone after the repository already validated it; forged entities
        // are still rebuilt defensively by the document constructor.
        next = createDrawingDocument({
          scopeKey: document.scopeKey,
          documentRevision: document.documentRevision,
          entities: document.entities,
          zOrder: document.zOrder,
          chartIndex: document.chartIndex,
        });
      } catch (error) {
        return loadFailure(snapshot, error);
      }
      const changed = !documentsEqual(snapshot, next);
      if (changed) { undo.length = 0; redo.length = 0; }
      currentDirtyRevision = null;
      if (changed) publish(next);
      return Object.freeze({ changed, document: snapshot, ok: true });
    },
    requirePersistence(scopeKey) {
      if (scopeKey !== snapshot.scopeKey) return false;
      currentDirtyRevision = snapshot.documentRevision;
      return true;
    },
    subscribe(listener) {
      if (typeof listener !== "function") throw new TypeError("drawing store listener must be a function");
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
  return Object.freeze(store);
}

/**
 * Session-lifetime scope registry. Dirty snapshots survive chart surface and
 * React host remounts so a failed localStorage write remains retryable.
 */
export function createDrawingDocumentSessionRegistry(): DrawingDocumentSessionRegistry {
  const stores = new Map<string, DrawingDocumentStore>();
  const loadedScopes = new Set<string>();
  let scopeRevision = 0;
  const scopeListeners = new Set<() => void>();
  return Object.freeze({
    loadedScopes() { return Object.freeze([...loadedScopes]); },
    getScopeRevision() { return scopeRevision; },
    subscribeScopeLoads(listener: () => void) {
      scopeListeners.add(listener);
      return () => { scopeListeners.delete(listener); };
    },
    getStore(scopeKey: string) {
      let store = stores.get(scopeKey);
      if (!store) {
        store = createDrawingDocumentStore(scopeKey);
        stores.set(scopeKey, store);
      }
      return store;
    },
    isLoaded(scopeKey: string) {
      return loadedScopes.has(scopeKey);
    },
    shouldLoadFromPersistence(scopeKey: string, store: DrawingDocumentStore) {
      return stores.get(scopeKey) === store
        && store.getSnapshot().scopeKey === scopeKey
        && !loadedScopes.has(scopeKey)
        && !store.dirty;
    },
    markLoaded(scopeKey: string, store: DrawingDocumentStore) {
      if (stores.get(scopeKey) !== store || store.getSnapshot().scopeKey !== scopeKey) return false;
      if (!loadedScopes.has(scopeKey)) {
        loadedScopes.add(scopeKey);
        scopeRevision += 1;
        for (const listener of [...scopeListeners]) {
          try { listener(); } catch { /* Observers cannot undo a loaded editor. */ }
        }
      }
      return true;
    },
  });
}

export const drawingDocumentSessionRegistry = createDrawingDocumentSessionRegistry();
