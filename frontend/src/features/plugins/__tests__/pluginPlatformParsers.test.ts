import { currentCandidate, discovery } from "../marketDiscovery.js";
import assert from "node:assert/strict";
import test from "node:test";
import {
  parsePluginCatalog,
  parsePluginManagementDetail,
  parsePluginMarketplaceCatalog,
  parsePluginMarketplaceStatus,
  parsePluginV1CompatibilityPreview,
} from "../pluginPlatformParsers.js";

function plugin(id = "acme.scanner", available = true) {
  return {
    id,
    name: "Scanner",
    version: "1.0.0",
    publisher: "acme",
    state: available ? "active" : "disabled",
    enabled: available,
    trustLevel: "local-trusted",
    available,
    ...(available ? {} : { unavailableReason: "PLUGIN_NOT_ACTIVE" }),
    permissions: {
      activationReady: true,
      requiredSatisfied: true,
      requiredPermissionIds: [],
      permissions: [],
    },
    contributions: [
      {
        id: `${id}.scan`,
        localId: "scan",
        kind: "command/1",
        title: "Scan",
        entrypointId: "main",
        configuration: {
          requiresUserAction: true,
          placements: ["commandPalette", "topToolbar"],
          inputSchema: { type: "object", properties: {}, required: [], additionalProperties: false },
        },
        available,
        ...(available ? {} : { unavailableReason: "PLUGIN_NOT_ACTIVE" }),
      },
      {
        id: `${id}.results`,
        localId: "results",
        kind: "view/1",
        title: "Results",
        entrypointId: "main",
        configuration: {
          slot: "sidePanel",
          renderer: "table",
          source: { kind: "storage.document", name: "latest", path: ["rows"] },
          fields: [{ field: "symbol", label: "Symbol", format: "text" }],
          maxItems: 50,
          emptyState: "No results",
          primaryCommand: "scan",
        },
        available,
        ...(available ? {} : { unavailableReason: "PLUGIN_NOT_ACTIVE" }),
      },
    ],
    runtime: { entrypoints: available ? [{ entrypointId: "main", state: "stopped", generation: 0 }] : [] },
  };
}

function catalog<T = ReturnType<typeof plugin>>(plugins: T[] = [plugin()] as T[]) {
  return {
    schemaVersion: "candlescope.plugin-catalog/2",
    platform: { enabled: true, started: true, status: "ok", registryRevision: 1 },
    plugins,
    compatibility: {
      schemaVersion: "candlescope.v1-script-runtime-compatibility/1",
      status: "ready",
      kind: "script-runtime/1",
      protocol: "candlescope.script-runtime/1",
      renderProtocol: "candlescope.render/1",
      import: {
        status: "current",
        stateRevision: 1,
        activeSnapshotRevision: 1,
        sourceSha256: `sha256:${"9".repeat(64)}`,
        importedSourceSha256: `sha256:${"9".repeat(64)}`,
        historyDepth: 1,
        rollbackAvailable: true,
      },
      contributions: [{
        id: "compat.v1.pyne.runtime",
        kind: "script-runtime/1",
        runtimeId: "pyne.runtime",
        title: "Pyne Runtime",
        version: "1.0.0",
        package: "candlescope-plugin-pyne",
        available: true,
        protocol: "candlescope.script-runtime/1",
        renderProtocol: "candlescope.render/1",
        languages: [{
          id: "pyne",
          name: "Pyne",
          extensions: [".pyne"],
          aliases: [],
          routeMode: "sidecar",
          available: true,
        }],
        features: ["batch-execution/1", "render.line-series/1"],
        routeModes: ["sidecar"],
        release: {
          managed: true,
          bundleSha256: `sha256:${"8".repeat(64)}`,
        },
        imported: true,
      }],
    },
  };
}

function marketplaceRelease() {
  const artifactSha256 = `sha256:${"a".repeat(64)}`;
  const fileName = "acme.scanner-1.1.0.cspkg";
  return {
    pluginId: "acme.scanner",
    version: "1.1.0",
    publisherId: "acme",
    artifact: {
      fileName,
      url: `https://plugins.example.invalid/artifacts/${fileName}`,
      sha256: artifactSha256,
      size: 1024,
      manifestSha256: `sha256:${"b".repeat(64)}`,
      sbomSha256: `sha256:${"c".repeat(64)}`,
    },
    publishedAt: "2026-07-23T02:00:00Z",
    licenseExpression: "MIT",
    dependencies: [{ name: "demo-wheel", version: "1.0.0", licenseExpression: "MIT" }],
    sha256Sums: `${"a".repeat(64)}  ${fileName}\n`,
    sha256SumsSha256: `sha256:${"d".repeat(64)}`,
    publisherKeyId: `hybrid1:${"e".repeat(64)}`,
    transparency: {
      logIndex: 1,
      leafSha256: `sha256:${"f".repeat(64)}`,
      recordSha256: `sha256:${"1".repeat(64)}`,
    },
    revoked: false,
  };
}

