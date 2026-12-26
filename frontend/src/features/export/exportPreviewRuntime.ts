import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../i18n/index.js";
import {
  buildExportPresentationKey,
  DEFAULT_EXPORT_OPTIONS,
  pagePreviewFrame,
  renderExportImage,
  type PagePreviewFrame,
} from "./exportService";
import type { MutableRefObject } from "react";
import type { ChartSurfaceActions } from "../../chart-adapter/useChartSurfaceRuntime.js";
import type {
  DrawingExportRuntimeInstrumentation,
  DrawingRuntimeExportPrepareOptions,
} from "../drawings/useDrawingRuntime.js";
import type { ExportDrawingLease } from "./pageDrawingExport.js";
import type { ExportImageResult, ExportMetadata, ExportOptions } from "./exportTypes.js";

export interface DrawingExportTarget {
  readonly scopeKey: string;
  readonly documentRevision: number;
  readonly pageTargetsKey?: string;
}

function revokeObjectUrl(url: string | null | undefined): void {
  if (url && url.startsWith("blob:")) {
    URL.revokeObjectURL(url);
  }
}

function withTimeout<T>(promise: Promise<T>, timeoutMs: number, message: string): Promise<T> {
  let timeoutId: ReturnType<typeof setTimeout> | null = null;
  const timeoutPromise = new Promise<T>((_resolve, reject) => {
    timeoutId = setTimeout(() => reject(new Error(message)), timeoutMs);
  });
  return Promise.race([
    promise.finally(() => {
      if (timeoutId) clearTimeout(timeoutId);
    }),
    timeoutPromise,
  ]);
}

export async function awaitDrawingExportLease(
  preparation: Promise<ExportDrawingLease | null>,
  controller: AbortController,
): Promise<ExportDrawingLease | null> {
  try {
    return await withTimeout(preparation, 5_250, t("export.drawPrepareTimeout"));
  } catch (error) {
    // The caller never acquired a lease, so its finally cannot restore one.
    // Cancel outstanding panes and take ownership of any late success.
    controller.abort();
    void preparation.then(
      lease => lease?.restore(),
      () => {}, // Preparation owns rollback on rejection.
    ).catch(restoreError => {
      console.warn("Failed to restore late drawing export", restoreError);
    });
    throw error;
  }
}

export interface ExportPreviewState {
  url: string | null;
  blob: Blob | null;
  filename: string;
  width: number;
  height: number;
  mimeType: string;
  optionsKey: string;
  generatedAt: number | null;
  drawingTarget: DrawingExportTarget | null;
}

const EMPTY_PREVIEW: ExportPreviewState = {
  url: null,
  blob: null,
  filename: "",
  width: 0,
  height: 0,
  mimeType: "",
  optionsKey: "",
  generatedAt: null,
  drawingTarget: null,
};

export interface ExportPreviewRuntime extends ExportPreviewState {
  loading: boolean;
  error: string | null;
  currentOptionsKey: string;
  refreshPreview(): Promise<ExportImageResult | null> | null;
  clearPreview(): void;
}

