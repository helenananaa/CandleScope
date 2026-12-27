import { Fragment, memo, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type RefObject } from "react";
import { Icon } from "../components/icons/Icon.js";
import { ControlButton, Input, MenuItemButton, Popover } from "../components/ui/index.js";
import {
  commonTimeZones, compactZoneOffset, displayTimeZoneLabel, otherTimeZones, resolveDisplayTimeZone,
} from "../features/settings/displayTimeZones.js";
import { t } from "../i18n/index.js";
import { useLocale } from "../i18n/useLocale.js";
import { formatZonedDateTimeInput } from "../utils/zonedDateTimeInput.js";

interface ClockProps {
  timezone: string;
  onChange(zone: string): void;
}

// Keep the one-second timer below the menu, the status bar and the chart tree.
function ClockReadout({ zone, id }: { zone: string; id: string }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    let timer: number;
    function tick() {
      window.clearTimeout(timer);
      if (document.hidden) return;
      const time = Date.now();
      setNow(time);
      timer = window.setTimeout(tick, 1000 - time % 1000);
    }
    tick();
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, []);
  return <span id={id} dir="ltr" className="market-clock-time">
    <time>{formatZonedDateTimeInput(now, zone).slice(11)}</time>
    <span>{compactZoneOffset(now, zone)}</span>
  </span>;
}

const BATCH = 32;

function ZonePicker({ timezone, onChange, inputRef }: ClockProps & { inputRef: RefObject<HTMLInputElement | null> }) {
  const id = useId();
  const list = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState("");
  const [time] = useState(Date.now);
  const [limit, setLimit] = useState(BATCH);
  const [cursor, setCursor] = useState(-1);
  const locale = useLocale();
  const options = useMemo(() => {
    // Keep the current selection visible even if it isn't a common zone.
    const pinned = new Set(["Local", ...commonTimeZones, timezone]);
    return [...pinned, ...otherTimeZones().filter(zone => !pinned.has(zone))].map(zone => {
      const actual = zone === "Local" ? resolveDisplayTimeZone(zone) : zone;
      const label = displayTimeZoneLabel(zone, locale);
      return { zone, label, actual, pinned: pinned.has(zone) };
    });
  }, [timezone, locale]);
  const filtered = useMemo(() => {
    const key = query.trim().toLowerCase().replaceAll("_", " ").replace("−", "-");
    if (!key) return options;
    const offset = /^(?:utc)?[+-]\d/.test(key) ? key.replace(/([+-])0/, "$1").replace(/:00$/, "") : "";
    return options.filter(({ label, actual, zone }) =>
      `${label} ${zone}`.toLowerCase().replaceAll("_", " ").includes(key)
      || (offset && compactZoneOffset(time, actual).toLowerCase().replace("−", "-").includes(offset)))
      .sort((a, b) => Number(a.zone === "Local") - Number(b.zone === "Local"));
  }, [options, query, time]);
  const active = filtered[cursor];
  useLayoutEffect(() => {
    if (cursor < 0) list.current?.scrollTo(0, 0);
    else document.getElementById(`${id}-${cursor}`)?.scrollIntoView({ block: "nearest" });
  }, [id, cursor, query]);

  function handleKey(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing || !filtered.length) return;
    if (event.key === "Enter" && active) {
      event.preventDefault();
      onChange(active.zone);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const current = cursor < 0 ? filtered.findIndex(item => item.zone === timezone) : cursor;
      const next = current + (event.key === "ArrowDown" ? 1 : -1);
      setCursor(Math.max(0, Math.min(filtered.length - 1, next)));
    }
  }
  return <>
    <div className="market-zone-search">
      <label htmlFor={id}><Icon name="globe" size={16} />{t("settings.appearance.timezoneTitle")}</label>
      <Input id={id} ref={inputRef} type="search" role="combobox" aria-autocomplete="list" aria-expanded
        aria-controls={`${id}-zones`} aria-activedescendant={active ? `${id}-${cursor}` : undefined}
        placeholder={t("settings.exchange.search")} autoComplete="off" value={query}
        onChange={event => { setQuery(event.target.value); setCursor(event.target.value.trim() ? 0 : -1); setLimit(BATCH); }}
        onKeyDown={handleKey} />
    </div>
    <div id={`${id}-zones`} ref={list} role="listbox" aria-label={t("settings.appearance.timezoneTitle")}
      className="market-zone-list" onScroll={event => {
        const el = event.currentTarget;
        if (el.scrollTop + el.clientHeight >= el.scrollHeight - 90 && limit < filtered.length) setLimit(limit + BATCH);
      }}>
      {filtered.slice(0, Math.max(limit, cursor + 1)).map(({ zone, label, actual, pinned }, index) => (
        <Fragment key={zone}>
          {!query.trim() && !pinned && filtered[index - 1]?.pinned &&
            <div className="market-zone-heading" role="presentation">{t("settings.appearance.timezoneAll")}</div>}
          <MenuItemButton id={`${id}-${index}`} role="option" tabIndex={-1} title={zone === "Local" ? label : actual}
            aria-selected={zone === timezone} aria-setsize={filtered.length} aria-posinset={index + 1}
            data-highlighted={index === cursor || undefined} data-zone={zone}
            icon={zone === timezone ? <Icon name="check" size={14} /> : null}
            hint={compactZoneOffset(time, actual)} onClick={() => onChange(zone)}>
            {label}
          </MenuItemButton>
        </Fragment>
      ))}
      {!filtered.length && <p role="status">{t("search.noResults")}</p>}
    </div>
  </>;
}

function MarketClock({ timezone, onChange }: ClockProps) {
  useLocale();
  const id = useId();
  const anchorRef = useRef<HTMLButtonElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const zone = useMemo(() => resolveDisplayTimeZone(timezone), [timezone]);
  const title = t("settings.appearance.timezoneTitle");
  const label = `${title} · ${timezone === "Local" ? displayTimeZoneLabel(timezone) : zone}`;
  return <span className="market-clock">
    <ControlButton ref={anchorRef} size="sm" title={label} aria-label={label} aria-describedby={id}
      aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(value => !value)}>
      <ClockReadout id={id} zone={zone} />
      <Icon name={open ? "chevron-down" : "chevron-up"} size={13} />
    </ControlButton>
    <Popover anchorRef={anchorRef} initialFocusRef={inputRef} label={title} open={open} onClose={() => setOpen(false)}
      placement="top-end" className="market-zone-picker">
      <ZonePicker inputRef={inputRef} timezone={timezone} onChange={next => {
        if (next !== timezone) onChange(next);
        setOpen(false);
      }} />
    </Popover>
  </span>;
}

export default memo(MarketClock);
