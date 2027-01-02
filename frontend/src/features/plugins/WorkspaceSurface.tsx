import { useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import type { UnifiedItem } from "../../../desktop/unified-entry-lifecycle.mjs";
import { Button } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { checkUnifiedView, getUnifiedState, refreshUnified, reportUnifiedView,
  subscribeUnified, workspaceDocument } from "../extensions/unifiedRuntime.js";
import { extensionError, extensionMessage, type Market } from "./extensionCatalog.js";
import { record } from "./extensionValidation.js";
import { unifiedAssetBase, unifiedBackgroundRequest } from "./pluginPlatformApi.js";
import { OpaquePluginFrame } from "./SandboxPluginFrame.js";
import { chartTarget, connectSurface, displayRows } from "./surfaceChannel.js";
import { methodLinks, type Value, type Widget, type Workspace } from "./workspaceCatalog.js";
import { observe, type DataRow } from "./workspaceState.js";

type Props = {
  widget: Widget; view: Workspace; inputs: Record<string, Value>; revision: number;
  onMarket?: ((market: Market) => void) | undefined;
};

export function WorkspaceSurface({ widget, view, ...props }: Props) {
  const [opened, setOpened] = useState(false);
  const [error, setError] = useState("");
  const state = useSyncExternalStore(subscribeUnified, getUnifiedState);
  const item = state.views.find(p => p.pluginId === view.pluginId && p.entry.id === widget.surface!.entryId
    && p.identity.generation === view.packageIdentity?.generation
    && p.identity.packageSha256 === view.packageIdentity.packageSha256 && workspaceDocument(p));
  const locale = useLocale();
  const stop = (code = "") => { setOpened(false); setError(code); };
  useLayoutEffect(() => {
    if (!item && opened) setOpened(false);
  }, [opened, item]);
  if (opened && item) return <Session key={item.instanceId} {...props} {...{ item, widget, view, stop }} />;
  return <div className="ext-surface" data-surface-prompt="">
    <small>{t("unified.view.share")} · <bdi>{view.pluginId} / {widget.method} / {widget.columns.join(" · ")}</bdi></small>
    <Button size="sm" data-surface-start="" onClick={() => {
      if (!item) { void refreshUnified(); setError("SERVICE_UNAVAILABLE"); return; }
      setError(""); setOpened(true);
    }}>{t(item ? "unified.view.start" : "extensions.refresh")}</Button>
    {error && <small role="alert">{extensionMessage(error, widget.title, locale)}</small>}
  </div>;
}

async function authorize(item: UnifiedItem, view: Workspace, widget: Widget, signal: AbortSignal) {
  await checkUnifiedView(item, signal);
  const raw = await unifiedBackgroundRequest("/extensions", {}, signal);
  if (signal.aborted || !record(raw) || !methodLinks(raw.services).some(m =>
    m.pluginId === view.pluginId && m.id === widget.method && m.approved && !m.reason
    && m.reviewId === widget.link.reviewId) || !Array.isArray(raw.workspaces) ||
    !raw.workspaces.some(v => record(v) && v.id === view.id && v.instanceId === view.instanceId &&
      v.pluginId === view.pluginId && v.viewKey === view.viewKey)) throw Error("ACTIVATION_CHANGED");
}

function Session({ item, view, widget, inputs, stop, onMarket, revision }: Props & {
  item: UnifiedItem; stop(code?: string): void;
}) {
  const [challenge] = useState(() => crypto.randomUUID().replaceAll("-", ""));
  const [height, setHeight] = useState(widget.surface!.height);
  const [loaded, setLoaded] = useState(false);
  const [data, setData] = useState<{ revision: number; rows: DataRow[] }>();
  const [selection, setSelection] = useState<{ row: number; notice: boolean }>();
  const [checking, setChecking] = useState(false);
  const frame = useRef<HTMLIFrameElement>(null);
  const initial = useRef({ item, view, widget, inputs, stop });
  const active = useRef<AbortController | null>(null);
  const current = useRef(0);
  const navigation = useRef(0);
  const reload = useRef<(() => void) | null>(null);
  const surface = widget.surface!;
  useLayoutEffect(() => {
    const bound = initial.current;
    const owner = active.current = new AbortController();
    const { signal } = owner;
    let release: (() => void) | undefined;
    let channel: ReturnType<typeof connectSurface> | undefined;
    const fail = (error: unknown) => {
      if (signal.aborted) return;
      owner.abort(); channel?.close(); release?.();
      bound.stop(extensionError(error));
    };
    const suspend = () => { if (document.hidden) bound.stop(); };
    document.addEventListener("visibilitychange", suspend);
    let job = 0, delivered = 0, pending = true;
    function start() {
      if (signal.aborted || document.hidden) { bound.stop(); return; }
      release?.();
      const stamp = ++job;
      pending = true;
      current.current++;
      setSelection(undefined);
      setData(undefined);
      void authorize(bound.item, bound.view, bound.widget, signal).then(() => {
        if (stamp !== job || signal.aborted) return;
        if (document.hidden) { bound.stop(); return; }
        if (!delivered) {
          reportUnifiedView(bound.item, "running");
          setLoaded(true);
        }
        release = observe(bound.view, bound.widget, bound.inputs, rows => {
          if (signal.aborted || stamp !== job) return;
          const safe = displayRows(bound.widget, rows);
          current.current++;
          pending = false;
          setData({ revision: ++delivered, rows: safe });
          setSelection(undefined);
          channel?.send(safe);
        }, fail);
      }, reason => { if (stamp === job) fail(reason); });
    }
    if (frame.current) channel = connectSurface(frame.current, challenge, msg => {
      if (signal.aborted) return;
      if (msg.type === "ready") {
        if (bound.widget.link.request.mode === "query") reload.current = start;
        start();
      } else if (msg.type === "height") {
        setHeight(msg.height!);
      } else if (!pending) {
        current.current++;
        setSelection({ row: msg.row!, notice: msg.type === "notice" });
      }
    }, () => fail(Error("INVALID_DATA")));
    return () => {
      owner.abort(); active.current = null; reload.current = null;
      document.removeEventListener("visibilitychange", suspend);
      channel?.close(); release?.(); reportUnifiedView(bound.item, "ready");
    };
  }, [challenge]);
  // A native command refreshes queries in place. It cannot open a closed
  // surface, reset the document or replace a live subscription.
  useLayoutEffect(() => { reload.current?.(); }, [revision]);
  const row = selection && data?.rows[selection.row];
  const market = chartTarget(surface, row);
  async function locate() {
    const signal = active.current?.signal;
    if (!signal || !market || !onMarket || checking) return;
    const stamp = current.current;
    setChecking(true);
    try {
      await authorize(item, view, widget, signal);
      if (!signal.aborted && current.current === stamp) {
        const { symbol, marketType, exchange } = market;
        onMarket({ symbol, marketType, exchange });
      }
    } catch (reason) {
      if (!signal.aborted) stop(extensionError(reason));
    } finally {
      if (!signal.aborted) setChecking(false);
    }
  }
  return <div className="ext-surface" data-surface-session="" data-surface-revision={data?.revision ?? 0}>
    <div className="ext-surface-controls">
      <Button size="sm" data-surface-stop="" onClick={() => stop()}>
        {t(widget.link.request.mode === "subscription" ? "unified.method.stop" : "common.close")}
      </Button>
      <small role="status">{loaded && data ? data.rows.length + " · #" + data.revision : t("indicator.loading")}</small>
    </div>
    <OpaquePluginFrame title={widget.title} frameRef={frame} height={height}
      src={unifiedAssetBase(item.assetBase) + item.entry.path + "#" + challenge}
      onLoad={() => { if (++navigation.current !== 1) stop("ACTIVATION_CHANGED"); }} />
    {row && <div className="ext-surface-choice" role={selection?.notice ? "status" : undefined}>
      <bdi>{widget.columns.map(k => [k, row[k] ?? "—"].join(" ")).join(" · ")}</bdi>
      {market && onMarket && <Button size="sm" disabled={checking} data-surface-locate="" onClick={() => void locate()}>
        {t("unified.view.locate")} · <bdi>{market.exchange} / {market.marketType} / {market.symbol}</bdi>
      </Button>}
    </div>}
    {data && <details><summary>{t("plugin.techDetails")}</summary>
      <div className="ext-method-table"><table>
        <thead><tr>{widget.columns.map(k => <th key={k} scope="col">{k}</th>)}</tr></thead>
        <tbody>{data.rows.map((r, index) => <tr key={index}>{widget.columns.map(k =>
          <td key={k}><bdi>{String(r[k] ?? "—")}</bdi></td>)}</tr>)}</tbody>
      </table></div></details>}
  </div>;
}
