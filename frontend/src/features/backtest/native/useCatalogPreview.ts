import { useEffect, useState } from "react";
import { ApiError, fetchExchangeInfo } from "../../../services/api.js";
import type { PineContractDraft } from "../../indicators/pineContractMetadata.js";
import { catalogPreview, type RuleMarket } from "./conditionModel.js";

export function catalogWarmingUp(error: unknown, exchange: string, marketType: string) {
  if (!(error instanceof ApiError) || error.status !== 503 || error.code !== "symbol_catalog_unavailable") return false;
  try {
    const details: unknown = JSON.parse(error.detail);
    if (!details || typeof details !== "object" || !("markets" in details) || !details.markets || typeof details.markets !== "object") return false;
    const market = (details.markets as Record<string, unknown>)[(exchange + ":" + marketType).toLowerCase()];
    return !!market && typeof market === "object" && "refreshing" in market && market.refreshing === true;
  } catch { return false; }
}

// A manual lot or currency override still needs a price grid. Scope the
// preview to this market and never persist its tick as the user's override.
export function useCatalogPreview({ symbol, exchange, marketType }: RuleMarket, enabled: boolean) {
  const [revision, refresh] = useState(0);
  const [result, setResult] = useState<{ key: string; preview: PineContractDraft | null; error: boolean }>();
  const key = JSON.stringify([symbol, exchange, marketType, revision]);
  useEffect(() => {
    if (!enabled || exchange === "local") return;
    const controller = new AbortController();
    const signal = controller.signal;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const request = async (retry: boolean) => {
      try {
        const raw = await fetchExchangeInfo(marketType, exchange, { search: symbol, signal });
        if (!signal.aborted) setResult({ key, preview: catalogPreview(raw, { exchange, marketType, symbol }), error: false });
      } catch (error) {
        if (signal.aborted) return;
        // An empty catalog can time out while a single refresh is already
        // running. Re-read once, without forcing a new exchange refresh.
        if (retry && catalogWarmingUp(error, exchange, marketType)) {
          timer = setTimeout(() => void request(false), 1500);
        } else setResult({ key, preview: null, error: true });
      }
    };
    void request(true);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [enabled, exchange, marketType, symbol, key]);
  return {
    preview: exchange === "local" ? null : result?.key === key ? result.preview : undefined,
    error: result?.key === key && result.error,
    refresh: () => refresh(value => value + 1),
  };
}
