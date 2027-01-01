import { useRef, useState, type ReactNode } from "react";
import { Icon, type IconName } from "../../../components/icons/Icon.js";
import { Button, Field, IconButton, Input, Menu, OptionButton, Popover, SegmentedControl, type MenuItem } from "../../../components/ui/index.js";
import { ConditionField } from "../conditions/ConditionParts.js";
import { bpsToPercent, percentToBps } from "../conditions/costUnits.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { formatIntervalLabel } from "../../../utils/intervals.js";
import type { FollowRange } from "../follow/scriptFollow.js";
import { exportTradeRows, orderTrades, recentTrades, tradeRow } from "../runResult/tradeReviewModel.js";
import type { RunResultTrade } from "../runResult/runResult.js";
import type { ReportNavigation } from "../runResult/useReportNavigation.js";
import { exportStrategyReport } from "./nativeReportDownload.js";
import type { NativeExecutionMode, NativeRun } from "./nativeBacktestApi.js";
import type { NativeHostSettings } from "./nativeExecutionSettings.js";
import { manualBounds, readSma, recentDates, smaSource, type DateSelection, type QuickChange, type SmaSettings } from "./nativeQuickSettings.js";

interface QuickFormProps {
  sma: SmaSettings | null;
  host: NativeHostSettings | null;
  runDisabled: boolean;
  apply(change: QuickChange): void;
}

export function StrategyActions({ navigate, trades, forward, refusal, run, navigation }: {
  run: NativeRun | null;
  navigation: ReportNavigation;
  navigate(tab: "script" | "settings" | "history"): void;
  trades: readonly RunResultTrade[] | undefined;
  forward: (() => void) | undefined;
  refusal: string | null;
}) {
  const [open, setOpen] = useState(false);
  const anchor = useRef<HTMLButtonElement>(null);
  const items: MenuItem[] = [
    { id: "script", label: t("native.source"), icon: <Icon name="pencil" size={15} />, onSelect: () => navigate("script") },
    { id: "history", label: t("ux.history"), icon: <Icon name="calendar" size={15} />, onSelect: () => navigate("history") },
    { id: "settings", label: t("replay.hub.sectionAdvanced"), icon: <Icon name="sliders" size={15} />, onSelect: () => navigate("settings") },
  ];
  if (forward) items.push({ id: "forward", label: <span data-testid="native-strategy-forward" title={refusal ?? undefined}>
    {t("strategyForward.title")}{refusal && <small className="native-forward-refusal">{refusal}</small>}
  </span>,
    disabled: refusal !== null, icon: <Icon name="chart-line" size={15} />, onSelect: forward });
  if (run?.result) {
    items.push({ id: "performance", label: t("strategyPanel.performance"), separatorBefore: true,
      icon: <Icon name="chart-line" size={15} />, disabled: !trades, onSelect: () => navigation.open("performance") });
    if (run.execution_mode !== "CANDLESCOPE" || run.replay_contract === "candlescope.external-replay/1") {
      items.push({ id: "replay", label: t("report.replay"), icon: <Icon name="play" size={14} />,
        onSelect: () => navigation.open("replay") });
    }
    items.push({ id: "diagnostics", label: t("strategyDock.diagnostics"), icon: <Icon name="info" size={15} />,
      onSelect: () => navigation.open("diagnostics") },
    { id: "report", label: t(run.execution_mode === "CANDLESCOPE" ? "native.external.export" : "native.export"),
      icon: <Icon name="external" size={15} />,
      onSelect: () => { void exportStrategyReport({ kind: run.execution_mode ?? "NATIVE", id: run.run_id }); } });
  }
  items.push({ id: "export", label: t("replay.integrity.exportCsv") + " · " + t("trade.all") + (trades ? ` (${trades.length})` : ""),
    separatorBefore: true, disabled: !trades?.length, icon: <Icon name="external" size={15} />,
    onSelect: () => { if (trades?.length) exportTradeRows(orderTrades(trades.map(tradeRow), "all", recentTrades)); } });
  return <>
    <IconButton size="sm" ref={anchor} label={t("report.more")} aria-haspopup="menu" aria-expanded={open}
      icon={<Icon name="more" size={17} />} onClick={() => setOpen(!open)} />
    <Menu open={open} anchorRef={anchor} placement="bottom-end" label={t("report.more")} items={items} onClose={() => setOpen(false)} />
  </>;
}

