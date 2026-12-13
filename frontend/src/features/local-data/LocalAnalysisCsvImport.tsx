import { describeError } from "../../i18n/serverErrors.js";
import { useLayoutEffect, useRef, useState } from "react";
import { Button, Disclosure, Field, FileDrop, InlineAlert, Select } from "../../components/ui/index.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { command } from "../app-control/commandRegistry.js";
import { choice, empty, nullable, object, optional, text } from "../app-control/commandSchema.js";
import { readControlFile } from "../app-control/controlFiles.js";
import { t, type MessageKey } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { resolveLocalEventTimes } from "./localDataApi.js";
import {
  eventCsvExtra,
  eventResolveBatches,
  MAX_EVENT_CSV_BYTES,
  parseEventCsvText,
  prepareEventCsv,
  sha256EventCsv,
  suggestEventCsvMapping,
  type EventCsvDocument,
  type EventCsvMapping,
  type EventCsvRejection,
  type EventCsvTimestampUnit,
} from "./localAnalysisCsv.js";
import { MAX_LOCAL_ANALYSIS_EVENTS, type LocalAnalysisEventStore } from "./localAnalysisStore.js";
import {
  LOCAL_ANALYSIS_EVENT_KINDS,
  LOCAL_ANALYSIS_KIND_LABELS,
  type LocalAnalysisEventImportDraft,
  type LocalAnalysisEventKind,
} from "./localAnalysisTypes.js";
import type {
  LocalDatasetManifest,
  LocalEventTimeResolution,
  LocalEventTimeResolutionMode,
} from "./localDataTypes.js";

interface LoadedEventCsv {
  fileName: string;
  hash: string;
  document: EventCsvDocument;
}

interface ImportReport {
  imported: number;
  skipped: number;
  otherSymbols: number;
  rejected: readonly EventCsvRejection[];
}

const MAPPING_LABEL_KEYS: Readonly<Record<keyof EventCsvMapping, MessageKey>> = {
  time: "local.csvTimeCol",
  symbol: "local.csvSymbolCol",
  price: "local.csvPriceCol",
  kind: "local.csvKindCol",
  label: "local.csvLabelCol",
  note: "local.csvNoteCol",
  color: "local.csvColorCol",
};

/** Files up to the old 5,000-row limit still list every rejected row in the control snapshot. */
const MAX_SNAPSHOT_REJECTIONS = 5_000;

const EMPTY_MAPPING: EventCsvMapping = {
  time: null,
  symbol: null,
  price: null,
  kind: null,
  label: null,
  note: null,
  color: null,
};

