import { t } from "../../i18n/index.js";
import { ApiError } from "../../services/api.js";
import { formatPrice } from "./tradingFormat.js";

function orderRejection(code: string | null, message: string): string {
  if (code === "TRADING_INVALID" && message.startsWith("qty ")) return t("trading.error.quantity");
  if (code === "TRADING_INSUFFICIENT_POSITION") return t("trading.error.position");
  if (code === "TRADING_BRACKET_INVALID") return t("trading.error.bracket");
  // The current API supplies the bound and balances only in the diagnostic.
  // Keep unfamiliar diagnostics intact rather than guessing at their amounts.
  if (code === "TRADING_QUANTITY_RULE") {
    const min = /^Quantity must be at least ([\d.]+)$/.exec(message)?.[1];
    if (min) return t("trading.ticket.quantityMinimum", { min });
    const step = /^Quantity must be a multiple of ([\d.]+)$/.exec(message)?.[1];
    if (step) return t("trading.error.step", { step });
  }
  if (code === "TRADING_INSUFFICIENT_BALANCE") {
    const match = /^Not enough available balance \(needs ([\d.]+), available (-?[\d.]+)\)$/.exec(message);
    if (match?.[1] && match[2]) {
      const required = formatPrice(match[1]);
      const available = formatPrice(match[2]);
      return t("trading.error.balance", required === available
        ? { required: match[1], available: match[2] }
        : { required, available });
    }
  }
  return message;
}

export function tradingErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    let message = error.detail;
    try {
      const parsed = JSON.parse(error.detail) as { message?: unknown };
      if (typeof parsed?.message === "string") message = parsed.message;
    } catch {
      // detail is plain text
    }
    return orderRejection(error.code, message);
  }
  return error instanceof Error ? error.message : String(error);
}
