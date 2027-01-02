import { useLayoutEffect, useRef, useState } from "react";
import { Badge, Button, Dialog, Field, InlineAlert, Input, SegmentedControl, Select } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { ArchiveReview } from "./ArchiveReview.js";
import { extensionError, extensionMessage, useExtensionCatalog } from "./extensionCatalog.js";
import { unifiedManagementRequest } from "./pluginPlatformApi.js";
import { activationKey, parseScan, parseUtc, screenKey, symbols, utcInput,
  type Comparison, type ScanQuery, type ScanReport, type Screen } from "./scanModel.js";
import { defaults, loadDraft, rememberDraft, type ScanDraft } from "./scanPreferences.js";
import { ScanResults } from "./ScanResults.js";

function ScanRun({ screen, draft }: { screen: Screen; draft: ScanDraft }) {
  const locale = useLocale();
  const request = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState<ScanReport | null>(null);
  const [error, setError] = useState("");
  const fromMs = parseUtc(draft.start);
  const throughMs = parseUtc(draft.end);
  const research = draft.mode === "research";
  const blocked = research && !screen.approvalId;
  const invalid = research && !(throughMs - fromMs >= 16);
  const threshold = Number(draft.threshold);
  const ready = !blocked && !invalid && draft.assets.length > 0 && !!draft.threshold.trim()
    && Math.abs(threshold) <= Number.MAX_SAFE_INTEGER;
  useLayoutEffect(() => () => { request.current?.abort(); }, []);

  function cancel() {
    request.current?.abort();
    request.current = null;
    setBusy(false);
  }

  async function run() {
    if (!ready || request.current) return;
    if (research && throughMs > Date.now()) {
      setError("INVALID_RANGE");
      return;
    }
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    setReport(null);
    const body: ScanQuery = {
      pluginId: screen.pluginId, id: screen.id, instanceId: screen.instanceId,
      credentialRevision: screen.credentialRevision, mode: draft.mode, assets: draft.assets,
      operator: draft.operator, threshold,
      ...(research ? { fromMs, throughMs, approvalId: screen.approvalId! } : {}),
    };
    const timeout = AbortSignal.timeout(27_000);
    try {
      const receipt = await unifiedManagementRequest("/extensions/scan", body, AbortSignal.any([timeout, controller.signal]));
      if (!controller.signal.aborted) {
        setReport(parseScan(receipt, screen, body));
        rememberDraft(screen, draft);
      }
    } catch (e) {
      if (!controller.signal.aborted) {
        setError(timeout.aborted ? "TIMEOUT" : e instanceof Error && e.message === "INVALID_DATA"
          ? "INVALID_DATA" : extensionError(e));
      }
    } finally {
      if (request.current === controller) {
        request.current = null;
        setBusy(false);
      }
    }
  }
  return <>
    <div className="scan-execute">
      <small>{t(research ? "unified.scan.evidence" : "unified.scan.quota")}</small>
      {busy ? <Button data-scan-cancel onClick={cancel}>{t("common.cancel")}</Button>
        : <Button variant="primary" disabled={!ready} data-scan-run onClick={() => void run()}>{t("unified.scan.run")}</Button>}
    </div>
    {busy && <small role="status">{t("status.loading")}</small>}
    {(invalid || error === "INVALID_RANGE") && <InlineAlert tone="danger">{t("unified.scan.range")}</InlineAlert>}
    {error && error !== "INVALID_RANGE" && <InlineAlert tone="danger">
      {extensionMessage(error, screen.pluginId, locale)}
    </InlineAlert>}
    {report && <ScanResults screen={screen} report={report} />}
  </>;
}

