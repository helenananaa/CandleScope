import { retryActions } from "./extensionRetry.js";
/**
 * IndicatorPanel — slide-out panel for browsing, adding, and managing indicators.
 *
 * Features:
 * - Browse built-in presets (MA, EMA, BOLL, RSI, MACD, etc.)
 * - View & manage active indicators (toggle visibility, remove, edit params)
 * - Open code editor for custom indicators
 */
import { RightDrawer } from "../../components/RightDrawer.js";
import { Button, IconButton } from "../../components/ui/Button.js";
import { TabPanel, Tabs } from "../../components/ui/Choice.js";
import { Badge, InlineAlert } from "../../components/ui/Display.js";
import { EmptyState } from "../../components/ui/EmptyState.js";
import { Checkbox, Field, Input, Select, Textarea } from "../../components/ui/Field.js";
import { confirmAction, notify } from "../../components/ui/overlay/overlayApi.js";
import { describeError } from "../../i18n/serverErrors.js";
import { Icon } from "../../components/icons/Icon.js";
import { useCallback, useEffect, useId, useState } from "react";
import { studySpec } from "./studyCatalog.js";
import { studyOptionLabel } from "./studyLabels.js";
import { IndicatorTemplates } from "./IndicatorTemplates.js";
import type { SelectedMarketStudy } from "./marketStudySettings.js";
import { describeInstance, LIBRARY_KEY, readLibrary, writeLibrary, type LibraryState, type IndicatorLayoutPort } from "./indicatorLibrary.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { command } from "../app-control/commandRegistry.js";
import { array, bool, choice, empty, json, number, object, optional, record, schema, text } from "../app-control/commandSchema.js";
import { t, type MessageKey } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import {
  shouldShowIndicatorCatalogLoading,
  useIndicatorCatalogRuntime,
} from "./useIndicatorCatalogRuntime";
import { indicatorDescription, indicatorDisplayName, indicatorDisplayPanes } from "./indicatorDisplayName.js";
import { IndicatorCategoryIcon } from "./IndicatorCategoryIcon.js";
import { IndicatorNumberInput } from "./IndicatorNumberInput.js";
import { IndicatorColorInput } from "./IndicatorColorInput.js";
import type { PublishIndicatorColor } from "./indicatorAppearance.js";
import { indicatorParamLabel, indicatorSourceLabel } from "./indicatorParamLabels.js";
import IndicatorEditor from "./IndicatorEditor";
import { isFrontendScript } from "./frontendScriptContract.js";
import { isRetiredScriptIndicator } from "./retiredScriptIndicator.js";
import type { ReactNode } from "react";
import type { CatalogIndicator } from "./useIndicatorCatalogRuntime.js";
import type {
  CustomIndicatorRecord,
  IndicatorDefinition,
  IndicatorParameterSchema,
  IndicatorParams,
} from "./indicatorTypes.js";
import type {
  IndicatorEditorSource,
  IndicatorEditorValue,
} from "./IndicatorEditor.js";

/**
 * Catalog category → stable group key. Built-ins report English categories;
 * the Chinese entries only recognise categories saved by older builds and
 * custom scripts. Labels come from the message catalogs, never from here.
 */
const CATEGORY_GROUP_KEYS: Record<string, string> = {
  trend: "trend", Trend: "trend", "趋势": "trend",
  momentum: "momentum", Momentum: "momentum", "动量": "momentum",
  oscillator: "oscillator", Oscillator: "oscillator", "震荡": "oscillator",
  volatility: "volatility", Volatility: "volatility", "波动": "volatility", "波动率": "volatility",
  volume: "volume", Volume: "volume", "成交量": "volume",
  "contract-data": "contract-data", "合约数据": "contract-data",
  custom: "custom", "自定义": "custom",
};

function categoryGroupKey(category: string | null | undefined, fallback: string): string {
  const raw = category || fallback;
  return Object.hasOwn(CATEGORY_GROUP_KEYS, raw) ? CATEGORY_GROUP_KEYS[raw]! : raw;
}

const CATEGORY_MESSAGE_KEYS: Record<string, MessageKey> = {
  plugins: "settings.category.plugins",
  trend: "indicator.category.trend",
  momentum: "indicator.category.momentum",
  oscillator: "indicator.category.oscillator",
  volatility: "indicator.category.volatility",
  volume: "indicator.category.volume",
  "contract-data": "indicator.category.contract",
  custom: "indicator.category.custom",
};

function categoryDisplayLabel(cat: string): string {
  const key = CATEGORY_MESSAGE_KEYS[cat];
  return key ? t(key) : cat;
}

const SOURCE_OPTIONS = ["open", "high", "low", "close", "hl2", "hlc3", "ohlc4", "hlcc4"];
const parameterFields = object({ key: optional(text(128)), name: optional(text(128)), label: optional(text(256, 0)), title: optional(text(256, 0)), tooltip: optional(text(2048, 0)), group: optional(text(128, 0)), inline: optional(text(128, 0)), type: optional(text(64)), default: optional(json), current: optional(json), min: optional(number()), max: optional(number()), minval: optional(number()), maxval: optional(number()), step: optional(number()), options: optional(array(text(256), 256)), confirm: optional(bool), active: optional(bool), display: optional(text(64)) });
const parameterSchema = schema<IndicatorParameterSchema>(parameterFields.jsonSchema, (input) => { const result = parameterFields.parse(input); if (!result.key && !result.name) throw new Error("PARAMETER_NAME_REQUIRED"); return result as IndicatorParameterSchema; });
const ENGINE_SCRIPT_MARKER = "# __ENGINE__:";

type IndicatorPanelTab = "presets" | "active" | "editor";
type IndicatorBadgeTone = "builtin" | "custom" | "main" | "sub" | "neutral";
export type IndicatorPanelMarketStudyStatus =
  | "idle"
  | "loading"
  | "ready"
  | "dormant"
  | "hidden"
  | "error";

export interface IndicatorPanelMarketStudy {
  id: string;
  name: string;
  description?: string;
  category?: string;
  added: boolean;
  visible: boolean;
  supported: boolean;
  unsupportedReason?: string | null;
  status?: IndicatorPanelMarketStudyStatus;
  statusText?: string | null;
  canRefreshHistory?: boolean;
  error?: string | null;
}

type UiParamSchema = IndicatorParameterSchema & {
  key: string;
  title?: string;
  tooltip?: string;
};

interface CustomIndicatorDraft extends IndicatorDefinition {
  id: string;
  name: string;
  script: string;
  params: IndicatorParams;
  securityMode?: string;
  kind: "script";
}

