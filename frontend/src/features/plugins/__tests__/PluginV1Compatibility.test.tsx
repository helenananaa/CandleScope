import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { PluginSettingsPanel } from "../PluginPlatformSurfaces.js";
import PluginPlatformToolbar from "../PluginPlatformToolbar.js";
import { SETTINGS_CATEGORIES } from "../../settings/settingsTabRegistry.js";
import type {
  PluginCatalog,
  PluginPlatformRuntime,
} from "../pluginPlatformTypes.js";

function catalog(platformEnabled: boolean): PluginCatalog {
  return {
    schemaVersion: "candlescope.plugin-catalog/2",
    platform: {
      enabled: platformEnabled,
      started: platformEnabled,
      status: platformEnabled ? "ok" : "disabled",
      registryRevision: 0,
    },
    plugins: [],
    compatibility: {
      schemaVersion: "candlescope.v1-script-runtime-compatibility/1",
      status: "ready",
      kind: "script-runtime/1",
      protocol: "candlescope.script-runtime/1",
      renderProtocol: "candlescope.render/1",
      import: {
        status: "not-imported",
        stateRevision: 0,
        activeSnapshotRevision: null,
        sourceSha256: `sha256:${"a".repeat(64)}`,
        importedSourceSha256: null,
        historyDepth: 0,
        rollbackAvailable: false,
      },
      contributions: [{
        id: "compat.v1.candlescope.pyne",
        kind: "script-runtime/1",
        runtimeId: "candlescope.pyne",
        title: "Pyne Runtime",
        version: "1.0.0",
        package: "candlescope-plugin-pyne",
        available: true,
        protocol: "candlescope.script-runtime/1",
        renderProtocol: "candlescope.render/1",
        languages: [{
          id: "pyne",
          name: "Pyne",
          extensions: [],
          aliases: [],
          routeMode: "sidecar",
          available: true,
        }],
        features: ["batch-execution/1", "render.line-series/1"],
        routeModes: ["sidecar"],
        release: {
          managed: true,
          bundleSha256: `sha256:${"b".repeat(64)}`,
        },
        imported: false,
      }],
    },
    ...(platformEnabled ? {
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
          kind: "java" as const,
          version: "21.0.12+8-LTS",
          os: "windows",
          arch: "x86_64",
          sourceUrl: "https://github.com/adoptium/temurin21-binaries/releases/download/runtime.zip",
          sha256: `sha256:${"a".repeat(64)}`,
          size: 48_993_215,
          license: "GPL-2.0 WITH Classpath-exception-2.0",
          upstreamReleaseUrl: "https://github.com/adoptium/temurin21-binaries/releases/tag/jdk-21.0.12%2B8",
          source: "host-managed" as const,
          registryId: "candlescope.reference-runtime",
          registryRevision: 1,
          registrySha256: `sha256:${"c".repeat(64)}`,
          verificationStatus: "verified" as const,
          cached: true,
          probeSha256: `sha256:${"b".repeat(64)}`,
          referenceCount: 0,
          reproducible: true as const,
        }],
        systemRuntimes: [],
      },
    } : {}),
  };
}

function runtime(platformEnabled: boolean): PluginPlatformRuntime {
  const emptyRegistries = {
    commandPalette: [],
    topToolbar: [],
    chartContextMenu: [],
    settings: [],
    sidePanel: [],
    bottomPanel: [],
    statusArea: [],
  };
  return {
    view: {
      catalog: catalog(platformEnabled),
      marketplaceCatalog: null,
      snapshot: null,
      registries: emptyRegistries,
      loading: false,
      error: null,
      managementAvailable: true,
      managerOpen: true,
      paletteOpen: false,
      openViewId: null,
      openSettingsId: null,
      notice: null,
      liveControl: {
        schemaVersion: "candlescope.live-control-status/1",
        available: false,
        mode: "disabled",
        generation: 0,
        policyEpoch: 0,
        updatedAt: null,
        outstandingConfirmationCount: 0,
        confirmationCounts: { consumed: 0, expired: 0, issued: 0, revoked: 0 },
        eventSequence: 0,
        eventSha256: null,
        liveSubmitAvailable: false,
        liveCancelAvailable: false,
        liveTransferAvailable: false,
      },
      liveControlOpen: false,
      markerSource: {},
      marketIdentity: {
        exchange: "binance",
        interval: "1m",
        marketType: "spot",
        symbol: "BTCUSDT",
      },
    },
    actions: {
      closeManager() {},
      openManager() {},
      clearNotice() {},
      closePalette() {},
      closeSettings() {},
      closeView() {},
    },
  } as unknown as PluginPlatformRuntime;
}

