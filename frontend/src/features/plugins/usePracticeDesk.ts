import { useCallback, useEffect, useRef, useState } from "react";
import { t, type LocaleId } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { extensionError } from "./extensionCatalog.js";
import { record } from "./extensionValidation.js";
import { unifiedBackgroundRequest, unifiedManagementRequest } from "./pluginPlatformApi.js";
import { activity, bindReview, control, overview, projection, type Card, type Draft,
  type Overview, type Page, type Review, type Snapshot } from "./practiceModel.js";

const endpoint = "/extensions/practice";
const request = (body: object, signal?: AbortSignal) => {
  const deadline = AbortSignal.timeout(12_000);
  return unifiedManagementRequest(endpoint, body, signal ? AbortSignal.any([signal, deadline]) : deadline);
};
const ref = (r: Review) => ({ reviewId: r.reviewId, digest: r.digest });
const target = (c: Card) => ({ pluginId: c.actor.pluginId, id: c.actor.id, instanceId: c.actor.instanceId });
const session = (c: Card) => ({ ...target(c), grantId: c.grant!.grantId });

async function current(change: string, signal: AbortSignal) {
  return control(await unifiedBackgroundRequest(endpoint + "/status", {}, signal)).change === change;
}

export function practiceError(code: string, locale: LocaleId) {
  switch (code) {
    case "PRACTICE_AMOUNT": case "PRACTICE_INVALID": return t("unified.practice.amount", {}, locale);
    case "TRADING_INSUFFICIENT_POSITION": return t("trading.error.position", {}, locale);
    case "PRACTICE_EXPIRED": return t("common.state.expired", {}, locale);
    case "PRACTICE_STOPPED": return t("common.state.paused", {}, locale);
    case "PRACTICE_NATIVE_REQUIRED": case "PRACTICE_DISABLED": return t("unified.practice.disabled", {}, locale);
    case "TRADING_INSUFFICIENT_BALANCE": case "PRACTICE_LIMIT": case "PRACTICE_DAILY_LIMIT":
    case "PRACTICE_EXPOSURE": return t("unified.practice.risk", {}, locale);
    case "PRACTICE_UNCERTAIN": case "PRACTICE_STORAGE": return t("unified.practice.uncertain", {}, locale);
    case "BUSY": return t("unified.series.busy", {}, locale);
    case "SERVICE_UNAVAILABLE": return t("plugin.unavailable", {}, locale);
    default: return t("unified.practice.changed", {}, locale);
  }
}

type Notice = { error?: string; result?: "filled" | "cancelled"; order?: string };
type Load = { overview?: Overview; selected?: string; view?: Snapshot; review?: Review; page?: Page };
type Work = (signal: AbortSignal) => Promise<{ data: Load; notice?: Notice }>;