export interface IndicatorPanelProps {
  staticCatalog?: import("./useIndicatorCatalogRuntime.js").StaticIndicatorCatalog;
  /** The tab shown when the drawer opens; the library by default. */
  initialTab?: "presets" | "active";
  allowCustomIndicators?: boolean;
  customIndicatorsUnavailableReason?: string;
  allowedScriptLanguages?: readonly string[];
  isOpen: boolean;
  onClose(): void;
  activeIndicators: IndicatorDefinition[];
  paramSchemas?: Record<string, IndicatorParameterSchema[]>;
  activeControls?: (indicator: IndicatorDefinition) => ReactNode;
  onAddIndicator(indicator: IndicatorDefinition): void;
  onReplaceIndicators?: ((items:IndicatorDefinition[])=>void) | undefined;
  onReplaceMarketStudies?: ((items:SelectedMarketStudy[])=>void) | undefined;
  studyDormancy?: Readonly<Record<string,string>> | undefined;
  indicatorLayout?: IndicatorLayoutPort | undefined;
  onRemoveIndicator(indicatorId: string): void;
  onToggleVisibility(indicatorId: string): void;
  onUpdateParams(indicatorId: string, params: IndicatorParams): void;
  onPreviewColor?: PublishIndicatorColor | undefined;
  onUpdateScript(
    indicatorId: string,
    script: string,
    language?: string,
    securityMode?: string,
    name?: string,
  ): void;
  computing: boolean;
  // A provided-data surface may supply its own truthful modeNotice instead
  // of the live-market finality badge (for example, a revealed replay tail).
  realtimeMode?: "enabled" | "degraded" | "historical-only" | null;
  /** False when no Pine alert rule can arm on this chart (see IndicatorEditor). */
  pineAlertsSupported?: boolean;
  onRecompute?: (force?: boolean) => void;
  marketStudies?: readonly IndicatorPanelMarketStudy[];
  onAddMarketStudy?: (studyId: string) => void;
  onRemoveMarketStudy?: (studyId: string) => void;
  onToggleMarketStudyVisibility?: (studyId: string) => void;
  onRefreshMarketStudyHistory?: (id: string) => void;
  modeNotice?: {
    label: string;
    description: string;
  } | null;
  resolveIndicatorSupport?: (
    indicator: IndicatorDefinition,
  ) => {
    supported: boolean;
    reason: string | null;
  };
}

type IndicatorBuiltinLike = Partial<Pick<
  IndicatorDefinition,
  "engineName" | "kind" | "is_builtin" | "script"
>>;

function isBuiltinIndicator(indicator: IndicatorBuiltinLike | null | undefined): boolean {
  return Boolean(
    indicator?.engineName ||
    indicator?.kind === "builtin" ||
    indicator?.is_builtin === true ||
    (typeof indicator?.script === "string" && indicator.script.startsWith(ENGINE_SCRIPT_MARKER))
  );
}

/** A saved Pyne script: the backend lists it with `retired: true`. */
function isRetiredCatalogItem(preset: CatalogIndicator): boolean {
  return ("retired" in preset && preset.retired === true) || isRetiredScriptIndicator(preset);
}

function normalizeParamSchema(schema: IndicatorParameterSchema[] | null | undefined): UiParamSchema[] {
  return Array.isArray(schema)
    ? schema.filter((item): item is UiParamSchema => Boolean(item && item.key))
    : [];
}

function getParamValue(params: IndicatorParams, schema: UiParamSchema): unknown {
  if (params && Object.prototype.hasOwnProperty.call(params, schema.key)) {
    return params[schema.key];
  }
  return schema.current ?? schema.default ?? "";
}

function parseParamValue(rawValue: string | boolean, type: string): unknown {
  if (type === "int") return Number.parseInt(String(rawValue), 10) || 0;
  if (type === "float") return Number.parseFloat(String(rawValue)) || 0;
  if (type === "bool") return Boolean(rawValue);
  return rawValue;
}

function renderInputValue(value: unknown): string | number {
  return typeof value === "string" || typeof value === "number"
    ? value
    : String(value ?? "");
}

function renderHintPaneTarget(renderHints: Record<string, unknown> | undefined): string | null {
  return typeof renderHints?.paneTarget === "string" ? renderHints.paneTarget : null;
}

function marketStudyStatusLabel(study: IndicatorPanelMarketStudy): string | null {
  if (!study.supported || study.status === "dormant") return t("indicator.status.dormant");
  if (!study.visible || study.status === "hidden") return t("drawing.objects.hidden");
  if (study.error || study.status === "error") return t("indicator.status.error");
  if (study.status === "loading") return t("indicator.status.loading");
  return null;
}

function marketStudyStatusMessage(study: IndicatorPanelMarketStudy): string | null {
  if (!study.supported) return study.unsupportedReason || t("indicator.unsupported");
  if (study.error) return study.error;
  return study.statusText || null;
}

function marketStudyMatchesSearch(
  study: IndicatorPanelMarketStudy,
  searchQuery: string,
): boolean {
  if (!searchQuery) return true;
  const query = searchQuery.toLowerCase();
  return [
    study.name,
    study.id,
    study.description,
    study.category,
    categoryDisplayLabel(categoryGroupKey(study.category, "contract-data")),
    study.unsupportedReason,
    study.statusText,
  ].some((value) => String(value || "").toLowerCase().includes(query));
}