function marketplaceReleaseV2() {
  const fileName = "candlescope.aho-corasick-0.1.0-windows-x86_64.cspkg";
  const artifactSha256 = `sha256:${"9".repeat(64)}`;
  const artifact = {
    artifactId: "windows-x86_64",
    os: "windows",
    arch: "x86_64",
    fileName,
    url: `https://plugins.example.invalid/artifacts/${fileName}`,
    sha256: artifactSha256,
    size: 4096,
    manifestSha256: `sha256:${"8".repeat(64)}`,
    sbomSha256: `sha256:${"7".repeat(64)}`,
    licenseInventorySha256: `sha256:${"6".repeat(64)}`,
    runtimeBindings: [{
      entrypointId: "main",
      runtimeKind: "native-executable",
      runtimeId: "native-host",
      pluginArtifactPath: "runtime/adapter.exe",
      pluginArtifactSha256: `sha256:${"5".repeat(64)}`,
      supplySource: "plugin-bundled",
      hostRuntime: null,
    }],
    provenance: {
      sourceRepository: "https://github.com/BurntSushi/aho-corasick",
      sourceCommit: "4".repeat(40),
      buildReceiptUrl: "https://plugins.example.invalid/provenance/receipt.json",
      buildReceiptSha256: `sha256:${"3".repeat(64)}`,
      rebuildInstructionsUrl: "https://plugins.example.invalid/provenance/rebuild.md",
      rebuildInstructionsSha256: `sha256:${"2".repeat(64)}`,
      reproducibleBuilds: true,
    },
    reviewPolicy: {
      distribution: "prebuilt-only",
      sourceBuild: false,
      systemRuntimeFallback: false,
      undeclaredDownloads: false,
    },
    signature: {
      algorithm: "ed25519+ml-dsa-65/v1",
      keyId: `hybrid1:${"e".repeat(64)}`,
      value: "A".repeat(4498),
    },
  };
  return {
    pluginId: "candlescope.aho-corasick",
    version: "0.1.0",
    publisherId: "candlescope",
    artifacts: [artifact],
    publishedAt: "2026-08-03T00:00:00Z",
    licenseExpression: "GPL-3.0-only",
    dependencies: [{ name: "aho-corasick", version: "1.1.4", licenseExpression: "Unlicense OR MIT" }],
    minimumHostVersion: "0.4.0",
    rolloutStage: "preview",
    officialMaintained: true,
    permissions: { required: [], optional: [] },
    sha256Sums: `${"9".repeat(64)}  ${fileName}\n`,
    sha256SumsSha256: `sha256:${"1".repeat(64)}`,
    publisherKeyId: `hybrid1:${"e".repeat(64)}`,
    runtimeKinds: ["native-executable"],
    transparency: {
      logIndex: 1,
      leafSha256: `sha256:${"f".repeat(64)}`,
      recordSha256: `sha256:${"0".repeat(64)}`,
    },
    revoked: false,
  };
}

function marketplaceCandidate() {
  return {
    pluginId: "acme.scanner",
    version: "1.1.0",
    marketplaceId: "candlescope.community",
    publisherId: "acme",
    bundleSha256: `sha256:${"a".repeat(64)}`,
    artifactFile: `${"a".repeat(64)}.cspkg`,
    phase: "verified-staged",
    preparedAt: "2026-07-23T02:01:00Z",
    fromVersion: "1.0.0",
    permissionDiff: {
      pluginId: "acme.scanner",
      publisherIdentityChanged: false,
      majorVersionChanged: false,
      bundleChanged: true,
      requiresConfirmation: true,
      permissions: [{
        permissionId: "market.bars.read",
        kind: "required",
        previousKind: null,
        change: "added",
        previousDecision: null,
        requestedScope: { maxHistoryBars: 50 },
        previousScope: null,
        requiresConfirmation: true,
      }],
    },
    compatibility: { hostVersion: "0.1.0", verified: true },
    migration: { required: false, supported: true, policy: "same-major-only" },
    observation: { status: "not-started", observedAt: null, detail: null },
  };
}

function sandboxPlugin() {
  const id = "acme.sandbox";
  return {
    id,
    name: "Sandbox",
    version: "1.0.0",
    publisher: "acme",
    state: "active",
    enabled: true,
    trustLevel: "untrusted",
    available: true,
    permissions: {
      activationReady: true,
      requiredSatisfied: true,
      requiredPermissionIds: [],
      permissions: [],
    },
    contributions: [{
      id: `${id}.main-view`,
      localId: "main-view",
      kind: "view/1",
      title: "Sandbox",
      entrypointId: "main",
      configuration: {
        slot: "sidePanel",
        renderer: "sandbox",
        surface: "main-view",
        asset: {
          bundleDigest: `sha256:${"a".repeat(64)}`,
          entry: "index.html",
          protocol: "candlescope.ui-bridge/1",
          sandbox: "allow-scripts",
          cspProfile: "opaque-origin-v1",
        },
      },
      available: true,
    }],
    runtime: { entrypoints: [{ entrypointId: "main", state: "stopped", generation: 0 }] },
  };
}

function providerPlugin() {
  const id = "candlescope.mock-provider";
  return {
    ...plugin(id),
    name: "Mock Exchange Provider",
    contributions: [
      {
        id: `${id}.symbols`,
        localId: "symbols",
        kind: "symbol-provider/1",
        title: "Mock Symbols",
        entrypointId: "main",
        configuration: {
          exchange: "mock",
          displayName: "Mock Exchange",
          marketTypes: [{
            id: "spot",
            productType: "spot",
            label: "Mock Spot",
            calendarId: "crypto.24x7.utc",
            timezone: "UTC",
          }],
          maxPageSize: 100,
          cacheTtlSeconds: 30,
        },
        available: true,
      },
      {
        id: `${id}.market-data`,
        localId: "market-data",
        kind: "market-data-provider/1",
        title: "Mock Market Data",
        entrypointId: "main",
        configuration: {
          exchange: "mock",
          dataPlane: "candlescope.stream/1",
          channels: [{
            kind: "kline",
            marketTypes: ["spot"],
            history: true,
            realtime: true,
            intervals: ["1m", "5m"],
            delivery: "append",
            finality: "explicit",
            corrections: true,
            maxPageSize: 500,
            maxBatch: 32,
            pollIntervalMs: 50,
            ratePerMinute: 600,
            maxConcurrent: 2,
          }],
          sourceQuality: { quality: "synthetic", finality: "explicit", timestamp: "provider" },
        },
        available: true,
      },
    ],
  };
}

