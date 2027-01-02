import { useState } from "react";
import { Button, Field, InlineAlert, Select, Textarea } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { marketSignals, releaseForMarket, useExtensionCatalog } from "../plugins/extensionCatalog.js";
import type { importedResearchRunSource } from "./importedDatasetSource.js";

export function ResearchReleaseInput({ symbol, busy, source, onRun }: {
  symbol: string; busy: boolean; source: ReturnType<typeof importedResearchRunSource> | null;
  onRun(snapshotId: string, expression: string): void;
}) {
  useLocale();
  const catalog = useExtensionCatalog(true);
  const [snapshotId, setSnapshotId] = useState("");
  const [expression, setExpression] = useState("");
  const market = { exchange: "local", marketType: "spot", symbol };
  const eligible = marketSignals(catalog.items, market, "backtest");
  const archived = eligible.flatMap(item => catalog.items.flatMap(provider => {
    const resolved = provider.kind === "series-provider/1" ? releaseForMarket(item, provider, market) : null;
    return resolved ? [{ item, ...resolved }] : [];
  }));
  const signals = [...archived, ...eligible.flatMap(item => item.candleSnapshot
    ? [{ item, pin: { snapshotId: item.candleSnapshot }, ledger: undefined }] : [])];
  const selected = signals.find(choice => choice.pin.snapshotId === snapshotId);
  const archive = selected?.ledger;
  const input = selected?.item.configuration.input;
  const window = input?.type === "candles" ? input.window : undefined;
  const anchor = window?.version === 2 ? window.anchorMs : undefined;
  const covered = !!source && (anchor === undefined || anchor === source.startTimeMs) && (!!selected?.item.candleSnapshot ||
    (!!archive && source.startTimeMs >= archive.startMs && source.endTimeMs - 1 <= archive.throughMs));
  if (catalog.state === "loading") return <p className="research-empty">{t("indicator.loading")}</p>;
  if (!signals.length) return <InlineAlert>{t("unified.history.required")} · {symbol}</InlineAlert>;
  return <>
    <Field label={t("indicator.title")}>
      <Select size="sm" value={selected ? snapshotId : ""} disabled={busy} onChange={e => setSnapshotId(e.target.value)}>
        <option value="" disabled>{symbol} · {source?.interval}</option>
        {signals.map(({ item, pin }) => <option key={pin.snapshotId} value={pin.snapshotId}>
          {item.configuration.title} · {item.pluginId}
        </option>)}
      </Select>
    </Field>
    {input?.type === "candles" && window && <p className="research-panel-copy">
      <bdi>{input.field} · {window.version === 1 ? window.operation + " × " + window.length
        : "ƒ (" + window.steps.length + ") · " + window.warmup + " / " + window.length}</bdi>
      {anchor !== undefined && <bdi> · {new Date(anchor).toISOString()}</bdi>}
      <br /><code dir="ltr" title={snapshotId}>{snapshotId.slice(0, 23)}…</code>
    </p>}
    {archive && <p className="research-panel-copy">
      {archive.authority}<br />
      <span dir="ltr">{new Date(archive.startMs).toISOString().slice(0, 16).replace("T", " ")}
        {" – "}{new Date(archive.throughMs).toISOString().slice(0, 16).replace("T", " ")} UTC</span>
      <br /><code dir="ltr" title={snapshotId}>{snapshotId.slice(0, 23)}…</code>
    </p>}
    {selected && !covered && <InlineAlert>{t("unified.history.coverage")}</InlineAlert>}
    <Field label={t("ux.parameters")} hint={t("unified.history.score", { variable: "signal" })}>
      <Textarea className="research-json-editor" rows={2} spellCheck={false} value={expression}
        disabled={busy} placeholder={t("unified.history.example", { formula: "signal - 55" })}
        maxLength={2000} onChange={e => setExpression(e.target.value)} />
    </Field>
    <Button size="sm" variant="primary" disabled={busy || !selected || !covered || !expression.trim()}
      onClick={() => onRun(snapshotId, expression.trim())}>{t("chartTester.run")}</Button>
  </>;
}
