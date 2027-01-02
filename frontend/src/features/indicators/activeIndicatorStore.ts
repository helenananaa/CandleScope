import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { Dispatch, SetStateAction } from "react";
import { fetchPreset } from "../../services/indicatorApi.js";
import type { IndicatorDefinition, IndicatorParams } from "./indicatorTypes.js";
import { isRetiredScriptIndicator, upgradePersistedIndicator } from "./retiredScriptIndicator.js";
import { indicatorCalculationParams } from "./indicatorAppearance.js";
import { studySpec } from "./studyCatalog.js";

const ACTIVE_INDICATORS_KEY = "candlescope-active-indicators";
const VOL_INIT_KEY = "candlescope-vol-initialized";

export interface IndicatorStorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface ActiveIndicatorPersistence {
  controlled?: boolean;
  load(): IndicatorDefinition[];
  save(list: IndicatorDefinition[]): void;
}

function browserStorage(): IndicatorStorageLike | null {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function isIndicatorDefinition(value: unknown): value is IndicatorDefinition {
  return Boolean(value)
    && typeof value === "object"
    && !Array.isArray(value)
    && typeof (value as Record<string, unknown>).id === "string";
}

export function loadActiveIndicators(
  storageKey = ACTIVE_INDICATORS_KEY,
  storage: IndicatorStorageLike | null = browserStorage(),
): IndicatorDefinition[] {
  if (!storage) return [];
  try {
    const raw = storage.getItem(storageKey);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed)
      ? parsed.filter(isIndicatorDefinition).map((indicator) => upgradePersistedIndicator({
        ...indicator,
        visible: indicator.visible !== false,
      }))
      : [];
  } catch {
    return [];
  }
}

export function saveActiveIndicators(
  list: IndicatorDefinition[],
  storageKey = ACTIVE_INDICATORS_KEY,
  storage: IndicatorStorageLike | null = browserStorage(),
): void {
  if (!storage) return;
  try {
    storage.setItem(storageKey, JSON.stringify(list));
  } catch {
    // Indicator preferences are best effort and must not break the chart.
  }
}

export function createActiveIndicatorPersistence(
  storageKey: string,
  storage: IndicatorStorageLike | null = browserStorage(),
): ActiveIndicatorPersistence {
  return {
    load: () => loadActiveIndicators(storageKey, storage),
    save: (list) => saveActiveIndicators(list, storageKey, storage),
  };
}

const LIVE_ACTIVE_INDICATOR_PERSISTENCE: ActiveIndicatorPersistence = {
  load: () => loadActiveIndicators(ACTIVE_INDICATORS_KEY, browserStorage()),
  save: (list) => saveActiveIndicators(
    list,
    ACTIVE_INDICATORS_KEY,
    browserStorage(),
  ),
};

export function stripIndicatorRuntimeFields(indicator: IndicatorDefinition): IndicatorDefinition {
  const rest = { ...indicator };
  delete rest.lines;
  delete rest.error;
  delete rest.dormantReason;
  delete rest.partialSeed;
  return rest;
}

function persistedIndicatorSignature(indicators: readonly IndicatorDefinition[]): string {
  return JSON.stringify(indicators.map(stripIndicatorRuntimeFields));
}

function sameCalculationParams(left: IndicatorDefinition, right: IndicatorDefinition): boolean {
  return JSON.stringify(indicatorCalculationParams(left)) === JSON.stringify(indicatorCalculationParams(right));
}

function withoutParams(indicator: IndicatorDefinition) {
  const definition = stripIndicatorRuntimeFields(indicator);
  delete definition.params;
  return definition;
}

/** Workspace snapshots omit runtime outputs. Reconcile each definition
 * independently so a linked edit cannot remove unrelated charts' series.
 * Program, binding and other ownership changes still invalidate the result. */