test("Phase 13 compatibility catalog is strict and never enters executable registries", () => {
  const parsed = parsePluginCatalog(catalog());
  assert.equal(parsed.schemaVersion, "candlescope.plugin-catalog/2");
  assert.equal(parsed.compatibility.import.status, "current");
  assert.equal(parsed.compatibility.contributions[0]?.kind, "script-runtime/1");
  assert.equal(parsed.compatibility.contributions[0]?.release.managed, true);

  const fullV1IdentifierRange = structuredClone(catalog());
  fullV1IdentifierRange.compatibility.contributions[0]!.id = "compat.v1.1_py.runtime";
  fullV1IdentifierRange.compatibility.contributions[0]!.runtimeId = "1_py.runtime";
  fullV1IdentifierRange.compatibility.contributions[0]!.languages[0]!.id = "1_pyne";
  assert.equal(
    parsePluginCatalog(fullV1IdentifierRange).compatibility.contributions[0]?.runtimeId,
    "1_py.runtime",
  );

  const mismatchedCompatibilityId = structuredClone(fullV1IdentifierRange);
  mismatchedCompatibilityId.compatibility.contributions[0]!.id = "compat.v1.other";
  assert.throws(() => parsePluginCatalog(mismatchedCompatibilityId), /invalid/i);

  const invalidSource = structuredClone(catalog());
  Object.assign(invalidSource.compatibility, {
    status: "invalid",
    contributions: [],
  });
  Object.assign(invalidSource.compatibility.import, {
    status: "invalid",
    stateRevision: 0,
    activeSnapshotRevision: null,
    sourceSha256: null,
    importedSourceSha256: null,
    historyDepth: 0,
    rollbackAvailable: false,
  });
  assert.equal(parsePluginCatalog(invalidSource).compatibility.status, "invalid");

  const inconsistentRollback = structuredClone(catalog());
  inconsistentRollback.compatibility.import.historyDepth = 0;
  assert.throws(() => parsePluginCatalog(inconsistentRollback), /invalid/i);

  const executable = structuredClone(catalog());
  (executable.compatibility.contributions[0] as Record<string, unknown>).executable = "python.exe";
  assert.throws(() => parsePluginCatalog(executable), /invalid/i);

  const falseImport = structuredClone(catalog());
  falseImport.compatibility.contributions[0]!.imported = false;
  assert.throws(() => parsePluginCatalog(falseImport), /invalid/i);

  const preview = parsePluginV1CompatibilityPreview({
    schemaVersion: "candlescope.v1-compatibility-preview/1",
    action: "import",
    available: true,
    stateRevision: 1,
    sourceSha256: `sha256:${"9".repeat(64)}`,
    targetSnapshotRevision: null,
    changes: [{ id: "compat.v1.pyne.runtime", action: "update" }],
    previewSha256: `sha256:${"7".repeat(64)}`,
  });
  assert.equal(preview.changes[0]?.action, "update");
  assert.throws(
    () => parsePluginV1CompatibilityPreview({ ...preview, executable: "python.exe" }),
    /invalid/i,
  );
  assert.throws(
    () => parsePluginV1CompatibilityPreview({ ...preview, previewSha256: null }),
    /invalid/i,
  );
});

function providerPluginV2(basisIntervals: Record<string, string> = { "1m": "1m", "5m": "5m" }) {
  const value = providerPlugin();
  const stockMarket = {
    id: "stock",
    productType: "stock",
    label: "Mock US Stocks",
    calendarId: "twelvedata.exchange-date.weekdays.utc",
    timezone: "America/New_York",
    assetClass: "stock",
    venues: ["xnas", "xnys"],
    currency: "USD",
    accountModel: "cash",
    seriesVariant: "ohlcv",
    priceAdjustment: "raw",
    sessionVariant: "regular",
    volumeSemantics: "shares",
  };
  const [symbols, market] = value.contributions;
  return {
    ...value,
    contributions: [
      {
        ...symbols!,
        kind: "symbol-provider/2",
        configuration: { ...symbols!.configuration, marketTypes: [stockMarket] },
      },
      {
        ...market!,
        kind: "market-data-provider/2",
        configuration: {
          ...market!.configuration,
          channels: [{
            ...market!.configuration.channels![0]!,
            marketTypes: ["stock"],
            barBasis: { schemaVersion: 1, intervals: basisIntervals },
          }],
        },
      },
    ],
  };
}

test("catalog reads contract v2 providers and their declared bar bases", () => {
  const parsed = parsePluginCatalog(catalog([providerPluginV2()]));
  const [symbols, market] = parsed.plugins[0]?.contributions ?? [];
  if (symbols?.kind !== "symbol-provider/2") assert.fail("v2 symbols missing");
  assert.deepEqual(symbols.configuration.marketTypes[0], providerPluginV2().contributions[0]!.configuration.marketTypes![0]);
  if (market?.kind !== "market-data-provider/2") assert.fail("v2 market data missing");
  assert.deepEqual(market.configuration.channels[0]?.barBasis, {
    schemaVersion: 1,
    intervals: { "1m": "1m", "5m": "5m" },
  });

  const v1WithIdentity = providerPlugin();
  Object.assign(v1WithIdentity.contributions[0]!.configuration.marketTypes![0]!, { assetClass: "stock" });
  assert.throws(() => parsePluginCatalog(catalog([v1WithIdentity])), /marketTypes\[0\]/);

  const unknownAsset = providerPluginV2();
  Object.assign(unknownAsset.contributions[0]!.configuration.marketTypes![0]!, { assetClass: "bond" });
  assert.throws(() => parsePluginCatalog(catalog([unknownAsset])), /assetClass/);

  const anchored = parsePluginCatalog(catalog([providerPluginV2({ "1m": "1m", "5m": "5m~a1~60000" })]));
  const anchoredMarket = anchored.plugins[0]?.contributions[1];
  if (anchoredMarket?.kind !== "market-data-provider/2") assert.fail("v2 market data missing");
  assert.equal(anchoredMarket.configuration.channels[0]?.barBasis?.intervals["5m"], "5m~a1~60000");
  assert.throws(
    () => parsePluginCatalog(catalog([providerPluginV2({ "1m": "1m", "5m": "five minutes" })])),
    /barBasis\.intervals\.5m/,
  );

  const partialBasis = providerPluginV2({ "1m": "1m", "5m": "5m", "15m": "15m" });
  assert.throws(() => parsePluginCatalog(catalog([partialBasis])), /barBasis\.intervals/);
});

test("catalog reads the keys and quotas a v2 market-data provider declares", () => {
  const credentials = [
    { id: "keyId", label: "API key ID", domains: ["data.example.com"], inject: { header: "x-api-key-id" } },
    { id: "token", label: "Token", domains: ["data.example.com"], inject: { header: "authorization", scheme: "Bearer" } },
    { id: "apiKey", label: "API key", domains: ["data.example.com"], inject: { query: "apikey" } },
  ];
  const quotas = { ratePerMinute: 200, realtimeSymbols: 30 };
  const keyed = providerPluginV2();
  Object.assign(keyed.contributions[1]!.configuration, { credentials, quotas });
  const market = parsePluginCatalog(catalog([keyed])).plugins[0]?.contributions[1];
  if (market?.kind !== "market-data-provider/2") assert.fail("v2 market data missing");
  assert.deepEqual(market.configuration.credentials, credentials);
  assert.deepEqual(market.configuration.quotas, quotas);

  const v1 = providerPlugin();
  Object.assign(v1.contributions[1]!.configuration, { quotas });
  assert.throws(() => parsePluginCatalog(catalog([v1])), /contributions\[1\]\.configuration/);
  const broken: Array<[Record<string, unknown>, RegExp]> = [
    [{ credentials: [{ ...credentials[0], inject: { header: "x-key", query: "key" } }] }, /credentials\[0\]\.inject/],
    [{ credentials: [credentials[0], credentials[0]] }, /configuration\.credentials/],
    [{ credentials: [{ ...credentials[0], domains: ["localhost"] }] }, /credentials\[0\]\.domains\[0\]/],
    [{ quotas: {} }, /configuration\.quotas/],
    [{ quotas: { ratePerMinute: 0 } }, /quotas\.ratePerMinute/],
  ];
  for (const [change, path] of broken) {
    const value = providerPluginV2();
    Object.assign(value.contributions[1]!.configuration, change);
    assert.throws(() => parsePluginCatalog(catalog([value])), path);
  }
});

