import { Fragment, useState } from "react";
import { Button, SegmentedControl } from "../../components/ui/index.js";
import { getNumberLocale, t, type LocaleId } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { extensionMessage } from "./extensionCatalog.js";
import { panelNumber } from "./presentationNumbers.js";
import { sortedRows, utcInput, type Reading, type ScanReport, type ScanRow, type Screen } from "./scanModel.js";

function stamp(time: number | null) {
  return time == null ? "—" : utcInput(time).replace("T", " ") + " UTC";
}

function value(point: Reading, locale: LocaleId) {
  switch (point.state) {
    case "withdrawn": return t("unified.views.withdrawn", {}, locale);
    case "expired": return t("common.state.expired", {}, locale);
    case "missing": return t("unified.scan.missing", {}, locale);
    case "unreleased": return t("unified.scan.unreleased", {}, locale);
    case "value": return panelNumber(getNumberLocale(locale), "events")(point.value!);
  }
}

function detail(row: ScanRow, s: Screen, locale: LocaleId, past: boolean) {
  if (row.error === "NOT_REQUESTED") return t("unified.scan.paused", {}, locale);
  if (row.error === "NO_COVERAGE" && past) return t("unified.history.coverage", {}, locale);
  return extensionMessage(row.error ?? "INVALID_DATA", s.pluginId, locale);
}

function Trend({ values }: { values: (number | null)[] }) {
  const numbers = values.filter(n => n !== null);
  if (!numbers.length) return <>—</>;
  const scale = Math.max(...numbers.map(Math.abs)) || 1;
  const lo = Math.min(...numbers) / scale;
  const range = Math.max(...numbers) / scale - lo;
  const y = (v: number) => range ? 26 - 22 * ((v / scale - lo) / range) : 15;
  return <svg className="scan-trend" viewBox="0 0 136 30" aria-hidden="true">
    {values.map((v, i) => {
      if (v === null) return null;
      const x = i * 8 + 4;
      const prev = values[i - 1];
      return <g key={i}>
        {prev != null && <line x1={x - 8} y1={y(prev)} x2={x} y2={y(v)} stroke="currentColor" strokeWidth="1.7" />}
        {(prev == null || values[i + 1] == null) && <circle cx={x} cy={y(v)} r="2.5" fill="currentColor" />}
      </g>;
    })}
  </svg>;
}

function Evidence({ row, report }: { row: ScanRow; report: ScanReport }) {
  const locale = useLocale();
  const start = report.fromMs;
  const end = report.throughMs;
  return <div className="scan-evidence">
    {[row.before, row.reading].map((point, i) => point && <div key={i}>
      <b dir="ltr">{stamp(i ? end : start ?? null)}</b>
      <span>{value(point, locale)}</span>
      {point.eventTimeMs !== null && <>
        <span>{t("trade.time")} · <bdi>{stamp(point.eventTimeMs)}</bdi></span>
        <span>{t("unified.scan.visible")} · <bdi>{stamp(point.visibleAtMs)}</bdi></span>
        <span>{t("local.revisions")} {point.revision}</span>
      </>}
    </div>)}
    {row.samples && start !== undefined && <div className="scan-samples" aria-label={t("unified.scan.trend")}>
      {row.samples.map((n, i) => <span key={i} dir="ltr"
        title={stamp(start + Math.floor((end - start) / 16 * i))}>
        {n == null ? "—" : n.toLocaleString(getNumberLocale(locale), { maximumSignificantDigits: 15 })}
      </span>)}
    </div>}
    {row.basis && <small>{t(row.basis === "publication" ? "unified.history.publication" : "unified.history.observation")}</small>}
    {row.observedAtMs != null && <small>{t("unified.views.asOf", { time: stamp(row.observedAtMs) })}</small>}
    {row.snapshotId && <code dir="ltr">{row.snapshotId}</code>}
  </div>;
}