export function usePracticeDesk(initial?: string) {
  const locale = useLocale();
  const [data, setData] = useState<Load>({ ...(initial ? { selected: initial } : {}) });
  const [notice, setNotice] = useState<Notice>({});
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(Date.now);
  const pending = useRef<AbortController | null>(null);
  const [lastRevision, setLastRevision] = useState<number>();
  const mounted = useRef(true);
  const card = data.overview?.cards.find(c => c.actor.pluginId === data.selected);
  const armed = !data.overview?.stopped && (card?.grant?.armedUntilMs ?? 0) > now;
  const clear = useCallback((code: string) => {
    setData(s => s.selected ? { selected: s.selected } : {});
    setNotice({ error: code });
  }, []);

  const run = useCallback(async (work: Work, interrupt = false) => {
    if (pending.current && !interrupt) return;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setNotice({});
    try {
      const result = await work(controller.signal);
      if (controller.signal.aborted || !mounted.current) return;
      if (result.data.overview) setLastRevision(result.data.overview.controlRevision);
      setNow(Date.now());
      setData(result.data);
      setNotice(result.notice ?? {});
    } catch (e) {
      if (controller.signal.aborted || !mounted.current) return;
      const code = e instanceof Error && e.message === "PRACTICE_INVALID" ? "PRACTICE_MISMATCH" : extensionError(e);
      if (["PRACTICE_AMOUNT", "PRACTICE_INVALID", "PRACTICE_LIMIT", "PRACTICE_DAILY_LIMIT",
        "PRACTICE_EXPOSURE", "TRADING_INSUFFICIENT_BALANCE", "TRADING_INSUFFICIENT_POSITION", "BUSY"].includes(code)) {
        setNotice({ error: code });
      } else clear(code);
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        if (mounted.current) setBusy(false);
      }
    }
  }, [clear]);

  const load = useCallback(async (signal: AbortSignal, selected?: string, expectedGrant?: string): Promise<Load> => {
    const index = overview(await request({ action: "open" }, signal));
    const pid = selected ?? index.cards[0]?.actor.pluginId;
    const next: Load = { overview: index, ...(pid ? { selected: pid } : {}) };
    const c = index.cards.find(v => v.actor.pluginId === pid);
    if (expectedGrant && c?.grant?.grantId === expectedGrant) {
      const quote = index.accounts.find(a => a.id === c.grant!.account)!.quote;
      next.view = projection(await request({ action: "read", ...session(c) }, signal), c.grant, quote);
      // The response can be in flight when a second window revokes access.
      if (!await current(index.change, signal)) throw new Error("PRACTICE_INVALID");
    }
    return next;
  }, []);

  useEffect(() => {
    mounted.current = true;
    void run(async signal => ({ data: await load(signal, initial) }));
    return () => {
      mounted.current = false;
      pending.current?.abort();
      pending.current = null;
    };
  }, [initial, run, load]);

  // Only a non-financial change token is polled. Stop displaying old data on
  // focus, another window's revocation or a lost connection.
  useEffect(() => {
    const expected = data.overview?.change;
    if (!expected) return;
    let check: AbortController | null = null;
    const poll = () => {
      if (pending.current || check) return;
      const job = new AbortController();
      check = job;
      void current(expected, job.signal).then(matches => {
        if (!job.signal.aborted && !pending.current && !matches) clear("PRACTICE_STALE");
      }).catch(() => {
        if (!job.signal.aborted && !pending.current) clear("SERVICE_UNAVAILABLE");
      }).finally(() => { if (check === job) check = null; });
    };
    const timer = window.setInterval(poll, 2500);
    const tick = window.setInterval(() => setNow(Date.now()), 500);
    window.addEventListener("focus", poll);
    window.addEventListener("candlescope:extensions-changed", poll);
    return () => {
      check?.abort();
      clearInterval(timer);
      clearInterval(tick);
      window.removeEventListener("focus", poll);
      window.removeEventListener("candlescope:extensions-changed", poll);
    };
  }, [clear, data.overview]);

  const refresh = () => run(async signal => ({
    data: await load(signal, data.selected, card?.grant?.grantId),
  }));
  const select = (pid: string) => run(async signal => ({ data: await load(signal, pid) }));
  const history = (before = 0) => run(async signal => ({
    data: { ...await load(signal, data.selected), page: activity(await request({ action: "history", before }, signal)) },
  }));
  const stop = (resume = false) => run(async signal => {
    await request({ action: resume ? "resume" : "stop", controlRevision: data.overview?.controlRevision ?? lastRevision }, signal);
    return { data: await load(signal, data.selected) };
  }, !resume);
  const decideAccess = (action: "grant" | "arm" | "disarm" | "revoke", fields: object = {}) => run(async signal => {
    const c = card!;
    const access = action === "grant" ? { ...target(c), previous: c.grant?.grantId ?? null }
      : action === "arm" ? { ...session(c), ticketId: c.actor.ticketId, controlRevision: data.overview!.controlRevision }
        : action === "disarm" ? { ...session(c), armId: c.grant!.armId } : session(c);
    const response = await request({ action, ...access, ...fields }, signal);
    return { data: await load(signal, c.actor.pluginId, record(response) && typeof response.grantId === "string"
      ? response.grantId : undefined) };
  });

  const prepare = (draft: Draft) => run(async signal => {
    const c = card!;
    const proposed = await request({ action: "prepare", ...session(c), armId: c.grant!.armId,
      ticketId: c.actor.ticketId, sequence: data.view!.cursor.sequence, ...draft }, signal);
    if (!await current(data.overview!.change, signal)) throw new Error("PRACTICE_INVALID");
    return { data: { ...data, review: bindReview(proposed, c, data.view!, draft) } };
  });
  const discard = () => run(async signal => {
    await request({ action: "discard", ...ref(data.review!) }, signal);
    return { data: await load(signal, data.selected, card?.grant?.grantId) };
  });
  const confirm = () => run(async signal => {
    const proposal = data.review!;
    const native = window.candlescopeDesktop?.confirmPractice;
    let outcome: Notice = { error: "PRACTICE_UNCERTAIN" };
    try {
      const v = native ? await native({ ...ref(proposal), locale }) : { code: "PRACTICE_NATIVE_REQUIRED" };
      if (record(v) && typeof v.code === "string") {
        outcome = { error: v.code };
        if (v.code === "PRACTICE_NATIVE_REQUIRED") await request({ action: "discard", ...ref(proposal) }, signal);
      }
      else if (record(v) && v.reviewId === proposal.reviewId) {
        if (v.status === "filled" && typeof v.orderId === "string" && /^ord_[a-f0-9]{20}$/.test(v.orderId))
          outcome = { result: "filled", order: v.orderId };
        else if (v.status === "cancelled") outcome = { result: "cancelled" };
      }
      return { data: await load(signal, data.selected, card?.grant?.grantId), notice: outcome };
    } catch {
      return { data: data.selected ? { selected: data.selected } : {}, notice: outcome };
    }
  });

  return { data, card, armed, busy, now, notice, lastRevision, refresh, select, history, stop, decideAccess, prepare, discard, confirm,
    abandon: () => { if (data.review) void request({ action: "discard", ...ref(data.review) }).catch(() => {}); } };
}

export type Desk = ReturnType<typeof usePracticeDesk>;
