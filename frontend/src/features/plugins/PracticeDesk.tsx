import { Badge, Button, Dialog, InlineAlert, SegmentedControl, Select } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { GrantAccess, PracticeAccount } from "./PracticeAccount.js";
import { PracticeTicket, ReviewTerms } from "./PracticeTicket.js";
import { utc, type Card, type Page } from "./practiceModel.js";
import { practiceError, usePracticeDesk, type Desk } from "./usePracticeDesk.js";

function eventLabel(event: string) {
  switch (event) {
    case "granted": return t("unified.practice.grant");
    case "armed": return t("unified.practice.arm");
    case "disarmed": return t("unified.practice.disarm");
    case "filled": return t("common.state.filled");
    case "revoked": return t("plugin.decision.revoked");
    case "pending": return t("unified.practice.pending");
    case "interrupted": return t("common.state.interrupted");
    case "stopped": return t("common.state.paused");
    case "resumed": return t("unified.practice.resume");
    case "cancelled": return t("common.state.cancelled");
    case "stale": case "replaced": case "expired": return t("common.state.expired");
    default: return t("account.unknown");
  }
}

function Activities({ page, desk }: { page: Page; desk: Desk }) {
  return <section className="exercise-activity" data-exercise-audit>
    {!page.records.length && <small className="exercise-empty">{t("extensions.none")}</small>}
    {page.records.map(r => <details className="exercise-record" key={r.number} data-exercise-event={r.event}>
      <summary>
        <Badge tone={r.event === "filled" ? "success" : r.event === "pending" ? "warning" : "neutral"}>{eventLabel(r.event)}</Badge>
        <bdi>{r.pluginId ?? "—"}</bdi>
        {r.review && <strong><bdi>{r.review.terms.quantity} {r.review.terms.base}</bdi>
          {" · "}{t(r.review.terms.side === "buy" ? "trading.ticket.buy" : "trading.ticket.sell")}</strong>}
        <small dir="ltr">{utc(r.finishedMs ?? r.createdMs)}</small>
      </summary>
      <div className="exercise-record-body">
        <small dir="ltr">#{r.number} · {utc(r.createdMs)} {r.orderId && " · " + r.orderId}</small>
        {r.review && <ReviewTerms review={r.review} />}
      </div>
    </details>)}
    {page.next && <Button size="sm" disabled={desk.busy} onClick={() => void desk.history(page.next!)}>
      {t("strategyReview.nextPage")}
    </Button>}
  </section>;
}

function Selected({ card, desk }: { card: Card; desk: Desk }) {
  const grant = card.grant;
  const hasTicket = !!(grant?.account === "rehearsal" && card.ticket
    && grant.sections.includes("funds") && grant.sections.includes("positions"));
  if (!grant) return <GrantAccess card={card} desk={desk} />;
  if (grant.readUntilMs <= desk.now) return <InlineAlert>{t("common.state.expired")}</InlineAlert>;
  return <div className="exercise-grid" data-ticket={hasTicket}>
    <PracticeAccount desk={desk} grant={grant} />
    {hasTicket && <PracticeTicket desk={desk} card={card} />}
  </div>;
}

export function PracticeDesk({ initial, onClose }: { initial: string | undefined; onClose: () => void }) {
  const locale = useLocale();
  const desk = usePracticeDesk(initial);
  const { overview: index, page, review } = desk.data;
  const { card, notice } = desk;
  return <Dialog open onClose={() => { desk.abandon(); onClose(); }} size="lg"
    title={t("unified.practice.title")} className="exercise-dialog">
    <div className="exercise" data-exercise>
      <header className="exercise-line">
        <SegmentedControl<"view" | "history"> value={page ? "history" : "view"} size="sm"
          label={t("unified.practice.title")} options={[
            { value: "view", label: t("trading.account"), disabled: desk.busy || !!review },
            { value: "history", label: t("unified.practice.audit"), disabled: desk.busy || !!review },
          ]} onChange={v => void (v === "history" ? desk.history() : desk.refresh())} />
        <div className="exercise-actions">
          <Badge tone="accent">{t("trading.mode.practice")}</Badge>
          <Button size="sm" data-exercise-refresh disabled={desk.busy || !!review}
            onClick={() => void (page ? desk.history() : desk.refresh())}>{t("extensions.refresh")}</Button>
          {desk.lastRevision && <Button size="sm" variant={index?.stopped ? "secondary" : "danger"} data-exercise-stop
            disabled={!!index?.restartRequired || (!!index?.stopped && desk.busy)} onClick={() => void desk.stop(index?.stopped)}>
            {t(index?.stopped ? "unified.practice.resume" : "unified.practice.stop")}
          </Button>}
        </div>
      </header>
      {index?.stopped && <InlineAlert tone="warning">{t("common.state.paused")} · {t("trading.ticket.title")}
        {index.restartRequired && <> · {t("unified.practice.uncertain")} · {t("backend.restart")}</>}</InlineAlert>}
      {notice.error && <InlineAlert tone="danger">{practiceError(notice.error, locale)}</InlineAlert>}
      {notice.result && <InlineAlert tone={notice.result === "filled" ? "success" : "info"}>
        <span data-exercise-outcome={notice.result}>{t(notice.result === "filled" ? "common.state.filled" : "common.state.cancelled")}
          {notice.order && <bdi> · {notice.order}</bdi>}</span>
      </InlineAlert>}
      {desk.busy && !index && <small role="status">{t("status.loading")}</small>}
      {page ? <Activities page={page} desk={desk} /> : index && <>
        {index.cards.length > 0 && <div className="exercise-source">
          <Select aria-label={t("unified.title")} data-exercise-source value={card?.actor.pluginId ?? ""}
            disabled={desk.busy || !!review} onChange={e => void desk.select(e.target.value)}>
            {!card && <option value="" disabled>{t("unified.series.inactive")}</option>}
            {index.cards.map(c => <option value={c.actor.pluginId} key={c.actor.pluginId}>
              {c.title} · {c.actor.pluginId} · {c.actor.version}
            </option>)}
          </Select>
          {card && (card.grant || !card.ticket) && <Badge tone={desk.armed ? "warning" : "neutral"}>
            {t(desk.armed ? "trading.ticket.title" : "settings.workbench.readOnly")}
          </Badge>}
        </div>}
        {card ? <>
          <details className="exercise-detail">
            <summary><bdi>{card.actor.publisherId}</bdi> · {t("plugin.techDetails")}</summary>
            <code>{card.actor.publisherKeyId}</code>
            <code>{card.actor.packageSha256}</code>
          </details>
          <Selected key={card.actor.instanceId + ":" + (card.grant?.grantId ?? "")} card={card} desk={desk} />
        </> : <InlineAlert>{t("unified.series.inactive")}</InlineAlert>}
      </>}
    </div>
  </Dialog>;
}
