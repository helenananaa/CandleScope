import { useState, type ReactNode } from "react";
import { Icon, type IconName } from "../../../components/icons/Icon.js";
import { Button, ConfirmDialog, Disclosure, Field, IconButton, Input, Tooltip, type InputProps } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";

export function Help({ text }: { text: string }) {
  return <Tooltip content={text} delayMs={180}>
    <span className="bt-help" tabIndex={0} role="img" aria-label={text}><Icon name="info" size={13} /></span>
  </Tooltip>;
}

export function ResetConditions({ onReset, disabled, confirm }: {
  onReset(): void; disabled?: boolean; confirm?: boolean;
}) {
  const [asking, setAsking] = useState(false);
  return <>
    <Button variant="ghost" size="sm" disabled={disabled} icon={<Icon name="refresh" size={13} />}
      onClick={() => confirm ? setAsking(true) : onReset()}>{t("conditions.reset")}</Button>
    <ConfirmDialog open={asking} busy={!!disabled} title={t("conditions.reset")} message={t("conditions.confirm")}
      confirmLabel={t("conditions.reset")} onCancel={() => setAsking(false)}
      onConfirm={() => { setAsking(false); onReset(); }} />
  </>;
}

// Keep decimal zeros and the cursor intact until blur. Passing a freshly
// converted value back to a number input mid-keystroke turns "0.0" into "0".
export function DecimalInput({ value, onChange, ...props }: Omit<InputProps, "value" | "type" | "onBlur"> & {
  value: string | number;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  return <Input {...props} type="number" value={editing ?? value}
    onChange={event => { setEditing(event.currentTarget.value); onChange?.(event); }}
    onBlur={() => setEditing(null)} />;
}

export function ConditionField({ label, help, error, reset, children }: {
  label: string; help?: string | undefined; error?: string | undefined; reset?: (() => void) | undefined; children: ReactNode;
}) {
  return <div className="bt-setting">
    <Field label={<>{label}{help && <Help text={help} />}</>} error={error}>{children}</Field>
    {reset && <IconButton size="sm" label={t("conditions.reset") + " · " + label}
      icon={<Icon name="refresh" size={12} />} onClick={reset} />}
  </div>;
}

export function ConditionGroup({ title, icon, count, summary, warning, children, onToggle }: {
  title: string; icon: IconName; count: number; summary?: string; warning?: boolean; children: ReactNode; onToggle?: (open: boolean) => void;
}) {
  return <Disclosure {...(onToggle ? { onToggle } : {})} className="bt-condition-group" summary={<>
    <Icon name={warning ? "warning" : icon} size={15} />
    <strong>{title}</strong>
    <span data-warning={!!warning} data-changed={count > 0}>
      {count ? t("conditions.changed", { count }) : summary ?? t("indicator.default")}
    </span>
  </>}>{children}</Disclosure>;
}
