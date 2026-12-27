import { CELL_CHART_APPEARANCE_KEYS } from "./chartWorkspaceTypes.js";
import { normalizeChartAccountOverlay, sameChartAccountOverlay, type ChartAccountOverlaySettings } from "./chartAccountOverlaySettings.js";
import { ALL_CELL_CHART_SETTING_KEYS, sameCellChartSettings } from "./chartWorkspaceChartSettings.js";
import type { ChartSession } from "../chart-session/chartSessionTypes.js";
import type { IndicatorDefinition } from "../indicators/indicatorTypes.js";
import { isIndicatorAppearanceParam } from "../indicators/indicatorAppearance.js";
import { editSelectedStudies, mergeSelectedStudies, type MarketStudyEdit } from "../indicators/marketStudySettings.js";
import type {
  ChartCellId,
  ChartCellChartSettings,
  ChartLinkGroupId,
  ChartLinkGroupSettings,
  ChartLinkIndicatorSettings,
  ChartWorkspaceDocument,
} from "./chartWorkspaceTypes.js";
import { chartQuickReplayKey, type QuickReplayChange, type UpdateChartQuickReplay } from "./chartQuickReplayState.js";
import { visibleCellIds } from "./chartWorkspaceLayout.js";
import { chartWorkspaceCell } from "./chartWorkspaceDocument.js";
import { buildChartSessionKey } from "../chart-session/chartSessionTransition.js";

export type ChartLinkChannel =
  | "market"
  | "interval"
  | "crosshair"
  | "timeAnchor"
  | "dateRange"
  | "drawings"
  | "drawingVisibility"
  | "chartStyle"
  | "accountSource"
  | "tradingOverlays"
  | "noteOverlays"
  | "studyCursor"
  | "studyMode"
  | "quickReplayMode"
  | "quickReplayCursor"
  | "indicators";

export type ChartLinkGroupSettingsPatch = Omit<Partial<ChartLinkGroupSettings>, "indicators"> & {
  indicators?: Partial<ChartLinkIndicatorSettings>;
};

export interface ResolvedChartLinkTarget {
  cellId: ChartCellId;
  groupId: ChartLinkGroupId;
  relationship: "peer" | "descendant";
  policy: ChartLinkGroupSettings;
}

function cloneIndicatorSettings(
  settings: ChartLinkIndicatorSettings,
): ChartLinkIndicatorSettings {
  return { ...settings };
}

export function cloneChartLinkSettings(
  settings: ChartLinkGroupSettings,
): ChartLinkGroupSettings {
  return { ...settings, indicators: cloneIndicatorSettings(settings.indicators) };
}

export function combineChartLinkSettings(
  left: ChartLinkGroupSettings,
  right: ChartLinkGroupSettings,
): ChartLinkGroupSettings {
  return {
    market: left.market && right.market,
    interval: left.interval && right.interval,
    crosshair: left.crosshair && right.crosshair,
    timeAnchor: left.timeAnchor && right.timeAnchor,
    dateRange: left.dateRange && right.dateRange,
    drawings: left.drawings && right.drawings,
    drawingVisibility: left.drawingVisibility === true && right.drawingVisibility === true,
    chartStyle: left.chartStyle === true && right.chartStyle === true,
    accountSource: left.accountSource === true && right.accountSource === true,
    tradingOverlays: left.tradingOverlays === true && right.tradingOverlays === true,
    noteOverlays: left.noteOverlays === true && right.noteOverlays === true,
    studyCursor: left.studyCursor === true && right.studyCursor === true,
    studyMode: left.studyMode === true && right.studyMode === true,
    quickReplayMode: left.quickReplayMode === true && right.quickReplayMode === true,
    quickReplayCursor: left.quickReplayCursor === true && right.quickReplayCursor === true,
    indicators: {
      definitions: left.indicators.definitions && right.indicators.definitions,
      parameters: left.indicators.parameters && right.indicators.parameters,
      visual: left.indicators.visual && right.indicators.visual,
      paneLayout: left.indicators.paneLayout && right.indicators.paneLayout,
    },
  };
}

export function chartLinkPolicyEnables(
  policy: ChartLinkGroupSettings,
  channel: ChartLinkChannel,
): boolean {
  if (channel !== "indicators") return policy[channel] === true;
  return Object.values(policy.indicators).some(Boolean);
}

