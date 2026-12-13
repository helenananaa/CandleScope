import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { drawingDocumentSessionRegistry as registry } from "../drawings/core/drawingDocumentStore.js";
import { drawingDocumentRepository } from "../drawings/persistence/drawingDocumentRepository.js";
import { chartCellDrawingScopeBase } from "../chart-workspace/chartWorkspaceDrawingLink.js";
import type { ChartWorkspaceDocument } from "../chart-workspace/chartWorkspaceTypes.js";
import type { ReplayIntegrityRuntime } from "./useReplayIntegrityRuntime.js";
import type { ReplayV2Json } from "./replayV2Types.js";
import { replayReviewDocumentHash, replayReviewDrawingDocument, replayReviewDrawingRecord } from "./replayReviewDrawing.js";
import {
  excludeRejectedDrawings,
  replayDrawingSaveDocument,
  replayRejectedDrawings,
  sameRejectedDrawings,
  type ReplayDrawingExclusions,
  type ReplayRejectedDrawing,
} from "./replayDrawingRejections.js";

export function replayWorkspaceDrawingCharts(
  value: Readonly<Record<string, unknown>> | null, runId?: string,
): Record<string, Readonly<Record<string, ReplayV2Json>>> {
  const charts = value?.documentSchemaVersion === 2 && value.charts && typeof value.charts === "object" && !Array.isArray(value.charts)
    ? value.charts as Record<string, Readonly<Record<string, ReplayV2Json>>> : {};
  if (!runId || typeof value?.scopeKey !== "string") return charts;
  const originalRun = value.scopeKey.slice("replay-run:".length);
  return Object.fromEntries(Object.entries(charts).map(([scope, chart]) => [
    scope.startsWith("workspace-link:")
      ? scope.replace(`workspace-link:${encodeURIComponent(`replay:${originalRun}:`)}`,
        `workspace-link:${encodeURIComponent(`replay:${runId}:`)}`)
      : scope.replace(`workspace:replay:${originalRun}:`, `workspace:replay:${runId}:`),
    { ...chart, scopeKey: `replay-run:${runId}` },
  ]));
}

/** Pane IDs can become available only after indicator output has loaded. */
export function replayWorkspaceDrawingScopes(bases: readonly string[], available: readonly string[]): string[] {
  return [...new Set([
    ...bases.map(base => `${base}__main`),
    ...available.filter(scope => bases.some(base => scope.startsWith(`${base}__`))),
  ])].sort();
}

/** One serialized evidence writer for every chart, including charts closed later. */
export function useReplayWorkspaceDrawings(runId: string, workspaceId: string,
  document: ChartWorkspaceDocument, integrity: ReplayIntegrityRuntime) {
  const [error, setError] = useState<string | null>(null);
  const [rejected, setRejected] = useState<readonly ReplayRejectedDrawing[]>([]);
  const charts = useRef<Record<string, Readonly<Record<string, unknown>>>>({});
  const exclusions = useRef<ReplayDrawingExclusions>(new Map());
  const loaded = useRef(new Set<string>());
  const tail = useRef(Promise.resolve());
  const latest = useRef(integrity);
  latest.current = integrity;
  useSyncExternalStore(registry.subscribeScopeLoads, registry.getScopeRevision, registry.getScopeRevision);
  const scopesKey = JSON.stringify(replayWorkspaceDrawingScopes(
    Object.keys(document.cells).map(id => chartCellDrawingScopeBase(`replay:${runId}:${workspaceId}`, document, id)),
    [...registry.loadedScopes(), ...Object.keys(replayWorkspaceDrawingCharts(integrity.currentDrawing?.document ?? null, runId))],
  ));
  const scopes = useMemo(() => JSON.parse(scopesKey) as string[], [scopesKey]);
  const flush = useCallback(() => {
    // Capture now: switching/closing a cell cannot change the pending document.
    for (const scope of scopes) {
      if (!registry.isLoaded(scope)) continue;
      const snapshot = registry.getStore(scope).getSnapshot();
      const previous = charts.current[scope];
      if (previous?.documentRevision !== snapshot.documentRevision || !previous) {
        charts.current[scope] = replayReviewDrawingRecord(snapshot, runId);
      }
    }
    const snapshot = { ...charts.current };
    tail.current = tail.current.catch(() => {}).then(async () => {
      // Drawings the server rejects are left out and the rest saved again. Each
      // retry leaves out at least one more drawing, so this ends.
      for (;;) {
        const save = replayDrawingSaveDocument(runId, snapshot, exclusions.current);
        setRejected((current) => sameRejectedDrawings(current, save.excluded) ? current : save.excluded);
        try {
          await latest.current.actions.recordDrawing(save.document, await replayReviewDocumentHash(save.document), save.count);
          setError(null);
          return;
        } catch (cause) {
          const named = replayRejectedDrawings(cause);
          if (named && excludeRejectedDrawings(exclusions.current, snapshot, named) > 0) continue;
          setError(String(cause));
          return;
        }
      }
    });
  }, [runId, scopes]);
  useEffect(() => {
    if (!integrity.drawingLoaded || !integrity.currentDrawing) return;
    const existing = integrity.currentDrawing.document;
    const stored = replayWorkspaceDrawingCharts(existing, runId);
    charts.current = { ...stored, ...charts.current };
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const schedule = () => {
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => { timer = null; flush(); }, 500);
    };
    const restore = async (scope: string) => {
      if (loaded.current.has(scope)) return;
      const store = registry.getStore(scope);
      const record = charts.current[scope] ?? (existing?.documentSchemaVersion === 1
        && scope === scopes.find(candidate => candidate.endsWith("__main")) ? existing : null);
      if (record) {
        // The local save and the run's evidence write are independent. Do not
        // mark the editor loaded from evidence before checking its own disk copy.
        const disk = registry.shouldLoadFromPersistence(scope, store)
          ? await drawingDocumentRepository.load(scope) : null;
        if (disposed) return;
        const remote = replayReviewDrawingDocument(record, scope);
        const local = registry.isLoaded(scope) || store.dirty ? store.getSnapshot()
          : disk?.status === "found" ? disk.document : null;
        // A filtered-out drawing can have the same document revision as the
        // accepted subset. A newer empty local revision is a deletion, too.
        const keepLocal = local !== null && (store.dirty || local.documentRevision > remote.documentRevision
          || (local.documentRevision === remote.documentRevision
            && local.zOrder.some(id => !remote.entities.has(id))));
        if (!store.dirty) {
          const result = store.loadDocument(keepLocal ? local : remote);
          if (!result.ok) throw new Error(result.error);
        }
        registry.markLoaded(scope, store);
        charts.current[scope] = keepLocal ? replayReviewDrawingRecord(store.getSnapshot(), runId)
          : { ...record, scopeKey: `replay-run:${runId}` };
        if (keepLocal) schedule();
      } else if (registry.isLoaded(scope) && store.getSnapshot().entities.size > 0) {
        schedule();
      }
      loaded.current.add(scope);
    };
    const unsubscribe = scopes.map(scope => {
      void restore(scope).catch(cause => { if (!disposed) setError(String(cause)); });
      return registry.getStore(scope).subscribe(() => {
        if (loaded.current.has(scope) || registry.getStore(scope).dirty) schedule();
      });
    });
    return () => {
      disposed = true;
      unsubscribe.forEach((release) => release());
      if (timer !== null) { clearTimeout(timer); flush(); }
    };
  }, [flush, integrity.currentDrawing, integrity.drawingLoaded, runId, scopes]);
  return { error, rejected, retry: flush };
}
