import { useEffect, useMemo, useRef, useState } from "react";
import { Button, Disclosure, Field, FileDrop, InlineAlert, Input, SegmentedControl, Select, Textarea } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import {
  cancelParquetBatchJob,
  createParquetBatch,
  discardParquetBatch,
  getParquetBatchJob,
  LocalDataApiError,
  scanParquetBatch,
  startParquetBatchImport,
  uploadParquetBatchFile,
} from "../local-data/localDataApi.js";
import {
  LOCAL_PARQUET_COLUMN_ROLES,
  type LocalParquetBatchJob,
  type LocalParquetBatchScan,
  type LocalParquetColumns,
} from "../local-data/localDataTypes.js";
import { CN_A_SHARE_CALENDAR_ID, findLocalImportCalendar, LOCAL_IMPORT_CALENDARS, localCalendarLabel } from "../local-data/localTradingCalendars.js";
import { formatResearchRows, researchLibraryErrorMessage, waitResearchMs } from "./researchDataFormat.js";
import {
  batchPollFailedBriefly,
  batchTimeSpan,
  DEFAULT_PARQUET_BATCH_DRAFT,
  formatBatchBytes,
  keepParquetBatch,
  keptParquetBatch,
  matchBatchSymbols,
  parquetBatchFiles,
  type KeptParquetBatch,
  type ParquetBatchDraft,
  type ParquetBatchFile,
} from "./researchParquetBatchModel.js";

type Busy = "uploading" | "scanning" | "importing" | null;
const REQUIRED_ROLES = new Set(["symbol", "time", "open", "high", "low", "close"]);
const BROWSE_ROWS = 100;

function finished(job: LocalParquetBatchJob): boolean {
  return job.status !== "queued" && job.status !== "running";
}

/**
 * ADR-DATA-002 D2j: import a long Parquet table, one dataset per symbol. Files upload into a staged batch,
 * a scan lists the symbols, and an import job brings in the chosen ones. The batch, the options and a running
 * job outlive the form (see keptParquetBatch), so closing the drawer does not throw an upload away.
 */