export function DiagnosticAdjustment({ navigate, ...form }: QuickFormProps & { navigate(tab: "script" | "settings"): void }) {
  const [open, setOpen] = useState(false);
  const anchor = useRef<HTMLButtonElement>(null);
  if (!form.host && !form.sma) return <Button size="sm" onClick={() => navigate("script")}>{t("native.source")}</Button>;
  return <>
    <Button ref={anchor} size="sm" aria-haspopup="dialog" aria-expanded={open} disabled={form.runDisabled}
      icon={<Icon name="sliders" size={14} />} onClick={() => setOpen(!open)}>{t("chartTester.tab.settings")}</Button>
    <Popover className="native-quick-popover" placement="bottom-end" label={t("chartTester.tab.settings")}
      open={open} anchorRef={anchor} onClose={() => setOpen(false)}>
      <NativeParameterForm {...form} apply={change => { setOpen(false); form.apply(change); }} />
      <Button size="sm" variant="ghost" onClick={() => navigate("settings")}>{t("replay.hub.sectionAdvanced")}</Button>
    </Popover>
  </>;
}

interface QuickBarProps extends QuickFormProps {
  session: { symbol: string; interval: string; exchange: string };
  range: DateSelection | null;
  loaded: FollowRange | null;
  allowLoaded: boolean;
  blockRun: boolean;
  busy: boolean;
  allowNative: boolean;
  onMode(mode: NativeExecutionMode): void;
  navigate(tab: "script" | "settings" | "overview"): void;
}

function QuickButton({ label, title, icon, disabled, children }: {
  label: string; title: string; icon: IconName; disabled: boolean;
  children(close: () => void): ReactNode;
}) {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const close = () => setOpen(false);
  return <>
    <Button variant="ghost" size="sm" ref={anchor} title={title} disabled={disabled} aria-haspopup="dialog"
      aria-expanded={open} icon={<Icon name={icon} size={15} />} onClick={() => setOpen(!open)}>
      {label}<Icon name="chevron-down" size={12} />
    </Button>
    <Popover className="native-quick-popover" label={title} open={open && !disabled} anchorRef={anchor} onClose={close}>
      {children(close)}
    </Popover>
  </>;
}

function RunButton({ disabled, script }: { disabled: boolean; script?: boolean }) {
  return <Button size="sm" type="submit" variant="primary" icon={<Icon name="play" size={11} filled />} disabled={disabled}>
    {t(script ? "strategyPanel.updateScript" : "strategyPanel.applyRun")}
  </Button>;
}

function RangeForm({ initial, allowLoaded, loaded, blockRun, submit }: {
  initial: DateSelection; allowLoaded: boolean; loaded: FollowRange | null; blockRun: boolean; submit(range: DateSelection): void;
}) {
  const locale = useLocale();
  const [range, setRange] = useState(initial);
  const manual = range.mode === "manual";
  const valid = manual ? !!manualBounds(range) : !!loaded;
  return <form className="native-quick-form" onSubmit={event => {
    event.preventDefault();
    if (valid && !blockRun) submit(range);
  }}>
    {allowLoaded && <SegmentedControl size="sm" label={t("chartTester.settings.date")} value={range.mode}
      options={[{ value: "loaded", label: t("native.loadedRange") }, { value: "manual", label: t("ux.customRange") }]}
      onChange={mode => setRange({ ...range, mode })} />}
    {!manual && <small>{loaded ? t("chartTester.settings.dateAbsolute", {
      start: new Date(loaded.start_time_ms).toLocaleString(locale, { timeZone: "UTC" }),
      end: new Date(loaded.end_time_ms).toLocaleString(locale, { timeZone: "UTC" }),
    }) + " UTC" : t("chartTester.run.waitingForChart")}</small>}
    <div className="native-date-presets">{[7, 30, 90, 180, 365].map(days =>
      <Button key={days} size="sm" onClick={() => setRange(recentDates(days))}>{t("strategyPanel.days", { days })}</Button>
    )}</div>
    {manual && <>
      <Field label={t("preparation.startDate")}><Input type="date" size="sm" required value={range.start}
        onChange={event => setRange({ ...range, start: event.target.value })} /></Field>
      <Field label={t("preparation.endDate")}><Input type="date" size="sm" required value={range.end}
        onChange={event => setRange({ ...range, end: event.target.value })} /></Field>
      {!valid && <small role="alert">{t("strategyPanel.badDate")}</small>}
    </>}
    <RunButton disabled={blockRun || !valid} />
  </form>;
}