test("retired script records do not appear in the product directory", () => {
  const value = runtime(false);
  const toolbar = renderToStaticMarkup(<PluginPlatformToolbar runtime={value} />);
  assert.equal(toolbar, "");
  assert.equal(
    SETTINGS_CATEGORIES.some((category) => category.key === "plugins"),
    true,
  );

  const manager = renderToStaticMarkup(<PluginSettingsPanel runtime={value} />);
  assert.doesNotMatch(manager, /data-v1-runtime/);
  assert.doesNotMatch(manager, /candlescope\.script-runtime\/1/);
  assert.match(manager, /签名插件市场 · /);
  assert.doesNotMatch(manager, /data-market-startup|兼容层导入快照/);
  assert.doesNotMatch(manager, /data-plugin-install-input/);
  assert.doesNotMatch(manager, /<iframe/);
});

test("an unavailable marketplace explains the cause without showing controls or retired imports", () => {
  for (const reason of ["marketplace-source", "startup"] as const) {
    const value = runtime(false);
    value.view.catalog!.platform.startupIssue = reason;
    const markup = renderToStaticMarkup(<PluginSettingsPanel runtime={value} initialSection="discover" />);
    assert.ok(markup.includes('data-market-startup="' + reason + '"'));
    assert.match(markup, reason === "marketplace-source" ? /来源校验失败/ : /插件中心启动失败/);
    assert.doesNotMatch(markup, /404|兼容层导入快照|data-marketplace-access|data-v1-runtime|data-plugin-install-input/);
  }
});

test("advanced settings retain runtime suppliers and retire compatibility mutations", () => {
  const manager = renderToStaticMarkup(
    <PluginSettingsPanel runtime={runtime(true)} initialSection="advanced" />,
  );
  assert.doesNotMatch(manager, /data-v1-compatibility-preview/);
  assert.doesNotMatch(manager, /data-plugin-install-input/);
  assert.match(manager, /data-runtime-registry-revision="1"/);
  assert.match(manager, /CandleScope 管理的运行环境/);
  assert.match(manager, /temurin-21\.0\.12\.8/);
  assert.match(manager, /自动网络更新已关闭/);
  assert.doesNotMatch(manager, /Apply exact import preview/);
});

test("the install action opens unified package review with a legacy trust profile present", () => {
  const value = runtime(true);
  if (!value.view.catalog) assert.fail("catalog missing");
  value.view.catalog.trustUx = {
    schemaVersion: "candlescope.plugin-trust-ux/1",
    enabled: true,
    localInstallFlow: "itemized-double-confirmation",
    actor: "local-desktop-user",
    profiles: [{
      profileId: "restricted-python-v1",
      runtimeKind: "python-module",
      sandboxMode: "windows-appcontainer",
      sandboxSupported: true,
      trustedLocalOnly: false,
      networkDefault: "denied",
      subprocessDeclared: false,
      limits: { maxProcesses: 1 },
    }],
    highRiskAuthorityIndependent: true,
  };
  const manager = renderToStaticMarkup(<PluginSettingsPanel runtime={value} initialSection="install" />);
  assert.match(manager, /<section class="extension-manager"/);
  assert.match(manager, /accept="\.cspkg,\.json" multiple=""/);
  assert.doesNotMatch(manager, /data-plugin-trust-flow|data-plugin-install-input/);
});