function ScanForm({ screen }: { screen: Screen }) {
  const [draft, setDraft] = useState(() => loadDraft(screen));
  const c = screen.configuration;
  const update = (part: Partial<ScanDraft>) => setDraft(v => ({ ...v, ...part }));
  function toggle(asset: string) {
    const selected = new Set(draft.assets);
    if (selected.has(asset)) selected.delete(asset);
    else selected.add(asset);
    update({ assets: c.assets.filter(a => selected.has(a)) });
  }
  return <>
    <div className="scan-toolrow">
      <SegmentedControl label={t("unified.scan.title")} value={draft.mode} onChange={mode => update({ mode })}
        options={c.modes.map(mode => ({ value: mode, label: t(mode === "live" ? "workbench.live" : "unified.scan.history") }))} />
      <div className="scan-rule">
        <bdi>{screen.plot.configuration.title}</bdi>
        <Select aria-label={t("settings.exchange.filter")} value={draft.operator} dir="ltr"
          onChange={e => update({ operator: e.target.value as Comparison })}>
          {Object.entries(symbols).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </Select>
        <Input type="number" step="any" aria-label={t("unified.scan.threshold")} value={draft.threshold}
          onChange={e => update({ threshold: e.target.value })} dir="ltr" />
        <bdi>{screen.unit}</bdi>
      </div>
    </div>
    <div className="scan-assets" role="group" aria-label={t("replay.wb.assets")}>
      {c.assets.map(asset => <Button key={asset} size="sm" data-scan-select={asset} aria-pressed={draft.assets.includes(asset)}
        onClick={() => toggle(asset)}><bdi>{asset}</bdi></Button>)}
      <Button size="sm" variant="ghost" onClick={() => update({ assets: c.assets })}>{t("trade.all")}</Button>
      <Button size="sm" variant="ghost" onClick={() => setDraft(defaults(screen))}>{t("workbench.reset")}</Button>
    </div>
    {draft.mode === "research" && <>
      <div className="scan-range">
        <Field label={t("replay.hub.start") + " · UTC"}>
          <Input type="datetime-local" value={draft.start} step="0.001" dir="ltr" data-scan-from
            onChange={e => update({ start: e.target.value })} />
        </Field>
        <Field label={t("replay.control.end") + " · UTC"}>
          <Input type="datetime-local" value={draft.end} step="0.001" dir="ltr" data-scan-until
            onChange={e => update({ end: e.target.value })} />
        </Field>
      </div>
      <ArchiveReview source={screen.series} time={ts => utcInput(ts).replace("T", " ") + " UTC"} />
    </>}
    {/* A new input, activation, approval or credential retires the entire old run. */}
    <ScanRun key={JSON.stringify([activationKey(screen), draft])} screen={screen} draft={draft} />
  </>;
}

export function ScanDialog({ initial, onClose }: { initial?: string; onClose: () => void }) {
  useLocale();
  const { scanners, state } = useExtensionCatalog(true);
  // Keep the choice through an empty/unavailable catalog as well as reordering.
  // Losing a source must not transfer a user's intention to another publisher.
  const [selected, setSelected] = useState(initial);
  if (selected === undefined && scanners[0]) setSelected(screenKey(scanners[0]));
  const current = scanners.find(s => screenKey(s) === selected);
  return <Dialog open onClose={onClose} title={t("unified.scan.title")} size="lg" className="indicator-scanner">
    <div className="scan-studio" data-scan-studio>
      {scanners.length > 0 && <div className="scan-source">
        <Select aria-label={t("research.drawer.title")} value={current ? screenKey(current) : ""}
          onChange={e => setSelected(e.target.value)}>
          {!current && <option value="" disabled>{t("unified.series.inactive")}</option>}
          {scanners.map(s => <option value={screenKey(s)} key={screenKey(s)}>{s.configuration.title} · {s.pluginId} · {s.identity.version}</option>)}
        </Select>
        {current && <Badge>{current.runtime === "python-module" ? "Python"
          : current.runtime === "node-module" ? "Node.js" : current.runtime}</Badge>}
      </div>}
      {current ? <ScanForm screen={current} key={screenKey(current) + ":" + current.instanceId} />
        : <InlineAlert>{t(state === "loading" ? "status.loading" : state !== "ready" ? "plugin.unavailable"
          : selected ? "unified.series.inactive" : "unified.scan.empty")}</InlineAlert>}
    </div>
  </Dialog>;
}