test("catalog validates public providers while keeping them out of UI extension registries", () => {
  const parsed = parsePluginCatalog(catalog([providerPlugin()]));
  assert.deepEqual(parsed.plugins[0]?.contributions.map((item) => item.kind), [
    "symbol-provider/1",
    "market-data-provider/1",
  ]);
  const market = parsed.plugins[0]?.contributions[1];
  assert.equal(market?.kind, "market-data-provider/1");
  if (market?.kind !== "market-data-provider/1") assert.fail("provider missing");
  assert.equal(market.configuration.dataPlane, "candlescope.stream/1");

  const invalid = providerPlugin();
  invalid.contributions[1]!.configuration.dataPlane = "direct-socket";
  assert.throws(() => parsePluginCatalog(catalog([invalid])), /configuration/);

  const invalidQuality = providerPlugin();
  const invalidQualitySource = invalidQuality.contributions[1]!.configuration.sourceQuality!;
  invalidQualitySource.quality = "trusted";
  assert.throws(() => parsePluginCatalog(catalog([invalidQuality])), /sourceQuality\.quality/);

  const invalidTimestamp = providerPlugin();
  const invalidTimestampSource = invalidTimestamp.contributions[1]!.configuration.sourceQuality!;
  invalidTimestampSource.timestamp = "sidecar";
  assert.throws(() => parsePluginCatalog(catalog([invalidTimestamp])), /sourceQuality\.timestamp/);
});

test("command file inputs require native user-action fields within declared bounds", () => {
  const value = catalog();
  const configuration = value.plugins[0]!.contributions[0]!.configuration as Record<string, unknown>;
  configuration.inputSchema = {
    type: "object",
    properties: {
      fileHandle: { type: "string", minLength: 1, maxLength: 256 },
    },
    required: ["fileHandle"],
    additionalProperties: false,
  };
  configuration.fileInputs = [{
    field: "fileHandle",
    mode: "open",
    accept: ["application/json", "text/plain"],
    maxBytes: 131_072,
  }];
  const command = parsePluginCatalog(value).plugins[0]!.contributions[0]!;
  assert.equal(command.kind, "command/1");
  if (command.kind !== "command/1") assert.fail("command missing");
  assert.deepEqual(command.configuration.fileInputs, [{
    field: "fileHandle",
    mode: "open",
    accept: ["application/json", "text/plain"],
    maxBytes: 131_072,
  }]);

  const invalidCases: Array<(wire: typeof value) => void> = [
    (wire) => {
      (wire.plugins[0]!.contributions[0]!.configuration as Record<string, unknown>).requiresUserAction = false;
    },
    (wire) => {
      const files = (wire.plugins[0]!.contributions[0]!.configuration as Record<string, unknown>).fileInputs as Array<Record<string, unknown>>;
      files[0]!.suggestedName = "not-allowed.json";
    },
    (wire) => {
      const files = (wire.plugins[0]!.contributions[0]!.configuration as Record<string, unknown>).fileInputs as Array<Record<string, unknown>>;
      files[0]!.maxBytes = 131_073;
    },
    (wire) => {
      const schema = (wire.plugins[0]!.contributions[0]!.configuration as Record<string, unknown>).inputSchema as { required: string[] };
      schema.required = [];
    },
    (wire) => {
      const config = wire.plugins[0]!.contributions[0]!.configuration as Record<string, unknown>;
      const schema = config.inputSchema as {
        properties: Record<string, unknown>;
        required: string[];
      };
      schema.properties.secondHandle = { type: "string", minLength: 1, maxLength: 256 };
      schema.required.push("secondHandle");
      config.fileInputs = [
        {
          field: "fileHandle",
          mode: "save",
          accept: ["application/json"],
          maxBytes: 131_072,
          suggestedName: "first.json",
        },
        {
          field: "secondHandle",
          mode: "save",
          accept: ["application/json"],
          maxBytes: 131_072,
          suggestedName: "second.json",
        },
      ];
    },
  ];
  for (const mutate of invalidCases) {
    const wire = structuredClone(value);
    mutate(wire);
    assert.throws(() => parsePluginCatalog(wire), /invalid/);
  }
});

test("unknown slots and duplicate contribution IDs fail closed", () => {
  const unknownSlot = catalog();
  unknownSlot.plugins[0]!.contributions[1]!.configuration.slot = "floatingWindow";
  assert.throws(() => parsePluginCatalog(unknownSlot), /invalid/);

  const mismatchedRenderer = catalog();
  mismatchedRenderer.plugins[0]!.contributions[1]!.configuration.renderer = "status";
  assert.throws(() => parsePluginCatalog(mismatchedRenderer), /invalid/);

  const duplicate = catalog([plugin("acme.scanner"), plugin("acme.scanner-2")]);
  duplicate.plugins[1]!.contributions[0]!.id = duplicate.plugins[0]!.contributions[0]!.id;
  assert.throws(() => parsePluginCatalog(duplicate), /invalid/);
});