export interface UseExportPreviewRuntimeOptions {
  isOpen: boolean;
  options: ExportOptions;
  metadata: ExportMetadata;
  chartSurfaceActions: ChartSurfaceActions | null | undefined;
  pageExportRef: MutableRefObject<HTMLElement | null>;
  drawingsHidden?: boolean | null;
  prepareDrawingExport?: ((
    options: DrawingRuntimeExportPrepareOptions & { scope: ExportOptions["scope"] },
  ) => Promise<ExportDrawingLease | null>) | null;
  drawingExportInstrumentation?: DrawingExportRuntimeInstrumentation | null;
  debounceMs?: number;
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export function useExportPreviewRuntime({
  isOpen,
  options,
  metadata,
  chartSurfaceActions,
  pageExportRef,
  drawingsHidden = false,
  prepareDrawingExport,
  drawingExportInstrumentation,
  debounceMs = options.scope === "page" ? 120 : 450,
}: UseExportPreviewRuntimeOptions): ExportPreviewRuntime {
  const [preview, setPreview] = useState<ExportPreviewState>(EMPTY_PREVIEW);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const urlRef = useRef<string | null>(null);
  const pageFrameRef = useRef<PagePreviewFrame | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const runningRef = useRef(false);
  const pendingRef = useRef(false);
  const mountedRef = useRef(true);
  const openRef = useRef(isOpen);
  const latestOptionsRef = useRef<ExportOptions | null>(null);
  const latestDrawingsHiddenRef = useRef(drawingsHidden === true);
  const latestOptionsKeyRef = useRef("");
  const runGenerationRef = useRef<(() => Promise<ExportImageResult | null>) | null>(null);
  const runAbortControllerRef = useRef<AbortController | null>(null);

  const desiredOptions = useMemo(() => ({
    ...DEFAULT_EXPORT_OPTIONS,
    ...options,
    metadata,
  }), [metadata, options]);

  const desiredOptionsKey = useMemo(
    () => buildExportPresentationKey(desiredOptions, drawingsHidden === true),
    [desiredOptions, drawingsHidden],
  );

  const clearTimer = useCallback(() => {
    if (timerRef.current) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const clearPreview = useCallback(() => {
    clearTimer();
    pageFrameRef.current = null;
    runAbortControllerRef.current?.abort();
    runAbortControllerRef.current = null;
    pendingRef.current = false;
    if (urlRef.current) {
      revokeObjectUrl(urlRef.current);
      urlRef.current = null;
    }
    setPreview(EMPTY_PREVIEW);
    setError(null);
    setLoading(false);
  }, [clearTimer]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearTimer();
      pageFrameRef.current = null;
      runAbortControllerRef.current?.abort();
      runAbortControllerRef.current = null;
      pendingRef.current = false;
      if (urlRef.current) {
        revokeObjectUrl(urlRef.current);
        urlRef.current = null;
      }
    };
  }, [clearTimer]);

  useEffect(() => {
    openRef.current = isOpen;
    if (!isOpen) {
      clearPreview();
    }
  }, [clearPreview, isOpen]);

  useEffect(() => {
    latestOptionsRef.current = desiredOptions;
    latestDrawingsHiddenRef.current = drawingsHidden === true;
    latestOptionsKeyRef.current = desiredOptionsKey;
  }, [desiredOptions, desiredOptionsKey, drawingsHidden]);

  const runGeneration = useCallback(async (): Promise<ExportImageResult | null> => {
    if (!openRef.current || !mountedRef.current) return null;

    if (runningRef.current) {
      pendingRef.current = true;
      return null;
    }

    runningRef.current = true;
    pendingRef.current = false;
    const runAbortController = new AbortController();
    runAbortControllerRef.current = runAbortController;

    const exportOptions = {
      ...DEFAULT_EXPORT_OPTIONS,
      ...(latestOptionsRef.current || {}),
      pageElement: pageExportRef.current,
    };
    const hidden = latestDrawingsHiddenRef.current;
    const requestKey = buildExportPresentationKey(exportOptions, hidden);
    let drawingLease: ExportDrawingLease | null = null;
    let drawingTarget: DrawingExportTarget | null = null;
    let exportLifecycleTransaction: ReturnType<
      DrawingExportRuntimeInstrumentation["begin"]
    > | null = null;

    if (mountedRef.current && openRef.current) {
      setLoading(true);
      setError(null);
    }

    try {
      if (typeof chartSurfaceActions?.getExportSnapshot !== "function") {
        throw new Error(t("export.chartNotReadyPreview"));
      }

      if (prepareDrawingExport) {
        drawingLease = await awaitDrawingExportLease(
          prepareDrawingExport({
            scope: exportOptions.scope,
            hideDrawings: exportOptions.hideDrawings,
            timeoutMs: 5_000,
            signal: runAbortController.signal,
          }),
          runAbortController,
        );
        drawingTarget = drawingLease
          ? Object.freeze({
              scopeKey: drawingLease.receipt.scopeKey,
              documentRevision: drawingLease.receipt.documentRevision,
              ...(drawingLease.pageTargetsKey === undefined ? {} : { pageTargetsKey: drawingLease.pageTargetsKey }),
            })
          : null;
        if (drawingLease && drawingExportInstrumentation) {
          exportLifecycleTransaction = drawingExportInstrumentation.begin(
            drawingLease,
            exportOptions.hideDrawings,
          );
          await drawingExportInstrumentation.awaitControlledCapture(
            exportLifecycleTransaction,
            runAbortController.signal,
          );
        }
      }

      runAbortController.signal.throwIfAborted();
      const snapshot = chartSurfaceActions.getExportSnapshot();
      const pageFrame = pagePreviewFrame(pageFrameRef.current, exportOptions, hidden, drawingTarget, snapshot);
      pageFrameRef.current = pageFrame;
      const result = await withTimeout<ExportImageResult>(
        renderExportImage(snapshot, exportOptions, {
          pageFrame,
          afterCapture: async () => {
            const captureLease = drawingLease;
            if (!captureLease) return;
            drawingExportInstrumentation?.recordCaptureSourceFixed(exportLifecycleTransaction);
            const valid = await captureLease.revalidate();
            drawingExportInstrumentation?.recordPostCaptureRevalidate(
              exportLifecycleTransaction,
              valid,
            );
            if (!valid) {
              throw new Error(t("export.drawChanged"));
            }
            await captureLease.restore();
            drawingExportInstrumentation?.recordLeaseRestored(exportLifecycleTransaction);
            if (drawingLease === captureLease) drawingLease = null;
          },
        }),
        30_000,
        t("export.previewTimeout"),
      );
      drawingExportInstrumentation?.recordImageEncoded(exportLifecycleTransaction, result);
      const isLatest = requestKey === latestOptionsKeyRef.current;

      if (mountedRef.current && openRef.current && isLatest && !runAbortController.signal.aborted) {
        // A burst can return to the format already being encoded.
        clearTimer();
        pendingRef.current = false;
        const nextUrl = URL.createObjectURL(result.blob);
        const oldUrl = urlRef.current;
        urlRef.current = nextUrl;
        setPreview({
          url: nextUrl,
          blob: result.blob,
          filename: result.filename,
          width: result.width,
          height: result.height,
          mimeType: result.mimeType,
          optionsKey: requestKey,
          generatedAt: Date.now(),
          drawingTarget,
        });
        drawingExportInstrumentation?.recordPreviewPublished(exportLifecycleTransaction);
        revokeObjectUrl(oldUrl);
        setError(null);
        return result;
      }

      return null;
    } catch (err: unknown) {
      const isLatest = requestKey === latestOptionsKeyRef.current;
      if (runAbortControllerRef.current === runAbortController) {
        pageFrameRef.current = null;
      }
      if (mountedRef.current && openRef.current && isLatest && runAbortControllerRef.current === runAbortController) {
        setError(errorMessage(err, t("export.previewFailedRetry")));
      }
      return null;
    } finally {
      if (drawingLease) {
        const leaseToRestore = drawingLease;
        drawingLease = null;
        try {
          await leaseToRestore.restore();
          drawingExportInstrumentation?.recordLeaseRestored(exportLifecycleTransaction);
        } catch (restoreError) {
          console.warn("Failed to restore drawing presentation after export", restoreError);
        }
      }

      runningRef.current = false;
      if (runAbortControllerRef.current === runAbortController) {
        runAbortControllerRef.current = null;
      }
      // A pending debounce owns the next run. Only replay a request whose
      // timer already fired while the previous capture was still in flight.
      if (mountedRef.current && openRef.current && timerRef.current === null) {
        if (pendingRef.current) {
          pendingRef.current = false;
          void runGenerationRef.current?.();
        } else {
          setLoading(false);
        }
      }
    }
  }, [
    chartSurfaceActions,
    clearTimer,
    drawingExportInstrumentation,
    pageExportRef,
    prepareDrawingExport,
  ]);

  useEffect(() => {
    runGenerationRef.current = runGeneration;
  }, [runGeneration]);

  useEffect(() => {
    if (!isOpen) return undefined;
    clearTimer();
    pendingRef.current = false;
    setLoading(true);
    setError(null);
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      void runGenerationRef.current?.();
    }, debounceMs);

    return () => clearTimer();
  }, [clearTimer, debounceMs, desiredOptionsKey, isOpen]);

  const refreshPreview = useCallback(() => {
    if (!openRef.current) return null;
    clearTimer();
    pageFrameRef.current = null;
    setLoading(true);
    setError(null);
    return runGenerationRef.current?.() || null;
  }, [clearTimer]);

  return {
    ...preview,
    loading,
    error,
    currentOptionsKey: desiredOptionsKey,
    refreshPreview,
    clearPreview,
  };
}

export default useExportPreviewRuntime;
