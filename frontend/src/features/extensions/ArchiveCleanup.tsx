import { useState } from "react";
import { Button, Checkbox, InlineAlert } from "../../components/ui/index.js";
import { confirmAction } from "../../components/ui/overlay/overlayApi.js";
import { unifiedManagementRequest } from "../plugins/pluginPlatformApi.js";
import { t } from "../../i18n/index.js";

interface Item {
  digest: string; id: string; version: string; size: number; publisher: string | null;
}
interface Inventory { items: Item[]; token: string; bytes: number; count: number }

export function ArchiveCleanup({ disabled }: { disabled: boolean }) {
  const [inventory, setInventory] = useState<Inventory>();
  const [selected, setSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function inspect(item?: Item | Item[]) {
    if (disabled || busy) return;
    setBusy(true); setError("");
    try {
      if (item && inventory) {
        const items = Array.isArray(item) ? item : [item];
        if (!items.length || !await confirmAction({ title: t("unified.archives"), tone: "danger", confirmLabel: t("format.delete"),
          message: items.map(row => [row.id, row.version, row.publisher, row.digest, row.size + " B"]
            .filter(Boolean).join(" · ")).join("\n") })) return;
        const selection = Array.isArray(item) ? { digests: items.map(i => i.digest) } : { digest: item.digest };
        await unifiedManagementRequest("/archives", { ...selection, token: inventory.token });
      }
      setSelected([]);
      setInventory(await unifiedManagementRequest("/archives", {}) as Inventory);
    } catch (e) {
      setInventory(undefined);
      setError(e instanceof Error && e.message === "LOCAL_REVIEW_CHANGED" ? t("unified.local.stale") : String(e));
    } finally { setBusy(false); }
  }
  return <div>
    <Button size="sm" variant="ghost" disabled={busy || disabled} onClick={() => void inspect()}>
      {t("unified.archives")}
    </Button>
    {error && <InlineAlert tone="danger">{error}</InlineAlert>}
    {inventory && <>
      <small>{t("unified.reclaimable")} · {inventory.items.length} / {inventory.count} · {(inventory.items.reduce(
        (total, item) => total + item.size, 0) / 1048576).toFixed(2)} / {(inventory.bytes / 1048576).toFixed(2)} MiB</small>
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => setInventory(undefined)}>{t("common.cancel")}</Button>
      {inventory.items.length > 1 && <Button size="sm" disabled={!selected.length || busy || disabled} onClick={() =>
        void inspect(inventory.items.filter(i => selected.includes(i.digest)))}>{t("format.delete")} ({selected.length})</Button>}
      {inventory.items.map(item => <div className="extension-actions" key={item.digest}>
        <Checkbox label={[item.id, item.version, item.publisher, item.size + " B"].filter(Boolean).join(" · ")}
          checked={selected.includes(item.digest)}
          disabled={busy || disabled || (selected.length >= 256 && !selected.includes(item.digest))}
          onChange={() => setSelected(values => values.includes(item.digest)
            ? values.filter(d => d !== item.digest) : [...values, item.digest])} />
        <code title={item.digest}>{item.digest.slice(7, 15)}</code>
        <Button size="sm" disabled={busy || disabled} onClick={() => void inspect(item)}>{t("format.delete")}</Button>
      </div>)}
    </>}
  </div>;
}


interface Previous {
  digest: string; version?: string; publisher?: string; unavailable?: boolean;
  diff?: { from: string; to: string; added: string[]; removed: string[]; changed: string[]; scopeChanged: boolean };
}

export function ArchiveHistory({ id, revision, disabled, review }: {
  id: string; revision: number; disabled: boolean; review(digest: string): void;
}) {
  const [rows, setRows] = useState<Previous[]>();
  const [error, setError] = useState(false);
  const [loading, setLoading] = useState(false);
  async function inspect() {
    if (rows || loading) return;
    setLoading(true);
    setError(false);
    try {
      const result = await unifiedManagementRequest("/archives", { history: id, revision }) as { history: Previous[] };
      setRows(result.history);
    } catch { setError(true); }
    finally { setLoading(false); }
  }
  // Verify the retained packages only when the user asks, outside the
  // recurring catalog reads. Review and activation both recheck the digest.
  return <details data-extension-history={id} onToggle={e => { if (e.currentTarget.open) void inspect(); }}>
    <summary>{t("extensions.reviewPrevious")}</summary>
    {loading && <small role="status">{t("plugin.market.verifying")}</small>}
    {error && <InlineAlert tone="warning">{t("unified.local.stale")}</InlineAlert>}
    {rows?.map(({ digest, version, publisher, unavailable, diff }) => <div key={digest} className="extension-ledger">
      <div className="extension-actions">
        <Button size="sm" variant="ghost" disabled={disabled || unavailable} onClick={() => review(digest)}>
          {t("extensions.reviewPrevious")} · <bdi>{version ?? t("plugin.unavailable")}</bdi>
        </Button>
        <bdi>{publisher ?? (unavailable ? "" : t("plugin.market.unverified"))}</bdi>
      </div>
      {diff && <small dir="ltr">{diff.from} → {diff.to}
        {diff.added.length > 0 && " · + " + diff.added.join(", ")}
        {diff.removed.length > 0 && " · − " + diff.removed.join(", ")}
        {diff.changed.length > 0 && " · Δ " + diff.changed.join(", ")}
      </small>}
      {diff?.scopeChanged && <small>{t("unified.local.changed")}</small>}
      <code dir="ltr" className="extension-detail">{digest}</code>
    </div>)}
  </details>;
}
