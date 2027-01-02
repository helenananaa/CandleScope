import { useState } from "react";
import { Badge, Button, InlineAlert } from "../../components/ui/index.js";
import { t, getDateTimeLocale } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { unifiedManagementRequest } from "../plugins/pluginPlatformApi.js";
import { downloadJson } from "./downloadJson.js";

type Entry = {
  id: string; runtime: string; isolated: boolean;
  calls: { completed: number; inFlight: number; limit: number; failed: number; lateResponses: number; cancelled: number;
    timeouts: number; lastFailure: string | null; lastFailureMs: number | null; lastMs: number | null; maxMs: number | null };
  resources: { peakMemoryBytes: number; diskBytes: number; cpuMs: number } | null;
};
type Report = {
  schema: "candlescope.plugin-diagnostics/1"; createdAtMs: number;
  host: { platform: string; architecture: string; contracts: { fingerprint: string; node?: { sha256: string } };
    runtimes: Record<string, { version?: string; binaryVerified?: boolean; source?: string; sandboxSupported?: boolean;
      reason?: string | null; sandboxMode?: string; limits: { memoryBytes: number; diskBytes: number } }> };
  mode: { safe: boolean; marketplace: boolean; publisherPreview: boolean; practice: boolean };
  plugins: { id: string; version: string; status: "ready" | "disabled" | "failed" | "checking" | "unavailable";
    activeLinks: number; subscriptions: number; entries: Entry[] }[];
};

const mb = (bytes: number) => (bytes / 1048576).toFixed(1);
const time = (value: number | null) => value === null ? "—" : value + " ms";

function Metrics({ entry, host }: { entry: Entry; host: Report["host"] }) {
  const { resources, calls } = entry;
  const language = getDateTimeLocale(useLocale());
  const limits = host.runtimes[entry.runtime]?.limits;
  const fields = [
    [t("unified.diag.calls"), calls.completed], [t("unified.diag.pending"), calls.inFlight + " / " + calls.limit],
    [t("unified.diag.failed"), calls.failed], [t("preparation.cancelled"), calls.cancelled],
    [t("search.sourceStatus.timeout"), calls.timeouts], [t("unified.diag.late"), calls.lateResponses],
    [t("unified.diag.latency"), time(calls.lastMs) + " / " + time(calls.maxMs)],
  ];
  if (entry.isolated) fields.push(
    [t("unified.diag.cpu"), resources ? time(resources.cpuMs) : "—"],
    [t("unified.diag.memory"), resources ? mb(resources.peakMemoryBytes) +
      (limits ? " / " + mb(limits.memoryBytes) : "") + " MiB" : "—"],
    [t("unified.diag.disk"), resources ? mb(resources.diskBytes) + (limits ? " / " + mb(limits.diskBytes) : "") + " MiB" : "—"],
  );
  return <section data-sidecar-stats={entry.id}>
    <bdi>{entry.id} · {entry.runtime}</bdi>
    <dl>{fields.map(([label, value]) => <div key={label}><dt>{label}</dt><dd dir="ltr">{value}</dd></div>)}</dl>
    {calls.lastFailure && <Badge tone="warning">
      {calls.lastFailure} · {calls.lastFailureMs && new Date(calls.lastFailureMs).toLocaleString(language)}
    </Badge>}
    {entry.isolated && !resources && <small>{t("extensions.status.unavailable")}</small>}
  </section>;
}

const prepareNode = ["candlescope-plugin", "runtime-prepare", "./node.exe", "--user"].join(" ");

function PluginEnvironment({ host }: { host: Report["host"] }) {
  return <section className="extension-runtime-info">
    <strong>{t("plugin.runtime")}</strong>
    {(["python-module", "node-module"] as const).map(id => {
      const env = host.runtimes[id];
      if (!env?.version) return null;
      const node = id === "node-module";
      const supported = env.sandboxSupported && (!node || env.binaryVerified);
      return <div key={id} data-extension-runtime={id}>
        <bdi>{node ? "Node.js" : "Python"} {env.version}</bdi>{" "}
        <Badge>{t(supported ? "plugin.available" : "plugin.unavailable")}</Badge>
        {node && !supported && <p>{t("unified.scan.node", { runtime: "Node.js " + env.version, platform: "Windows x64" })}</p>}
        {node && env.sandboxSupported && !supported && env.source !== "explicit" && env.source !== "bundled" &&
          <p>{t("unified.diag.prepare")} <code className="extension-detail" dir="ltr">{prepareNode}</code></p>}
        <details><summary>{t("plugin.techDetails")}</summary>
          <code className="extension-detail" dir="ltr">{[env.source, env.sandboxMode, env.reason,
            node && host.contracts.node?.sha256].filter(Boolean).join(" · ")}</code>
        </details>
      </div>;
    })}
  </section>;
}

export function PluginDiagnostics() {
  const [data, setData] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const language = getDateTimeLocale(useLocale());
  async function load() {
    setBusy(true);
    setFailed(false);
    try {
      const result = await unifiedManagementRequest("/diagnostics", {}) as Report;
      if (result.schema !== "candlescope.plugin-diagnostics/1") throw Error("Unsupported format");
      setData(result);
    } catch {
      setData(undefined);
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }
  const status = { ready: t("plugin.available"), disabled: t("pc.disabled"), checking: t("status.loading"),
    failed: t("extensions.status.failed"), unavailable: t("extensions.status.unavailable") };
  return <details className="extension-history extension-inspection" data-plugin-diagnostics=""
    onToggle={e => { if (e.currentTarget.open && !busy) void load(); }}>
    <summary>{t("unified.diag.title")}</summary>
    <p>{t("unified.diag.info")}</p>
    <div className="extension-actions" aria-busy={busy}>
      <Button size="sm" disabled={busy} onClick={() => void load()}>{t(busy ? "settings.diag.refreshing" : "settings.diag.refresh")}</Button>
      <Button size="sm" disabled={busy || !data} data-export-diagnostics=""
        onClick={() => data && downloadJson("candlescope-plugin-diagnostics.json", data)}>{t("settings.support.export")}</Button>
      {data && !busy && <time dateTime={new Date(data.createdAtMs).toISOString()}>{new Date(data.createdAtMs).toLocaleString(language)}</time>}
    </div>
    {failed && <InlineAlert tone="warning">{status.unavailable}</InlineAlert>}
    {data && !busy && <>
      <p><bdi>{data.host.platform} · {data.host.architecture}</bdi> · {t("plugin.marketplace")} {t(data.mode.marketplace ? "common.on" : "common.off")}
        {data.mode.publisherPreview && <> · {t("unified.local.title")}</>}
        {data.mode.practice && <> · {t("unified.practice.title")}</>}</p>
      <details><summary>{t("plugin.techDetails")}</summary>
        <code className="extension-detail">{data.host.contracts.fingerprint}</code>
      </details>
      <PluginEnvironment host={data.host} />
      {data.plugins.map(row => <article key={row.id} className="extension-item" data-runtime-plugin={row.id}>
        <header><strong><bdi>{row.id} · {row.version}</bdi></strong><Badge>{status[row.status]}</Badge></header>
        {(row.subscriptions > 0 || row.activeLinks > 0) && <small>
          {t("unified.service.active")} {row.activeLinks} · {t("unified.method.subscription")} {row.subscriptions}
        </small>}
        {row.entries.map(entry => <Metrics key={entry.id} entry={entry} host={data.host} />)}
      </article>)}
    </>}
  </details>;
}
