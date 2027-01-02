import { useState } from "react";
import { Badge, Button, Checkbox, Field, InlineAlert, Select } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { timeLeft, utc, type Card, type Grant, type Section, type Snapshot } from "./practiceModel.js";
import type { Desk } from "./usePracticeDesk.js";

function label(key: Section) {
  if (key === "funds") return t("chartTester.settings.capital");
  return t(key === "positions" ? "trading.tab.positions" : "replay.wb.fills");
}

export function GrantAccess({ card, desk }: { card: Card; desk: Desk }) {
  const [selection, select] = useState("rehearsal");
  const [sections, setSections] = useState<Section[]>(card.sections);
  const accounts = desk.data.overview!.accounts;
  const source = accounts.find(a => a.id === selection);
  return <div className="exercise-consent">
    <Field label={t("trading.overlay.source")}>
      <Select data-exercise-accounts value={selection} onChange={e => select(e.target.value)} disabled={desk.busy}>
        {accounts.map(a => <option key={a.id} value={a.id}>
          {a.id === "rehearsal" ? t("unified.practice.ledger") : a.name + " · " + t("settings.workbench.readOnly") + " · " + a.id.slice(-6)}
          {" · "}{a.quote}
        </option>)}
      </Select>
    </Field>
    <div className="exercise-fields">
      {card.sections.map(k => <Checkbox key={k} label={label(k)} checked={sections.includes(k)} data-exercise-field={k}
        disabled={desk.busy} onChange={e => setSections(e.target.checked
          ? card.sections.filter(f => f === k || sections.includes(f)) : sections.filter(f => f !== k))} />)}
    </div>
    <div className="exercise-line">
      <small>{t("unified.practice.scope")}</small>
      <Button variant="primary" disabled={!source || !sections.length || desk.busy} data-exercise-grant
        onClick={() => void desk.decideAccess("grant", { account: selection, sections })}>
        {t("unified.practice.grant")}
      </Button>
    </div>
  </div>;
}

function Balances({ data }: { data: Snapshot }) {
  const f = data.funds!;
  const mark = data.valuation === "unknown";
  return <dl className="exercise-balances">
    <div><dt>{t("account.fundingAvailable")}</dt>
      <dd data-exercise-available><bdi>{mark ? "—" : f.available}</bdi> <small>{data.quote}</small></dd></div>
    <div><dt>{t("trading.equity")}</dt><dd><bdi>{mark ? "—" : f.equity}</bdi></dd></div>
    <div><dt>{t("trading.replay.unrealized")}</dt><dd>
      <bdi>{mark ? "—" : f.unrealizedPnl}</bdi>
    </dd></div>
    <div><dt>{t("account.fundingTotal")}</dt><dd><bdi>{f.balance}</bdi></dd></div>
  </dl>;
}

function Positions({ data }: { data: Snapshot }) {
  const rows = data.positions!;
  return <section className="exercise-block">
    <div className="exercise-label">{t("trading.tab.positions")} <Badge>{rows.length === data.positionCount
      ? rows.length : rows.length + " / " + data.positionCount}</Badge></div>
    {rows.length ? <div className="exercise-table">
      <table>
        <thead><tr><th>{t("replay.wb.assets")}</th><th>{t("trade.qty")}</th>
          <th>{t("trading.replay.avgEntry")}</th><th>{t("trading.replay.unrealized")}</th></tr></thead>
        <tbody>{rows.map((p, i) => <tr data-exercise-position={p.symbol} key={i}>
          <th scope="row"><bdi>{p.symbol}</bdi><small>
            <bdi>{p.exchange} · {p.marketType}</bdi> · {t(p.direction.toLowerCase() === "short" ? "trading.short" : "trading.long")}
          </small></th>
          <td><bdi>{p.openQty}</bdi></td>
          <td><bdi>{p.avgEntryPrice ?? "—"}</bdi></td>
          <td><bdi>{p.unrealizedPnl ?? "—"}</bdi>
            <small title={p.markAtMs == null ? "" : utc(p.markAtMs)}>{t("trading.ticket.reference")} <bdi>{p.markPrice ?? "—"}</bdi></small>
          </td>
        </tr>)}</tbody>
      </table>
    </div> : <small className="exercise-empty">{t("trading.positions.empty")}</small>}
  </section>;
}

function Fills({ data }: { data: Snapshot }) {
  const rows = data.fills!;
  return <section className="exercise-block">
    <div className="exercise-label">{t("replay.wb.fills")} <Badge>{rows.length}</Badge></div>
    {!rows.length ? <small className="exercise-empty">{t("extensions.none")}</small> : <div className="exercise-table">
      <table>
        <thead><tr><th>{t("replay.wb.assets")}</th><th>{t("trade.qty")}</th><th>{t("trading.manual.price")}</th>
          <th>{t("trading.manual.fee")}</th></tr></thead>
        <tbody>{rows.map((f, i) => <tr key={i} data-exercise-fill={f.symbol}>
          <th scope="row"><bdi>{f.symbol}</bdi> <span data-side={f.side}>{t(f.side === "buy" ? "trading.ticket.buy" : "trading.ticket.sell")}</span>
            <small title={f.exchange + " · " + f.marketType}><bdi>{utc(f.timeMs)}</bdi></small></th>
          <td><bdi>{f.quantity}</bdi></td><td><bdi>{f.price}</bdi></td>
          <td><bdi>{f.fee} {f.feeCurrency}</bdi></td>
        </tr>)}</tbody>
      </table>
    </div>}
  </section>;
}

export function PracticeAccount({ desk, grant }: { desk: Desk; grant: Grant }) {
  const data = desk.data.view;
  const entry = desk.data.overview!.accounts.find(a => a.id === grant.account);
  return <div className="exercise-account">
    <div className="exercise-line">
      <div className="exercise-name">
        <strong><bdi>{grant.account === "rehearsal" ? t("unified.practice.ledger") : entry?.name}</bdi></strong>
        <small>{t("settings.workbench.readOnly")} · <bdi>{timeLeft(grant.readUntilMs, desk.now)}</bdi>
          {" · "}{grant.sections.map(label).join(" / ")}</small>
      </div>
      <Button size="sm" disabled={desk.busy} data-exercise-revoke
        onClick={() => void desk.decideAccess("revoke")}>{t("unified.local.revoke")}</Button>
    </div>
    {!data ? <Button disabled={desk.busy} data-exercise-read onClick={() => void desk.refresh()}>{t("extensions.refresh")}</Button> : <>
      {data.account !== "rehearsal" && data.valuation && data.valuation !== "current"
        && <InlineAlert tone="warning">{t(data.valuation === "stale" ? "account.stale" : "account.unknown")}</InlineAlert>}
      {data.funds && <Balances data={data} />}
      {data.positions && <Positions data={data} />}
      {data.fills && <Fills data={data} />}
      <small className="exercise-meta">{t("unified.views.asOf", { time: utc(data.asOfMs) })} · <bdi>{data.quote}</bdi></small>
    </>}
  </div>;
}