export default function LocalAnalysisCsvImport({
  manifest,
  eventStore,
  storageError,
  onError,
}: {
  manifest: LocalDatasetManifest;
  eventStore: LocalAnalysisEventStore;
  storageError: string | null;
  onError(message: string): void;
}) {
  useLocale();
  const [loaded, setLoaded] = useState<LoadedEventCsv | null>(null);
  const [mapping, setMapping] = useState<EventCsvMapping>(EMPTY_MAPPING);
  const [timestampUnit, setTimestampUnit] = useState<EventCsvTimestampUnit>("auto");
  const [resolutionMode, setResolutionMode] = useState<LocalEventTimeResolutionMode>("containing");
  const [defaultKind, setDefaultKind] = useState<LocalAnalysisEventKind>("note");
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState<ImportReport | null>(null);

  // The same dataset can be reopened with a new store while a batch is
  // resolving. Only the mounted store may publish this work.
  const owner = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    const controller = new AbortController();
    owner.current = controller;
    setBusy(false);
    setReport(null);
    setLoaded(null);
    return () => controller.abort();
  }, [eventStore]);

  const loadFile = async (file: File) => {
    const signal = owner.current?.signal;
    if (!signal || signal.aborted) return;
    setBusy(true);
    setReport(null);
    try {
      if (file.size > MAX_EVENT_CSV_BYTES) throw new Error(t("local.csvOversize"));
      const bytes = await file.arrayBuffer();
      if (signal.aborted) return;
      let text: string;
      try {
        text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
      } catch {
        throw new Error(t("local.csvUtf8"));
      }
      const document = parseEventCsvText(text);
      const hash = await sha256EventCsv(bytes);
      if (signal.aborted) return;
      setLoaded({ fileName: file.name, hash, document });
      setMapping(suggestEventCsvMapping(document.headers));
    } catch (reason) {
      if (signal.aborted) return;
      setLoaded(null);
      setMapping(EMPTY_MAPPING);
      onError(reason instanceof Error ? describeError(reason, reason.message) : t("local.csvReadFailed"));
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  };

  const importEvents = async () => {
    const signal = owner.current?.signal;
    if (loaded === null || !signal || signal.aborted) return;
    setBusy(true);
    setReport(null);
    try {
      // Let the busy state paint before a large file is checked row by row.
      await new Promise((resolve) => setTimeout(resolve, 0));
      if (signal.aborted) return;
      const prepared = prepareEventCsv(loaded.document, mapping, timestampUnit, defaultKind, manifest.symbol);
      if (prepared.accepted.length === 0) {
        setReport({ imported: 0, skipped: 0, otherSymbols: prepared.otherSymbols, rejected: prepared.rejected });
        return;
      }
      const results: LocalEventTimeResolution[] = [];
      for (const batch of eventResolveBatches(prepared.accepted)) {
        const resolution = await resolveLocalEventTimes(manifest, batch.map((row) => row.inputTimeMs), resolutionMode, signal);
        if (signal.aborted) return;
        results.push(...resolution.results);
      }
      const rejected = [...prepared.rejected];
      const existing = new Set(eventStore.getSnapshot().events.map((event) => event.id));
      const fresh: { row: (typeof prepared.accepted)[number]; resolved: LocalEventTimeResolution; id: string }[] = [];
      let duplicates = 0;
      prepared.accepted.forEach((row, index) => {
        const resolved = results[index];
        if (resolved === undefined || !resolved.matched || resolved.bar_open_ms === undefined) {
          rejected.push({ rowNumber: row.rowNumber, reason: t("local.csvNoBar") });
          return;
        }
        const id = `csv:${loaded.hash}:${row.rowNumber}`;
        if (existing.has(id)) duplicates += 1;
        else fresh.push({ row, resolved, id });
      });
      // Check the store's room before building each row's kept columns; the import stays all or nothing.
      if (eventStore.getSnapshot().events.length + fresh.length > MAX_LOCAL_ANALYSIS_EVENTS) {
        throw new Error(t("local.err.maxEvents", { count: MAX_LOCAL_ANALYSIS_EVENTS }));
      }
      const drafts: LocalAnalysisEventImportDraft[] = fresh.map(({ row, resolved, id }) => ({
        id,
        ...row.draft,
        time: resolved.bar_open_ms! / 1_000,
        source: "csv",
        extra: Object.freeze({
          ...eventCsvExtra(loaded.document, mapping, row),
          csv_file: loaded.fileName,
          csv_sha256: loaded.hash,
          input_time_ms: row.inputTimeMs,
          resolved_bar_open_ms: resolved.bar_open_ms,
          resolution_mode: resolutionMode,
          resolution_delta_ms: resolved.delta_ms ?? 0,
        }),
      }));
      const result = drafts.length > 0 ? eventStore.importBatch(drafts) : { imported: 0, skipped: 0 };
      setReport({ imported: result.imported, skipped: result.skipped + duplicates, otherSymbols: prepared.otherSymbols, rejected });
    } catch (reason) {
      if (!signal.aborted) onError(reason instanceof Error ? describeError(reason, reason.message) : t("local.csvImportFailed"));
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  };

  useControlCommands(() => ({ id: "analysis-csv", title: "Analysis event CSV import", context: () => ({ datasetId: manifest.dataset_id, dataEpoch: manifest.data_epoch, fileHash: loaded?.hash, mapping, timestampUnit, resolutionMode, defaultKind, busy }),
    snapshot: () => ({ file: loaded ? { name: loaded.fileName, hash: loaded.hash, headers: loaded.document.headers, rows: loaded.document.rowCount } : null, mapping, timestampUnit, resolutionMode, defaultKind, busy,
      // A large file can reject many rows; the snapshot carries the count and the first 5,000 (the old row limit).
      report: report === null ? null : { ...report, rejected: report.rejected.slice(0, MAX_SNAPSHOT_REJECTIONS), rejectedCount: report.rejected.length }, storageError }), commands: [
      command("load", "Load a staged CSV using the existing size, encoding and parser checks.", object({ fileRef: text(96) }), async ({ fileRef }) => loadFile(await readControlFile(fileRef)), { available: () => !busy }),
      command("mapping", "Edit known event column mapping and alignment options. An omitted symbol keeps the current symbol column; null clears it.", object({ mapping: object({ time: nullable(text(128)), symbol: optional(nullable(text(128))), price: nullable(text(128)), kind: nullable(text(128)), label: nullable(text(128)), note: nullable(text(128)), color: nullable(text(128)) }), timestampUnit: choice(["auto", "s", "ms", "iso"]), resolutionMode: choice(["exact", "containing"]), defaultKind: choice(LOCAL_ANALYSIS_EVENT_KINDS) }), (input) => { setMapping((current) => ({ ...input.mapping, symbol: input.mapping.symbol === undefined ? current.symbol : input.mapping.symbol })); setTimestampUnit(input.timestampUnit); setResolutionMode(input.resolutionMode); setDefaultKind(input.defaultKind); }, { available: () => !busy && !!loaded }),
      command("import", "Resolve each event time against the named data epoch and import with the existing hash-based deduplication.", empty, () => importEvents(), { available: () => !busy && !!loaded && !storageError }),
    ] }));
  return (
    <Disclosure className="local-analysis-csv-import" summary={t("local.csvImport")}>
      <p className="local-analysis-csv-hint">{t("local.csvHint")}</p>
      <FileDrop
        compact
        label={loaded === null ? t("local.csvFile") : loaded.fileName}
        hint={loaded === null ? ".csv" : t("local.csvCount", { count: loaded.document.rowCount, hash: loaded.hash.slice(0, 12) })}
        accept=".csv,text/csv"
        disabled={busy}
        onFiles={([file]) => { if (file !== undefined) void loadFile(file); }}
      />

      {loaded !== null && (
        <>
          <div className="local-analysis-csv-grid">
            {(Object.keys(MAPPING_LABEL_KEYS) as (keyof EventCsvMapping)[]).map((key) => (
              <Field label={t(MAPPING_LABEL_KEYS[key])} key={key}>
                <Select
                  size="sm"
                  value={mapping[key] ?? ""}
                  onChange={(event) => setMapping({ ...mapping, [key]: event.target.value || null })}
                >
                  <option value="">{key === "time" ? t("local.csvPick") : t("local.csvUnmapped")}</option>
                  {loaded.document.headers.map((header) => <option value={header} key={header}>{header}</option>)}
                </Select>
              </Field>
            ))}
            <Field label={t("local.csvTimeFmt")}>
              <Select size="sm" value={timestampUnit} onChange={(event) => setTimestampUnit(event.target.value as EventCsvTimestampUnit)}>
                <option value="auto">{t("local.csvAuto")}</option>
                <option value="s">{t("local.unixS")}</option>
                <option value="ms">{t("local.unixMs")}</option>
                <option value="iso">{t("local.csvIsoZ")}</option>
              </Select>
            </Field>
            <Field label={t("local.csvBarMatch")}>
              <Select size="sm" value={resolutionMode} onChange={(event) => setResolutionMode(event.target.value as LocalEventTimeResolutionMode)}>
                <option value="containing">{t("local.csvContaining")}</option>
                <option value="exact">{t("local.csvExact")}</option>
              </Select>
            </Field>
            <Field label={t("local.csvDefaultKind")}>
              <Select size="sm" value={defaultKind} onChange={(event) => setDefaultKind(event.target.value as LocalAnalysisEventKind)}>
                {LOCAL_ANALYSIS_EVENT_KINDS.map((kind) => (
                  <option value={kind} key={kind}>{LOCAL_ANALYSIS_KIND_LABELS[kind]}</option>
                ))}
              </Select>
            </Field>
          </div>

          <div className="local-analysis-csv-preview" role="region" aria-label={t("local.csvPreview")} tabIndex={0}>
            <table>
              <thead><tr>{loaded.document.headers.map((header) => <th key={header}>{header}</th>)}</tr></thead>
              <tbody>{loaded.document.preview.map((row) => (
                <tr key={row.rowNumber}>{loaded.document.headers.map((header, index) => <td key={header}>{row.cells[index] ?? ""}</td>)}</tr>
              ))}</tbody>
            </table>
          </div>
          {mapping.symbol !== null && (
            <p className="local-analysis-csv-hint" data-testid="local-analysis-csv-symbol-hint">
              {t("local.csvSymbolHint", { symbol: manifest.symbol })}
            </p>
          )}
          <p className="local-analysis-csv-hint">{t("local.csvTzNote")}</p>
          <Button
            size="sm"
            variant="primary"
            className="local-analysis-csv-submit"
            disabled={busy || storageError !== null || mapping.time === null}
            onClick={() => { void importEvents(); }}
          >
            {busy ? t("local.csvValidating") : t("local.csvImportBtn")}
          </Button>
        </>
      )}

      {report !== null && (
        <InlineAlert
          tone={report.rejected.length > 0 ? "warning" : "success"}
          title={t("local.csvImported", { count: report.imported })}
        >
          <span>{t("local.csvSkipped", { skipped: report.skipped, rejected: report.rejected.length })}</span>
          {report.otherSymbols > 0 && <span> · {t("local.csvOtherSymbols", { count: report.otherSymbols })}</span>}
          {report.rejected.length > 0 && (
            <ul className="local-analysis-csv-rejected">{report.rejected.slice(0, 20).map((item) => (
              <li key={`${item.rowNumber}:${item.reason}`}>{t("local.csvRow", { row: item.rowNumber, reason: item.reason })}</li>
            ))}</ul>
          )}
        </InlineAlert>
      )}
    </Disclosure>
  );
}