function sameSession(left: ChartSession, right: ChartSession): boolean {
  return buildChartSessionKey(left) === buildChartSessionKey(right);
}

function linkedSession(
  target: ChartSession,
  source: ChartSession,
  policy: ChartLinkGroupSettings,
): ChartSession {
  return {
    ...(policy.market ? source : target),
    interval: policy.interval ? source.interval : target.interval,
  };
}

function childGroups(
  document: ChartWorkspaceDocument,
  parentId: ChartLinkGroupId,
) {
  return Object.values(document.linkGroups)
    .filter((group) => group.parentId === parentId)
    .sort((left, right) => left.name.localeCompare(right.name) || left.id.localeCompare(right.id));
}

/**
 * Resolve the directed link graph once for a user-originated event.
 * Peers use the source group's peer policy. Descendants compose every
 * receive-from-parent policy along the path, so no applied event needs to be
 * re-published by a target chart.
 */
export function resolveChartLinkTargets(
  document: ChartWorkspaceDocument,
  sourceCellId: ChartCellId,
): ResolvedChartLinkTarget[] {
  const sourceCell = document.cells[sourceCellId];
  const sourceGroupId = sourceCell?.linkGroupId ?? null;
  if (!sourceCell || !sourceGroupId) return [];
  const sourceGroup = document.linkGroups[sourceGroupId];
  if (!sourceGroup) return [];

  const targets: ResolvedChartLinkTarget[] = [];
  for (const cell of Object.values(document.cells)) {
    if (cell.id === sourceCellId || cell.linkGroupId !== sourceGroupId) continue;
    targets.push({
      cellId: cell.id,
      groupId: sourceGroupId,
      relationship: "peer",
      policy: cloneChartLinkSettings(sourceGroup.peerPolicy),
    });
  }

  const visited = new Set<ChartLinkGroupId>([sourceGroupId]);
  const queue = childGroups(document, sourceGroupId).map((group) => ({
    group,
    policy: cloneChartLinkSettings(group.receiveFromParent),
  }));
  while (queue.length > 0) {
    const current = queue.shift()!;
    if (visited.has(current.group.id)) continue;
    visited.add(current.group.id);
    for (const cell of Object.values(document.cells)) {
      if (cell.linkGroupId !== current.group.id) continue;
      targets.push({
        cellId: cell.id,
        groupId: current.group.id,
        relationship: "descendant",
        policy: cloneChartLinkSettings(current.policy),
      });
    }
    for (const child of childGroups(document, current.group.id)) {
      queue.push({
        group: child,
        policy: combineChartLinkSettings(current.policy, child.receiveFromParent),
      });
    }
  }
  return targets.sort((left, right) => left.cellId.localeCompare(right.cellId));
}

export function resolveChartLinkTargetsForChannel(
  document: ChartWorkspaceDocument,
  sourceCellId: ChartCellId,
  channel: ChartLinkChannel,
): ResolvedChartLinkTarget[] {
  return resolveChartLinkTargets(document, sourceCellId)
    .filter((target) => (
      // A child must never write into a parent's shared drawing document.
      // Until inherited drawings have a dedicated read-only projection,
      // drawing documents remain a same-group peer channel.
      (channel !== "drawings" || target.relationship === "peer")
      && chartLinkPolicyEnables(target.policy, channel)
    ));
}

export function applyChartLinkSettingsPatch(
  previous: ChartLinkGroupSettings,
  patch: ChartLinkGroupSettingsPatch,
): ChartLinkGroupSettings {
  const next: ChartLinkGroupSettings = {
    ...previous,
    ...patch,
    indicators: patch.indicators
      ? { ...previous.indicators, ...patch.indicators }
      : { ...previous.indicators },
  };
  // A viewport can either preserve each target's zoom around the shared right
  // edge, or reproduce the source date span. Both would issue competing writes.
  if (patch.timeAnchor === true) next.dateRange = false;
  if (patch.dateRange === true) next.timeAnchor = false;
  return next;
}

