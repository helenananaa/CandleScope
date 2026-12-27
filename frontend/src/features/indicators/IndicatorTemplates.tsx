import { useState } from "react";
import { Button, IconButton } from "../../components/ui/Button.js";
import { Input } from "../../components/ui/Field.js";
import { Icon } from "../../components/icons/Icon.js";
import { confirmAction, notify } from "../../components/ui/overlay/overlayApi.js";
import { useLocale } from "../../i18n/useLocale.js";
import {
  templateEntries,
  templateBuiltin,
  templateLayout,
  type LibraryState,
  type LibraryTemplate,
  type IndicatorLayoutPort,
} from "./indicatorLibrary.js";
import type { IndicatorDefinition, IndicatorPreset } from "./indicatorTypes.js";
import type { IndicatorPanelMarketStudy } from "./IndicatorPanel.js";
import { isMarketStudyId, type SelectedMarketStudy } from "./marketStudySettings.js";

interface Props {
  state: LibraryState;
  save: (update: (s: LibraryState) => LibraryState) => boolean;
  active: IndicatorDefinition[];
  marketStudies: readonly IndicatorPanelMarketStudy[];
  applyMarket: ((items: SelectedMarketStudy[]) => void) | undefined;
  presets: IndicatorPreset[];
  resolve: (item: IndicatorPreset) => Promise<IndicatorDefinition>;
  apply: (items: IndicatorDefinition[]) => void;
  layout: IndicatorLayoutPort | undefined;
  close: () => void;
}
export function IndicatorTemplates({
  state,
  save,
  active,
  marketStudies,
  applyMarket,
  presets,
  resolve,
  apply,
  layout,
  close,
}: Props) {
  const zh = useLocale().startsWith("zh");
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const entries = templateEntries(active);
  const selected = marketStudies.flatMap((item) =>
    item.added && isMarketStudyId(item.id) ? [{ id: item.id, visible: item.visible }] : [],
  );
  const hasStudies = entries.length > 0 || (!!applyMarket && selected.length > 0);
  const store = async () => {
    const title = name.trim();
    if (!title || !hasStudies) return;
    if (
      state.templates.some((item) => item.name === title) &&
      !(await confirmAction({
        title: zh ? "覆盖组合「" + title + "」？" : "Replace “" + title + "”?",
        confirmLabel: zh ? "覆盖" : "Replace",
      }))
    )
      return;
    const captured = templateLayout(layout?.current?.capture() ?? null, entries, selected);
    if (
      save((s) => ({
        ...s,
        templates: [
          { name: title, entries, ...(applyMarket ? { marketStudies: selected } : {}), layout: captured },
          ...s.templates.filter((t) => t.name !== title),
        ],
      }))
    )
      setName("");
  };
  const load = async (template: LibraryTemplate) => {
    setBusy(true);
    try {
      if (
        template.marketStudies?.length &&
        (!applyMarket ||
          template.marketStudies.some((item) => !marketStudies.some((option) => option.id === item.id)))
      ) {
        throw new Error("Market studies are unavailable on this surface");
      }
      const custom = active.filter((item) => !templateBuiltin(item));
      const pending = new Map<string, Promise<IndicatorDefinition>>();
      // Resolve trusted catalog records afresh. Templates never carry script
      // sources or runtime output, and unavailable entries abort the whole edit.
      const next = await Promise.all(
        template.entries.map(async (item) => {
          const preset = presets.find((p) => p.engineName === item.engine);
          if (!preset || custom.some((c) => c.id === item.id)) throw new Error(item.engine);
          const promise = pending.get(item.engine) ?? resolve(preset);
          pending.set(item.engine, promise);
          const definition = await promise;
          if (definition.engineName !== item.engine) throw new Error(item.engine);
          const params = { ...definition.params };
          for (const input of definition.paramSchema ?? []) {
            const key = input.key ?? input.name;
            if (!key || !Object.hasOwn(item.params, key)) continue;
            const v = item.params[key];
            if (
              (input.options && !input.options.includes(String(v))) ||
              (input.type === "color" && !/^#[0-9a-f]{6}$/i.test(String(v))) ||
              (input.type === "bool" && typeof v !== "boolean") ||
              (["int", "float"].includes(input.type ?? "") &&
                (typeof v !== "number" ||
                  !Number.isFinite(v) ||
                  (input.type === "int" && !Number.isInteger(v)) ||
                  v < (input.min ?? -Infinity) ||
                  v > (input.max ?? Infinity)))
            )
              throw new Error(key);
            params[key] = v;
          }
          return { ...definition, id: item.id, params, visible: item.visible };
        }),
      );
      apply([...next, ...custom]);
      if (template.marketStudies) applyMarket?.(template.marketStudies);
      if (template.layout) layout?.current?.restore(template.layout);
      close();
    } catch {
      notify({
        tone: "danger",
        title: zh ? "组合未应用，请检查指标是否可用" : "Template unavailable. Check the required studies.",
      });
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="indicator-templates">
      <div className="indicator-row-desc">
        {!applyMarket
          ? zh
            ? "保存内置指标、参数、颜色及副图布局。应用时保留自定义脚本。"
            : "Save builtins, settings, colors and panes. Applying preserves scripts."
          : zh
            ? "保存内置指标、行情数据指标和副图布局，包括隐藏或休眠的指标。应用时保留自定义脚本。"
            : "Save builtins, market studies and panes, including hidden or dormant studies. Applying preserves scripts."}
      </div>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void store();
        }}
      >
        <Input
          size="sm"
          aria-label={zh ? "组合名称" : "Template name"}
          placeholder={zh ? "组合名称" : "Template name"}
          maxLength={48}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <Button size="sm" type="submit" disabled={!name.trim() || !hasStudies || busy}>
          {zh ? "保存当前" : "Save current"}
        </Button>
      </form>
      {!hasStudies && (
        <span className="indicator-row-desc">
          {applyMarket
            ? zh ? "请先添加内置指标或行情数据指标" : "Add a built-in indicator or market study first"
            : zh ? "请先添加内置指标" : "Add a built-in indicator first"}
        </span>
      )}
      <ul className="indicator-list">
        {state.templates.map((t) => (
          <li key={t.name} className="indicator-preset-item">
            <div className="indicator-row-main">
              <strong>{t.name}</strong>
              <span className="indicator-row-desc">
                {t.entries
                  .map((e) => e.engine + (e.params.period ? " " + String(e.params.period) : ""))
                  .concat(
                    (t.marketStudies ?? []).map((s) => marketStudies.find((m) => m.id === s.id)?.name ?? s.id),
                  )
                  .join(" · ")}
              </span>
            </div>
            <div className="indicator-row-actions">
              <Button size="sm" disabled={busy} onClick={() => void load(t)}>
                {zh ? "应用" : "Apply"}
              </Button>
              <IconButton
                size="sm"
                icon={<Icon name="trash" size={14} />}
                label={zh ? "删除组合" : "Delete template"}
                onClick={async () => {
                  if (
                    await confirmAction({
                      title: zh ? "删除组合「" + t.name + "」？" : "Delete “" + t.name + "”?",
                      tone: "danger",
                      confirmLabel: zh ? "删除" : "Delete",
                    })
                  )
                    save((s) => ({ ...s, templates: s.templates.filter((item) => item.name !== t.name) }));
                }}
              />
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