export function reconcilePersistedIndicatorDefinitions(
  current: IndicatorDefinition[],
  persisted: readonly IndicatorDefinition[],
  normalizeIndicator?: (
    indicator: IndicatorDefinition,
  ) => IndicatorDefinition | null,
  onRequireCompute?: () => void,
): IndicatorDefinition[] {
  const prepared = persisted.flatMap((indicator) => {
    const normalized = normalizeIndicator ? normalizeIndicator(indicator) : indicator;
    return normalized === null ? [] : [normalized];
  });
  if (persistedIndicatorSignature(current) === persistedIndicatorSignature(prepared)) return current;
  const byId = new Map(current.map(item => [item.id, item]));
  let requireCompute = false;
  const next = prepared.map(item => {
    const previous = byId.get(item.id);
    if (!previous || JSON.stringify(withoutParams(previous)) !== JSON.stringify(withoutParams(item))) {
      if (!independentStudy(item)) requireCompute = true;
      return item;
    }
    if (JSON.stringify(previous.params) === JSON.stringify(item.params)) return previous;
    if (!independentStudy(item) && !sameCalculationParams(previous, item)) requireCompute = true;
    // Match a direct edit. Cache hydration will separate the previous series
    // from the new calculation before displaying a result for this parameter.
    const updated = { ...previous };
    if (item.params === undefined) delete updated.params;
    else updated.params = item.params;
    return updated;
  });
  if (requireCompute) onRequireCompute?.();
  return next;
}

export interface ActiveIndicatorUpdate {
  durableChanged: boolean;
  indicators: IndicatorDefinition[];
}

/**
 * Apply one live-store update without confusing computed lines/errors with a
 * durable workspace edit. Controlled chart cells still need to accept every
 * runtime update locally; only definition changes are sent back to the
 * workspace owner.
 */
export function applyActiveIndicatorUpdate(
  current: IndicatorDefinition[],
  action: SetStateAction<IndicatorDefinition[]>,
): ActiveIndicatorUpdate {
  const indicators = typeof action === "function" ? action(current) : action;
  return {
    durableChanged:
      persistedIndicatorSignature(indicators) !== persistedIndicatorSignature(current),
    indicators,
  };
}

export interface UseActiveIndicatorStoreOptions {
  autoAddVolume?: boolean;
  normalizeIndicator?: (
    indicator: IndicatorDefinition,
  ) => IndicatorDefinition | null;
  onRequireCompute?: () => void;
  persistence?: ActiveIndicatorPersistence | null;
}

export function applyIndicatorScriptUpdate(
  indicator: IndicatorDefinition,
  newScript: string,
  language?: string,
  securityMode?: string,
  normalizeIndicator?: (
    indicator: IndicatorDefinition,
  ) => IndicatorDefinition | null,
): IndicatorDefinition {
  // A retired Pyne script keeps its original source and language; an edit
  // must not relabel it as another language.
  if (isRetiredScriptIndicator(indicator)) return indicator;
  const updated: IndicatorDefinition = {
    ...indicator,
    script: newScript,
    ...(language ? { language } : {}),
    ...(securityMode ? { securityMode } : {}),
  };
  if (updated.script !== indicator.script || updated.language !== indicator.language
    || updated.securityMode !== indicator.securityMode) {
    // Output identity belongs to the old program. Range patches may merge
    // points, but must not keep removed plot names from that program.
    updated.lines = [];
    delete updated.error;
    delete updated.paramSchema;
    delete updated.partialSeed;
  }
  return normalizeIndicator?.(updated) ?? (
    normalizeIndicator ? indicator : updated
  );
}

export interface ActiveIndicatorStore {
  definitions: IndicatorDefinition[];
  replaceIndicators(indicators: IndicatorDefinition[]): void;
  activeIndicators: IndicatorDefinition[];
  setActiveIndicators: Dispatch<SetStateAction<IndicatorDefinition[]>>;
  addIndicator(indicator: IndicatorDefinition): void;
  removeIndicator(indicatorId: string): void;
  toggleVisibility(indicatorId: string): void;
  updateIndicatorParams(indicatorId: string, newParams: IndicatorParams): void;
  updateIndicatorScript(
    indicatorId: string,
    newScript: string,
    language?: string,
    securityMode?: string,
    name?: string,
  ): void;
}