/** Policy changes can immediately synchronize sessions, before the next render. */
export function applyChartLinkGroupPolicyUpdate(
  document: ChartWorkspaceDocument,
  groupId: ChartLinkGroupId,
  relationship: "peers" | "parent",
  patch: ChartLinkGroupSettingsPatch,
): ChartWorkspaceDocument {
  const group = document.linkGroups[groupId];
  if (!group || (relationship === "parent" && group.parentId === null)) return document;
  const policyKey = relationship === "peers" ? "peerPolicy" : "receiveFromParent";
  const previous = group[policyKey];
  const nextSettings = applyChartLinkSettingsPatch(previous, patch);
  if (JSON.stringify(previous) === JSON.stringify(nextSettings)) return document;
  let next: ChartWorkspaceDocument = {
    ...document,
    linkGroups: { ...document.linkGroups, [groupId]: { ...group, [policyKey]: nextSettings } },
  };
  const enablesSessionLink = (patch.market === true && !previous.market)
    || (patch.interval === true && !previous.interval);
  const enablesIndicatorLink = patch.indicators
    ? Object.entries(patch.indicators).some(([key, enabled]) => enabled === true
      && previous.indicators[key as keyof typeof previous.indicators] === false)
    : false;
  const anchorGroupId = relationship === "parent" ? group.parentId : groupId;
  const anchor = Object.values(next.cells).find((cell) => cell.linkGroupId === anchorGroupId);
  if (enablesSessionLink && anchor) next = applyLinkedSessionUpdate(next, anchor.id, anchor.session, true);
  if (enablesIndicatorLink && anchor) next = synchronizeIndicatorGroup(next, anchor.id);
  return next;
}

export function applyLinkedSessionUpdate(
  document: ChartWorkspaceDocument,
  sourceCellId: ChartCellId,
  session: ChartSession,
  synchronizeUnchangedChannels = false,
): ChartWorkspaceDocument {
  const previous = chartWorkspaceCell(document, sourceCellId).session;
  // Changing a period must not re-broadcast an unchanged market (or vice versa).
  // Explicitly joining/enabling a link group can still synchronize both channels.
  const marketChanged = synchronizeUnchangedChannels || !sameSession({ ...previous, interval: session.interval }, session);
  const intervalChanged = synchronizeUnchangedChannels || previous.interval !== session.interval;
  const policies = new Map(resolveChartLinkTargets(document, sourceCellId)
    .map((target) => [target.cellId, target.policy] as const));
  let changed = false;
  const cells = { ...document.cells };

  for (const [cellId, cell] of Object.entries(document.cells) as Array<[
    ChartCellId,
    ChartWorkspaceDocument["cells"][ChartCellId],
  ]>) {
    const policy = policies.get(cellId);
    const nextSession = cellId === sourceCellId
      ? session
      : policy ? linkedSession(cell.session, session, { ...policy,
        market: policy.market && marketChanged, interval: policy.interval && intervalChanged,
      }) : cell.session;
    if (sameSession(cell.session, nextSession)) continue;
    cells[cellId] = { ...cell, session: nextSession };
    changed = true;
  }

  return changed ? { ...document, cells } : document;
}

/** Apply one user edit along the resolved directed graph; targets do not re-emit. */
export function applyLinkedChartSettingsUpdate(
  document: ChartWorkspaceDocument, sourceCellId: ChartCellId, settings: ChartCellChartSettings,
): ChartWorkspaceDocument {
  const source = chartWorkspaceCell(document, sourceCellId);
  if (sameCellChartSettings(source.chartSettings, settings)) return document;
  const patch = Object.fromEntries(ALL_CELL_CHART_SETTING_KEYS
    .filter(key => source.chartSettings[key] !== settings[key]).map(key => [key, settings[key]]));
  const cells = { ...document.cells, [sourceCellId]: { ...source, chartSettings: settings } };
  for (const target of resolveChartLinkTargetsForChannel(document, sourceCellId, "chartStyle")) {
    const cell = cells[target.cellId]!;
    const chartSettings = { ...cell.chartSettings, ...patch };
    for (const key of CELL_CHART_APPEARANCE_KEYS) if (chartSettings[key] === undefined) delete chartSettings[key];
    cells[target.cellId] = { ...cell, chartSettings };
  }
  return { ...document, cells };
}

