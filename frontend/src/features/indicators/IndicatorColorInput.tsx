import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { Input } from "../../components/ui/Field.js";
import { isIndicatorAppearanceParam, type PublishIndicatorColor } from "./indicatorAppearance.js";
import type { IndicatorDefinition } from "./indicatorTypes.js";

interface Props {
  indicator: IndicatorDefinition;
  paramKey: string;
  value: string;
  title?: string;
  disabled?: boolean;
  onPreview?: PublishIndicatorColor | undefined;
  onCommit(indicator: IndicatorDefinition, key: string, value: string): void;
}

/** Native color pickers can emit an input for every pointer position. Keep
 * the swatch responsive, but don't write each sample to the workspace. */
export function IndicatorColorInput(props: Props) {
  const latest = useRef(props);
  const [draft, setDraft] = useState<string | null>(null);
  const pending = useRef<string | null>(null);
  const frame = useRef<number | undefined>(undefined);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const finish = useCallback((commit: boolean) => {
    clearTimeout(timer.current);
    if (frame.current !== undefined) cancelAnimationFrame(frame.current);
    frame.current = undefined;
    const color = pending.current;
    if (color === null) return;
    pending.current = null;
    const { indicator, paramKey, value, onPreview, onCommit } = latest.current;
    const changed = commit && color !== value;
    if (changed) onCommit(indicator, paramKey, color);
    if (isIndicatorAppearanceParam(indicator, paramKey)) onPreview?.(null, changed);
    setDraft(null);
  }, []);

  useLayoutEffect(() => {
    if (latest.current.value !== props.value || latest.current.indicator.id !== props.indicator.id
      || latest.current.onPreview !== props.onPreview) finish(false);
    latest.current = props;
  });
  useLayoutEffect(() => () => finish(true), [finish]);

  const change = (color: string) => {
    pending.current = color;
    setDraft(color);
    if (props.onPreview && isIndicatorAppearanceParam(props.indicator, props.paramKey)
      && frame.current === undefined) {
      frame.current = requestAnimationFrame(() => {
        frame.current = undefined;
        const { indicator, paramKey, onPreview } = latest.current;
        if (pending.current !== null) onPreview?.({ id: indicator.id, key: paramKey, color: pending.current });
      });
    }
    clearTimeout(timer.current);
    // Some desktop pickers return focus to the same field without blurring.
    timer.current = setTimeout(() => finish(true), 350);
  };

  return <Input size="sm" type="color" title={props.title} disabled={props.disabled}
    value={draft ?? props.value} onChange={event => change(event.currentTarget.value)}
    onBlur={() => finish(true)} />;
}
