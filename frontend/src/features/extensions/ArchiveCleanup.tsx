import { useState } from "react";
import { Button, InlineAlert } from "../../components/ui/index.js";
import { confirmAction } from "../../components/ui/overlay/overlayApi.js";
import { unifiedManagementRequest } from "../plugins/pluginPlatformApi.js";
import { t } from "../../i18n/index.js";

interface Item {
  digest: string; id: string; version: string; size: number; publisher: string | null;
}
interface Inventory { items: Item[]; token: string; bytes: number; count: number }

export function ArchiveCleanup({ disabled }: { disabled: boolean }) {
  const [inventory, setInventory] = useState<Inventory>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function inspect(item?: Item) {
    if (disabled || busy) return;
    setBusy(true); setError("");
    try {
      if (item && inventory) {
        if (!await confirmAction({ title: t("unified.archives"), confirmLabel: t("format.delete"),
          message: [item.id, item.version, item.publisher, item.digest, item.size + " B"].filter(Boolean).join(" · ") })) return;
        await unifiedManagementRequest("/archives", { digest: item.digest, token: inventory.token });
      }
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
      <small>{inventory.items.length} / {inventory.count} · {(inventory.bytes / 1048576).toFixed(2)} MiB</small>
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => setInventory(undefined)}>{t("common.cancel")}</Button>
      {inventory.items.map(item => <div className="extension-actions" key={item.digest}>
        <bdi>{item.id} · {item.version} · {item.publisher} · {item.size} B</bdi>
        <code title={item.digest}>{item.digest.slice(7, 15)}</code>
        <Button size="sm" disabled={busy || disabled} onClick={() => void inspect(item)}>{t("format.delete")}</Button>
      </div>)}
    </>}
  </div>;
}