export function applyLinkedDrawingVisibility(
  document: ChartWorkspaceDocument, sourceCellId: ChartCellId, hidden: boolean,
): ChartWorkspaceDocument {
  const source = document.cells[sourceCellId];
  if (!source || (source.drawingsHidden === true) === hidden) return document;
  const cells = { ...document.cells, [sourceCellId]: { ...source, drawingsHidden: hidden } };
  for (const { cellId } of resolveChartLinkTargetsForChannel(document, sourceCellId, "drawingVisibility")) {
    const target = cells[cellId]!;
    if ((target.drawingsHidden === true) !== hidden) cells[cellId] = { ...target, drawingsHidden: hidden };
  }
  return { ...document, cells };
}

/** Only changed preferences travel along explicitly enabled channels. */
export function applyLinkedAccountOverlayUpdate(
  document: ChartWorkspaceDocument, sourceCellId: ChartCellId, value: ChartAccountOverlaySettings,
): ChartWorkspaceDocument {
  const source = chartWorkspaceCell(document, sourceCellId);
  const previous = normalizeChartAccountOverlay(source.accountOverlay);
  const next = normalizeChartAccountOverlay(value);
  if (sameChartAccountOverlay(previous, next)) return document;
  const cells = { ...document.cells, [sourceCellId]: { ...source, accountOverlay: next } };
  const channels = {
    accountSource: ["accountId"], tradingOverlays: ["trades", "positions"], noteOverlays: ["notes", "noteSource", "noteFilter"],
  } as const;
  for (const channel of Object.keys(channels) as (keyof typeof channels)[]) {
    const keys = channels[channel].filter(key => previous[key] !== next[key]);
    if (keys.length === 0) continue;
    const patch = Object.fromEntries(keys.map(key => [key, next[key]]));
    for (const target of resolveChartLinkTargetsForChannel(document, sourceCellId, channel)) {
      const cell = cells[target.cellId]!;
      cells[target.cellId] = { ...cell, accountOverlay: normalizeChartAccountOverlay({
        ...normalizeChartAccountOverlay(cell.accountOverlay), ...patch,
      }) };
    }
  }
  return { ...document, cells };
}

/** Apply one user action to the graph. Targets keep their trade, interval and step. */
export function applyQuickReplayUpdate(
  document: ChartWorkspaceDocument, sourceId: ChartCellId, update: UpdateChartQuickReplay, change: QuickReplayChange,
): ChartWorkspaceDocument {
  const source = document.cells[sourceId];
  if (!source) return document;
  const previous = source.quickReplay;
  const next = update(previous);
  if (next === previous || (next && previous && chartQuickReplayKey(next) === chartQuickReplayKey(previous)
    && next.cursorSec === previous.cursorSec && next.step === previous.step && (next.active !== false) === (previous.active !== false))) return document;

  const { quickReplay: _quickReplay, ...rest } = source;
  const cells: ChartWorkspaceDocument["cells"] = { ...document.cells, [sourceId]: next ? { ...rest, quickReplay: next } : rest };
  const wasActive = previous !== undefined && previous.active !== false;
  const isActive = next !== undefined && next.active !== false;
  const changeMode = change === "mode" && wasActive !== isActive;
  const cursorToLink = change === "cursor" && isActive && next.cursorSec !== previous?.cursorSec ? next.cursorSec : undefined;
  if (!changeMode && cursorToLink === undefined) return { ...document, cells };

  const visible = new Set(Object.values(document.windows).flatMap(window => visibleCellIds(window.layoutTree)));
  for (const { cellId } of resolveChartLinkTargetsForChannel(document, sourceId, changeMode ? "quickReplayMode" : "quickReplayCursor")) {
    const cell = cells[cellId]!;
    const target = cell.quickReplay;
    if (!visible.has(cellId) || !target) continue;
    if (changeMode && (target.active !== false) !== isActive) {
      cells[cellId] = { ...cell, quickReplay: { ...target, active: isActive } };
    } else if (cursorToLink !== undefined && target.active !== false && target.cursorSec !== cursorToLink) {
      cells[cellId] = { ...cell, quickReplay: { ...target, cursorSec: cursorToLink } };
    }
  }
  return { ...document, cells };
}

function bindingId(indicator: IndicatorDefinition): string {
  return indicator.bindingId?.trim() || `indicator:${indicator.id}`;
}

function withBinding(indicator: IndicatorDefinition): IndicatorDefinition {
  const nextBindingId = bindingId(indicator);
  return indicator.bindingId === nextBindingId
    ? structuredClone(indicator)
    : { ...structuredClone(indicator), bindingId: nextBindingId };
}

