import { getStrategyStorage, type StrategyStorage } from "../../shared/strategyStorage.js";
import { parseExtensions } from "./extensionCatalog.js";
import { record } from "./extensionValidation.js";
import { unifiedBackgroundRequest, unifiedManagementRequest } from "./pluginPlatformApi.js";
import { loadDraft, scanDraftKey } from "./scanPreferences.js";
import { resolveScanners, type Screen } from "./scanModel.js";
import { mergeViewOptions, readViewOptions, viewKeys } from "./studyViewPreferences.js";
import { methodLinks, workspacesFor, type Workspace } from "./workspaceCatalog.js";
import { normalizeLayout } from "./workspaceState.js";

type Pins = { artifacts: { pluginId: string; sha256: string }[] };
type Options = { workspace: Record<string, unknown>[]; scans: Record<string, unknown>[] };
type Catalog = { desks: Workspace[]; screens: Screen[] };
export const PROFILE = "candlescope.plugin-profile/1";

export function readOptions(raw: unknown): Options {
  if (!record(raw) || Object.keys(raw).length !== 2 || !Array.isArray(raw.workspace)
      || !Array.isArray(raw.scans) || raw.workspace.length > 24 || raw.scans.length > 24
      || !raw.scans.every(record) || !raw.workspace.every(record)) throw Error("Invalid view options");
  return { workspace: raw.workspace, scans: raw.scans };
}

async function selected(lock: Pins): Promise<Catalog> {
  const raw = await unifiedBackgroundRequest("/extensions", {});
  const active = await unifiedManagementRequest("") as {
    plugins: { id: string; desired: { enabled: boolean; packageSha256: string }; error?: string }[];
  };
  const pins = new Map(lock.artifacts.map(r => [r.pluginId, r.sha256]));
  if (!record(raw) || !lock.artifacts.every(r => active.plugins.some(p =>
    p.id === r.pluginId && p.desired.enabled && !p.error && p.desired.packageSha256 === r.sha256)))
    throw Error("SET_ARCHIVE_CHANGED");
  return {
    desks: workspacesFor(raw.workspaces, methodLinks(raw.services)).filter(d => pins.has(d.pluginId)),
    screens: resolveScanners(raw.scanners, parseExtensions(raw)).filter(s => pins.get(s.pluginId) === s.identity.packageSha256),
  };
}

/** Project saved choices back through the current declarations. Never export a raw storage object. */
export function optionsFor(catalog: Catalog, storage: StrategyStorage): Options {
  const workspace = [], scans = [];
  const rows = readViewOptions(storage, "workspace").reverse();
  const drafts = readViewOptions(storage, "scans");
  for (const desk of catalog.desks) {
    const row = rows.find(r => r.viewKey === desk.viewKey);
    if (row) workspace.push({ scope: "portable", viewKey: desk.viewKey, ...normalizeLayout(desk, row) });
  }
  for (const screen of catalog.screens) {
    const key = scanDraftKey(screen);
    if (!drafts.some(item => item.key === key)) continue;
    const draft = loadDraft(screen, storage);
    scans.push({ key, ...draft, threshold: Number(draft.threshold) });
  }
  return { workspace, scans };
}

export async function exportOptions(lock: Pins) {
  const store = getStrategyStorage();
  if (!store) throw Error("View storage unavailable");
  return optionsFor(await selected(lock), store);
}

export async function importOptions(lock: Pins, input: Options) {
  const store = getStrategyStorage();
  if (!store) throw Error("View storage unavailable");
  await checkAndMerge(await selected(lock), input, store);
}

export async function checkAndMerge(catalog: Catalog, input: Options, store: StrategyStorage) {
  // Read through the same constrained reader as each view. Accept only a full, exact round trip.
  const safe = optionsFor(catalog, {
    getItem: key => JSON.stringify(key === viewKeys.scans ? input.scans : input.workspace),
    setItem: () => { throw Error("Read only"); },
  });
  const byId = (rows: Record<string, unknown>[]) =>
    rows.map(row => sorted(row)).sort();
  if (JSON.stringify(byId(safe.workspace)) !== JSON.stringify(byId(input.workspace))
      || JSON.stringify(byId(safe.scans)) !== JSON.stringify(byId(input.scans))) throw Error("Invalid view options");
  await mergeViewOptions(store, safe.workspace, safe.scans);
}

function sorted(row: Record<string, unknown>) {
  const canonical = (v: unknown): unknown => record(v)
    ? Object.fromEntries(Object.keys(v).sort().map(k => [k, canonical(v[k])])) : v;
  return JSON.stringify(canonical(row));
}
