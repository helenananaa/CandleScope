import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';
import * as refreshHelpers from '../src/features/plugins/pluginRefreshRuntime.ts';

// Execute the production hook with controlled hook storage and network promises.
// Effects are started explicitly so each test can schedule the poll/write race.
const source = fs.readFileSync(new URL('../src/features/plugins/usePluginPlatformRuntime.ts', import.meta.url), 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
} }).outputText;
const catalog = revision => ({ platform: { registryRevision: revision }, plugins: [] });
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
function harness(overrides = {}) {
  const slots = [];
  let cursor = 0;
  let effects = [];
  const timers = [];
  const restored = [];
  const api = {
    pluginManagementAvailable: () => false,
    fetchPluginCatalog: async () => catalog(1),
    fetchPluginMarketplaceCatalog: async () => ({ marketplaces: [] }),
    preparePluginMarketplaceRelease: async () => {},
    PluginPlatformApiError: class extends Error {},
    ...overrides,
  };
  const react = {
    useState(initial) {
      const i = cursor++;
      if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial;
      return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; }];
    },
    useRef(initial) {
      const i = cursor++;
      if (!(i in slots)) slots[i] = { current: initial };
      return slots[i];
    },
    useMemo: fn => fn(),
    useCallback: fn => fn,
    useEffect: fn => { effects.push(fn); },
  };
  const imports = {
    react,
    './pluginPlatformApi.js': api,
    './pluginRegistries.js': { buildPluginRegistries: () => ({ commandPalette: [] }) },
    './pluginRefreshRuntime.js': {
      ...refreshHelpers,
      createDeferredAbortableTask: () => ({ start() {}, stop() {} }),
    },
    '../../desktop/backendConnection.js': { useBackendRestored: callback => { restored.push(callback); } },
    '../../i18n/index.js': { t: (key, vars) => vars ? `${key}:${JSON.stringify(vars)}` : key },
  };
  const exports = {};
  vm.runInNewContext(compiled, {
    exports,
    require: name => {
      assert.ok(name in imports, `unmocked module ${name}`);
      return imports[name];
    },
    AbortController, Error, Promise,
    window: {
      setInterval: (fn, delay) => { timers.push({ fn, delay }); return timers.length; },
      clearInterval() {},
    },
  });
  function render() {
    cursor = 0;
    effects = [];
    return exports.usePluginPlatformRuntime({ exchange: 'test', interval: '1m', marketType: 'spot', symbol: 'BTC' });
  }
  return {
    api, render,
    // Runs the newest render's backend-restored callback, as after a sidecar restart.
    backendRestored() { restored.at(-1)(); },
    startPolls() { timers.length = 0; effects.forEach(fn => fn()); return timers; },
  };
}

test('a stale catalog poll cannot overwrite a newer refresh', async () => {
  const h = harness();
  await h.render().actions.refresh();
  const runtime = h.render();
  const polls = h.startPolls();
  const slow = deferred();
  h.api.fetchPluginCatalog = () => slow.promise;
  polls[0].fn();
  h.api.fetchPluginCatalog = async () => catalog(3);
  await runtime.actions.refresh();
  slow.resolve(catalog(2));
  await flush();
  assert.equal(h.render().view.catalog.platform.registryRevision, 3);
});

test('a failed catalog read fails closed and publishes its error', async () => {
  const h = harness({ fetchPluginCatalog: async () => { throw new Error('catalog offline'); } });
  await assert.rejects(h.render().actions.refresh(), /catalog offline/);
  const runtime = h.render();
  assert.equal(runtime.view.catalog, null);
  assert.equal(runtime.view.error, 'catalog offline');
});

test('a marketplace change that worked stays reported as done when the refresh after it fails', async () => {
  const h = harness();
  await h.render().actions.refresh();
  h.api.fetchPluginCatalog = async () => { throw new Error('catalog offline'); };
  await h.render().actions.prepareMarketplaceRelease('acme.plugin', '1.2.0');
  await flush();
  const runtime = h.render();
  assert.equal(runtime.view.notice, 'plugin.notice.marketplacePrepared');
  assert.equal(runtime.view.error, 'catalog offline');
});

test('a marketplace change that failed reports its own error', async () => {
  const h = harness({ preparePluginMarketplaceRelease: async () => { throw new Error('release revoked'); } });
  await h.render().actions.refresh();
  await assert.rejects(h.render().actions.prepareMarketplaceRelease('acme.plugin', '1.2.0'), /release revoked/);
  assert.equal(h.render().view.notice, 'release revoked');
});

test('a restarted local service refreshes the catalog at once', async () => {
  let catalogReads = 0;
  const h = harness({
    fetchPluginCatalog: async () => { catalogReads++; return catalog(1); },
  });
  h.render();
  assert.equal(catalogReads, 0);
  h.backendRestored();
  await flush();
  assert.equal(catalogReads, 1);
  assert.equal(h.render().view.catalog.platform.registryRevision, 1);
});