export function ResearchParquetBatchForm({ onImported }: { onImported(): Promise<unknown> }) {
  useLocale();
  const [initial] = useState(keptParquetBatch);
  const [files, setFiles] = useState<ParquetBatchFile[]>([]);
  const [batchId, setBatchId] = useState<string | null>(initial?.batchId ?? null);
  const [stagedFiles, setStagedFiles] = useState({ count: initial?.files ?? 0, bytes: initial?.bytes ?? 0 });
  const [scan, setScan] = useState<LocalParquetBatchScan | null>(null);
  const [columns, setColumns] = useState<LocalParquetColumns | null>(initial?.columns ?? null);
  const [draft, setDraft] = useState<ParquetBatchDraft>(initial?.draft ?? DEFAULT_PARQUET_BATCH_DRAFT);
  const [busy, setBusy] = useState<Busy>(initial !== null ? "scanning" : null);
  const [uploaded, setUploaded] = useState({ current: 0, fraction: 0 });
  const [job, setJob] = useState<LocalParquetBatchJob | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [browse, setBrowse] = useState("");
  const abortRef = useRef<AbortController | null>(null);
  const folderRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);
  // An import outlives many renders; it reports to the page's latest callback, not the one it started with.
  const onImportedRef = useRef(onImported);
  useEffect(() => { onImportedRef.current = onImported; }, [onImported]);

  // The page-level holder is the one record of the batch, shared with any form mounted after this one.
  const keep = (next: KeptParquetBatch | null) => keepParquetBatch(next);
  /** Changes the kept batch only while it is still `forBatch`, so a late reply cannot touch a newer batch. */
  const update = (forBatch: string | null, patch: Partial<KeptParquetBatch>) => {
    const current = keptParquetBatch();
    if (current !== null && current.batchId === forBatch) keepParquetBatch({ ...current, ...patch });
  };

  const watch = async (start: LocalParquetBatchJob, forBatch: string) => {
    let current = start;
    setJob(current);
    // A closed form keeps watching, so the page still refreshes its library (and the revision it shows) when
    // the job ends; a form opened meanwhile watches too, and only the first to see the end reports it.
    while (!finished(current)) {
      await waitResearchMs(500);
      try {
        current = await getParquetBatchJob(current.job_id);
      } catch (reason) {
        // The job runs on in the backend, so a dropped request only delays the next look at it.
        if (!batchPollFailedBriefly(reason)) throw reason;
        await waitResearchMs(1_500);
        continue;
      }
      setJob(current);
    }
    if (current.status === "failed") setError(current.error?.message ?? t("local.importFailed"));
    const kept = keptParquetBatch();
    if (kept?.batchId === forBatch && !kept.reported) {
      // Marked only once it worked, so a form opened later repeats a refresh that failed.
      await onImportedRef.current();
      update(forBatch, { reported: true });
    }
  };

  useEffect(() => {
    mountedRef.current = true;
    const resumed = initial;
    if (resumed !== null) {
      void (async () => {
        try {
          // An import an earlier form was still starting is joined once the backend answers.
          const pending = resumed.starting === null ? null : await resumed.starting;
          const jobId = pending?.job_id ?? keptParquetBatch()?.jobId ?? null;
          // A running job holds the batch, so it is watched before the batch is scanned again.
          const found = jobId === null ? null : await getParquetBatchJob(jobId).catch((reason: unknown) => {
            // A job the backend no longer lists leaves the batch as it was.
            if (reason instanceof LocalDataApiError && reason.code === "job_not_found") return null;
            throw reason;
          });
          if (!mountedRef.current) return;
          if (found === null) {
            if (jobId !== null) update(resumed.batchId, { jobId: null, reported: true });
          } else {
            // A job that finished while the form was closed still refreshes the library once.
            if (!finished(found)) setBusy("importing");
            await watch(found, resumed.batchId);
            if (!mountedRef.current) return;
            setBusy("scanning");
          }
          let scanned: LocalParquetBatchScan;
          try {
            scanned = await scanParquetBatch(resumed.batchId, resumed.columns ?? undefined);
          } catch (reason) {
            if (resumed.columns === null || (reason instanceof LocalDataApiError && reason.code === "batch_not_found")) throw reason;
            // A saved column choice that no longer scans still leaves the columns to correct.
            scanned = await scanParquetBatch(resumed.batchId);
            setError(researchLibraryErrorMessage(reason));
          }
          if (!mountedRef.current) return;
          setScan(scanned);
          setColumns(resumed.columns ?? scanned.mapping);
        } catch (reason) {
          if (!mountedRef.current) return;
          // An expired batch is gone from the backend; the form starts over.
          if (reason instanceof LocalDataApiError && reason.code === "batch_not_found") {
            keep(null);
            setBatchId(null);
            setColumns(null);
            setStagedFiles({ count: 0, bytes: 0 });
          } else {
            setError(researchLibraryErrorMessage(reason));
          }
        } finally {
          if (mountedRef.current) setBusy(null);
        }
      })();
    }
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
    // Runs once per form; later changes go through keep() and update().
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const set = (patch: Partial<ParquetBatchDraft>) => {
    const next = { ...draft, ...patch };
    setDraft(next);
    update(batchId, { draft: next });
  };
  const choose = (role: keyof LocalParquetColumns, column: string | null) => {
    if (columns === null) return;
    const next = { ...columns, [role]: column };
    setColumns(next);
    update(batchId, { columns: next });
  };

  const calendar = findLocalImportCalendar(draft.calendarId);
  const interval = calendar?.interval ?? draft.interval;
  const timezone = calendar?.timezone ?? draft.timezone;
  const symbols = scan?.symbols ?? null;
  const span = useMemo(() => (symbols ? batchTimeSpan(symbols) : null), [symbols]);
  const browsed = useMemo(() => {
    if (symbols === null) return null;
    const filter = browse.trim().toUpperCase();
    const matches = filter ? symbols.filter((item) => item.symbol.toUpperCase().includes(filter)) : symbols;
    return { shown: matches.slice(0, BROWSE_ROWS), more: Math.max(0, matches.length - BROWSE_ROWS) };
  }, [symbols, browse]);
  const listed = useMemo(
    () => (symbols && draft.mode === "list" ? matchBatchSymbols(draft.symbolText, symbols) : null),
    [symbols, draft.mode, draft.symbolText],
  );
  const totalBytes = files.reduce((sum, item) => sum + item.file.size, 0);
  const columnsReady = columns !== null && [...REQUIRED_ROLES].every((role) => columns[role as keyof LocalParquetColumns]);
  const scannedWith = scan?.mapping;
  const rescanNeeded = columns !== null && scannedWith !== undefined
    && (columns.symbol !== scannedWith.symbol || columns.time !== scannedWith.time);
  const importCount = draft.mode === "all" ? symbols?.length ?? 0 : listed?.symbols.length ?? 0;
  const summary = job?.batch ?? null;

  const discard = () => {
    const current = keptParquetBatch()?.batchId ?? batchId;
    keep(null);
    setBatchId(null); setScan(null); setColumns(null); setJob(null); setStagedFiles({ count: 0, bytes: 0 });
    if (current !== null) void discardParquetBatch(current).catch(() => undefined);
  };

  const pick = (chosen: File[]) => {
    if (busy !== null) return;
    discard();
    const picked = parquetBatchFiles(chosen);
    setFiles(picked);
    setError(picked.length === 0 ? t("local.batch.noParquet") : null);
  };

  const uploadAndScan = async () => {
    setError(null);
    setBusy("uploading");
    setUploaded({ current: 1, fraction: 0 });
    const controller = new AbortController();
    abortRef.current = controller;
    let created: string | null = null;
    let staged = false;
    try {
      created = (await createParquetBatch()).batch_id;
      setBatchId(created);
      let sent = 0;
      for (const [index, item] of files.entries()) {
        await uploadParquetBatchFile(created, item.file, item.name, {
          signal: controller.signal,
          onUploadProgress: (fraction) => setUploaded({
            current: index + 1, fraction: totalBytes > 0 ? (sent + fraction * item.file.size) / totalBytes : 0,
          }),
        });
        sent += item.file.size;
        setUploaded({ current: Math.min(index + 2, files.length), fraction: totalBytes > 0 ? sent / totalBytes : 1 });
      }
      // Every file has arrived, so from here the batch is kept even if the form closes or the scan fails.
      staged = true;
      setStagedFiles({ count: files.length, bytes: totalBytes });
      keep({
        batchId: created, files: files.length, bytes: totalBytes, columns: null, draft, jobId: null, reported: true,
        starting: null,
      });
      setBusy("scanning");
      const scanned = await scanParquetBatch(created, undefined, controller.signal);
      setScan(scanned);
      setColumns(scanned.mapping);
      update(created, { columns: scanned.mapping });
    } catch (reason) {
      // A batch that never finished uploading cannot be resumed, so it goes.
      if (created !== null && !staged) {
        setBatchId(null);
        void discardParquetBatch(created).catch(() => undefined);
      }
      if (!(reason instanceof DOMException && reason.name === "AbortError")) setError(researchLibraryErrorMessage(reason));
    } finally {
      abortRef.current = null;
      if (mountedRef.current) setBusy(null);
    }
  };

  const rescan = async () => {
    if (batchId === null) return;
    setError(null);
    setBusy("scanning");
    try {
      // The user's column choices stand; the scan only lists the symbols for the chosen symbol and time columns.
      const scanned = await scanParquetBatch(batchId, columns ?? undefined);
      setScan(scanned);
      if (columns === null) {
        setColumns(scanned.mapping);
        update(batchId, { columns: scanned.mapping });
      }
    } catch (reason) {
      setError(researchLibraryErrorMessage(reason));
    } finally {
      setBusy(null);
    }
  };

  const startImport = async () => {
    if (batchId === null || columns === null) return;
    setError(null);
    setBusy("importing");
    setJob(null);
    const forBatch = batchId;
    try {
      const request = startParquetBatchImport(batchId, {
        columns,
        symbols: draft.mode === "all" ? null : listed?.symbols ?? [],
        ...(draft.startDate ? { start_date: draft.startDate } : {}),
        ...(draft.endDate ? { end_date: draft.endDate } : {}),
        interval,
        timezone,
        timestamp_unit: draft.timestampUnit,
        ...(calendar !== null ? { calendar_id: calendar.id } : {}),
        ...(draft.quoteAsset.trim() ? { quote_asset: draft.quoteAsset.trim() } : {}),
      });
      // A form mounted while the backend checks the request joins the same job.
      // The previous import's result goes, so it cannot show again if this one is refused.
      update(forBatch, { starting: request.catch(() => null), jobId: null, reported: true });
      const started = await request;
      update(forBatch, { jobId: started.job_id, reported: false, starting: null });
      await watch(started, forBatch);
    } catch (reason) {
      update(forBatch, { starting: null });
      setError(researchLibraryErrorMessage(reason));
    } finally {
      if (mountedRef.current) setBusy(null);
    }
  };

  const cancel = () => {
    if (busy === "importing" && job !== null) {
      void cancelParquetBatchJob(job.job_id).then(setJob).catch((reason: unknown) => setError(researchLibraryErrorMessage(reason)));
    } else {
      abortRef.current?.abort();
    }
  };

  const fileLabel = files.length > 0
    ? t("local.batch.selected", { count: files.length, size: formatBatchBytes(totalBytes) })
    : stagedFiles.count > 0
      ? t("local.batch.selected", { count: stagedFiles.count, size: formatBatchBytes(stagedFiles.bytes) })
      : t("local.batch.pickFiles");

  return (
    <section className="research-import-form" data-testid="research-parquet-batch-form">
      <header className="research-import-head">
        <h3>{t("local.batch.title")}</h3>
        <p>{t("local.batch.hint")}</p>
      </header>
      <FileDrop compact multiple disabled={busy !== null} label={fileLabel} hint=".parquet" accept=".parquet" onFiles={pick} />
      <input
        type="file"
        multiple
        hidden
        data-testid="research-parquet-batch-folder"
        ref={(node) => { folderRef.current = node; node?.setAttribute("webkitdirectory", ""); }}
        onChange={(event) => { pick(event.target.files ? [...event.target.files] : []); event.target.value = ""; }}
      />
      <Button size="sm" disabled={busy !== null} onClick={() => folderRef.current?.click()}>{t("local.batch.pickFolder")}</Button>
      {files.length > 0 && batchId === null && (
        <Button variant="primary" disabled={busy !== null} onClick={() => { void uploadAndScan(); }}>
          {t("local.batch.upload")}
        </Button>
      )}
      {busy === "uploading" && (
        <div className="local-import-progress" role="status">
          <div><span>{t("local.batch.uploading", { current: uploaded.current, count: files.length })}</span><b>{Math.round(uploaded.fraction * 100)}%</b></div>
          <progress value={uploaded.fraction} />
          <Button size="sm" variant="ghost" onClick={cancel}>{t("local.cancelImport")}</Button>
        </div>
      )}
      {busy === "scanning" && <p className="research-import-note" role="status">{t("local.batch.scanning")}</p>}
      {error && <InlineAlert tone="danger">{error}</InlineAlert>}

      {scan !== null && columns !== null && (
        <>
          <p className="research-import-note" data-testid="research-parquet-batch-scan">
            {symbols !== null && span !== null
              ? t("local.batch.scanned", { symbols: formatResearchRows(symbols.length), rows: formatResearchRows(scan.rows ?? 0), first: span.first ?? "—", last: span.last ?? "—" })
              : t("local.batch.chooseColumns")}
            {scan.rows_without_symbol ? ` ${t("local.batch.noSymbol", { count: formatResearchRows(scan.rows_without_symbol) })}` : ""}
          </p>
          {scan.mapping_error && symbols === null && <InlineAlert tone="warning">{scan.mapping_error}</InlineAlert>}
          <div className="research-import-grid">
            {LOCAL_PARQUET_COLUMN_ROLES.map((role) => (
              <Field key={role} label={role} required={REQUIRED_ROLES.has(role)}>
                <Select size="sm" value={columns[role] ?? ""} disabled={busy !== null}
                  onChange={(event) => choose(role, event.target.value || null)}>
                  <option value="">—</option>
                  {scan.columns.map((column) => <option key={column.name} value={column.name}>{column.name} · {column.type}</option>)}
                </Select>
              </Field>
            ))}
          </div>
          {rescanNeeded && (
            <Button size="sm" disabled={busy !== null || !columns.symbol || !columns.time} onClick={() => { void rescan(); }}>
              {t("local.batch.rescan")}
            </Button>
          )}
          {symbols !== null && !rescanNeeded && (
            <>
              {browsed !== null && (
                <Disclosure summary={t("local.batch.browse")}>
                  <Input size="sm" value={browse} placeholder={t("local.batch.browseFilter")} aria-label={t("local.batch.browseFilter")}
                    data-testid="research-parquet-batch-browse" onChange={(event) => setBrowse(event.target.value)} />
                  <ul className="local-analysis-csv-rejected" data-testid="research-parquet-batch-browse-list">
                    {browsed.shown.map((item) => (
                      <li key={item.symbol}>
                        {item.symbol} · {t("local.rows", { count: formatResearchRows(item.rows) })}
                        {item.first && item.last ? ` · ${item.first} – ${item.last}` : ""}
                      </li>
                    ))}
                  </ul>
                  {browsed.more > 0 && <p className="research-import-note">{t("local.batch.browseMore", { count: formatResearchRows(browsed.more) })}</p>}
                </Disclosure>
              )}
              <Field label={t("local.batch.symbols")}>
                <SegmentedControl
                  label={t("local.batch.symbols")}
                  size="sm"
                  value={draft.mode}
                  onChange={(mode) => set({ mode })}
                  options={[
                    { value: "all", label: t("local.batch.allSymbols", { count: formatResearchRows(symbols.length) }) },
                    { value: "list", label: t("local.batch.listSymbols") },
                  ]}
                />
              </Field>
              {draft.mode === "list" && (
                <Field label={t("local.batch.listSymbols")}>
                  <Textarea rows={3} value={draft.symbolText} placeholder={t("local.batch.listPlaceholder")}
                    data-testid="research-parquet-batch-symbols"
                    onChange={(event) => set({ symbolText: event.target.value })} />
                </Field>
              )}
              {listed !== null && draft.symbolText.trim() && (
                <p className="research-import-note">
                  {t("local.batch.listMatched", { matched: listed.symbols.length })}
                  {listed.unknown.length > 0 && ` ${t("local.batch.listUnknown", { list: listed.unknown.slice(0, 10).join(", ") })}`}
                </p>
              )}
              <div className="research-import-grid">
                <Field label={t("local.calendar")}>
                  <Select size="sm" value={draft.calendarId} data-testid="research-parquet-batch-calendar" onChange={(event) => set({
                    calendarId: event.target.value,
                    ...(event.target.value === CN_A_SHARE_CALENDAR_ID && !draft.quoteAsset.trim() ? { quoteAsset: "CNY" } : {}),
                  })}>
                    <option value="">{t("local.calendar.none")}</option>
                    {LOCAL_IMPORT_CALENDARS.map((item) => <option key={item.id} value={item.id}>{localCalendarLabel(item.id)}</option>)}
                  </Select>
                </Field>
                <Field label={t("local.quoteAsset")}>
                  <Input size="sm" value={draft.quoteAsset} maxLength={32} onChange={(event) => set({ quoteAsset: event.target.value })} />
                </Field>
                <Field label={t("local.interval")} required>
                  <Input size="sm" value={interval} disabled={calendar !== null} onChange={(event) => set({ interval: event.target.value })} />
                </Field>
                <Field label={t("local.timezone")} required>
                  <Input size="sm" value={timezone} disabled={calendar !== null} onChange={(event) => set({ timezone: event.target.value })} />
                </Field>
                <Field label={t("local.timeFormat")}>
                  <Select size="sm" value={draft.timestampUnit}
                    onChange={(event) => set({ timestampUnit: event.target.value as ParquetBatchDraft["timestampUnit"] })}>
                    <option value="auto">{t("local.autoDetect")}</option>
                    <option value="s">{t("local.unixS")}</option>
                    <option value="ms">{t("local.unixMs")}</option>
                    <option value="iso">{t("local.iso")}</option>
                  </Select>
                </Field>
                <Field label={t("local.batch.from")}>
                  <Input size="sm" type="date" value={draft.startDate} data-testid="research-parquet-batch-from"
                    onChange={(event) => set({ startDate: event.target.value })} />
                </Field>
                <Field label={t("local.batch.to")}>
                  <Input size="sm" type="date" value={draft.endDate} onChange={(event) => set({ endDate: event.target.value })} />
                </Field>
              </div>
              <p className="research-import-note">{t("local.batch.optionsHint")}</p>
              <Button variant="primary" data-testid="research-parquet-batch-import"
                disabled={busy !== null || !columnsReady || importCount === 0}
                onClick={() => { void startImport(); }}>
                {t("local.batch.importBtn", { count: formatResearchRows(importCount) })}
              </Button>
            </>
          )}
        </>
      )}

      {job !== null && (summary !== null || !finished(job)) && (
        <div className="local-import-progress" role="status" data-testid="research-parquet-batch-progress">
          <div>
            {/* A queued job, or one still listing its symbols, has no summary yet but can be cancelled. */}
            <span>{t("local.batch.progress", {
              done: formatResearchRows(summary?.processed ?? 0), count: summary ? formatResearchRows(summary.symbols) : "…",
            })}</span>
            {summary && <b>{t("local.rows", { count: formatResearchRows(summary.rows) })}</b>}
          </div>
          {summary && summary.symbols > 0 ? <progress value={summary.processed / summary.symbols} /> : <progress />}
          {busy === "importing" && <Button size="sm" variant="ghost" onClick={cancel}>{t("local.cancelImport")}</Button>}
        </div>
      )}
      {summary !== null && job !== null && finished(job) && (
        <InlineAlert tone={summary.failed > 0 || summary.cancelled ? "warning" : "success"}
          title={summary.cancelled ? t("local.batch.cancelled", { count: formatResearchRows(summary.processed) }) : undefined}>
          <span data-testid="research-parquet-batch-result">{t("local.batch.result", {
            created: summary.created, revised: summary.revised, unchanged: summary.unchanged, empty: summary.empty, failed: summary.failed,
          })}</span>
          {summary.failures.length > 0 && (
            <Disclosure summary={t("local.batch.failures", { count: summary.failed })}>
              <ul className="local-analysis-csv-rejected" data-testid="research-parquet-batch-failures">
                {summary.failures.map((failure) => <li key={failure.symbol}>{failure.symbol}: {failure.message}</li>)}
              </ul>
              {summary.failed > summary.failures.length && (
                <p className="research-import-note">{t("local.batch.failuresTruncated", { shown: summary.failures.length })}</p>
              )}
            </Disclosure>
          )}
        </InlineAlert>
      )}
      {batchId !== null && busy === null && scan === null && (
        <Button size="sm" onClick={() => { void rescan(); }}>{t("local.batch.rescan")}</Button>
      )}
      {batchId !== null && busy === null && (
        <p className="research-import-note">
          {t("local.batch.kept")}{" "}
          <Button size="sm" variant="ghost" onClick={() => { discard(); setFiles([]); }}>{t("local.batch.discard")}</Button>
        </p>
      )}
    </section>
  );
}