test("sandbox view catalog accepts only digest-addressed opaque-origin assets", () => {
  const parsed = parsePluginCatalog(catalog([sandboxPlugin()]));
  const view = parsed.plugins[0]?.contributions[0];
  if (!view || view.kind !== "view/1" || view.configuration.renderer !== "sandbox") assert.fail("sandbox view missing");
  assert.equal(view.configuration.asset.protocol, "candlescope.ui-bridge/1");
  assert.equal(view.configuration.asset.bundleDigest, `sha256:${"a".repeat(64)}`);

  const badDigest = catalog([sandboxPlugin()]);
  badDigest.plugins[0]!.contributions[0]!.configuration.asset.bundleDigest = "sha256:abc";
  assert.throws(() => parsePluginCatalog(badDigest), /invalid/);

  const unsafeSlot = catalog([sandboxPlugin()]);
  unsafeSlot.plugins[0]!.contributions[0]!.configuration.slot = "statusArea";
  assert.throws(() => parsePluginCatalog(unsafeSlot), /invalid/);

  const executableExtra = catalog([sandboxPlugin()]);
  Object.assign(executableExtra.plugins[0]!.contributions[0]!.configuration, {
    componentUrl: "https://untrusted.invalid/plugin.js",
  });
  assert.throws(() => parsePluginCatalog(executableExtra), /invalid/);
});

test("Phase 4 catalog strictly preserves managed Registry and runtime supply provenance", () => {
  const runtimeSupply = {
    source: "host-managed" as const,
    runtimeId: "temurin-21.0.12.8",
    runtimeKind: "java" as const,
    version: "21.0.12+8-LTS",
    executable: "C:\\CandleScope\\managed-runtimes\\bin\\java.exe",
    artifactSha256: `sha256:${"a".repeat(64)}`,
    artifactSize: 48_993_215,
    probeSha256: `sha256:${"b".repeat(64)}`,
    verificationStatus: "verified" as const,
    reproducible: true as const,
    licenseSpdx: "GPL-2.0 WITH Classpath-exception-2.0",
    registryId: "candlescope.reference-runtime",
    registryRevision: 1,
    registrySha256: `sha256:${"c".repeat(64)}`,
    sourceUrl: "https://github.com/adoptium/temurin21-binaries/releases/download/runtime.zip",
  };
  const value = {
    ...catalog([{
      ...plugin(),
      runtime: {
        entrypoints: [{
          entrypointId: "main",
          state: "stopped",
          generation: 0,
          runtimeSupply,
        }],
      },
    }]),
    runtimeRegistry: {
      schemaVersion: "candlescope.runtime-registry-status/1",
      enabled: true,
      networkUpdatesEnabled: false,
      automaticUpdates: false,
      active: {
        registryId: "candlescope.reference-runtime",
        revision: 1,
        registrySha256: `sha256:${"c".repeat(64)}`,
        issuedAt: "2026-08-03T00:00:00Z",
        rollbackAvailable: false,
        revokedArtifactCount: 0,
      },
      runtimes: [{
        runtimeId: "temurin-21.0.12.8",
        kind: "java",
        version: "21.0.12+8-LTS",
        os: "windows",
        arch: "x86_64",
        sourceUrl: runtimeSupply.sourceUrl,
        sha256: runtimeSupply.artifactSha256,
        size: runtimeSupply.artifactSize,
        license: runtimeSupply.licenseSpdx,
        upstreamReleaseUrl: "https://github.com/adoptium/temurin21-binaries/releases/tag/jdk-21.0.12%2B8",
        source: "host-managed",
        registryId: runtimeSupply.registryId,
        registryRevision: runtimeSupply.registryRevision,
        registrySha256: runtimeSupply.registrySha256,
        verificationStatus: "verified",
        cached: true,
        probeSha256: runtimeSupply.probeSha256,
        referenceCount: 2,
        reproducible: true,
      }],
      systemRuntimes: [],
    },
  };

  const parsed = parsePluginCatalog(value);
  assert.equal(parsed.runtimeRegistry?.runtimes[0]?.runtimeId, "temurin-21.0.12.8");
  assert.equal(parsed.runtimeRegistry?.automaticUpdates, false);
  assert.deepEqual(parsed.plugins[0]?.runtime.entrypoints[0]?.runtimeSupply, runtimeSupply);

  const automatic = structuredClone(value);
  automatic.runtimeRegistry.automaticUpdates = true;
  assert.throws(() => parsePluginCatalog(automatic), /invalid/i);

  const nonreproducible = structuredClone(value);
  Object.assign(
    nonreproducible.plugins[0]!.runtime.entrypoints[0]!.runtimeSupply,
    { reproducible: false },
  );
  assert.throws(() => parsePluginCatalog(nonreproducible), /invalid/i);

  const extra = structuredClone(value);
  Object.assign(extra.runtimeRegistry, { updateUrl: "https://example.invalid/latest" });
  assert.throws(() => parsePluginCatalog(extra), /invalid/i);

  const insecureSource = structuredClone(value);
  insecureSource.runtimeRegistry.runtimes[0]!.sourceUrl = "http://example.invalid/runtime.zip";
  assert.throws(() => parsePluginCatalog(insecureSource), /invalid/i);
});

