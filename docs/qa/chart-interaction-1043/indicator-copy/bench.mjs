// Run from frontend with Node 24. Both bundles use the same compiler and dependencies.
// The baseline commit must be available in the local git repository.
import { createRequire } from 'node:module';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { execFileSync } from 'node:child_process';
import assert from 'node:assert/strict';
import os from 'node:os';
import { setTimeout as delay } from 'node:timers/promises';

const maxBackground = Number(process.env.CS_INDICATOR_MAX_CPU || "16");
if (!Number.isFinite(maxBackground) || maxBackground <= 0 || maxBackground > 100) {
  throw new RangeError("Expected a CPU threshold in (0, 100]");
}
const esbuild = createRequire(resolve('package.json'))('esbuild');
const reference = '6fe4743c83d6b55d11eb7ea5248de61719059146';
const entry = `
import { IndicatorResultManager } from './src/features/indicators/indicatorResultManager.ts';
import { buildIndicatorCacheContext, resetIndicatorResultCache } from './src/features/indicators/indicatorResultCacheStore.ts';
import { normalizeParsedIndicatorPayload } from './src/features/indicators/indicatorPayloadRuntime.ts';
import { parseIndicatorPayloadEnvelope } from './src/features/indicators/indicatorContracts.ts';
import { SharedMarketCache } from './src/features/market-data/manager/sharedMarketCache.ts';
import { registerSharedMarketCache } from './src/features/cache-gc/sharedMarketCacheOwner.ts';

export function create() {
  const cache = new SharedMarketCache(), manager = new IndicatorResultManager();
  const contexts = ['1m','5m','15m','30m'].map(interval => {
    const series = { exchange: 'binance', marketType: 'spot', symbol: 'BTCUSDT', interval };
    const token = cache.beginRead(series);
    cache.admitResponse(token, { data: [{ time: 60, open: 10, high: 20, low: 5, close: 12, volume: 1, is_closed: true }], endpoint: 'history' });
    token.release();
    return buildIndicatorCacheContext(series);
  });
  const release = registerSharedMarketCache(cache);
  return {
    parse: parseIndicatorPayloadEnvelope,
    execute(jobs) {
      let published = 0, stored = 0;
      const entries = [];
      for (const { input, indicator, slot } of jobs) {
        const a = performance.now();
        const result = manager.publishCompute(null, input, 'live-builtin');
        const b = performance.now();
        const normalized = normalizeParsedIndicatorPayload(result, indicator.id);
        const entry = manager.snapshot(indicator, contexts[slot], normalized);
        const c = performance.now();
        published += b - a;
        stored += c - b;
        entries.push([result,entry]);
      }
      return { published, stored, entries };
    },
    close() { manager.dispose(); resetIndicatorResultCache(); release(); },
  };
}
`;
const work = mkdtempSync(join(tmpdir(), 'cs-indicator-results-'));
async function bundle(version) {
  const outfile = join(work, version + '.mjs');
  // The baseline manager has no third parameter. It always clones the full
  // envelope, exactly as it does for the ordinary publication route.
  const plugins = version === 'pre' ? [{
    name: 'baseline',
    setup(build) {
      build.onLoad({ filter: /[\\/]indicators[\\/]indicator(ResultManager|ResultCacheStore|DataManager)\.ts$/ }, args => {
        const contents = execFileSync('git', ['show', reference + ':frontend/src/features/indicators/' + args.path.split(/[\\/]/).at(-1)], { encoding: 'utf8' });
        return { contents, loader: 'ts' };
      });
    },
  }] : [];
  await esbuild.build({
    stdin: { contents: entry, loader: 'ts', resolveDir: process.cwd() }, outfile,
    format: 'esm', platform: 'node', bundle: true, minify: true, target: 'node22',
    define: { 'import.meta.env': '{}', 'process.env.NODE_ENV': '"production"' }, plugins,
  });
  return (await import(pathToFileURL(outfile))).create();
}
function payload(name, count, minutes, parse) {
  const length = name === 'BOLL' || name === 'MACD' ? 3 : 1;
  const lines = Array.from({ length }, (_, i) => {
    const data = Array.from({ length: count - 20 - i }, (_, j) =>
      ({ time: 1700000000 + j * minutes * 60, value: Math.sin((j + i) / 13) }));
    const colorData = name === 'MACD' && i === 2
      ? data.map(p => ({ time: p.time, color: p.value > 0 ? '#12ab34' : '#ef3456' })) : undefined;
    return { name: name + i, type: colorData ? 'histogram' : 'line', data, colorData };
  });
  const series = lines.map(l => ({ id: l.name, localId: l.name, type: l.type, data: l.data,
    style: { title: l.name, colorData: l.colorData } }));
  const result = parse({ ok: true, lines, series });
  if (length === 1) {
    // Incremental EMA, MA and RSI already share their two representations.
    result.series[0].data = result.lines[0].data;
    result.lines[0].data.forEach(Object.freeze);
  }
  return result;
}
const cpu = () => os.cpus().reduce((a, c) => {
  a.idle += c.times.idle;
  a.total += Object.values(c.times).reduce((s,v) => s+v,0);
  return a;
}, { idle:0,total:0 });
const usage = (a,b) => +(100 * (1 - (b.idle - a.idle) / (b.total - a.total))).toFixed(1);
const rounded = x => +x.toFixed(4);
async function main() {
  const engines = { pre:await bundle('pre'), rev:await bundle('rev') };
  // Use equivalent parsed outputs across both versions. This measures
  // publication, normalization and cache writes, excluding HTTP and parsing.
  const jobs = [1,5,15,30].flatMap((minutes,slot) =>
    ['EMA','MA','BOLL','MACD','RSI'].map(name => {
      const input = payload(name, slot ? 501 : 1501, minutes, engines.pre.parse);
      return { slot, indicator:{ id:name + slot,engineName:name,params:{} },input };
    }));
  const scenarios = { remote:jobs.slice(2,4), all:jobs };
  for (const [key,group] of Object.entries(scenarios)) {
    const baseline = engines.pre.execute(group), optimized = engines.rev.execute(group);
    for (let i=0;i<group.length;i++) {
      const [a, aa] = baseline.entries[i], [b, bb] = optimized.entries[i];
      assert.ok(aa && bb);
      assert.deepEqual(a,b);
      assert.deepEqual(aa.normalized,bb.normalized);
      assert.deepEqual(aa.coverage,bb.coverage);
      assert.ok(Object.isFrozen(b.series[0].data[0]));
      assert.notEqual(b.series[0].data,group[i].input.series[0].data);
      assert.equal(b.series[0].data,b.lines[0].data);
      assert.equal(bb.normalized.lines[0].data,b.series[0].data);
    }
    const results = [];
    for (let pair=-4;pair<=20;pair++) {
      const order = pair % 2 ? ['pre','rev'] : ['rev','pre'];
      const batch = { pair, gate: maxBackground };
      if (pair>0) {
        const started = performance.now();
        do {
          const before = cpu();
          await delay(1000);
          batch.idle = usage(before, cpu());
          if (performance.now() - started > 600_000) throw Error("No low CPU interval within ten minutes");
        } while (batch.idle > maxBackground);
      }
      for (const v of order) {
        let publish=0,store=0;
        const loops=key==='remote'?6:3;
        for (let n=0;n<loops;n++) {
          const result=engines[v].execute(group);
          publish+=result.published;
          store+=result.stored;
        }
        batch[v]=[publish/loops,store/loops,(publish+store)/loops].map(rounded);
      }
      if (pair>0) results.push(batch);
    }
    console.log(JSON.stringify({key,results}));
  }
  engines.pre.close();
  engines.rev.close();
}
try { await main(); } finally { rmSync(work,{ recursive:true,force:true,maxRetries:3 }); }