function mergeIndicatorDefinition(
  target: IndicatorDefinition | null,
  source: IndicatorDefinition,
  settings: ChartLinkIndicatorSettings,
): IndicatorDefinition {
  if (!target) return withBinding(source);
  const next = settings.definitions ? withBinding(source) : withBinding(target);
  next.bindingId = bindingId(source);
  if (settings.parameters) next.params = structuredClone(source.params ?? {});
  else if (settings.definitions) next.params = structuredClone(target.params ?? source.params ?? {});
  // The color controls of builtins share the params object with numeric inputs.
  // Apply the visual link independently from calculation parameters.
  if (settings.visual !== settings.parameters) {
    const appearance = settings.visual ? source : target;
    for (const key of new Set([...Object.keys(source.params ?? {}), ...Object.keys(target.params ?? {})])) {
      if (!isIndicatorAppearanceParam(source, key)) continue;
      if (appearance.params && Object.hasOwn(appearance.params, key)) {
        (next.params ??= {})[key] = structuredClone(appearance.params[key]);
      } else if (next.params) delete next.params[key];
    }
  }
  const copyVisual = (from: IndicatorDefinition) => {
    if (from.visible === undefined) delete next.visible;
    else next.visible = from.visible;
    if (from.lines === undefined) delete next.lines;
    else next.lines = structuredClone(from.lines);
    if (from.renderHints === undefined) delete next.renderHints;
    else next.renderHints = structuredClone(from.renderHints);
  };
  if (settings.visual) {
    copyVisual(source);
  } else if (settings.definitions) {
    copyVisual(target);
  }
  const paneTarget = settings.paneLayout
    ? source.paneTarget
    : settings.definitions ? target.paneTarget : next.paneTarget;
  if (paneTarget === undefined) delete next.paneTarget;
  else next.paneTarget = paneTarget;
  return next;
}

export function mergeLinkedIndicators(
  target: readonly IndicatorDefinition[],
  source: readonly IndicatorDefinition[],
  settings: ChartLinkIndicatorSettings,
): IndicatorDefinition[] {
  const sourceDefinitions = source.map(withBinding);
  const targetDefinitions = target.map(withBinding);
  const sourceByBinding = new Map(sourceDefinitions.map((indicator) => [bindingId(indicator), indicator]));
  const targetByBinding = new Map(targetDefinitions.map((indicator) => [bindingId(indicator), indicator]));

  if (settings.definitions) {
    return sourceDefinitions.map((indicator) => mergeIndicatorDefinition(
      targetByBinding.get(bindingId(indicator)) ?? null,
      indicator,
      settings,
    ));
  }
  return targetDefinitions.map((indicator) => {
    const linkedSource = sourceByBinding.get(bindingId(indicator));
    return linkedSource
      ? mergeIndicatorDefinition(indicator, linkedSource, settings)
      : indicator;
  });
}

export function applyLinkedIndicatorUpdate(
  document: ChartWorkspaceDocument,
  sourceCellId: ChartCellId,
  indicators: readonly IndicatorDefinition[],
): ChartWorkspaceDocument {
  const sourceCell = chartWorkspaceCell(document, sourceCellId);
  const sourceIndicators = indicators.map(withBinding);
  const targets = resolveChartLinkTargetsForChannel(document, sourceCellId, "indicators");
  const cells = {
    ...document.cells,
    [sourceCellId]: { ...sourceCell, indicators: sourceIndicators },
  };
  for (const target of targets) {
    const cell = cells[target.cellId];
    if (!cell) continue;
    cells[target.cellId] = {
      ...cell,
      indicators: mergeLinkedIndicators(cell.indicators, sourceIndicators, target.policy.indicators),
    };
  }
  return { ...document, cells };
}