test("marketplace catalog and status preserve only verified distribution metadata", () => {
  const release = marketplaceRelease();
  const candidate = marketplaceCandidate();
  const marketplaceCatalog = {
    schemaVersion: "candlescope.marketplace-catalog/1",
    enabled: true,
    marketplaces: [{
      marketplaceId: "candlescope.community",
      indexUrl: "https://plugins.example.invalid/index.json",
      keyId: `hybrid1:${"2".repeat(64)}`,
      enabled: true,
      cache: {
        status: "valid",
        sequence: 1,
        expiresAt: "2026-07-30T02:00:00Z",
      },
    }],
    plugins: [{
      pluginId: "acme.scanner",
      publisher: {
        publisherId: "acme",
        displayName: "Acme",
        keyId: `hybrid1:${"e".repeat(64)}`,
        status: "active",
      },
      latest: release,
      releaseCount: 1,
      installedVersion: "1.0.0",
      installable: true,
    }],
  };
  assert.equal(parsePluginMarketplaceCatalog(marketplaceCatalog).plugins[0]?.latest.version, "1.1.0");

  const progress = (historyRemaining: number) => ({ ...marketplaceCatalog,
    marketplaces: [{ ...marketplaceCatalog.marketplaces[0], historyRemaining }] });
  assert.equal(parsePluginMarketplaceCatalog(progress(73)).marketplaces[0]?.historyRemaining, 73);
  assert.throws(() => parsePluginMarketplaceCatalog(progress(0)), /invalid/);
  const validSemver = structuredClone(marketplaceCatalog);
  validSemver.plugins[0]!.latest.version = "1.1.0-1alpha+build.01";
  assert.equal(
    parsePluginMarketplaceCatalog(validSemver).plugins[0]?.latest.version,
    "1.1.0-1alpha+build.01",
  );

  const longArtifact = structuredClone(marketplaceCatalog);
  const longFileName = `a${"b".repeat(199)}.cspkg`;
  longArtifact.plugins[0]!.latest.artifact.fileName = longFileName;
  longArtifact.plugins[0]!.latest.artifact.url = `https://plugins.example.invalid/artifacts/${longFileName}`;
  longArtifact.plugins[0]!.latest.sha256Sums = `${"a".repeat(64)}  ${longFileName}\n`;
  assert.equal(
    parsePluginMarketplaceCatalog(longArtifact).plugins[0]?.latest.artifact.fileName,
    longFileName,
  );

  const oversized = structuredClone(marketplaceCatalog);
  oversized.plugins[0]!.latest.artifact.size = 128 * 1024 * 1024 + 1;
  oversized.plugins[0]!.installable = false;
  assert.equal(parsePluginMarketplaceCatalog(oversized).plugins[0]?.installable, false);
  oversized.plugins[0]!.installable = true;
  assert.throws(() => parsePluginMarketplaceCatalog(oversized), /invalid/);

  const invalidVersion = structuredClone(marketplaceCatalog);
  invalidVersion.plugins[0]!.latest.version = "1.01.0";
  assert.throws(() => parsePluginMarketplaceCatalog(invalidVersion), /invalid/);

  const inactivePublisher = structuredClone(marketplaceCatalog);
  inactivePublisher.plugins[0]!.publisher.status = "disabled";
  assert.throws(() => parsePluginMarketplaceCatalog(inactivePublisher), /invalid/);

  const update = {
    policy: "signed-marketplace-or-local-artifact",
    automatic: false,
    available: true,
    ownership: "signed-marketplace",
    reason: null,
    candidate,
    latest: release,
  };
  const status = {
    schemaVersion: "candlescope.marketplace-status/1",
    enabled: true,
    automaticUpdates: false,
    rootCount: 1,
    validCacheCount: 1,
    cacheErrors: {},
    candidates: [candidate],
    updates: [{ pluginId: "acme.scanner", ...update }],
  };
  assert.equal(parsePluginMarketplaceStatus(status).candidates[0]?.permissionDiff.requiresConfirmation, true);

  const packageFormat = "candlescope.unified-bundle/2";
  const unifiedCatalog = structuredClone(marketplaceCatalog);
  Object.assign(unifiedCatalog.plugins[0]!.latest.artifact, { packageFormat });
  assert.equal(parsePluginMarketplaceCatalog(unifiedCatalog).plugins[0]?.latest.artifact.packageFormat, packageFormat);

  const unifiedCandidate = {
    ...candidate,
    phase: "active",
    observation: { status: "passed", observedAt: "2026-07-23T02:01:00Z", detail: "Host health passed" },
    permissionDiff: {
      ...candidate.permissionDiff,
      permissions: [{ ...candidate.permissionDiff.permissions[0]!, permissionId: "chart.compute/1" }],
    },
    unifiedApproval: {
      packageSha256: candidate.bundleSha256,
      permissions: ["chart.compute/1"],
      previousGeneration: 7,
    },
  };
  const unifiedStatus = { ...status, candidates: [unifiedCandidate] };
  const info = {
    pluginId: candidate.pluginId, packageSha256: candidate.bundleSha256, version: candidate.version, name: "Trend board",
    services: [{ provider: "studio.candles", version: "1.0.0", beforeVersion: "2.0.0" }], dependencies: {},
    features: [{ id: "trend", kind: "indicator/1", title: "Slope histogram" }], requires: { programs: "1" }, optional: {},
  };
  const prepared = (overview: unknown) => ({ ...unifiedStatus, candidates: [{ ...unifiedCandidate,
    phase: candidate.phase, observation: candidate.observation, compatibility: {
      ...unifiedCandidate.compatibility, overview, marketplaceSchema: "candlescope.marketplace-index/1",
      platform: { os: "windows", arch: "x64", artifactId: "legacy" },
      runtimeKinds: [], runtimeRegistry: [], sandboxAvailable: true, cacheReuse: false, rolloutStage: "stable",
    } }] });
  const found = parsePluginMarketplaceStatus(prepared(info)).candidates[0]!;
  const plugin = { ...parsePluginMarketplaceCatalog(unifiedCatalog).plugins[0]!, marketplaceId: found.marketplaceId };
  assert.equal(currentCandidate(plugin, found), found);
  const matches = discovery([plugin], [found], "HISTOGRAM programs candles");
  assert.equal(matches.counts.updates, 1);
  assert.equal(matches.counts.attention, 0);
  assert.equal(discovery([plugin], [], "HISTOGRAM").rows.length, 0);
  for (const patch of [{ bundleSha256: "sha256:" + "3".repeat(64) }, { publisherId: "another" },
    { version: "1.2.0" }, { marketplaceId: "different" }]) {
    const stale = discovery([plugin], [{ ...found, ...patch }], "").rows[0]!;
    assert.ok(stale.stale && !stale.candidate && stale.filters.attention);
  }
  for (const patch of [{ version: "0.1.0" }, { pluginId: "other" }, { packageSha256: "sha256:" + "4".repeat(64) },
    { features: [...info.features, ...info.features] }, { approved: true }])
    assert.throws(() => parsePluginMarketplaceStatus(prepared({ ...info, ...patch })), /invalid/);
  const revoked = { ...plugin, latest: { ...plugin.latest, revoked: true }, installable: false };
  assert.equal(currentCandidate(revoked, found), null);
  const quarantine = { ...found, phase: "quarantined" as const };
  assert.equal(currentCandidate(revoked, quarantine), quarantine);
  assert.equal(currentCandidate(revoked, { ...quarantine, version: "0.9.0" }), null);
  assert.equal(discovery([revoked], [quarantine], "").counts.attention, 1);
  assert.equal(discovery([revoked], [quarantine], "").counts.available, 0);
  const disabled = { ...unifiedCatalog, plugins: [{ ...unifiedCatalog.plugins[0], installable: false, blockedBy: "owner" }] };
  assert.equal(parsePluginMarketplaceCatalog(disabled).plugins[0]?.blockedBy, "owner");
  assert.throws(() => parsePluginMarketplaceCatalog({ ...disabled,
    plugins: [{ ...disabled.plugins[0], installable: true }] }), /invalid/);
  const updatePolicy = { pluginId: "acme.scanner", marketplaceId: "sample.market", publisherId: "studio",
    publisherKeyId: "hybrid1:" + "3".repeat(64), reviewId: "sha256:" + "4".repeat(64),
    installedVersion: "1.2.0", available: true, enabled: true, checkedAt: "2026-07-23T02:01:00Z", outcome: "current" };
  const automatic = { ...unifiedStatus, automaticUpdates: true, updatePolicies: [updatePolicy] };
  assert.deepEqual(parsePluginMarketplaceStatus(automatic).updatePolicies, [updatePolicy]);
  for (const invalid of [{ automaticUpdates: false }, { updatePolicies: [updatePolicy, updatePolicy] },
    { updatePolicies: [{ ...updatePolicy, publisherKeyId: "invalid" }] }, { updatePolicies: undefined }])
    assert.throws(() => parsePluginMarketplaceStatus({ ...automatic, ...invalid }), /invalid/);
  const scope = { data: "live-bars", fields: ["close"], maxBars: 400 };
  const access = "indicator.input/1";
  const scoped = { ...unifiedStatus, candidates: [{ ...unifiedCandidate,
    permissionDiff: { ...unifiedCandidate.permissionDiff, permissions: [{
      ...candidate.permissionDiff.permissions[0]!, permissionId: access, requestedScope: scope,
    }] }, unifiedApproval: { ...unifiedCandidate.unifiedApproval, permissions: [access],
      scopes: { [access]: scope }, contributions: [{ id: "close", entryId: "math", kind: "indicator/1" }] },
  }] };
  assert.deepEqual(parsePluginMarketplaceStatus(scoped).candidates[0]?.unifiedApproval?.scopes, { [access]: scope });
  scoped.candidates[0]!.unifiedApproval.scopes[access] = { ...scope, maxBars: 401 };
  assert.throws(() => parsePluginMarketplaceStatus(scoped), /invalid/);
  const offline = structuredClone(unifiedCatalog);
  Object.assign(offline.marketplaces[0]!, { offlineOnly: true });
  Object.assign(offline.plugins[0]!, { marketplaceId: "candlescope.community" });
  assert.equal(parsePluginMarketplaceCatalog(offline).marketplaces[0]?.offlineOnly, true);
  Object.assign(offline.plugins[0]!, { marketplaceId: "other.authority" });
  assert.throws(() => parsePluginMarketplaceCatalog(offline), /invalid/);
  const declaration = { id: "field", entryId: "inputs", kind: "series-import/1" };
  const shared = { ...unifiedStatus, accessId: "f".repeat(32), candidates: [{
    ...unifiedCandidate,
    permissionDiff: { ...unifiedCandidate.permissionDiff, permissions: [], authorizationIdentityChanged: true },
    unifiedApproval: { ...unifiedCandidate.unifiedApproval, permissions: [], contributions: [declaration] },
  }] };
  assert.deepEqual(parsePluginMarketplaceStatus(shared).candidates[0]?.unifiedApproval?.contributions, [declaration]);
  assert.throws(() => parsePluginMarketplaceStatus({ ...shared, accessId: "stale" }), /invalid/);
  shared.candidates[0]!.unifiedApproval.contributions.push(declaration);
  assert.throws(() => parsePluginMarketplaceStatus(shared), /invalid/);
  shared.candidates[0]!.unifiedApproval.contributions = [{ ...declaration, kind: "unknown/1" }];
  assert.throws(() => parsePluginMarketplaceStatus(shared), /invalid/);
  assert.deepEqual(parsePluginMarketplaceStatus(unifiedStatus).candidates[0]?.unifiedApproval, unifiedCandidate.unifiedApproval);
  unifiedCandidate.unifiedApproval.permissions = [];
  assert.throws(() => parsePluginMarketplaceStatus(unifiedStatus), /invalid/);

  const injected = structuredClone(marketplaceCatalog);
  Object.assign(injected.plugins[0]!.latest, { installScript: "powershell -enc ..." });
  assert.throws(() => parsePluginMarketplaceCatalog(injected), /invalid/);
});

