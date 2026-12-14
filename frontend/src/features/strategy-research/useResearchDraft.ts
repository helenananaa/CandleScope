import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createChartStrategyDraftId, strategyDraftContentRevision } from "../backtest/chart-tester/chartStrategyTesterDrafts.js";
import {
  pendingStrategyDraftSave, sameStrategyDraftCursor, type SaveStrategyDraftInput, type StrategyDraftCursor,
  type StrategyDraftRecord, type StrategyDraftStore,
} from "../backtest/chart-tester/StrategyDraftStore.js";
import { RESEARCH_STRATEGY_TEMPLATES } from "./strategyTemplateDraft.js";

interface DraftEdits {
  draft: StrategyDraftRecord | null;
  source: string;
  cursor: StrategyDraftCursor | null;
  failed: SaveStrategyDraftInput | null;
}

function unsavedDraft(edits: DraftEdits): SaveStrategyDraftInput | null {
  // A failed write may have changed the language alone. Never replay its
  // old text or cursor over edits made since the request started.
  if (edits.failed && edits.failed.id === edits.draft?.id) {
    return { ...edits.failed, language: edits.draft.language, source: edits.source, cursor: edits.cursor };
  }
  return pendingStrategyDraftSave(edits);
}

async function flushStrategyResearchDraft(
  pending: DraftEdits,
  save: (input: SaveStrategyDraftInput) => Promise<StrategyDraftRecord>,
  pendingOperation: Promise<StrategyDraftRecord> | null,
): Promise<void> {
  const input = unsavedDraft(pending);
  if (input !== null) {
    await save(input);
    return;
  }
  await pendingOperation;
}