test("Marketplace v2 renders publisher, maintenance, sandbox, and permission assurances separately", () => {
  const value = runtime(true);
  const artifactSha256 = `sha256:${"9".repeat(64)}`;
  value.view.marketplaceCatalog = {
    schemaVersion: "candlescope.marketplace-catalog/2",
    enabled: true,
    rollout: {
      channel: "preview",
      stages: ["internal", "opted-in-local", "preview", "stable"],
    },
    marketplaces: [],
    plugins: [{
      pluginId: "candlescope.aho-corasick",
      publisher: {
        publisherId: "candlescope",
        displayName: "CandleScope Official",
        keyId: `hybrid1:${"e".repeat(64)}`,
        status: "active",
        verificationTier: "official",
      },
      latest: {
        pluginId: "candlescope.aho-corasick",
        version: "0.1.0",
        publisherId: "candlescope",
        artifact: {
          fileName: "aho.cspkg",
          url: "https://plugins.example.invalid/aho.cspkg",
          sha256: artifactSha256,
          size: 4096,
          manifestSha256: `sha256:${"8".repeat(64)}`,
          sbomSha256: `sha256:${"7".repeat(64)}`,
        },
        publishedAt: "2026-08-03T00:00:00Z",
        licenseExpression: "GPL-3.0-only",
        dependencies: [],
        sha256Sums: `${"9".repeat(64)}  aho.cspkg\n`,
        sha256SumsSha256: `sha256:${"6".repeat(64)}`,
        publisherKeyId: `hybrid1:${"e".repeat(64)}`,
        minimumHostVersion: "0.4.0",
        rolloutStage: "preview",
        officialMaintained: true,
        permissions: {
          required: [{ id: "market.bars.read", scope: { maxHistoryBars: 5000 } }],
          optional: [],
        },
        transparency: {
          logIndex: 1,
          leafSha256: `sha256:${"5".repeat(64)}`,
          recordSha256: `sha256:${"4".repeat(64)}`,
        },
        revoked: false,
      },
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
        permissions: {
          required: [{ id: "market.bars.read", scope: { maxHistoryBars: 5000 } }],
          optional: [],
        },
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

  const manager = renderToStaticMarkup(<PluginSettingsPanel runtime={value} initialSection="discover" />);
  assert.match(manager, /data-marketplace-publisher-verified="true"/);
  assert.match(manager, /data-marketplace-official-maintained="true"/);
  assert.match(manager, /data-marketplace-sandbox-available="true"/);
  assert.match(manager, /data-marketplace-permission-scope="true"/);
  assert.match(manager, /发布者：已验证/);
  assert.match(manager, /维护方：CandleScope 官方/);
  assert.match(manager, /权限范围：1 个必需，0 个可选/);
  assert.match(manager, /发布者验证不等于代码安全/);
});

test("default plugin center prioritizes the library and keeps maintenance and installation off the first page", () => {
  const value = runtime(true);
  const manager = renderToStaticMarkup(<PluginSettingsPanel runtime={value} />);
  assert.match(manager, /我的插件/);
  assert.match(manager, /发现插件/);
  assert.match(manager, /高级管理/);
  assert.doesNotMatch(manager, /data-v1-runtime/);
  assert.doesNotMatch(manager, /data-v1-compatibility-preview|data-runtime-registry-revision|data-plugin-install-input/);
});

test("read-only connections hide both install actions while management connections keep them", () => {
  const value = runtime(true);
  if (!value.view.catalog) assert.fail("catalog missing");
  value.view.catalog.plugins = [];
  const writable = renderToStaticMarkup(<PluginSettingsPanel runtime={value} />);
  assert.equal((writable.match(/>安装插件<\/button>/g) ?? []).length, 2);
  value.view.managementAvailable = false;
  const readOnly = renderToStaticMarkup(<PluginSettingsPanel runtime={value} />);
  assert.match(readOnly, /当前连接仅支持查看/);
  assert.doesNotMatch(readOnly, />安装插件<\/button>/);
});

test("twenty installed plugins render a searchable directory without mounting their protected details", () => {
  const value = runtime(true);
  if (!value.view.catalog) assert.fail("catalog missing");
  value.view.catalog.plugins = Array.from({ length: 20 }, (_, index) => ({
    id: `test.extension-${index}`, name: `Extension ${index}`, publisher: "Test publisher", version: "1.0.0",
    state: "disabled", enabled: false, available: false, trustLevel: "local-developer",
    permissions: { activationReady: true, requiredSatisfied: true, requiredPermissionIds: [], permissions: [] },
    contributions: [], runtime: { entrypoints: [] },
  }));
  const manager = renderToStaticMarkup(<PluginSettingsPanel runtime={value} />);
  assert.match(manager, /Extension 19/);
  assert.match(manager, /搜索插件、作者或功能/);
  assert.doesNotMatch(manager, /data-v1-compatibility-preview/);
});


test("historical compatibility contributions never advertise a runtime", () => {
  const value = runtime(false);
  const contributions = value.view.catalog!.compatibility!.contributions;
  const pyne = contributions[0]!;
  pyne.available = false;
  contributions.push({ ...pyne, id: "compat.pine", runtimeId: "pine", title: "Pine Runtime", available: true });
  const html = renderToStaticMarkup(<PluginSettingsPanel runtime={value} />);
  assert.doesNotMatch(html, /Pyne Runtime|Pine Runtime|data-v1-runtime/);
});