export function useActiveIndicatorStore({
  autoAddVolume = true,
  normalizeIndicator,
  onRequireCompute,
  persistence = LIVE_ACTIVE_INDICATOR_PERSISTENCE,
}: UseActiveIndicatorStoreOptions = {}): ActiveIndicatorStore {
  const prepareIndicator = useCallback((indicator: IndicatorDefinition) => (
    normalizeIndicator ? normalizeIndicator(indicator) : indicator
  ), [normalizeIndicator]);
  const [ownedIndicators, setOwnedIndicators] = useState<IndicatorDefinition[]>(() => (
    (persistence?.load() ?? []).flatMap((indicator) => {
      const prepared = normalizeIndicator ? normalizeIndicator(indicator) : indicator;
      return prepared === null ? [] : [prepared];
    })
  ));
  const ownedIndicatorsRef = useRef(ownedIndicators);
  const persistenceRef = useRef(persistence);
  const volInitRef = useRef(false);
  const controlled = persistence?.controlled === true;
  useLayoutEffect(() => {
    persistenceRef.current = persistence;
  }, [persistence]);
  const controlledIndicators = useMemo(() => (
    controlled
      ? (persistence?.load() ?? []).flatMap((indicator) => {
          const prepared = normalizeIndicator ? normalizeIndicator(indicator) : indicator;
          return prepared === null ? [] : [prepared];
        })
      : []
  ), [controlled, normalizeIndicator, persistence]);
  // Chart studies have a separate worker. Never submit them to the script
  // transports, including on replay or when restoring a linked workspace.
  const activeIndicators = useMemo(() => calculationDefinitions(ownedIndicators), [ownedIndicators]);
  const setActiveIndicators = useCallback<Dispatch<SetStateAction<IndicatorDefinition[]>>>(
    (action) => {
      const update = applyActiveIndicatorUpdate(ownedIndicatorsRef.current, action);
      if (update.indicators !== ownedIndicatorsRef.current) {
        ownedIndicatorsRef.current = update.indicators;
        setOwnedIndicators(update.indicators);
      }
      if (controlled && update.durableChanged) {
        persistenceRef.current?.save(update.indicators.map(stripIndicatorRuntimeFields));
      }
    },
    [controlled],
  );

  useEffect(() => {
    if (!controlled) return;
    const reconciled = reconcilePersistedIndicatorDefinitions(
      ownedIndicatorsRef.current,
      controlledIndicators,
      undefined,
      onRequireCompute,
    );
    if (reconciled === ownedIndicatorsRef.current) return;
    ownedIndicatorsRef.current = reconciled;
    setOwnedIndicators(reconciled);
  }, [controlled, controlledIndicators, onRequireCompute]);

  useEffect(() => {
    if (!controlled) persistence?.save(ownedIndicators.map(stripIndicatorRuntimeFields));
  }, [controlled, ownedIndicators, persistence]);

  useEffect(() => {
    if (!autoAddVolume) return;
    if (volInitRef.current) return;
    volInitRef.current = true;

    if (ownedIndicators.some((indicator) => indicator.id === "vol")) return;

    fetchPreset("vol")
      .then((full) => {
        if (!full) return;
        try {
          browserStorage()?.setItem(VOL_INIT_KEY, "1");
        } catch {
          // The indicator itself can still be added when storage is unavailable.
        }
        const prepared = prepareIndicator({
          id: full.id,
          name: full.name,
          engineName: full.engineName || null,
          script: full.script,
          params: full.params || {},
          description: full.description || "",
          category: full.category || "",
          paneTarget: full.paneTarget || "sub",
          isPreset: true,
          visible: true,
          lines: [],
        });
        if (prepared === null) return;
        setActiveIndicators((prev) => {
          if (prev.some((indicator) => indicator.id === "vol")) return prev;
          return [...prev, prepared];
        });
        onRequireCompute?.();
      })
      .catch((err) => console.warn("Failed to auto-add vol indicator:", err));
  }, [
    ownedIndicators,
    autoAddVolume,
    onRequireCompute,
    prepareIndicator,
    setActiveIndicators,
  ]);

  const replaceIndicators = useCallback((definitions: IndicatorDefinition[]) => {
    const prepared = definitions.map(prepareIndicator);
    if (prepared.some(item => item === null)) return;
    setActiveIndicators(previous => reconcilePersistedIndicatorDefinitions(
      previous, prepared as IndicatorDefinition[], undefined, onRequireCompute,
    ));
  }, [prepareIndicator, setActiveIndicators, onRequireCompute]);

  const addIndicator = useCallback((indicator: IndicatorDefinition) => {
    const prepared = prepareIndicator(indicator);
    if (prepared === null) return;
    setActiveIndicators((prev) => {
      const duplicate = prev.some(item => item.id === prepared.id);
      if (duplicate && !prepared.engineName) return prev;
      const id = duplicate ? prepared.id + "-" + crypto.randomUUID() : prepared.id;
      return [...prev, { ...prepared, id, ...(duplicate ? {bindingId:"indicator:"+id} : {}), visible: true, lines: [] }];
    });
    if (!independentStudy(prepared)) onRequireCompute?.();
  }, [onRequireCompute, prepareIndicator, setActiveIndicators]);

  const removeIndicator = useCallback((indicatorId: string) => {
    setActiveIndicators((prev) => prev.filter((indicator) => indicator.id !== indicatorId));
  }, [setActiveIndicators]);

  const toggleVisibility = useCallback((indicatorId: string) => {
    setActiveIndicators((prev) =>
      prev.map((indicator) =>
        indicator.id === indicatorId
          ? { ...indicator, visible: indicator.visible === false }
          : indicator
      )
    );
  }, [setActiveIndicators]);

  const updateIndicatorParams = useCallback((indicatorId: string, newParams: IndicatorParams) => {
    const previous = ownedIndicatorsRef.current.find(item => item.id === indicatorId);
    if (!previous || JSON.stringify(previous.params) === JSON.stringify(newParams)) return;
    const updated = { ...previous, params: newParams };
    if (!independentStudy(previous) && !sameCalculationParams(previous, updated)) onRequireCompute?.();
    setActiveIndicators(prev => prev.map(item => item === previous ? updated : item));
  }, [onRequireCompute, setActiveIndicators]);

  const updateIndicatorScript = useCallback((
    indicatorId: string,
    newScript: string,
    language?: string,
    securityMode?: string,
    name?: string,
  ) => {
    setActiveIndicators((prev) => prev.map((indicator) => {
      if (indicator.id !== indicatorId) return indicator;
      return applyIndicatorScriptUpdate(
        name && !isRetiredScriptIndicator(indicator) ? { ...indicator, name } : indicator,
        newScript,
        language,
        securityMode,
        normalizeIndicator,
      );
    }));
    onRequireCompute?.();
  }, [normalizeIndicator, onRequireCompute, setActiveIndicators]);

  const setResults = useCallback<ActiveIndicatorStore["setActiveIndicators"]>(action => {
    setActiveIndicators(previous => {
      const inputs = calculationDefinitions(previous);
      const next = typeof action === "function" ? action(inputs) : action;
      if (next === inputs) return previous;
      if (inputs === previous) return next;
      const byId = new Map(next.map(item=>[item.id,item]));
      return previous.map(item=>byId.get(item.id) ?? item);
    });
  }, [setActiveIndicators]);
  return {
    definitions: ownedIndicators,
    replaceIndicators,
    activeIndicators,
    setActiveIndicators: setResults,
    addIndicator,
    removeIndicator,
    toggleVisibility,
    updateIndicatorParams,
    updateIndicatorScript,
  };
}

function independentStudy(item: IndicatorDefinition) {
  return item.kind === "plugin" || !!studySpec(item);
}

function calculationDefinitions(definitions: IndicatorDefinition[]) {
  return definitions.some(independentStudy) ? definitions.filter(item => !independentStudy(item)) : definitions;
}
