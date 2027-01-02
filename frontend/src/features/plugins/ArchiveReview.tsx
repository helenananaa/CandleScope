import { useState } from "react";
import { ReadDecision } from "./ReadDecision.js";
import { Badge, Button, Field, Input } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { extensionError, extensionMessage, type SeriesEntry } from "./extensionCatalog.js";
import type { EventSource } from "./presentationCatalog.js";
import { unifiedManagementRequest } from "./pluginPlatformApi.js";

export function ArchiveReview({ source, time }: { source: SeriesEntry | EventSource; time(ms: number): string }) {
  const locale = useLocale();
  const [digest, setDigest] = useState("");
  const [busy, setBusy] = useState(false);
  const [remember, setRemember] = useState(false);
  const [error, setError] = useState("");
  const a = source.archive;
  if (!a) return null;
  if (a.sharedFrom) return <div className="extension-history">
    {t("unified.history.title")} · <bdi>{a.sharedFrom}</bdi> · {t(a.approved ? "unified.history.ready" : "unified.history.required")}
  </div>;
  const matches = digest.trim().toLowerCase() === a.sha256;
  return <details className="extension-history">
    <summary>{t("unified.history.title")} · {a.assets.map(entry => entry.asset).join(", ")}
      {a.approved && <Badge>{t("unified.history.ready")}</Badge>}</summary>
    <div className="extension-series">
      {a.assets.map(entry => <div key={entry.asset} className="extension-series extension-ledger">
        <strong>{entry.asset} · {entry.authority}</strong>
        <small>{time(entry.startMs)} – {time(entry.throughMs)}</small>
        <small>{t(entry.basis === "publication" ? "unified.history.publication" : "unified.history.observation")}
          {" · "}{t("unified.history.scope", { count: entry.count })}</small>
        <code className="extension-detail" dir="ltr">{entry.firstEvidence} … {entry.lastEvidence}</code>
      </div>)}
      {!a.approved && <Field label={t("unified.history.check")} hint={"SHA-256 · " + a.sha256.slice(0, 8) + "…" + a.sha256.slice(-8)}>
        <Input dir="ltr" value={digest} autoComplete="off" spellCheck={false} disabled={busy}
          onChange={event => setDigest(event.target.value)} />
      </Field>}
      {a.remembered && <small>{t("unified.consent.remember")}</small>}
      {!a.approved && a.remembered === false && <ReadDecision remember={remember} setRemember={setRemember} disabled={busy} />}
      <div className="extension-history-action">
        <Button size="sm" disabled={busy || (!a.approved && !matches)} onClick={() => {
          setBusy(true);
          setError("");
          void unifiedManagementRequest("/extensions/history", {
            pluginId: source.pluginId, id: source.id, instanceId: source.instanceId,
            sha256: a.approved ? a.sha256 : digest.trim().toLowerCase(), approved: !a.approved,
            ...(!a.approved && remember && a.remembered === false ? { remember: true } : {}),
          }).then(() => { setDigest(""); setRemember(false); }, reason => {
            setError(extensionMessage(extensionError(reason), source.configuration.title, locale));
          }).finally(() => setBusy(false));
        }}>{t(a.approved ? "unified.history.revoke" : remember ? "unified.consent.remember" : "unified.history.accept")}</Button>
      </div>
      {error && <small role="alert">{error}</small>}
    </div>
  </details>;
}
