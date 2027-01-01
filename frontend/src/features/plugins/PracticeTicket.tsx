import { useState } from "react";
import { Badge, Button, Field, Input, SegmentedControl, Select } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { timeLeft, utc, validInput, type Card, type Draft, type Review, type Side } from "./practiceModel.js";
import type { Desk } from "./usePracticeDesk.js";

export function ReviewTerms({ review }: { review: Review }) {
  const v = review.terms;
  return <>
    <div className="exercise-equation" data-side={v.side}>
      <strong>{t(v.side === "buy" ? "trading.ticket.buy" : "trading.ticket.sell")}</strong>
      <bdi>{v.quantity} {v.base} × {v.price} {review.quote}</bdi>
    </div>
    <dl className="exercise-numbers">
      <div><dt>{t("trading.ticket.notional")}</dt><dd>{v.notional}</dd></div>
      <div><dt>{t("trading.manual.fee")}</dt><dd>{v.fee}</dd></div>
      <div><dt>{t("unified.practice.net")}</dt><dd data-exercise-net>{v.side === "buy" ? "−" : "+"}{v.net} {review.quote}</dd></div>
      <div><dt>{t("account.fundingAvailable")}</dt><dd>{v.availableBefore} → {v.availableAfter}</dd></div>
      <div><dt>{t("trading.tab.positions")}</dt><dd>{v.holdingAfter} {v.base}</dd></div>
      <div><dt>{t("unified.practice.remaining")}</dt><dd>{v.remainingAfter} {review.quote}</dd></div>
    </dl>
    <details className="exercise-detail">
      <summary>{t("unified.scan.receipt")}</summary>
      <code>{review.actor.publisherId} · {review.actor.pluginId} · {review.actor.version}</code>
      <code>{review.actor.packageSha256}</code>
      <code>{review.actor.publisherKeyId}</code>
      <code>{review.accountId} · {review.actor.ticketId}</code>
      <code>{review.reviewId}</code>
      <code>{review.digest}</code>
      <small>{t("unified.local.until", { time: utc(review.expiresMs) })}</small>
    </details>
  </>;
}

function DraftForm({ card, desk }: { card: Card; desk: Desk }) {
  const config = card.ticket!.configuration;
  const first = config.assets[0]!;
  const [order, update] = useState<Draft>({ base: first.base, quantity: first.quantity,
    price: "", side: config.sides[0]! });
  const meta = desk.data.overview!;
  const invalid = !validInput(order.price) || !validInput(order.quantity);
  return <>
    {config.sides.length > 1 ? <SegmentedControl<Side> fullWidth label={t("trading.ticket.side")} value={order.side}
      options={config.sides.map(side => ({ value: side, label: t(side === "buy" ? "trading.ticket.buy" : "trading.ticket.sell") }))}
      onChange={side => { if (!desk.busy) update({ ...order, side }); }} />
      : <Badge>{t(order.side === "buy" ? "trading.ticket.buy" : "trading.ticket.sell")}</Badge>}
    <Field label={t("replay.wb.assets")}><Select disabled={desk.busy} value={order.base} data-exercise-base
      onChange={e => {
        const item = config.assets.find(a => a.base === e.target.value)!;
        update({ ...order, base: item.base, quantity: item.quantity, price: "" });
      }}>
      {config.assets.map(a => <option key={a.base} value={a.base}>{a.base + " / USDT"}</option>)}
    </Select></Field>
    <Field label={t("trading.ticket.qty", { base: order.base })}>
      <Input type="text" dir="ltr" inputMode="decimal" autoComplete="off" maxLength={17} data-exercise-quantity
        disabled={desk.busy} value={order.quantity} onChange={e => update({ ...order, quantity: e.target.value })} />
    </Field>
    <Field label={t("unified.practice.price") + " · USDT"}>
      <Input type="text" dir="ltr" inputMode="decimal" autoComplete="off" maxLength={17} data-exercise-price
        placeholder="0.00" disabled={desk.busy} value={order.price} onChange={e => update({ ...order, price: e.target.value })} />
    </Field>
    {invalid && order.price && <small>{t("unified.practice.amount")}</small>}
    <dl className="exercise-numbers">
      <div><dt>{t("unified.practice.limit")}</dt><dd>{config.maxNotional} USDT</dd></div>
      <div><dt>{t("unified.practice.remaining")}</dt><dd>{meta.limits.remaining} / {meta.limits.daily} USDT</dd></div>
    </dl>
    <Button variant="primary" disabled={desk.busy || invalid || !desk.data.view} fullWidth
      data-exercise-prepare onClick={() => void desk.prepare(order)}>{t("unified.practice.review")}</Button>
  </>;
}

export function PracticeTicket({ card, desk }: { card: Card; desk: Desk }) {
  const proposal = desk.data.review;
  const grant = card.grant!;
  const off = desk.data.overview!.stopped;
  const armed = !off && grant.armedUntilMs !== null && grant.armedUntilMs > desk.now;
  const expired = proposal && proposal.expiresMs <= desk.now;
  return <section className="exercise-ticket" data-exercise-ticket>
    <div className="exercise-line"><strong>{t("trading.ticket.title")}</strong>
      {armed && <Button size="sm" variant="ghost" disabled={desk.busy} data-exercise-disarm
        onClick={() => void desk.decideAccess("disarm")}>{t("unified.practice.disarm")}</Button>}
    </div>
    <small>{t("unified.practice.notice")}</small>
    {off ? <Badge tone="warning">{t("common.state.paused")}</Badge>
      : !armed ? <>
        <dl className="exercise-numbers">
          <div><dt>{t("replay.wb.assets")}</dt><dd>{card.ticket!.configuration.assets.map(a => a.base).join(" · ")}</dd></div>
          <div><dt>{t("unified.practice.limit")}</dt><dd>{card.ticket!.configuration.maxNotional} USDT</dd></div>
          <div><dt>{t("unified.practice.remaining")}</dt><dd>{desk.data.overview!.limits.remaining} USDT</dd></div>
        </dl>
        <Button disabled={desk.busy || !desk.data.view || !!grant.armId} data-exercise-arm
          onClick={() => void desk.decideAccess("arm")}>{t("unified.practice.arm")}</Button>
      </> : proposal ? <div className="exercise-review" data-exercise-review={proposal.reviewId}>
        <div className="exercise-line">
          <Badge tone="warning">{t(expired ? "common.state.expired" : "unified.practice.pending")}</Badge>
          <bdi>{timeLeft(proposal.expiresMs, desk.now)}</bdi>
        </div>
        <ReviewTerms review={proposal} />
        <Button fullWidth variant="primary" disabled={desk.busy || expired} data-exercise-confirm
          onClick={() => void desk.confirm()}>{t("unified.practice.confirm")}</Button>
        <Button disabled={desk.busy} data-exercise-cancel onClick={() => void desk.discard()}>{t("common.cancel")}</Button>
      </div> : <>
        <div className="exercise-line"><bdi>{card.ticket!.configuration.title}</bdi>
          <Badge tone="accent">{timeLeft(grant.armedUntilMs!, desk.now)}</Badge></div>
        <DraftForm card={card} desk={desk} />
      </>}
  </section>;
}
