/** No renderer-controlled labels, prices, account IDs, destinations or callbacks.
 * The main process reads the proposed trade again from its supervised host. */
import { createHash } from "node:crypto";

const id = /^[a-z0-9][a-z0-9._-]{0,127}$/;
const digest = /^sha256:[0-9a-f]{64}$/;
const value = /^(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,48})?$/;
const safe = (v, pattern) => typeof v === "string" && pattern.test(v);

// The review schema has ASCII field names, plain decimals as strings, and
// safe integer times/counters. Match the SDK's canonical JSON for this subset.
function fingerprint(data) {
  const payload = { ...data };
  delete payload.digest;
  const encoded = JSON.stringify(payload, (_, v) => v && typeof v === "object" && !Array.isArray(v)
    ? Object.fromEntries(Object.keys(v).sort().map(k => [k, v[k]])) : v);
  return "sha256:" + createHash("sha256").update(encoded, "utf8").digest("hex");
}

export function practicePrompt(data, ref, locale, now) {
  const a = data?.actor;
  const p = data?.terms;
  if (data?.schema !== "candlescope.practice-review/1" || data.reviewId !== ref.reviewId || data.digest !== ref.digest
    || data.quote !== "USDT" || !safe(data.accountId, /^acc_[a-f0-9]{20}$/)
    || !Number.isSafeInteger(data.createdMs) || !Number.isSafeInteger(data.expiresMs)
    || data.createdMs > now || now >= data.expiresMs || data.expiresMs - data.createdMs > 60_000
    || !safe(a?.pluginId, id) || !safe(a.publisherId, id) || !safe(a.ticketId, id) || !safe(a.id, id)
    || !safe(a.publisherKeyId, /^hybrid1:[0-9a-f]{64}$/) || !safe(a.instanceId, /^[a-f0-9]{32}$/)
    || !Number.isSafeInteger(a.generation) || a.generation < 1
    || !safe(a.version, /^[0-9][a-zA-Z0-9.+-]{0,127}$/) || !safe(a.packageSha256, digest)
    || !safe(p?.base, /^[A-Z][A-Z0-9]{1,9}$/) || p.base === "USDT" || !["buy", "sell"].includes(p.side)
    || p.feeRate !== "0.001" || !["quantity", "price", "notional", "fee", "net", "remainingAfter",
      "availableBefore", "availableAfter", "holdingAfter"].every(key => safe(p[key], value))
    || fingerprint(data) !== ref.digest) return null;
  const cn = locale.startsWith("zh");
  const buy = p.side === "buy";
  const line = (zh, en) => cn ? zh : en;
  const side = buy ? line("买入", "Buy") : line("卖出", "Sell");
  const cost = buy ? line("合计支出", "Total debit") : line("实际收入", "Net credit");
  return {
    type: "warning",
    title: line("CandleScope · 仅限本地演练", "CandleScope · Local simulation only"),
    message: side + " " + p.quantity + " " + p.base + " × " + p.price + " USDT",
    detail: [
      line("假设成交价，仅更新隔离的演练账本。", "Hypothetical price. Only the isolated practice ledger will change."),
      line("成交额", "Notional") + "  " + p.notional + " USDT    " + line("手续费", "Fee") + "  " + p.fee + " USDT",
      cost + "  " + p.net + " USDT",
      line("成交后可用", "Available after") + "  " + p.availableAfter + " USDT",
      line("今日剩余额度", "Daily limit left") + "  " + p.remainingAfter + " USDT",
      "",
      line("演练账户", "Rehearsal account") + "  " + data.accountId,
      line("发布者", "Publisher") + "  " + a.publisherId + " · " + a.publisherKeyId.slice(8, 20) + "…" + a.publisherKeyId.slice(-8),
      a.pluginId + " · " + a.version + " · " + a.ticketId,
      line("提案", "Proposal") + "  " + ref.reviewId,
      line("有效期至", "Valid until") + "  " + new Date(data.expiresMs).toISOString(),
    ].join("\n"),
    buttons: [line("取消", "Cancel"), line("确认演练成交", "Confirm simulated fill")],
    cancelId: 0, defaultId: 0, noLink: true,
  };
}

export function practiceDecision({ key, management, endpoint, show, now = Date.now, post = fetch }) {
  let busy = false;
  return async (raw, active, owner) => {
    if (busy) return { code: "BUSY" };
    if (!key || !active() || !raw || typeof raw !== "object" || Object.keys(raw).length !== 3
        || !safe(raw.reviewId, /^[a-f0-9]{32}$/) || !safe(raw.digest, digest)
        || !safe(raw.locale, /^[a-z]{2}(?:-[A-Za-z]{2,4})?$/)) return { code: "PRACTICE_NATIVE_REQUIRED" };
    const ref = { reviewId: raw.reviewId, digest: raw.digest };
    const { port, origin } = endpoint();
    if (!Number.isInteger(port) || port < 1 || port > 65535) return { code: "PRACTICE_DISABLED" };
    const url = "http://127.0.0.1:" + port + "/api/v2/plugins/manage/unified/extensions/practice/decision";
    async function send(action) {
      const r = await post(url, { method: "POST", redirect: "error", credentials: "omit", cache: "no-store",
        signal: AbortSignal.timeout(8000),
        headers: { Origin: origin, "Content-Type": "application/json",
          "X-CandleScope-Plugin-Session": management.sessionToken, "X-CandleScope-CSRF": management.csrfToken,
          "X-CandleScope-User-Action": "exercise-" + action, "X-CandleScope-Exercise-Approval": key },
        body: JSON.stringify({ action, ...ref }),
      });
      const data = await r.json();
      if (!r.ok) return { code: safe(data?.detail?.code, /^[A-Z_]{1,64}$/) ? data.detail.code : "PRACTICE_STALE" };
      return data;
    }
    busy = true;
    try {
      const review = await send("inspect");
      if (review.code) return { code: review.code };
      const options = practicePrompt(review, ref, raw.locale, now());
      if (!options || !active()) return { code: "PRACTICE_STALE" };
      const choice = await show({ ...options, signal: AbortSignal.timeout(Math.max(1, review.expiresMs - now())) }, owner);
      const accept = choice.response === 1 && now() < review.expiresMs && active();
      const current = endpoint();
      if (current.port !== port || current.origin !== origin) return { code: "PRACTICE_STALE" };
      const result = await send(accept ? "confirm" : "decline");
      if (result.code) return { code: result.code };
      if (result.reviewId !== ref.reviewId || result.status !== (accept ? "filled" : "cancelled")
          || (accept && result.orderId !== "ord_" + ref.reviewId.slice(0, 20))) return { code: "PRACTICE_UNCERTAIN" };
      return { status: result.status, reviewId: ref.reviewId, ...(accept ? { orderId: result.orderId } : {}) };
    } catch {
      // Lost response after a write? Never retry on behalf of the user.
      return { code: "PRACTICE_UNCERTAIN" };
    } finally {
      busy = false;
    }
  };
}