export function useResearchDraft(
  draftStore: StrategyDraftStore,
  draftId: string | null,
  onDraftId: (draftId: string | null) => void,
  onDraftRevision: (revision: number) => void,
  hasSession: boolean,
  onOpenAdvanced?: () => void,
) {
  const [draft, setDraft] = useState<StrategyDraftRecord | null>(null);
  const [source, setSource] = useState("");
  const [cursor, setCursor] = useState<StrategyDraftCursor | null>(null);
  const [openEditor, setOpenEditor] = useState(false);
  const restoreGenerationRef = useRef(0);
  const restorePromiseRef = useRef<Promise<void> | null>(null);
  const inFlight = useRef<{ input: SaveStrategyDraftInput; operation: Promise<StrategyDraftRecord> } | null>(null);
  const [failure, setFailure] = useState<{ input: SaveStrategyDraftInput; attempts: number } | null>(null);
  const failed = failure?.input ?? null;
  const pendingSaveRef = useRef<DraftEdits>({ draft, source, cursor, failed });

  useLayoutEffect(() => {
    pendingSaveRef.current = { draft, source, cursor, failed };
  }, [cursor, draft, source, failed]);

  useEffect(() => {
    if (draft === null) {
      if (draftId === null) onDraftRevision(0);
      return;
    }
    onDraftRevision(strategyDraftContentRevision(source));
  }, [draft, draftId, onDraftRevision, source]);

  const saveDraft = useCallback((input: SaveStrategyDraftInput) => {
    const current = inFlight.current;
    if (current && current.input.id === input.id && current.input.language === input.language
      && current.input.displayName === input.displayName && current.input.source === input.source
      && sameStrategyDraftCursor(current.input.cursor, input.cursor)) return current.operation;
    const operation = draftStore.save(input);
    inFlight.current = { input, operation };
    // Autosave must see the selected language immediately, but source and
    // cursor stay at their committed revision until the write succeeds.
    setDraft(previous => previous?.id === input.id && previous.language !== input.language
      ? { ...previous, language: input.language } : previous);
    void operation.then(() => {
      if (inFlight.current?.operation !== operation) return;
      inFlight.current = null;
      setFailure(null);
    }, () => {
      if (inFlight.current?.operation !== operation) return;
      inFlight.current = null;
      setFailure(previous => ({ input, attempts: previous?.input.id === input.id ? previous.attempts + 1 : 1 }));
    });
    return operation;
  }, [draftStore]);

  const flushPendingDraft = useCallback(async () => {
    await flushStrategyResearchDraft(
      pendingSaveRef.current,
      saveDraft,
      inFlight.current?.operation ?? null,
    );
  }, [saveDraft]);

  useEffect(() => {
    const generation = restoreGenerationRef.current + 1;
    restoreGenerationRef.current = generation;
    const previousPending = pendingSaveRef.current;
    const previousOperation = inFlight.current?.operation ?? null;
    if (draftId === null) {
      restorePromiseRef.current = null;
      setDraft(null);
      setSource("");
      setCursor(null);
      setOpenEditor(false);
      void flushStrategyResearchDraft(previousPending, saveDraft, previousOperation).catch(() => undefined);
      return undefined;
    }
    let cancelled = false;
    const restore = flushStrategyResearchDraft(previousPending, saveDraft, previousOperation)
      .then(() => draftStore.load(draftId))
      .then((view) => {
        if (cancelled || restoreGenerationRef.current !== generation) return;
        if (view.record === null) {
          setDraft(null);
          setSource("");
          setCursor(null);
          setOpenEditor(false);
          onDraftId(null);
          return;
        }
        setDraft(view.record);
        setSource(view.record.source);
        setCursor(view.record.cursor);
        setOpenEditor(true);
      });
    restorePromiseRef.current = restore;
    void restore.catch(() => undefined);
    const unsubscribe = draftStore.subscribe((id, view) => {
      if (
        cancelled
        || restoreGenerationRef.current !== generation
        || id !== draftId
        // SAVING and ERROR carry the candidate, not a committed revision.
        || view.saveState !== "SAVED"
        || view.record === null
      ) return;
      const pending = pendingSaveRef.current;
      const latest = inFlight.current?.input;
      const dirty = latest !== undefined || unsavedDraft(pending) !== null;
      // A preceding write can finish while a newer language selection is queued.
      setDraft(latest?.id === id ? { ...view.record, language: latest.language } : view.record);
      if (!dirty) {
        setSource(view.record.source);
        setCursor(view.record.cursor);
      }
    });
    return () => {
      cancelled = true;
      unsubscribe();
      if (restoreGenerationRef.current === generation) restoreGenerationRef.current += 1;
      if (restorePromiseRef.current === restore) restorePromiseRef.current = null;
    };
  }, [draftId, draftStore, onDraftId, saveDraft]);

  useEffect(() => {
    const input = unsavedDraft({ draft, source, cursor, failed });
    if (input === null || input.id !== draftId) return undefined;
    const retry = failure && failure.input.id === input.id && failure.input.source === input.source;
    const delay = retry ? Math.min(30_000, 1000 * 2 ** (failure.attempts - 1)) : 550;
    const timer = window.setTimeout(() => { void saveDraft(input); }, delay);
    return () => window.clearTimeout(timer);
  }, [cursor, draft, draftId, failed, failure, saveDraft, source]);

  useEffect(() => {
    const flush = (event?: BeforeUnloadEvent) => {
      if (event && (unsavedDraft(pendingSaveRef.current) || inFlight.current)) {
        event.preventDefault();
        event.returnValue = true;
      }
      void flushPendingDraft().catch(() => undefined);
    };
    window.addEventListener("beforeunload", flush);
    return () => {
      window.removeEventListener("beforeunload", flush);
      flush();
    };
  }, [flushPendingDraft]);

  const startDraft = useCallback(async (templateId: string) => {
    const template = RESEARCH_STRATEGY_TEMPLATES.find((item) => item.id === templateId);
    if (!template || !hasSession) return;
    const generation = restoreGenerationRef.current + 1;
    restoreGenerationRef.current = generation;
    const record = await saveDraft({
      id: createChartStrategyDraftId(),
      displayName: template.displayName,
      language: template.language,
      source: template.source,
      cursor: { line: 1, column: 1 },
    });
    if (restoreGenerationRef.current !== generation) return;
    setDraft(record);
    setSource(record.source);
    setCursor(record.cursor);
    setOpenEditor(true);
    onDraftId(record.id);
  }, [hasSession, onDraftId, saveDraft]);

  const openAdvanced = useCallback(async () => {
    try {
      await restorePromiseRef.current;
      if (draftId !== null && pendingSaveRef.current.draft?.id !== draftId) return;
      await flushPendingDraft();
    } catch {
      return;
    }
    onOpenAdvanced?.();
  }, [draftId, flushPendingDraft, onOpenAdvanced]);

  const selectDraft = useCallback(async (next: string | null) => {
    const submitted = pendingSaveRef.current;
    await flushPendingDraft();
    if (pendingSaveRef.current.source === submitted.source && pendingSaveRef.current.draft?.id === submitted.draft?.id) {
      onDraftId(next);
    }
  }, [flushPendingDraft, onDraftId]);

  return { draft, source, setSource, cursor, setCursor, openEditor, setOpenEditor, saveDraft, selectDraft,
    saveFailed: failed !== null && failed.id === draft?.id,
    flushPendingDraft, startDraft, openAdvanced };
}