function CapitalForm({ sma, host, runDisabled, apply }: QuickFormProps) {
  const [value, setValue] = useState(String(host?.initial_balance ?? sma?.capital ?? ""));
  const capital = Number(value);
  const valid = Number.isFinite(capital) && capital > 0;
  return <form className="native-quick-form" onSubmit={event => {
    event.preventDefault();
    if (!valid || runDisabled) return;
    if (host) apply({ hostSettings: { ...host, initial_balance: capital },
      ...(sma ? { source: smaSource({ ...sma, capital, fee: 0 }) } : {}) });
    else if (sma) apply({ source: smaSource({ ...sma, capital }) });
  }}>
    <Field label={t("native.external.initial_balance")}><Input type="number" required size="sm" min="0" step="any"
      value={value} onChange={event => setValue(event.target.value)} /></Field>
    <RunButton disabled={!valid || runDisabled} script={!!sma} />
  </form>;
}

export function NativeParameterForm({ sma, host, runDisabled, apply }: QuickFormProps) {
  const [fast, setFast] = useState(String(sma?.fast ?? ""));
  const [slow, setSlow] = useState(String(sma?.slow ?? ""));
  const valid = !sma || (Number.isSafeInteger(+fast) && Number.isSafeInteger(+slow) && +fast > 0 && +fast < +slow);
  return <form className="native-quick-form" onSubmit={event => {
    event.preventDefault();
    if (!valid || runDisabled) return;
    const fields = new FormData(event.currentTarget);
    const fee = String(fields.get("fee"));
    const change: QuickChange = {};
    if (sma) change.source = smaSource({ capital: host?.initial_balance ?? sma.capital,
      fast: +fast, slow: +slow, size: Number(fields.get("size")), fee: host ? 0 : Number(fee) });
    if (host) change.hostSettings = { ...host, taker_fee_bps: Number(percentToBps(fee)), slippage_bps: Number(percentToBps(String(fields.get("slippage")))) };
    apply(change);
  }}>
    {sma && <>
      <div className="native-quick-pair">
        <Field label={t("indicator.param.fast")}><Input type="number" required size="sm" min={1} step={1}
          value={fast} onChange={event => setFast(event.target.value)} /></Field>
        <Field label={t("indicator.param.slow")}><Input type="number" required size="sm" min={2} step={1}
          value={slow} onChange={event => setSlow(event.target.value)} /></Field>
      </div>
      {!valid && <small role="alert">{t("strategyPanel.badLength")}</small>}
      <ConditionField label={t("conditions.size")} help={t("conditions.sizeHelp")}><Input type="number" required size="sm" name="size" min="0.000001" max="100" step="any" defaultValue={sma.size} /></ConditionField>
    </>}
    <ConditionField label={t("strategyPanel.fee")} help={t("conditions.feeHelp")}>
      <Input type="number" required size="sm" name="fee" min="0" max={10} step="any" defaultValue={host ? bpsToPercent(host.taker_fee_bps) : sma?.fee} />
    </ConditionField>
    {host && <ConditionField label={t("ux.slippage") + " (%)"} help={t("conditions.slipHelp")}><Input type="number" required size="sm"
      name="slippage" min="0" max={10} step="any" defaultValue={bpsToPercent(host.slippage_bps)} /></ConditionField>}
    <RunButton disabled={!valid || runDisabled} script={!!sma} />
  </form>;
}

