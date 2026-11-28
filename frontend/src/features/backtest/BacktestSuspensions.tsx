import { t } from "../../i18n/index.js";
import type { BacktestReport } from "./backtestTypes.js";

interface ReportSuspension {
  firstSessionMs: number;
  lastSessionMs: number;
  sessions: number;
}

const LISTED_RANGES = 5;

/** ADR-DATA-002 D2f: the suspensions an imported stock had inside the run range. */
function reportSuspensions(report: Pick<BacktestReport, "data_quality">): ReportSuspension[] {
  const rows = report.data_quality?.suspensions;
  if (!Array.isArray(rows)) return [];
  return rows.flatMap((row: { first_session_ms?: unknown; last_session_ms?: unknown; sessions?: unknown }) =>
    typeof row?.first_session_ms === "number" && typeof row.last_session_ms === "number" && typeof row.sessions === "number"
      ? [{ firstSessionMs: row.first_session_ms, lastSessionMs: row.last_session_ms, sessions: row.sessions }]
      : []);
}

function sessionDate(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

function rangeLabel(item: ReportSuspension): string {
  const first = sessionDate(item.firstSessionMs);
  return item.sessions === 1 ? first : `${first} – ${sessionDate(item.lastSessionMs)}`;
}

export default function BacktestSuspensions({ report }: { report: Pick<BacktestReport, "data_quality"> }) {
  const suspensions = reportSuspensions(report);
  if (suspensions.length === 0) return null;
  const listed = suspensions.slice(0, LISTED_RANGES).map(rangeLabel).join(", ");
  return <p role="status" data-testid="chart-strategy-suspensions">{t("chartTester.result.suspensions", {
    count: suspensions.length,
    sessions: suspensions.reduce((total, item) => total + item.sessions, 0),
    ranges: suspensions.length > LISTED_RANGES ? `${listed}, …` : listed,
  })}</p>;
}
