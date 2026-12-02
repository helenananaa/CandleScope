import { useMemo, useState } from "react";
import { Button, Checkbox, DateTimeInput, Input, Select } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";

import {
  getCommonLocalIntervals,
  resolveLocalIntervalSupport,
} from "./localIntervalPolicy.js";
import { findLocalImportCalendar } from "./localTradingCalendars.js";
import type { LocalDatasetManifest } from "./localDataTypes.js";
import { CALENDAR_ZONES, type CalendarZone } from "../../utils/calendarBasis.js";
import { formatIntervalLabel, intervalWithAnchor, parseIntervalParts } from "../../utils/intervals.js";


export default function LocalIntervalSelector({
  manifest,
  interval,
  onSelect,
}: {
  manifest: LocalDatasetManifest;
  interval: string;
  onSelect(interval: string): void;
}) {
  useLocale();
  const [custom, setCustom] = useState("90m");
  const [mode, setMode] = useState<"default" | "anchor" | "calendar">("default");
  const [zone, setZone] = useState<CalendarZone>("UTC");
  const [anchorTime, setAnchorTime] = useState("");
  const [customEdited, setCustomEdited] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const tradingCalendar = findLocalImportCalendar(manifest.calendar_id) !== null;
  const common = useMemo(() => {
    const values = getCommonLocalIntervals(manifest);
    const active = resolveLocalIntervalSupport(manifest, interval);
    if (active.supported && !values.includes(active.target)) values.push(active.target);
    return values;
  }, [interval, manifest]);
  const customValue = useMemo(() => {
    if (mode === "calendar") return `${custom}~c1~${zone}`;
    if (mode === "anchor") {
      const at = Date.parse(`${anchorTime}Z`);
      if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(anchorTime) || !Number.isFinite(at)
        || new Date(at).toISOString().slice(0, 16) !== anchorTime) return "";
      return intervalWithAnchor(custom, at);
    }
    return custom;
  }, [custom, mode, zone, anchorTime]);
  const customSupport = useMemo(() => {
    const support = resolveLocalIntervalSupport(manifest, customValue);
    return mode === "anchor" && !customValue
      ? { ...support, message: t("interval.anchorInvalid") } : support;
  }, [customValue, manifest, mode]);

  return (
    <div className="local-interval-selector" aria-label={t("local.intervalAria")}>
      <div className="local-interval-buttons" role="toolbar" aria-label={t("local.availableIntervals")}>
        {common.map((value) => {
          const support = resolveLocalIntervalSupport(manifest, value);
          return (
            <Button
              size="sm"
              key={value}
              aria-pressed={support.target === interval}
              onClick={() => {
                onSelect(support.target);
                setFeedback(support.message);
              }}
              title={support.message}
            >
              {formatIntervalLabel(value)}
              {/* Weeks and months of trading days hold a varying number of sessions. */}
              {support.derived && !value.includes("~c1~") && !tradingCalendar && <small>{support.factor}×</small>}
            </Button>
          );
        })}
      </div>
      <form
        className="local-custom-interval"
        onSubmit={(event) => {
          event.preventDefault();
          if (!customSupport.supported) {
            setFeedback(customSupport.message);
            return;
          }
          onSelect(customSupport.target);
          setFeedback(customSupport.message);
        }}
      >
        <label className="local-custom-interval-field">
          <span>{t("local.custom")}</span>
          <Input
            size="sm"
            value={custom}
            onChange={(event) => {
              setCustom(event.target.value);
              setCustomEdited(true);
              setFeedback(null);
            }}
            placeholder="90m"
            aria-label={t("local.customInterval")}
          />
        </label>
        <Checkbox label={t("interval.anchorEnabled")} checked={mode === "anchor"} onChange={(event) => { setMode(event.target.checked ? "anchor" : "default"); setCustomEdited(true); setFeedback(null); }} />
        {mode === "anchor" && (
          <label className="local-custom-interval-field">
            <span>{t("interval.anchorTime")}</span>
            <DateTimeInput size="sm" zoneLabel={false} value={anchorTime ? Date.parse(`${anchorTime}Z`) : null}
              onChange={(ms) => { setAnchorTime(ms === null ? "" : new Date(ms).toISOString().slice(0, 16)); setFeedback(null); }} />
          </label>
        )}
        <Checkbox label={t("interval.calendarEnabled")} checked={mode === "calendar"} onChange={(event) => {
          setMode(event.target.checked ? "calendar" : "default"); setCustomEdited(true); setFeedback(null);
          if (event.target.checked && !["d", "w", "M"].includes(parseIntervalParts(custom)?.unit ?? "")) setCustom("1d");
        }} />
        {mode === "calendar" && <Select size="sm" aria-label={t("interval.calendarZone")} value={zone} onChange={(event) => { setZone(event.target.value as CalendarZone); setFeedback(null); }}>
          {CALENDAR_ZONES.map(value => <option key={value} value={value}>{value}</option>)}
        </Select>}
        <Button size="sm" type="submit" disabled={!customSupport.supported}>{t("local.switch")}</Button>
      </form>
      <span
        className={`local-interval-feedback ${customSupport.supported ? "ok" : "error"}`}
        role={customSupport.supported ? "status" : "alert"}
      >
        {feedback ?? (customEdited ? customSupport.message : "")}
      </span>
    </div>
  );
}