export function applyMarketStudyEdit(
  document: ChartWorkspaceDocument,
  cellId: ChartCellId,
  action: MarketStudyEdit | { kind: "sync" },
): ChartWorkspaceDocument {
  const source = document.cells[cellId];
  if (!source || (action.kind === "initialize" && source.marketStudies !== undefined)) return document;
  const cells = { ...document.cells };
  if (action.kind === "layout") {
    cells[cellId] = { ...source, indicatorPaneLayout: structuredClone(action.layout) };
  } else if (action.kind !== "sync") {
    cells[cellId] = { ...source, marketStudies: editSelectedStudies(source.marketStudies ?? [], action) };
  }
  if (action.kind === "initialize") return { ...document, cells };
  const updated = cells[cellId]!;
  for (const peer of resolveChartLinkTargetsForChannel(document, cellId, "indicators")) {
    const cell = cells[peer.cellId];
    if (!cell) continue;
    const policy = peer.policy.indicators;
    let next = cell;
    if (action.kind !== "layout" && (policy.definitions || policy.visual)) {
      const merged = mergeSelectedStudies(cell.marketStudies ?? [], updated.marketStudies ?? [], policy);
      if ((policy.definitions && !cell.marketStudies) || JSON.stringify(merged) !== JSON.stringify(cell.marketStudies ?? [])) {
        next = { ...next, marketStudies: merged };
      }
    }
    if (policy.paneLayout && updated.indicatorPaneLayout && (action.kind === "sync" || action.kind === "layout")) {
      next = { ...next, indicatorPaneLayout: structuredClone(updated.indicatorPaneLayout) };
    }
    cells[peer.cellId] = next;
  }
  return { ...document, cells };
}

function synchronizeIndicatorGroup(document: ChartWorkspaceDocument, id: ChartCellId) {
  const next = applyLinkedIndicatorUpdate(document, id, chartWorkspaceCell(document, id).indicators);
  return applyMarketStudyEdit(next, id, { kind: "sync" });
}

/** Apply a membership change as one document update, retaining normal join policies. */
export function assignCellsLinkGroup(
  document: ChartWorkspaceDocument,
  cellIds: readonly ChartCellId[],
  groupId: ChartLinkGroupId | null,
): ChartWorkspaceDocument {
  if (groupId !== null && !document.linkGroups[groupId]) return document;
  return [...new Set(cellIds)].reduce((current, cellId) => (
    current.cells[cellId] ? assignCellLinkGroup(current, cellId, groupId) : current
  ), document);
}

export function assignCellLinkGroup(
  document: ChartWorkspaceDocument,
  cellId: ChartCellId,
  groupId: ChartLinkGroupId | null,
): ChartWorkspaceDocument {
  const cell = chartWorkspaceCell(document, cellId);
  const normalizedGroupId = groupId && document.linkGroups[groupId] ? groupId : null;
  if (cell.linkGroupId === normalizedGroupId) return document;
  let next: ChartWorkspaceDocument = {
    ...document,
    cells: {
      ...document.cells,
      [cellId]: { ...cell, linkGroupId: normalizedGroupId },
    },
  };
  if (normalizedGroupId === null) return next;
  const group = next.linkGroups[normalizedGroupId];
  if (!group) return next;
  const peerAnchor = Object.values(next.cells).find((candidate) => (
    candidate.id !== cellId && candidate.linkGroupId === normalizedGroupId
  ));
  const parentAnchor = group.parentId
    ? Object.values(next.cells).find((candidate) => candidate.linkGroupId === group.parentId)
    : undefined;
  const anchor = peerAnchor ?? parentAnchor;
  if (!anchor) return next;
  next = applyLinkedSessionUpdate(next, anchor.id, anchor.session, true);
  return synchronizeIndicatorGroup(next, anchor.id);
}

export function chartLinkGroupDepth(
  document: ChartWorkspaceDocument,
  groupId: ChartLinkGroupId,
): number {
  let depth = 1;
  let current = document.linkGroups[groupId] ?? null;
  const visited = new Set<ChartLinkGroupId>();
  while (current?.parentId) {
    if (visited.has(current.id)) return Number.POSITIVE_INFINITY;
    visited.add(current.id);
    current = document.linkGroups[current.parentId] ?? null;
    depth += 1;
  }
  return depth;
}

export function isChartLinkGroupDescendant(
  document: ChartWorkspaceDocument,
  candidateId: ChartLinkGroupId,
  ancestorId: ChartLinkGroupId,
): boolean {
  let current = document.linkGroups[candidateId] ?? null;
  const visited = new Set<ChartLinkGroupId>();
  while (current?.parentId) {
    if (current.parentId === ancestorId) return true;
    if (visited.has(current.id)) return false;
    visited.add(current.id);
    current = document.linkGroups[current.parentId] ?? null;
  }
  return false;
}