export default function IndicatorPanel({
  staticCatalog,
  initialTab = "presets",
  allowCustomIndicators = true,
  customIndicatorsUnavailableReason,
  allowedScriptLanguages,
  isOpen,
  onClose,
  activeIndicators,
  paramSchemas = {},
  activeControls,
  onAddIndicator,
  onReplaceIndicators,
  onReplaceMarketStudies,
  studyDormancy,
  indicatorLayout,
  onRemoveIndicator,
  onToggleVisibility,
  onUpdateParams,
  onPreviewColor,
  onUpdateScript,
  computing,
  realtimeMode = "enabled",
  pineAlertsSupported = true,
  onRecompute,
  marketStudies = [],
  onAddMarketStudy,
  onRemoveMarketStudy,
  onToggleMarketStudyVisibility,
  onRefreshMarketStudyHistory,
  modeNotice = null,
  resolveIndicatorSupport,
}: IndicatorPanelProps) {
  const zh=useLocale().startsWith("zh");
  const [library,setLibrary]=useState(readLibrary);
  const [filter,setFilter]=useState("all");
  useEffect(()=>{
    if(!isOpen)return;
    const reload=()=>setLibrary(readLibrary());
    reload();
    const listen=(event:StorageEvent)=>{if(event.key===LIBRARY_KEY)reload();};
    window.addEventListener("storage",listen);
    window.addEventListener("focus",reload);
    return ()=>{
      window.removeEventListener("storage",listen);
      window.removeEventListener("focus",reload);
    };
  },[isOpen]);
  const saveLibrary=useCallback((change:(s:LibraryState)=>LibraryState)=>{
    const failed=()=>notify({tone:"danger",title:zh?"无法保存指标偏好":"Unable to save indicator preferences"});
    try {
      const next=change(readLibrary());
      void Promise.resolve(writeLibrary(next)).catch(failed);
      setLibrary(next);
      return true;
    }catch{
      failed();
      return false;
    }
  },[zh]);
  const remember=useCallback((id:string)=>saveLibrary(s=>({...s,recent:[id,...s.recent.filter(v=>v!==id)].slice(0,12)})),[saveLibrary]);
  const favorite=(id:string)=>{
    const marked=library.favorites.includes(id);
    return <IconButton className="indicator-favorite" size="sm" pressed={marked}
      label={marked?(zh?"取消收藏":"Unfavorite"):(zh?"收藏":"Favorite")} icon={<Icon name="star" size={15}/>}
      onClick={()=>saveLibrary(s=>({...s,favorites:marked?s.favorites.filter(v=>v!==id):[...s.favorites,id]}))}/>;
  };
  const [tab, setTab] = useState<IndicatorPanelTab>(initialTab);
  const tabsId = useId();
  const {
    customIndicators,
    deleteCustomIndicator,
    presets,
    presetsLoading,
    resolvePresetForChart,
    saveCustomIndicator,
  } = useIndicatorCatalogRuntime({
    isOpen,
    ...(staticCatalog === undefined ? {} : { staticCatalog }),
  });
  const [searchQuery, setSearchQuery] = useState("");
  const [editingIndicator, setEditingIndicator] = useState<IndicatorEditorSource | null>(null);
  // Preview assigns an id and can change the saved language. Neither starts a
  // new editing session: remounting here would discard other language drafts.
  const [editorSession, setEditorSession] = useState(0);
  const activeMarketStudies = marketStudies.filter((study) => study.added);
  const activeItemCount = activeIndicators.length + activeMarketStudies.length;


  const getSchemaForIndicator = useCallback((indicator: IndicatorDefinition): UiParamSchema[] => {
    const spec=studySpec(indicator);
    if(spec){
      const schema=presets.find(p=>p.engineName===spec.code)?.paramSchema??indicator.paramSchema;
      return normalizeParamSchema(schema).filter(field=>spec.code!=="DIVERGENCE"||field.key!=="period"||indicator.params?.oscillator==="RSI");
    }
    const liveSchema = normalizeParamSchema(paramSchemas[indicator.id]);
    if (liveSchema.length > 0 || (indicator.language === "pine" && paramSchemas[indicator.id])) return liveSchema;
    const savedSchema = normalizeParamSchema(indicator.paramSchema);
    if (savedSchema.length > 0) return savedSchema;
    const preset = isBuiltinIndicator(indicator)
      ? presets.find((item) => item.engineName === indicator.engineName || item.id === indicator.id)
      : undefined;
    return normalizeParamSchema(preset?.paramSchema);
  }, [paramSchemas, presets]);

  const handleParamChange = useCallback((
    indicator: IndicatorDefinition,
    key: string,
    value: unknown,
  ) => {
    onUpdateParams(indicator.id, {
      ...(indicator.params || {}),
      [key]: value,
    });
  }, [onUpdateParams]);

  const renderParamControl = useCallback((indicator: IndicatorDefinition, schema: UiParamSchema) => {
    const type = schema.type || "string";
    const value = getParamValue(indicator.params || {}, schema);
    const title = schema.tooltip || "";
    const disabled = schema.active === false;

    if (type === "bool") {
      return (
        <Checkbox
          label={indicatorParamLabel(schema.key, schema.label || schema.title || schema.key, isBuiltinIndicator(indicator))}
          title={title}
          disabled={disabled}
          checked={Boolean(value)}
          onChange={(e) => handleParamChange(indicator, schema.key, e.target.checked)}
        />
      );
    }

    const options = type === "source"
      ? (schema.options || SOURCE_OPTIONS)
      : schema.options;
    if (Array.isArray(options) && options.length > 0) {
      return (
        <Select
          size="sm"
          title={title}
          disabled={disabled}
          value={String(value)}
          onChange={(e) => {
            handleParamChange(indicator, schema.key, parseParamValue(e.target.value, type));
          }}
        >
          {options.map((option) => (
            <option key={option} value={option}>
              {studySpec(indicator)? studyOptionLabel(option,zh) : isBuiltinIndicator(indicator) && schema.key === "source" ? indicatorSourceLabel(option) : option}
            </option>
          ))}
        </Select>
      );
    }

    if (type === "int" || type === "float" || type === "price") {
      return (
        <IndicatorNumberInput
          key={`${indicator.id}:${schema.key}:${String(value)}`}
          value={String(value)}
          title={title}
          disabled={disabled}
          min={schema.min ?? schema.minval}
          max={schema.max ?? schema.maxval}
          step={schema.step ?? (type === "int" ? 1 : 0.1)}
          onCommit={(next) => handleParamChange(indicator, schema.key, next)}
        />
      );
    }

    if (type === "color") {
      return <IndicatorColorInput indicator={indicator} paramKey={schema.key}
        title={title} disabled={disabled} value={String(value)}
        onPreview={onPreviewColor} onCommit={handleParamChange} />;
    }

    if (type === "text_area") {
      return (
        <Textarea
          title={title}
          disabled={disabled}
          value={renderInputValue(value)}
          onChange={(e) => {
            handleParamChange(indicator, schema.key, e.target.value);
          }}
        />
      );
    }

    return (
      <Input
        size="sm"
        title={title}
        disabled={disabled}
        type="text"
        value={renderInputValue(value)}
        onChange={(e) => {
          handleParamChange(indicator, schema.key, parseParamValue(e.target.value, type));
        }}
      />
    );
  }, [handleParamChange, onPreviewColor,zh]);

  const handleAddPreset = useCallback(async (preset: CatalogIndicator) => {
    if (isRetiredCatalogItem(preset)) return;
    try {
      const resolved = await resolvePresetForChart(preset);
      if (!studySpec(resolved) && resolveIndicatorSupport?.(resolved).supported === false) return;
      onAddIndicator(resolved);
      remember(preset.id);
    } catch (err) {
      console.error("Failed to add preset:", err);
    }
  }, [onAddIndicator, remember, resolveIndicatorSupport, resolvePresetForChart]);

  const handleDeleteCustomPreset = useCallback(async (preset: CatalogIndicator) => {
    if (isBuiltinIndicator(preset)) return;
    const confirmed = await confirmAction({
      title: t("indicator.deleteConfirm", { name: preset.name ?? preset.id }),
      confirmLabel: t("indicator.deleteCustom"),
      tone: "danger",
    });
    if (!confirmed) return;

    try {
      await deleteCustomIndicator(preset.id);
      if (activeIndicators.some((item) => item.id === preset.id)) {
        onRemoveIndicator(preset.id);
      }
    } catch (err: unknown) {
      console.error("Failed to delete custom indicator:", err);
      notify({ tone: "danger", title: t("indicator.deleteFailed", { error: err instanceof Error ? describeError(err, err.message) : String(err) }) });
    }
  }, [activeIndicators, deleteCustomIndicator, onRemoveIndicator]);

  const handleCreateCustom = useCallback(() => {
    setEditorSession((session) => session + 1);
    setEditingIndicator({
      id: null,
      name: "My Indicator",
      // The runtime catalog chooses both the language and its starter source.
      script: "",
      params: {},
      description: "",
      securityMode: "safe",
      kind: "script",
      isPreset: false,
    });
    setTab("editor");
  }, []);

  const handleEditIndicator = useCallback((indicator: IndicatorDefinition) => {
    // The editor would offer another language for the old source.
    if (isRetiredScriptIndicator(indicator) || indicator.kind === "plugin") return;
    setEditorSession((session) => session + 1);
    setEditingIndicator({ ...indicator });
    setTab("editor");
  }, []);

  const toCustomDraft = useCallback((updated: IndicatorEditorSource): CustomIndicatorDraft => ({
    ...updated,
    id: updated.id || `custom-${Date.now()}`,
    name: updated.name || "My Indicator",
    script: updated.script || "",
    params: updated.params || {},
    kind: "script",
    engineName: null,
    isPreset: false,
    is_builtin: false,
    category: updated.category || "custom",
  }), []);

  const handleForkBuiltin = useCallback((indicator: IndicatorEditorValue) => {
    setEditorSession((session) => session + 1);
    const draft = toCustomDraft({
      ...indicator,
      id: null,
      name: `${indicator.name || "Builtin Indicator"} Custom`,
      description: indicator.description || "",
      paneTarget: indicator.paneTarget || renderHintPaneTarget(indicator.renderHints) || "sub",
      securityMode: "safe",
    });
    setEditingIndicator(draft);
  }, [toCustomDraft]);

  const handleEditorPreview = useCallback((updated: IndicatorEditorValue) => {
    const active = updated.id ? activeIndicators.find((i) => i.id === updated.id) : null;
    if (updated.id && active && !active.isPreset && !active.engineName) {
      onUpdateScript(
        updated.id,
        updated.script,
        updated.language,
        updated.securityMode,
      );
      if (updated.params) onUpdateParams(updated.id, updated.params);
      setEditingIndicator((prev) => prev ? { ...prev, ...updated } : updated);
    } else {
      const draft = toCustomDraft({ ...updated, id: null });
      onAddIndicator(draft);
      setEditingIndicator((prev) => prev ? { ...prev, ...draft } : draft);
    }
  }, [activeIndicators, onAddIndicator, onUpdateScript, onUpdateParams, toCustomDraft]);

  const handleEditorSave = useCallback(async (updated: IndicatorEditorValue, isCurrent: () => boolean) => {
    const active = updated.id ? activeIndicators.find((i) => i.id === updated.id) : null;
    const shouldFork = !active || active.isPreset || active.engineName;
    const indicatorToSave = shouldFork ? toCustomDraft({ ...updated, id: null }) : toCustomDraft(updated);

    let saved = indicatorToSave;
    try {
      const persisted = await saveCustomIndicator({
        id: indicatorToSave.id,
        kind: "script",
        ...(indicatorToSave.language ? { language: indicatorToSave.language } : {}),
        name: indicatorToSave.name,
        script: indicatorToSave.script,
        description: indicatorToSave.description || "",
        params: indicatorToSave.params || {},
        paramSchema: indicatorToSave.paramSchema || [],
        renderHints: { paneTarget: indicatorToSave.paneTarget || "sub" },
        ...(indicatorToSave.securityMode
          ? { securityMode: indicatorToSave.securityMode }
          : {}),
      });
      const {
        securityMode: persistedSecurityModeValue,
        ...persistedFields
      }: CustomIndicatorRecord = persisted;
      const persistedLanguage = persisted.language || indicatorToSave.language;
      const persistedSecurityMode = persistedSecurityModeValue || indicatorToSave.securityMode;
      saved = toCustomDraft({
        ...persistedFields,
        ...(persistedLanguage ? { language: persistedLanguage } : {}),
        ...(persistedSecurityMode ? { securityMode: persistedSecurityMode } : {}),
      });
    } catch (err) {
      console.error("Failed to save custom indicator:", err);
      notify({ tone: "danger", title: t("indicator.saveFailed", {
        error: err instanceof Error ? describeError(err, err.message) : String(err),
      }) });
      return;
    }

    if (!isCurrent()) return;
    if (!shouldFork && activeIndicators.some((i) => i.id === saved.id)) {
      // Update existing — these already trigger pendingForceCompute in the indicators runtime
      onUpdateScript(
        saved.id,
        saved.script,
        saved.language,
        saved.securityMode || indicatorToSave.securityMode,
        saved.name,
      );
      if (saved.params) onUpdateParams(saved.id, saved.params);
    } else {
      // Add new — addIndicator already triggers pendingForceCompute
      const savedLanguage = saved.language || indicatorToSave.language;
      const savedSecurityMode = saved.securityMode || indicatorToSave.securityMode;
      onAddIndicator({
        ...saved,
        kind: "script",
        engineName: null,
        category: "custom",
        paneTarget: renderHintPaneTarget(saved.renderHints) || indicatorToSave.paneTarget || "sub",
        ...(savedLanguage ? { language: savedLanguage } : {}),
        ...(savedSecurityMode ? { securityMode: savedSecurityMode } : {}),
        isPreset: false,
      });
    }
    setEditingIndicator(null);
    setTab("active");
    // No need to manually call onRecompute — the state changes above
    // already set pendingForceComputeRef which triggers automatic recompute
  }, [activeIndicators, onAddIndicator, onUpdateScript, onUpdateParams, saveCustomIndicator, toCustomDraft]);

  const handleEditorBack = useCallback(() => {
    setEditingIndicator(null);
    setTab(activeItemCount > 0 ? "active" : "presets");
  }, [activeItemCount]);

  // Calculate previewState
  const previewedActiveIndicator = editingIndicator?.id ? activeIndicators.find(i => i.id === editingIndicator.id) : null;
  const previewState = editingIndicator ? {
    id: previewedActiveIndicator?.id || null,
    error: previewedActiveIndicator?.error || null,
    visible: previewedActiveIndicator ? previewedActiveIndicator.visible !== false : true,
    // Preview/add/source changes clear lines before the asynchronous worker
    // publishes a result. Frontend scripts always return at least one line,
    // including successful all-null warm-up output. An ID alone is not success.
    isComputing: computing || Boolean(previewedActiveIndicator
      && isFrontendScript(previewedActiveIndicator)
      && !previewedActiveIndicator.error
      && !previewedActiveIndicator.lines?.length)
  } : null;

  // Filter presets by search
  const allPresets = [...presets, ...customIndicators];
  const marketCategory=(study:IndicatorPanelMarketStudy)=>/delta|cvd/i.test(study.id)?"order-flow":categoryGroupKey(study.category,"contract-data");
  const categories=Array.from(new Set([...allPresets.map(p=>categoryGroupKey(p.category,"custom")),...marketStudies.map(marketCategory)]));
  const categoryName=(name:string)=>name==="levels"?(zh?"支撑与压力":"Levels"):name==="order-flow"?(zh?"订单流":"Order flow"):categoryDisplayLabel(name);
  const accepts=(id:string,category:string)=>filter==="all"||filter===category||
    filter==="favorites"&&library.favorites.includes(id)||filter==="recent"&&library.recent.includes(id);
  const filteredPresets = allPresets.filter((p) => {
    if(!accepts(p.id,categoryGroupKey(p.category,"custom")))return false;
    if (!searchQuery) return true;
    const q = searchQuery.toLowerCase();
    return (
      p.name.toLowerCase().includes(q) ||
      (studySpec(p)?.en??"").toLowerCase().includes(q) ||
      (studySpec(p)?.zh??"").includes(q) ||
      categoryName(categoryGroupKey(p.category,"custom")).toLowerCase().includes(q) ||
      indicatorDisplayName(p).toLowerCase().includes(q) ||
      p.id.toLowerCase().includes(q) ||
      (p.description || "").toLowerCase().includes(q) ||
      indicatorDescription(p).toLowerCase().includes(q) ||
      (p.category || "").toLowerCase().includes(q)
    );
  });
  const filteredMarketStudies = marketStudies.filter((study) => (
    accepts(study.id,marketCategory(study)) && marketStudyMatchesSearch(study, searchQuery)
  ));
  const catalogLoading = shouldShowIndicatorCatalogLoading(
    presetsLoading,
    presets,
    customIndicators,
  );

  // Group presets by category
  const groupedPresets: Record<string, CatalogIndicator[]> = {};
  for (const p of filteredPresets) {
    const cat = filter==="recent"?p.id:categoryGroupKey(p.category, "custom");
    if (!groupedPresets[cat]) groupedPresets[cat] = [];
    groupedPresets[cat].push(p);
  }
  const groupedMarketStudies: Record<string, IndicatorPanelMarketStudy[]> = {};
  for (const study of filteredMarketStudies) {
    const cat = filter==="recent"?study.id:marketCategory(study);
    if (!groupedMarketStudies[cat]) groupedMarketStudies[cat] = [];
    groupedMarketStudies[cat].push(study);
  }
  const groupedCategoryOrder = Array.from(new Set([
    ...Object.keys(groupedPresets),
    ...Object.keys(groupedMarketStudies),
  ]));
  if(filter==="recent"){
    groupedCategoryOrder.sort((a,b)=>library.recent.indexOf(a)-library.recent.indexOf(b));
  }

  const isActive = (presetId: string): boolean => activeIndicators.some((i) => i.id === presetId);

  const controlId = useId();
  useControlCommands(() => ({ id: `indicator-catalog:${controlId}`, title: "Indicator catalog and custom presets", context: () => ({ presets: presets.map((item) => item.id), customIndicators, active: activeIndicators.map((item) => item.id), allowedScriptLanguages }),
    snapshot: () => ({ presets, customIndicators, presetsLoading, tab, searchQuery, allowCustomIndicators, allowedScriptLanguages, marketStudies }), commands: [
      command("tab", "Select the indicator catalog/active/editor tab.", object({ tab: choice(["presets", "active", "editor"]) }), ({ tab }) => setTab(tab)),
      command("search", "Search the catalog.", object({ query: text(256, 0) }), ({ query }) => setSearchQuery(query)),
      command("addPreset", "Resolve a catalog preset and add it through the same support/runtime guards as the UI.", object({ presetId: text(128) }), async ({ presetId }) => {
        const preset = [...presets, ...customIndicators].find((row) => row.id === presetId); if (!preset) throw new Error("PRESET_UNAVAILABLE");
        if (isRetiredCatalogItem(preset)) throw new Error("PYNE_RETIRED: Pyne scripts are no longer supported");
        const resolved = await resolvePresetForChart(preset); if (!studySpec(resolved)&&resolveIndicatorSupport?.(resolved).supported === false) throw new Error("INDICATOR_UNSUPPORTED");
        if (!resolved.engineName&&activeIndicators.some((row) => row.id === resolved.id)) throw new Error("INDICATOR_ID_CONFLICT"); onAddIndicator(resolved);remember(preset.id);
      }),
      command("saveCustom", "Save a custom preset through the catalog service. Unsafe trust is not granted.", object({ id: optional(text(128)), name: text(128), description: text(2048, 0), script: text(48000, 0), language: choice(["pine"]), securityMode: choice(["safe", "research"]), params: record, paramSchema: array(parameterSchema, 128), renderHints: record }), async (value) => {
        if ((allowedScriptLanguages && !allowedScriptLanguages.includes(value.language))) throw new Error("SCRIPT_MODE_UNAVAILABLE");
        return saveCustomIndicator({ ...value, kind: "script" });
      }, { available: () => allowCustomIndicators }),
      command("deleteCustom", "Delete an existing custom preset with explicit confirmation.", object({ presetId: text(128), confirmed: choice([true]) }), async ({ presetId }) => {
        if (!customIndicators.some((row) => row.id === presetId)) throw new Error("CUSTOM_PRESET_UNAVAILABLE"); await deleteCustomIndicator(presetId);
        if (activeIndicators.some((row) => row.id === presetId)) onRemoveIndicator(presetId);
      }, { available: () => allowCustomIndicators }),
      command("marketStudy", "Add, remove or toggle a market study. Unavailable studies remain dormant.", object({ studyId: text(128), action: choice(["add", "remove", "toggle"]) }), ({ studyId, action }) => {
        if (!marketStudies.some((row) => row.id === studyId)) throw new Error("STUDY_UNAVAILABLE");
        const callback = action === "add" ? onAddMarketStudy : action === "remove" ? onRemoveMarketStudy : onToggleMarketStudyVisibility;
        if (!callback) throw new Error("STUDY_UNAVAILABLE"); callback(studyId);
      }),
      command("close", "Close indicator panel.", empty, () => onClose()),
    ] }), isOpen);
  if (!isOpen) return null;

  const paneText = (panes: readonly string[]) => panes.map((pane) => (pane === "main" ? t("indicator.mainPane") : t("indicator.subPane"))).join(" · ");
  const libraryTab: "presets" | "active" = tab === "active" ? "active" : "presets";
  // Closing unmounts the editor and drops its unsaved script, so only its own buttons may close it.
  const editing = tab === "editor" && editingIndicator !== null;

  return (
    <RightDrawer panel="indicator" title={t("indicator.title")} closeLabel={t("indicator.closePanel")}
      onClose={onClose} customHeader={editing} status={
        <div className="indicator-panel-heading">
          {computing && <Badge tone="accent">{t("indicator.computing")}</Badge>}
          {realtimeMode === "historical-only" && (
            <Badge tone="warning" title={t("indicator.historicalOnlyTitle")}>{t("indicator.historicalOnly")}</Badge>
          )}
          {realtimeMode === "degraded" && (
            <Badge tone="warning" title={t("indicator.degradedTitle")}>{t("indicator.degraded")}</Badge>
          )}
          {modeNotice && <Badge title={modeNotice.description}>{modeNotice.label}</Badge>}
        </div>
      }>
        {tab === "editor" && editingIndicator ? (
          <IndicatorEditor
            {...(allowedScriptLanguages === undefined
              ? {}
              : { allowedScriptLanguages })}
            key={editorSession}
            indicator={editingIndicator}
            onSave={handleEditorSave}
            onBack={handleEditorBack}
            onPreview={handleEditorPreview}
            onForkBuiltin={handleForkBuiltin}
            readOnly={isBuiltinIndicator(editingIndicator)}
            previewState={previewState}
            pineAlertsSupported={pineAlertsSupported}
            onToggleVisibility={onToggleVisibility}
          />
        ) : (
          <>
            <div className="indicator-toolbar">
              <Tabs<"presets" | "active">
                id={tabsId}
                className="indicator-tab-bar"
                label={t("indicator.title")}
                value={libraryTab}
                onChange={(next) => setTab(next)}
                tabs={[
                  { value: "presets", label: t("indicator.library") },
                  { value: "active", label: t("indicator.added"), ...(activeItemCount > 0 ? { badge: activeItemCount } : {}) },
                ]}
              />
              {allowCustomIndicators ? (
                <Button size="sm" className="indicator-tab-create" onClick={handleCreateCustom} title={t("indicator.createCustom")}>
                  {t("indicator.custom")}
                </Button>
              ) : (
                <span className="indicator-builtin-only" title={customIndicatorsUnavailableReason}>
                  {t("indicator.builtinOnly")}
                </span>
              )}
            </div>

            <TabPanel tabsId={tabsId} value={libraryTab}>
              {libraryTab === "presets" && (
                <div className="indicator-library">
                  <div className="indicator-library-nav">
                    {[["all",zh?"全部":"All"],["favorites",zh?"收藏":"Favorites"],["recent",zh?"最近":"Recent"],
                      ...(onReplaceIndicators?[["templates",zh?"组合":"Templates"]]:[])].map(([key,label])=>
                      <Button key={key} size="sm" variant="ghost" aria-pressed={filter===key} onClick={()=>setFilter(key!)}>{label}</Button>)}
                  </div>
                  {filter==="templates" && onReplaceIndicators ? <IndicatorTemplates state={library} save={saveLibrary} active={activeIndicators}
                    marketStudies={marketStudies} applyMarket={onReplaceMarketStudies}
                    presets={presets} resolve={resolvePresetForChart} apply={onReplaceIndicators} layout={indicatorLayout} close={()=>setTab("active")}/> : <>
                  <div className="indicator-library-query">
                  <Input
                    type="search"
                    aria-label={t("indicator.search")}
                    placeholder={t("indicator.search")}
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                  />
                  <Select size="sm" aria-label={zh?"指标分类":"Category"} value={categories.includes(filter)?filter:"all"} onChange={e=>setFilter(e.target.value)}>
                    <option value="all">{zh?"全部分类":"Categories"}</option>
                    {categories.map(c=><option key={c} value={c}>{categoryName(c)}</option>)}
                  </Select>
                  </div>

                  {catalogLoading && <EmptyState compact title={t("indicator.loading")} />}

                  {groupedCategoryOrder.map((cat) => {
                    const items = groupedPresets[cat] || [];
                    const studies = groupedMarketStudies[cat] || [];
                    return (
                      <section key={cat} className="indicator-category-group" aria-label={filter==="recent"?undefined:categoryName(cat)}>
                        {filter!=="recent"&&<h4 className="indicator-category-label">
                          <IndicatorCategoryIcon category={cat} />
                          <span>{categoryName(cat)}</span>
                        </h4>}
                        <ul className="indicator-list">
                          {items.map((preset) => {
                            const retired = isRetiredCatalogItem(preset);
                            const support = retired
                              ? { supported: false, reason: t("indicator.pyneRetired") }
                              : (!studySpec(preset) && resolveIndicatorSupport ? resolveIndicatorSupport(preset) : { supported: true, reason: null });
                            const count=preset.engineName?activeIndicators.filter(i=>i.engineName===preset.engineName).length:0;
                            const dormant = studySpec(preset) && studyDormancy?.[preset.engineName!];
                            const active = count>0 || isActive(preset.id);
                            const addDisabled = !active && !support.supported;
                            const builtin = isBuiltinIndicator(preset);
                            const meta = [
                              paneText(indicatorDisplayPanes(preset, builtin || preset.kind === "plugin")),
                              ...(("defaultEnabled" in preset && preset.defaultEnabled) ? [t("indicator.default")] : []),
                            ].filter(Boolean).join(" · ");
                            return (
                              <li key={preset.id} data-indicator-id={preset.id} className="indicator-preset-item" data-active={active ? "true" : undefined} data-retired={retired ? "true" : undefined}>
                                <div className="indicator-row-main">
                                  <span className="indicator-preset-name">
                                    <strong>{indicatorDisplayName(preset)}</strong>
                                    {count>0&&<Badge>×{count}</Badge>}
                                    {dormant && <Badge title={dormant}>{t("indicator.status.dormant")}</Badge>}
                                    {!builtin && <Badge tone="accent">{t(preset.kind === "plugin" ? "settings.category.plugins" : "indicator.customBadge")}</Badge>}
                                    {retired && <Badge tone="warning">{t("indicator.retiredBadge")}</Badge>}
                                    {!retired && !support.supported && <Badge>{t("indicator.replayUnavailable")}</Badge>}
                                  </span>
                                  <span className="indicator-row-desc">
                                    {[indicatorDescription(preset), meta].filter(Boolean).join(" · ")}
                                  </span>
                                  {dormant && <span className="indicator-row-desc">{dormant}</span>}
                                  {!support.supported && support.reason && (
                                    <span className="indicator-row-warning">{support.reason}</span>
                                  )}
                                </div>
                                <div className="indicator-row-actions">
                                  {favorite(preset.id)}
                                  {allowCustomIndicators && !builtin && preset.kind !== "plugin" && (
                                    <IconButton
                                      size="sm"
                                      label={t("indicator.deleteCustom")}
                                      icon={<Icon name="trash" size={14} />}
                                      onClick={() => handleDeleteCustomPreset(preset)}
                                    />
                                  )}
                                  <IconButton
                                    size="sm"
                                    variant={active ? "secondary" : "ghost"}
                                    className={`indicator-add-btn ${active ? "added" : ""}`}
                                    label={active ? (builtin?(zh?"再添加一个":"Add another"):t("indicator.removeFromChart")) : support.reason || t("indicator.addToChart")}
                                    icon={<Icon name={active && !builtin ? "check" : "plus"} size={14} />}
                                    onClick={() => active && !builtin ? onRemoveIndicator(preset.id) : handleAddPreset(preset)}
                                    disabled={addDisabled}
                                  />
                                </div>
                              </li>
                            );
                          })}
                          {studies.map((study) => {
                            const callback = study.added ? onRemoveMarketStudy : onAddMarketStudy;
                            const disabled = !callback;
                            const disabledReason = study.supported
                              ? t("indicator.actionUnavailable")
                              : study.unsupportedReason || t("indicator.unsupported");
                            return (
                              <li key={study.id} data-market-study-id={study.id} className="indicator-preset-item" data-active={study.added ? "true" : undefined}>
                                <div className="indicator-row-main">
                                  <span className="indicator-preset-name">
                                    <strong>{study.name}</strong>
                                    <Badge>{t("indicator.marketDataBadge")}</Badge>
                                    {!study.supported && <Badge title={disabledReason}>{t("indicator.status.dormant")}</Badge>}
                                  </span>
                                  <span className="indicator-row-desc">
                                    {[study.description, t("indicator.subPane")].filter(Boolean).join(" · ")}
                                  </span>
                                  {!study.supported && <span className="indicator-row-desc">{disabledReason}</span>}
                                </div>
                                <div className="indicator-row-actions">
                                  {favorite(study.id)}
                                  <IconButton
                                    size="sm"
                                    variant={study.added ? "secondary" : "ghost"}
                                    className={`indicator-add-btn ${study.added ? "added" : ""}`}
                                    label={disabled
                                      ? disabledReason
                                      : study.added ? t("indicator.removeFromChart") : t("indicator.addToChart")}
                                    pressed={study.added}
                                    icon={<Icon name={study.added ? "check" : "plus"} size={14} />}
                                    onClick={() => {
                                      callback?.(study.id);
                                      if (!study.added) remember(study.id);
                                    }}
                                    disabled={disabled}
                                  />
                                </div>
                              </li>
                            );
                          })}
                        </ul>
                      </section>
                    );
                  })}

                  {!catalogLoading
                    && filteredPresets.length === 0
                    && filteredMarketStudies.length === 0 && (
                    <EmptyState compact title={t("indicator.noMatch")} />
                  )}
                  </>}
                </div>
              )}

              {libraryTab === "active" && (
                <div className="indicator-active-list">
                  {activeItemCount === 0 ? (
                    <EmptyState
                      icon={<Icon name="inbox" size={22} />}
                      title={t("indicator.emptyActive")}
                      description={t("indicator.emptyActiveHint")}
                    />
                  ) : (
                    <ul className="indicator-list">
                      {activeIndicators.map((ind) => {
                        const builtin = isBuiltinIndicator(ind);
                        const retired = isRetiredScriptIndicator(ind);
                        const schema = getSchemaForIndicator(ind);
                        const freeParams = schema.length === 0 && ind.language !== "pine" ? Object.entries(ind.params || {}) : [];
                        return (
                          <li key={ind.id} className="indicator-active-item" data-hidden={ind.visible === false || ind.dormantReason ? "true" : undefined} data-retired={retired ? "true" : undefined}>
                            <div className="indicator-active-header">
                              <IconButton
                                size="sm"
                                className={`indicator-visibility-btn ${ind.visible ? "" : "hidden"}`}
                                label={ind.visible ? t("indicator.hide") : t("indicator.show")}
                                icon={<Icon name={ind.visible ? "eye" : "eye-off"} size={14} />}
                                onClick={() => onToggleVisibility(ind.id)}
                              />
                              <span className="indicator-active-name">
                                <strong>{indicatorDisplayName(ind)}</strong>
                                {ind.dormantReason && <Badge title={ind.dormantReason}>{t("indicator.status.dormant")}</Badge>}
                                {!ind.dormantReason && ind.visible===false && <Badge>{t("drawing.objects.hidden")}</Badge>}
                                {builtin&&describeInstance(ind)&&<span className="indicator-row-tag">{describeInstance(ind)}</span>}
                                {!builtin && <Badge tone="accent">{t(ind.kind === "plugin" ? "settings.category.plugins" : "indicator.customBadge")}</Badge>}
                                {retired && <Badge tone="warning">{t("indicator.retiredBadge")}</Badge>}
                                <span className="indicator-row-tag">{paneText(indicatorDisplayPanes(ind, builtin))}</span>
                              </span>
                              {ind.error && !retired && (
                                <span className="indicator-error-badge" title={ind.error} role="img" aria-label={ind.error}><Icon name="warning" size={14} /></span>
                              )}
                              <div className="indicator-row-actions">
                                {!studySpec(ind) && ind.kind !== "plugin" && <IconButton
                                  size="sm"
                                  label={retired ? t("indicator.pyneRetired") : builtin ? t("indicator.viewReference") : t("indicator.editCode")}
                                  icon={<Icon name={builtin ? "book" : "pencil"} size={14} />}
                                  onClick={() => handleEditIndicator(ind)}
                                  disabled={retired}
                                />}
                                <IconButton
                                  size="sm"
                                  label={t("indicator.remove")}
                                  icon={<Icon name="trash" size={14} />}
                                  onClick={() => onRemoveIndicator(ind.id)}
                                />
                              </div>
                            </div>

                            {ind.dormantReason && <p className="indicator-row-desc indicator-study-status">{ind.dormantReason}</p>}
                            {!retired && (schema.length > 0 || freeParams.length > 0) && (
                              <div className="indicator-params">
                                {schema.map((item) => (
                                  (item.type || "string") === "bool"
                                    ? <div key={item.key} className="indicator-param-row">{renderParamControl(ind, item)}</div>
                                    : (
                                    <Field key={item.key} className="indicator-param-row" label={indicatorParamLabel(item.key, item.label || item.title || item.key, builtin&&!studySpec(ind))}>
                                        {renderParamControl(ind, item)}
                                      </Field>
                                    )
                                ))}
                                {freeParams.map(([key, value]) => {
                                  const isColor = typeof value === "string" && /^#[0-9a-fA-F]{3,8}$/.test(value);
                                  const isNumber = typeof value === "number";
                                  return (
                                    <Field key={key} className="indicator-param-row" label={indicatorParamLabel(key, key, builtin)}>
                                      {isColor ? <IndicatorColorInput indicator={ind} paramKey={key}
                                        value={value} onPreview={onPreviewColor} onCommit={handleParamChange} /> : <Input
                                        size="sm"
                                        type={isNumber ? "number" : "text"}
                                        value={renderInputValue(value)}
                                        step={isNumber && !Number.isInteger(value) ? "0.1" : undefined}
                                        onChange={(e) => {
                                          const newVal = isNumber ? Number(e.target.value) : e.target.value;
                                          onUpdateParams(ind.id, { ...ind.params, [key]: newVal });
                                        }}
                                      />}
                                    </Field>
                                  );
                                })}
                              </div>
                            )}

                            {activeControls?.(ind)}
                            {retired && <InlineAlert tone="warning">{t("indicator.pyneRetired")}</InlineAlert>}
                            {ind.error && !retired && <InlineAlert tone="danger" action={retryActions.has(ind)
                              ? <Button size="sm" data-extension-retry={ind.id} onClick={retryActions.get(ind)}>{t("shell.retry")}</Button> : null}>
                              {ind.error}
                            </InlineAlert>}
                            {ind.runtimeNotice && <InlineAlert>{t(ind.runtimeNotice)}</InlineAlert>}

                            {ind.lines && ind.lines.length > 0 && (
                              <div className="indicator-lines-legend">
                                {ind.lines.map((line, idx) => (
                                  <span key={idx} className="indicator-line-badge">
                                    <span className="indicator-line-dot" style={{ background: line.color || "#f59e0b" }} />
                                    {line.title || `Line ${idx + 1}`}
                                  </span>
                                ))}
                              </div>
                            )}
                          </li>
                        );
                      })}

                      {activeMarketStudies.map((study) => {
                        const statusLabel = marketStudyStatusLabel(study);
                        const statusMessage = marketStudyStatusMessage(study);
                        const hasError = study.supported && Boolean(study.error || study.status === "error");
                        return (
                          <li key={study.id} className="indicator-active-item" data-hidden={study.visible && study.supported ? undefined : "true"}>
                            <div className="indicator-active-header">
                              <IconButton
                                size="sm"
                                className={`indicator-visibility-btn ${study.visible ? "" : "hidden"}`}
                                label={study.visible ? t("indicator.hide") : t("indicator.show")}
                                icon={<Icon name={study.visible ? "eye" : "eye-off"} size={14} />}
                                onClick={() => onToggleMarketStudyVisibility?.(study.id)}
                                disabled={!onToggleMarketStudyVisibility}
                              />
                              <span className="indicator-active-name">
                                <strong>{study.name}</strong>
                                <Badge>{t("indicator.marketDataBadge")}</Badge>
                                {statusLabel && <Badge>{statusLabel}</Badge>}
                                <span className="indicator-row-tag">{t("indicator.subPane")}</span>
                              </span>
                              {hasError && (
                                <span className="indicator-error-badge" title={statusMessage || t("indicator.marketError")} role="img" aria-label={statusMessage || t("indicator.marketError")}>
                                  <Icon name="warning" size={14} />
                                </span>
                              )}
                              <div className="indicator-row-actions">
                                {study.canRefreshHistory && study.supported && study.visible && onRefreshMarketStudyHistory && (
                                  <IconButton
                                    size="sm"
                                    label={t("alert.refreshHistory")}
                                    icon={<Icon name="refresh" size={14} />}
                                    onClick={() => onRefreshMarketStudyHistory(study.id)}
                                  />
                                )}
                                <IconButton
                                  size="sm"
                                  label={t("indicator.remove")}
                                  icon={<Icon name="trash" size={14} />}
                                  onClick={() => onRemoveMarketStudy?.(study.id)}
                                  disabled={!onRemoveMarketStudy}
                                />
                              </div>
                            </div>
                            {statusMessage && (hasError
                              ? <InlineAlert tone="danger">{statusMessage}</InlineAlert>
                              : <p className="indicator-row-desc indicator-study-status">{statusMessage}</p>)}
                          </li>
                        );
                      })}
                    </ul>
                  )}

                  {activeIndicators.length > 0 && (
                    <div className="indicator-active-footer">
                      <Button size="sm" onClick={() => onRecompute?.(true)} disabled={computing}>
                        {computing ? t("indicator.computing") : t("indicator.recalculate")}
                      </Button>
                    </div>
                  )}
                </div>
              )}
            </TabPanel>
          </>
        )}
    </RightDrawer>
  );
}
