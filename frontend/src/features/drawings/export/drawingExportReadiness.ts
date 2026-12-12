import type {
  DrawingExportLease,
  DrawingExportPrepareOptions,
} from "../drawingInteractionController.js";
import { t } from "../../../i18n/index.js";

export interface DrawingExportReadyApi {
  prepareExport(options?: DrawingExportPrepareOptions): Promise<DrawingExportLease>;
}

export interface DrawingExportReadinessDependencies {
  readonly drawingKey: string;
  readonly drawingToolActive: boolean;
  readonly engineLoadError: Error | null;
  readonly getApi: () => DrawingExportReadyApi | null;
  readonly hasPresenceHint: () => boolean;
  readonly probePresence: () => Promise<boolean>;
  readonly supportsDrawingFeatures: boolean;
}

// A shared storage probe may outlive this export. Stop waiting on cancellation
// so the chart can release leases it already holds for other panes.
async function probeForExport(
  dependencies: DrawingExportReadinessDependencies,
  signal?: AbortSignal,
): Promise<boolean> {
  if (!signal) return dependencies.probePresence();
  let abort!: () => void;
  const cancelled = new Promise<never>((_, reject) => {
    abort = () => reject(signal.reason instanceof Error
      ? signal.reason
      : new DOMException("Drawing presence probe aborted", "AbortError"));
    signal.addEventListener("abort", abort, { once: true });
  });
  try {
    return await Promise.race([dependencies.probePresence(), cancelled]);
  } finally {
    signal.removeEventListener("abort", abort);
  }
}

/** Only an authoritative missing result may bypass the drawing export barrier. */
export async function prepareDrawingExportFailClosed(
  dependencies: DrawingExportReadinessDependencies,
  options?: DrawingExportPrepareOptions,
): Promise<DrawingExportLease | null> {
  options?.signal?.throwIfAborted();
  const readyApi = dependencies.getApi();
  if (readyApi) return readyApi.prepareExport(options);
  if (!dependencies.supportsDrawingFeatures || !dependencies.drawingKey) return null;

  const present = dependencies.hasPresenceHint() || await probeForExport(dependencies, options?.signal);
  options?.signal?.throwIfAborted();
  const loadedApi = dependencies.getApi();
  if (loadedApi) return loadedApi.prepareExport(options);
  if (!present && !dependencies.drawingToolActive) return null;
  if (dependencies.engineLoadError) {
    throw new Error(t("core.error.drawingLoad"), {
      cause: dependencies.engineLoadError,
    });
  }
  throw new Error(t("core.error.drawingLoading"));
}