test("marketplace v2 preserves separate supply-chain assurances and local-only telemetry", () => {
  const release = marketplaceReleaseV2();
  const catalog = {
    schemaVersion: "candlescope.marketplace-catalog/2",
    enabled: true,
    rollout: {
      channel: "preview",
      stages: ["internal", "opted-in-local", "preview", "stable"],
    },
    marketplaces: [{
      marketplaceId: "candlescope.community",
      indexUrl: "https://plugins.example.invalid/index.json",
      keyId: `hybrid1:${"2".repeat(64)}`,
      enabled: true,
      cache: {
        status: "valid",
        sequence: 2,
        expiresAt: "2026-09-02T00:00:00Z",
      },
    }],
    plugins: [{
      pluginId: "candlescope.aho-corasick",
      publisher: {
        publisherId: "candlescope",
        displayName: "CandleScope Official",
        keyId: `hybrid1:${"e".repeat(64)}`,
        status: "active",
        verificationTier: "official",
      },
      latest: release,
      assurances: {
        publisherVerified: true,
        officialMaintained: true,
        sandbox: {
          available: true,
          runtimeKinds: ["native-executable"],
          profiles: [{
            profileId: "restricted-native-v1",
            runtimeKind: "native-executable",
            sandboxMode: "windows-appcontainer",
            sandboxSupported: true,
            trustedLocalOnly: false,
            networkDefault: "denied",
            subprocessDeclared: false,
            limits: { maxProcesses: 1 },
          }],
        },
        permissions: { required: [], optional: [] },
        rolloutStage: "preview",
        minimumHostVersion: "0.4.0",
        platform: {
          os: "windows",
          arch: "x86_64",
          available: true,
          artifactId: "windows-x86_64",
        },
      },
      releaseCount: 1,
      installedVersion: null,
      installable: true,
    }],
  };
  const parsed = parsePluginMarketplaceCatalog(catalog);
  assert.equal(parsed.schemaVersion, "candlescope.marketplace-catalog/2");
  assert.equal(parsed.plugins[0]?.publisher.verificationTier, "official");
  assert.equal(parsed.plugins[0]?.assurances?.sandbox.available, true);
  assert.equal(parsed.plugins[0]?.latest.artifacts?.[0]?.reviewPolicy.sourceBuild, false);

  const migrated = structuredClone(catalog);
  const migratedEntry = migrated.plugins[0]!;
  Object.assign(migratedEntry.latest.artifacts[0]!, { packageFormat: "candlescope.unified-bundle/2", runtimeBindings: [] });
  migratedEntry.latest.runtimeKinds = [];
  migratedEntry.assurances.sandbox.runtimeKinds = [];
  migratedEntry.assurances.sandbox.profiles = [];
  Object.assign(migratedEntry, { legacyRollback: { version: "0.1.0", migrationGeneration: 4, registryRevision: 8 } });
  const migratedResult = parsePluginMarketplaceCatalog(migrated).plugins[0]!;
  assert.equal(migratedResult.latest.artifact.packageFormat, "candlescope.unified-bundle/2");
  assert.equal(migratedResult.legacyRollback?.migrationGeneration, 4);

  const status = {
    schemaVersion: "candlescope.marketplace-status/2",
    enabled: true,
    automaticUpdates: false,
    rootCount: 1,
    validCacheCount: 1,
    cacheErrors: {},
    candidates: [],
    updates: [],
    rollout: catalog.rollout,
    telemetry: {
      enabled: true,
      uploadEnabled: false,
      storage: "local-aggregate-only",
      privacy: {
        identifiers: false,
        strategyInputs: false,
        accounts: false,
        pluginPrivateData: false,
      },
      counters: [{ runtimeKind: "native-executable", operation: "prepare", outcome: "success", count: 1 }],
    },
    quarantine: [{
      schemaVersion: "candlescope.marketplace-quarantine/1",
      pluginId: "candlescope.aho-corasick",
      version: "0.1.0",
      bundleSha256: `sha256:${"9".repeat(64)}`,
      reason: "MALICIOUS_RELEASE",
      quarantinedAt: "2026-08-03T01:00:00Z",
      artifactFile: `${"9".repeat(64)}.cspkg`,
      payloadMoved: true,
    }],
  };
  const parsedStatus = parsePluginMarketplaceStatus(status);
  assert.equal(parsedStatus.telemetry?.uploadEnabled, false);
  assert.equal(parsedStatus.quarantine?.[0]?.reason, "MALICIOUS_RELEASE");

  for (const invalid of [
    { algorithm: "ed25519" },
    { keyId: "ed25519:" + "e".repeat(64) },
    { value: "A".repeat(86) },
    { value: "A".repeat(4497) + "B" },
    { value: "A".repeat(4498) + "=" },
  ]) {
    const downgraded = structuredClone(catalog);
    Object.assign(downgraded.plugins[0]!.latest.artifacts[0]!.signature, invalid);
    assert.throws(() => parsePluginMarketplaceCatalog(downgraded), /signature/);
  }

  const unsafe = structuredClone(catalog);
  unsafe.plugins[0]!.latest.artifacts[0]!.reviewPolicy.sourceBuild = true;
  assert.throws(() => parsePluginMarketplaceCatalog(unsafe), /reviewPolicy/);
});