export function ScanResults({ report, screen }: { report: ScanReport; screen: Screen }) {
  const locale = useLocale();
  const [matched, setMatched] = useState(false);
  const [ascending, setAscending] = useState(false);
  const [expanded, setExpanded] = useState("");
  const past = report.fromMs !== undefined;
  const count = report.rows.filter(r => r.matched).length;
  const scale = Math.max(...report.rows.map(r => Math.abs(r.reading?.value ?? 0))) || 1;
  const rows = sortedRows(report.rows, matched, ascending);
  const columns = past ? 5 : 3;
  return <section data-scan-results className="scan-output" aria-label={t("strategy.resultSlot")}>
    <header>
      <SegmentedControl size="sm" label={t("settings.exchange.filter")} value={matched ? "hit" : "all"}
        options={[{ value: "all", label: t("trade.all") + " " + report.rows.length },
          { value: "hit", label: t("unified.scan.hit") + " " + count }]}
        onChange={v => setMatched(v === "hit")} />
      <small role="status">{t("unified.views.asOf", { time: stamp(report.throughMs) })}</small>
    </header>
    <div className="scan-table">
      <table>
        <thead><tr>
          <th scope="col">{t("replay.wb.assets")}</th>
          {past && <th scope="col">{t("replay.hub.start")}</th>}
          <th scope="col" aria-sort={ascending ? "ascending" : "descending"}>
            <Button size="sm" variant="ghost" onClick={() => setAscending(!ascending)} data-scan-sort>
              {t(past ? "replay.control.end" : "unified.scan.value")} · <bdi>{screen.unit}</bdi> {ascending ? "↑" : "↓"}
            </Button>
          </th>
          {past && <th scope="col">{t("unified.scan.change")}</th>}
          <th scope="col">{t(past ? "unified.scan.trend" : "unified.scan.visible")}</th>
        </tr></thead>
        <tbody>
          {!rows.length && <tr><td colSpan={columns}>{t("pc.noResults")}</td></tr>}
          {rows.map(row => {
            const now = row.reading?.value;
            const before = row.before?.value;
            const delta = now != null && before != null ? now - before : null;
            const open = expanded === row.asset;
            return <Fragment key={row.asset}>
              <tr data-scan-asset={row.asset} data-hit={row.matched}>
                <th scope="row">
                  <Button size="sm" variant="ghost" disabled={!!row.error} aria-expanded={open}
                    onClick={() => setExpanded(open ? "" : row.asset)}>
                    <span aria-hidden="true">{open ? "▾" : "▸"}</span><bdi>{row.asset}</bdi>
                  </Button>
                  {row.matched && <span className="scan-hit">{t("unified.scan.hit")}</span>}
                </th>
                {row.error ? <td colSpan={columns - 1} className="scan-issue">{detail(row, screen, locale, past)}</td> : <>
                  {past && <td>{value(row.before!, locale)}</td>}
                  <td><span className="scan-score" data-state={row.reading!.state}>
                    {!past && now != null && <i style={{ width: Math.abs(now) / scale * 100 + "%" }} />}
                    <bdi>{value(row.reading!, locale)}</bdi>
                  </span></td>
                  {past && <td className="scan-change" data-up={delta == null || !delta ? "" : String(delta > 0)}>
                    {delta !== null && Number.isFinite(delta) ? delta.toLocaleString(getNumberLocale(locale),
                      { signDisplay: "exceptZero", maximumSignificantDigits: 10 }) : "—"}
                  </td>}
                  <td>{past ? <Trend values={row.samples!} /> : <small dir="ltr">{stamp(row.reading!.visibleAtMs)}</small>}</td>
                </>}
              </tr>
              {open && <tr><td colSpan={columns}><Evidence row={row} report={report} /></td></tr>}
            </Fragment>;
          })}
        </tbody>
      </table>
    </div>
    <details className="scan-audit">
      <summary>{t("unified.scan.receipt")}</summary>
      <div><bdi>{screen.pluginId} · {screen.identity.version} · {screen.id} · {screen.runtime}</bdi>
        <code dir="ltr">{screen.identity.packageSha256}</code></div>
      {past && <div>{t("unified.history.title")}<code dir="ltr">{screen.series.archive?.sha256}</code></div>}
      <div>{t("strategy.resultSlot")}<code dir="ltr">{report.receiptId}</code></div>
    </details>
  </section>;
}