export function HistoricalConditions({ run, onClose }: { run: NativeRun; onClose(): void }) {
  const locale = useLocale();
  const config = run.config;
  const sma = config && readSma(config.source);
  const capital = run.execution_mode === "CANDLESCOPE" ? config?.host_settings?.initial_balance : sma?.capital;
  const start = config?.start_time_ms, end = config?.end_time_ms;
  const date = (ms: number) => new Date(ms).toISOString().slice(0, 10).replaceAll("-", "/");
  return <div className="native-quick-bar native-historical-conditions">
    <strong title={run.run_id}>{t("strategyHistory.viewing")}</strong>
    {config?.context?.symbol && <span>{config.context.symbol} · {formatIntervalLabel(config.interval ?? config.context.timeframe)}</span>}
    {start != null && end != null && <span title={new Date(start).toISOString() + " – " + new Date(end).toISOString()}>
      <Icon name="calendar" size={14} />{date(start)} – {date(end)}
    </span>}
    {capital != null && <span title={t("native.external.initial_balance")}><Icon name="wallet" size={14} />{capital.toLocaleString(locale, { maximumFractionDigits: 8 })}</span>}
    {sma && <span title={t("indicator.param.fast") + " / " + t("indicator.param.slow")}>{sma.fast} / {sma.slow} · {sma.size}%</span>}
    <Button variant="ghost" size="sm" onClick={onClose}>{t("strategyHistory.latest")}</Button>
  </div>;
}

export function NativeQuickControls(props: QuickBarProps) {
  const { sma, host, session, range, loaded, busy, navigate } = props;
  const locale = useLocale();
  const bounds = range?.mode === "loaded" ? loaded : range && manualBounds(range);
  const date = (ms: number) => new Date(ms).toISOString().slice(0, 10).replaceAll("-", "/");
  const label = t(range?.mode === "loaded" ? "strategyPanel.range" : "ux.customRange");
  const dates = bounds ? date(bounds.start_time_ms) + " – " + date(bounds.end_time_ms) : "";
  const capital = host?.initial_balance ?? sma?.capital;
  const editor = (close: () => void) => <Button size="sm" variant="ghost" icon={<Icon name="pencil" size={14} />}
    onClick={() => { close(); navigate("script"); }}>{t("native.source")}</Button>;
  const form = (close: () => void) => ({ sma, host, runDisabled: props.runDisabled,
    apply(change: QuickChange) { close(); props.apply(change); } });
  return <div className="native-quick-bar">
    {range && <QuickButton icon="calendar" disabled={busy} label={[label, dates].filter(Boolean).join("  ")} title={t("chartTester.settings.date") + " · UTC"}>
      {close => <RangeForm initial={range} allowLoaded={props.allowLoaded} loaded={loaded} blockRun={props.blockRun}
        submit={next => form(close).apply({ range: next })} />}
    </QuickButton>}
    <QuickButton icon="wallet" disabled={busy} label={capital == null ? t("native.external.initial_balance") : capital.toLocaleString(locale, { maximumFractionDigits: 8 })}
      title={t("native.external.initial_balance")}>
      {close => capital == null ? <><small>{t("native.description")}</small>{editor(close)}</> : <CapitalForm {...form(close)} />}
    </QuickButton>
    <QuickButton icon="exchange" disabled={busy} label={t(host ? "strategyExecution.candleScope" : "strategyExecution.script")} title={t("strategyExecution.title")}>
      {close => <div className="native-quick-engines" role="radiogroup" aria-label={t("strategyExecution.title")}>
        {(["NATIVE", "CANDLESCOPE"] as const).map(mode => <OptionButton key={mode} variant="row" role="radio"
          selected={(mode === "NATIVE") === !host} disabled={mode === "NATIVE" && !props.allowNative}
          onClick={() => { close(); props.onMode(mode); }}>
          <strong>{t(mode === "NATIVE" ? "strategyExecution.script" : "strategyExecution.candleScope")}</strong>
          <small>{t(mode === "NATIVE" ? "native.description" : "native.external.description")}</small>
        </OptionButton>)}
      </div>}
    </QuickButton>
    <QuickButton icon="sliders" disabled={busy} label={t("chartTester.tab.settings")} title={t("chartTester.tab.settings")}>
      {close => <>
        {(sma || host) && <NativeParameterForm {...form(close)} />}
        {!sma && editor(close)}
        <Button size="sm" variant="ghost" icon={<Icon name="sliders" size={14} />}
          onClick={() => { close(); navigate("settings"); }}>
          {t("replay.hub.sectionAdvanced")}
        </Button>
      </>}
    </QuickButton>
    <span className="native-quick-market"><strong>{session.symbol}</strong> · {formatIntervalLabel(session.interval)} · {session.exchange.toUpperCase()}</span>
  </div>;
}
