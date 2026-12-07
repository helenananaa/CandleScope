import assert from "node:assert/strict";
import test from "node:test";

import type { WatchlistRuntime } from "../watchlist/useWatchlistRuntime.js";
import type { WatchlistGroup } from "../watchlist/watchlistTypes.js";
import { resolveKlineSeriesIdentity, type KlineSeriesIdentityInput } from "../market-data/klineSeriesIdentity.js";
import { watchlistCommands } from "./watchlistCommands.js";

// Twelve Data's EUR/USD: a forex series, not the exchange's own crypto series.
const EURUSD = "twelvedata:forex:EUR/USD";
const eurusd = resolveKlineSeriesIdentity("twelvedata", {
  providerId: "twelvedata", venue: "physical currency", assetClass: "forex", seriesVariant: "ohlcv",
  sessionVariant: "continuous_24x5", volumeSemantics: "unavailable",
});

function harness(seriesIdentities: Record<string, ReturnType<typeof resolveKlineSeriesIdentity>>) {
  const files = new Map<string, Uint8Array>();
  const scope = globalThis as Record<string, unknown>;
  scope.window = globalThis;
  scope.candlescopeDesktop = { controlEnabled: true, controlFile: async (op: string, args: Record<string, unknown>) => {
    if (op === "begin") { files.set("export", new Uint8Array(Number(args.size))); return { fileRef: "export", chunkBytes: 1 << 20 }; }
    if (op === "write") {
      const data = Uint8Array.from(atob(String(args.data)), (c) => c.charCodeAt(0));
      files.get(String(args.fileRef))?.set(data, Number(args.offset));
      return {};
    }
    if (op === "commit") return { fileRef: args.fileRef };
    const bytes = files.get(String(args.fileRef)) ?? new Uint8Array();
    let data = ""; for (const byte of bytes) data += String.fromCharCode(byte);
    return { committed: true, size: bytes.length, data: btoa(data) };
  } };
  const imported: { lists: WatchlistGroup[] | null; identities: Record<string, KlineSeriesIdentityInput> | null;
    added: [string, string, KlineSeriesIdentityInput | undefined][] } = { lists: null, identities: null, added: [] };
  const runtime = {
    view: { watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols: [EURUSD] }], seriesIdentities, layout: {},
      subscriptionTiers: {}, subscriptionResourceSummaries: {} },
    actions: {
      setWatchlists: (lists: WatchlistGroup[]) => { imported.lists = lists; },
      rememberSeriesIdentities: (identities: Record<string, KlineSeriesIdentityInput>) => { imported.identities = identities; },
      addToWatchlist: (listId: string, key: string, identity?: KlineSeriesIdentityInput) => { imported.added.push([listId, key, identity]); },
    },
  } as unknown as WatchlistRuntime;
  const group = watchlistCommands(runtime);
  const run = (name: string, args: unknown) => {
    const found = group.commands.find((item) => item.name === name);
    if (!found) throw new Error(`missing ${name}`);
    return found.execute(found.validate(args));
  };
  const stage = (document: unknown) => files.set("staged", new TextEncoder().encode(JSON.stringify(document)));
  return { files, imported, run, stage };
}

test("a watchlist export keeps each symbol's saved series and an import restores it", async () => {
  const { files, imported, run } = harness({ [EURUSD]: eurusd, "okx:spot:BTC-USDT": eurusd });

  await run("export", {});
  const document = JSON.parse(new TextDecoder().decode(files.get("export"))) as {
    watchlists: WatchlistGroup[]; seriesIdentities: Record<string, unknown>;
  };
  assert.deepEqual(document.seriesIdentities, { [EURUSD]: eurusd }, "only the exported lists' symbols");

  files.set("staged", files.get("export") ?? new Uint8Array());
  await run("import", { fileRef: "staged", confirmed: true });
  assert.deepEqual(imported.lists, document.watchlists);
  assert.deepEqual(imported.identities, { [EURUSD]: eurusd });
});

test("an export with more saved series than a command argument may hold still imports", async () => {
  const symbols = Array.from({ length: 300 }, (_, index) => `twelvedata:stock:S${index}:NASDAQ`);
  const stock = resolveKlineSeriesIdentity("twelvedata", { providerId: "twelvedata", venue: "NASDAQ", assetClass: "stock" });
  const { imported, run, stage } = harness({});
  stage({ schema: "candlescope.watchlists/1", seriesIdentities: Object.fromEntries(symbols.map((key) => [key, stock])),
    watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols }] });

  await run("import", { fileRef: "staged", confirmed: true });

  assert.equal(Object.keys(imported.identities ?? {}).length, 300);
});

test("a symbol an identity-aware export saved on the exchange's own series is restored to it", async () => {
  const GATE = "gate:swap.inverse:BTC_USD";
  const { imported, run, stage } = harness({});
  stage({ schema: "candlescope.watchlists/1", seriesIdentities: { [EURUSD]: eurusd },
    watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols: [EURUSD, GATE] }] });

  await run("import", { fileRef: "staged", confirmed: true });

  // An empty identity is the exchange's own series: it clears a series saved here since the export.
  assert.deepEqual(imported.identities, { [EURUSD]: eurusd, [GATE]: {} });
});

test("an export made before series identities imports without touching saved series", async () => {
  const { imported, run, stage } = harness({});
  stage({ schema: "candlescope.watchlists/1", watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols: [EURUSD] }] });

  await run("import", { fileRef: "staged", confirmed: true });

  assert.deepEqual(imported.identities, {});
});

test("a document whose saved series is not an identity, or names no listed symbol, is refused", async () => {
  for (const seriesIdentities of [{ [EURUSD]: { volumeSemantics: 1 } }, { [EURUSD]: "forex" }, { "spot:BTCUSDT": eurusd }]) {
    const { imported, run, stage } = harness({});
    stage({ schema: "candlescope.watchlists/1", seriesIdentities,
      watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols: [EURUSD] }] });
    await assert.rejects(Promise.resolve().then(() => run("import", { fileRef: "staged", confirmed: true })),
      /WATCHLIST_DOCUMENT_INVALID/);
    assert.equal(imported.lists, null, "nothing is replaced");
  }
});

test("app control adds a catalog symbol with its series; a bare key keeps what is saved", async () => {
  const GATE = "gate:swap.inverse:BTC_USD";
  const { imported, run } = harness({});

  await run("addSymbol", { listId: "main", symbolKey: GATE, volumeSemantics: "contract_count" });
  await run("addSymbol", { listId: "main", symbolKey: EURUSD });

  assert.deepEqual(imported.added, [
    ["main", GATE, resolveKlineSeriesIdentity("gate", { volumeSemantics: "contract_count" })],
    ["main", EURUSD, undefined],
  ]);
  await assert.rejects(Promise.resolve().then(() => run("addSymbol", { listId: "main", symbolKey: GATE, venue: "x".repeat(65) })));
  await assert.rejects(Promise.resolve().then(() => run("addSymbol", { listId: "main", symbolKey: GATE, volume: "contracts" })));
});

test("a document whose saved series has a field longer than the server accepts is refused", async () => {
  const { imported, run, stage } = harness({});
  stage({ schema: "candlescope.watchlists/1", seriesIdentities: { [EURUSD]: { ...eurusd, venue: "x".repeat(65) } },
    watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols: [EURUSD] }] });

  await assert.rejects(Promise.resolve().then(() => run("import", { fileRef: "staged", confirmed: true })), /WATCHLIST_DOCUMENT_INVALID/);
  assert.equal(imported.lists, null, "nothing is replaced");
});