test("management detail accepts only the Host-projected lifecycle shape", () => {
  const value = {
    schemaVersion: "candlescope.plugin-management-detail/1",
    plugin: plugin(),
    permissions: [{
      pluginId: "acme.scanner",
      activationReady: true,
      requiredSatisfied: true,
      permissions: [{
        permissionId: "market.bars.read",
        kind: "required",
        decision: "pending",
        requestedScope: { maxHistoryBars: 50 },
        grantedScope: null,
      }],
    }],
    health: { available: true, entrypoints: [{ entrypointId: "main", state: "stopped", generation: 0 }] },
    update: {
      policy: "signed-marketplace-or-local-artifact",
      automatic: false,
      available: false,
      ownership: "local-or-first-party",
      reason: "NO_SIGNED_UPDATE",
      candidate: null,
      latest: null,
    },
    rollback: { available: true, target: { state: "disabled", version: "1.0.0" } },
    dataRetention: {
      retainedOnDisable: true,
      retainedOnUninstall: true,
      automaticDeletion: false,
      storage: { available: true, exists: false, usageBytes: 0 },
    },
  };
  assert.equal(parsePluginManagementDetail(value).permissions[0]?.permissions[0]?.permissionId, "market.bars.read");

  const executableExtra = structuredClone(value);
  Object.assign(executableExtra.health, { componentUrl: "https://untrusted.invalid/plugin.js" });
  assert.throws(() => parsePluginManagementDetail(executableExtra), /invalid/);
});

test("catalog platform notices are optional, exact and keep the folders they name", () => {
  assert.equal(parsePluginCatalog(catalog()).platform.notices, undefined);
  const notice = {
    code: "PLUGIN_TRADING_FOUNDATION_RETIRED",
    message: "retired",
    switches: ["CANDLESCOPE_PLUGIN_PLATFORM_V2_PAPER_TRADING_ENABLED"],
    paths: ["live-broker-v1", "paper-v1", "audit-v2/events"],
  };
  const withNotice = structuredClone(catalog()) as ReturnType<typeof catalog> & { platform: Record<string, unknown> };
  withNotice.platform.notices = [notice];
  assert.deepEqual(parsePluginCatalog(withNotice).platform.notices, [notice]);

  const extra = structuredClone(withNotice);
  extra.platform.notices = [{ ...notice, action: "start" }];
  assert.throws(() => parsePluginCatalog(extra), /notices/);
  const duplicate = structuredClone(withNotice);
  duplicate.platform.notices = [notice, notice];
  assert.throws(() => parsePluginCatalog(duplicate), /notices/);
  const notList = structuredClone(withNotice);
  notList.platform.notices = notice;
  assert.throws(() => parsePluginCatalog(notList), /notices/);
});

test("a disabled center only reports the known sanitized startup category", () => {
  const src = catalog();
  const platform = { enabled: false, started: false, status: "disabled", registryRevision: 0 };
  for (const startupIssue of ["marketplace-source", "startup"]) {
    assert.equal(parsePluginCatalog({ ...src, platform: { ...platform, startupIssue } }).platform.startupIssue, startupIssue);
    assert.throws(() => parsePluginCatalog({ ...src, platform: { ...src.platform, enabled: true, startupIssue } }), /invalid/);
  }
  assert.throws(() => parsePluginCatalog({ ...src, platform: { ...platform, startupIssue: "raw log" } }), /invalid/);
});
