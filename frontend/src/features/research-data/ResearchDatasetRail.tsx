import { HistoryDownloadForm } from "./HistoryDownloadForm.js";
import { useLocale } from "../../i18n/useLocale.js";
import { useId, useState, type ReactNode } from "react";

import { Disclosure, EmptyState, OptionButton, TabPanel, Tabs } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import type { LocalDatasetManifest, LocalImportJob } from "./researchDataApi.js";
import { formatResearchRows } from "./researchDataFormat.js";
import { ResearchMarketTradeImportForm } from "./ResearchMarketTradeImportForm.js";
import { ResearchDataImportForm } from "./ResearchDataImportForm.js";
import { ResearchParquetBatchForm } from "./ResearchParquetBatchForm.js";
import { keptParquetBatch } from "./researchParquetBatchModel.js";
import type { ResearchImportSubmitInput } from "./useResearchDataLibrary.js";
import { browserHost } from "../../app/browserHost.js";

export function ResearchDatasetRail({
  datasets,
  selectedId,
  importing,
  importJob,
  uploadProgress,
  onSelect,
  onImport,
  onMarketTradesImported,
  onCancelImport,
  onBatchImported,
  management,
  analysis,
}: {
  datasets: LocalDatasetManifest[];
  selectedId: string | null;
  importing: boolean;
  importJob: LocalImportJob | null;
  uploadProgress: number | null;
  onSelect(datasetId: string): void;
  onImport(input: ResearchImportSubmitInput): Promise<unknown>;
  onMarketTradesImported?(dataset: LocalDatasetManifest): Promise<void>;
  onCancelImport(): void;
  /** Refreshes the library after a batch Parquet import; the desktop backend only. */
  onBatchImported?(): Promise<unknown>;
  management: ReactNode;
  analysis: ReactNode;
}) {
  useLocale();
  const downloads = browserHost() && onMarketTradesImported;
  // The browser build has no Parquet reader, so batch imports need the desktop backend.
  const batch = !browserHost() && onBatchImported;
  // A batch upload in progress elsewhere on the page reopens on its own tab.
  const [view, setView] = useState<"library" | "import" | "batch" | "download">(
    batch && keptParquetBatch() !== null ? "batch" : datasets.length === 0 ? "import" : "library",
  );
  const tabsId = useId();
  const selected = datasets.find((dataset) => dataset.dataset_id === selectedId) ?? null;
  return (
    <section className="research-dataset-rail" aria-label={t("local.libraryAria")} data-testid="research-dataset-rail">
      <Tabs
        id={tabsId}
        label={t("local.libraryAria")}
        value={view}
        onChange={setView}
        tabs={[
          { value: "library", label: t("local.datasets"), badge: datasets.length },
          { value: "import", label: t("local.import") },
          ...(batch ? [{ value: "batch" as const, label: t("local.batch.tab") }] : []),
          ...(downloads ? [{value:"download" as const, label:t("browser.download.tab")}] : []),
        ]}
      />
      {/* Both panels stay mounted, so a half-filled import form survives a look at the library. */}
      <div hidden={view !== "library"}>
        <TabPanel tabsId={tabsId} value="library" className="research-dataset-panel">
          {datasets.length === 0 ? (
            <EmptyState compact title={t("local.empty")} />
          ) : (
            <ul className="research-dataset-list">
              {datasets.map((dataset) => (
                <li key={dataset.dataset_id}>
                  <OptionButton
                    className="research-dataset-row"
                    data-active={dataset.dataset_id === selectedId ? "true" : undefined}
                    aria-current={dataset.dataset_id === selectedId ? "true" : undefined}
                    data-testid={`research-dataset-${dataset.dataset_id}`}
                    onClick={() => onSelect(dataset.dataset_id)}
                  >
                    <span>
                      <strong>{dataset.name}</strong>
                      <small>{dataset.symbol} · {dataset.interval} · {dataset.market_trade_input ? t(dataset.market_trade_input.kind === "MARKET_AGG_TRADE" ? "settings.exchange.channel.aggTrade" : "settings.exchange.channel.trade") : dataset.volume_available ? "OHLCV" : "OHLC-only"}</small>
                    </span>
                    <span className="research-dataset-rows">
                      <b>{formatResearchRows(dataset.rows)}</b>
                      <small>{t("local.gaps", { count: dataset.excluded_range_count })}</small>
                    </span>
                  </OptionButton>
                </li>
              ))}
            </ul>
          )}
        </TabPanel>
      </div>
      {downloads && <div hidden={view !== "download"}>
        <TabPanel tabsId={tabsId} value="download" className="research-dataset-panel">
          <HistoryDownloadForm onImported={downloads} />
        </TabPanel>
      </div>}
      {batch && <div hidden={view !== "batch"}>
        <TabPanel tabsId={tabsId} value="batch" className="research-dataset-panel">
          <ResearchParquetBatchForm onImported={batch} />
        </TabPanel>
      </div>}
      <div hidden={view !== "import"}>
        <TabPanel tabsId={tabsId} value="import" className="research-dataset-panel">
          <ResearchDataImportForm
            importing={importing}
            importJob={importJob}
            uploadProgress={uploadProgress}
            selected={selected}
            onCancel={onCancelImport}
            onImport={onImport}
          />
          {onMarketTradesImported && <ResearchMarketTradeImportForm selected={selected} onImported={onMarketTradesImported} />}
        </TabPanel>
      </div>
      <Disclosure className="research-dataset-ops" summary={t("local.ops")}>{management}</Disclosure>
      {analysis}
    </section>
  );
}
