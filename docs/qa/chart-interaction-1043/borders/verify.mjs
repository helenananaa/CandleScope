// Offline checks, Node.js 24. The timeline arrays use tenths of a millisecond.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const json = file => JSON.parse(readFileSync(new URL(file, import.meta.url), 'utf8'));
const rows = readFileSync(new URL('./runs.ndjson', import.meta.url), 'utf8').trim().split(/\r?\n/).map(JSON.parse);
const sum = (xs, fn = x => x) => xs.reduce((a, x) => a + fn(x), 0);
const round = x => +x.toFixed(3);
const sorted = xs => xs.toSorted((a, b) => a - b);
const median = xs => {
  const v = sorted(xs);
  return v.length ? round((v[(v.length - 1) >> 1] + v[v.length >> 1]) / 2) : null;
};
const q = (xs, p) => sorted(xs)[Math.ceil(xs.length * p) - 1];
const group = scenario => rows.filter(r => r.tag.split('_')[0] === scenario);
const tag = r => r.tag.split('_')[1];
const pair = r => Number(r.tag.split('_')[2]);
const p99 = r => q(r.frames, .99) / 10;
const costs = r => r.trace.score.raster[1] / r.moves;
const measure = (name, data) => {
  const med = fn => median(data.map(fn));
  const frames = data.flatMap(r => r.frames);
  return {
    name, runs: data.length, moves: sum(data, r => r.moves), frames: frames.length,
    before: med(r => r.atStart), cpu: med(r => r.cpu), hz: med(r => r.actual),
    thread: med(r => r.thread), raster: data.every(r => r.trace) ? med(costs) : null,
    p95: med(r => q(r.frames, .95) / 10), p99: med(p99), max: Math.max(...frames) / 10,
    over33: frames.filter(t => t > 10000 / 30).length, over50: frames.filter(t => t > 500).length,
    klines: sum(data, r => Object.entries(r.ws).reduce((s, [k, v]) => /^(1|5|15|30)m$/.test(k) ? s + v : s, 0)),
  };
};
const scenarios = Array.from(new Set(rows.map(r => r.tag.split('_')[0])));
assert.equal(new Set(rows.map(r => r.tag)).size, rows.length);
assert.deepEqual(Object.fromEntries(scenarios.map(k => [k, group(k).length])), {
  single: 16, bare: 24, heavy: 8, quadMain: 8, quadSub: 8, quietMain: 24, quietSub: 24,
  linkedMain: 6, linkedSub: 6, linkedPacedMain: 4, linkedPacedSub: 4,
  sampleMain: 6, sampleSub: 6, profile: 6, sixtySingle: 12, sixtyMain: 12, sixtySub: 12,
});
for (const r of rows) {
  assert.ok(r.visible && r.focus && r.connected && !r.exceptions, r.tag);
  assert.equal(r.moves, r.steps);
  assert.ok(r.atStart <= r.gate && r.wait >= 1, r.tag);
  assert.ok(r.frames.length > 0 && r.first >= 0 && r.thread > 0 && r.actual > 0);
  assert.equal(r.moves, r.links ? 176 : 256);
  assert.equal(r.target, r.tag.startsWith('linkedPaced') ? 40 : r.tag.startsWith('sixty') ? 60 : 120);
  assert.equal(r.pane, r.tag.includes('Sub_') ? 1 : 0);
  assert.equal(r.charts, /^(single|bare|heavy|profile|sixtySingle)_/.test(r.tag) ? 1 : 4);
  assert.equal(!!r.trace, !/^(bare|quiet|linked|sixty)/.test(r.tag));
  assert.equal(!!r.links, r.tag.startsWith('linked'));
  assert.equal(r.charts, r.px.length);
  assert.equal(r.canvas.length, 6 * r.charts);
  assert.deepEqual(r.size, [1702, 1009, 1.5]);
  for (const [w, h, read] of r.canvas) assert.ok(w > 200 && h > 45 && !read);
  for (const [drawing, macd, rsi] of r.px) assert.ok(drawing > 35 && macd > 40 && rsi > 40);
  assert.ok(r.labels.every(n => n === 3));
  assert.ok(r.frames.every(t => Number.isSafeInteger(t) && t > 0));
  assert.ok(r.first + sum(r.frames) / 10 <= r.ms + 0.1);
  if (r.trace) {
    const tr = r.trace;
    assert.ok(!tr.lost && tr.score.raster[1] > 0 && tr.score.raster[1] <= tr.score.graphics[1]);
    assert.equal(tr.dispatch.moves, r.moves);
    assert.equal(tr.peaks[0].gap, Math.max(...r.frames) / 10);
    for (const peak of tr.peaks) {
      assert.equal(peak.gap, r.frames[peak.index - 1] / 10);
      assert.equal(peak.start, round(r.first + sum(r.frames.slice(0, peak.index - 1)) / 10));
    }
    if (r.tag.startsWith('heavy_')) {
      assert.ok(tr.work[0] === 40 && tr.work[1] > 0 && !tr.work[4]);
      assert.deepEqual(tr.pressure.long.map(a => a[1]), r.frames.filter(t => t > 500).map(t => t / 10));
    }
  }
}
const scores = [], wins = [];
for (const scenario of scenarios) {
  const data = group(scenario);
  const pre = data.filter(r => tag(r) === 'pre');
  const rev = data.filter(r => tag(r) === 'rev');
  assert.deepEqual(pre.map(pair), rev.map(pair), scenario);
  assert.deepEqual(pre.map(pair), Array.from({ length: pre.length }, (_, i) => i + 1));
  for (const [i, r] of data.entries()) {
    const expected = pair(r) % 2 === 1 ? ['pre', 'rev'] : ['rev', 'pre'];
    assert.equal(tag(r), expected[i % 2], r.tag);
  }
  for (const [i, b] of rev.entries()) {
    const a = pre[i];
    assert.ok(a.entry !== b.entry && a.target === b.target && a.moves === b.moves);
    assert.ok(a.pane === b.pane && a.charts === b.charts && !!a.trace === !!b.trace);
  }
  for (const [v, set] of [['pre', pre], ['rev', rev]]) scores.push(measure(scenario + '_' + v, set));
  const improved = fn => rev.filter((r, i) => fn(r) < fn(pre[i])).length;
  wins.push({ scenario, pairs: pre.length, p99: improved(p99),
    raster: data.every(r => r.trace) ? improved(costs) : null, thread: improved(r => r.thread),
    hz: improved(r => -r.actual), peak: improved(r => Math.max(...r.frames)) });
}
console.table(scores);
console.table(wins);
console.table(['pre', 'rev'].map(v => measure('idle15_' + v, group('bare').filter(r => pair(r) <= 4 && tag(r) === v))));
console.log('Total', measure('all scenarios', rows));

const slots = [60, 300, 900, 1800];
const labels = slots.map(s => [s, true, 9, 0]);
const checkCounters = (c, dates, cursors) => {
  assert.deepEqual(c, {
    crosshairPublishes: cursors,
    crosshairTargetAttempts: cursors * 3, crosshairTargetDeliveries: cursors * 3, crosshairTargetFailures: 0,
    dateRangePublishes: dates, timeAnchorPublishes: 0,
    viewportTargetAttempts: dates * 3, viewportTargetDeliveries: dates * 3, viewportTargetFailures: 0,
  });
};

const linked = rows.filter(r => r.links);
const ranges = [];
for (const r of linked) {
  const l = r.links;
  assert.ok(l.complete && !l.issue && l.focus && l.visibility === 'visible');
  assert.deepEqual(l.periods, ['1m', '5m', '15m', '30m']);
  assert.deepEqual(l.indicators, [5, 5, 5, 5]);
  assert.deepEqual(l.drawings, [8, 8, 8, 8]);
  assert.equal(l.observed, r.moves);
  assert.equal(l.active, 0);
  assert.deepEqual(l.sources, [0]);
  assert.deepEqual(l.check, labels);
  assert.equal(l.range.length, l.all);
  assert.ok(l.all > 0 && l.cursors > 0);
  checkCounters(l.counters, l.all, l.cursors);
  assert.deepEqual(l.finalDiff, [0, 0, 0, 0]);
  let last = 0;
  for (const [move, at, time, source, error, ...lags] of l.range) {
    assert.ok(move >= last && move <= r.moves && at >= 0 && time >= 0);
    assert.equal(source, 0);
    assert.equal(error, 0);
    assert.equal(lags.length, 3);
    assert.ok(lags.every(x => x === null || x >= 0));
    last = move;
    ranges.push({ row: r, move, lags });
  }
}
const latencies = [];
for (const scenario of scenarios.filter(k => k.startsWith('linked'))) {
  for (const v of ['pre', 'rev']) {
    const data = ranges.filter(p => tag(p.row) === v && p.row.tag.startsWith(scenario + '_'));
    const complete = data.filter(p => p.lags.every(Number.isFinite));
    const lag = complete.map(p => Math.max(...p.lags));
    latencies.push({ scenario, version: v, sent: data.length, matched: complete.length,
      missing: sum(data, p => p.lags.filter(x => x == null).length),
      median: median(lag), p95: q(lag, .95), p99: q(lag, .99), max: Math.max(...lag) });
  }
}
assert.equal(ranges.length, 3320);
assert.equal(sum(linked, r => r.links.cursors), 3584);
assert.ok(ranges.every(p => p.lags.every(Number.isFinite)));
console.table(latencies);
console.log('Link observations', {
  runs: linked.length, dates: ranges.length, cursors: sum(linked, r => r.links.cursors),
  unmatched: sum(ranges, p => p.lags.filter(x => x === null).length),
  labelChecks: linked.length * 4 * (4 + 9),
});

const additional = json('./additional.json');
const { pixels, zoom, styles, profiles, incidents, backfill } = additional;
assert.deepEqual(pixels.map(x => x.dpr), [1, 1.25, 1.5, 2, 2.5, 1, 1.25, 1.5, 2, 2.5]);
for (const [i, row] of pixels.entries()) {
  assert.equal(row.variant, i < 5 ? 'development' : 'production');
  assert.equal(row.series.length, 19);
  assert.equal(row.passed, row.series.length * 8);
  assert.equal(sum(row.byStyle), row.merged);
  assert.ok(row.byStyle.every(n => n > 0 && n <= row.series.length));
  assert.equal(row.byStyle[3], row.series.filter(([, a, b]) => a > b).length);
  for (const [spacing, a, b] of row.series) {
    assert.ok(b > 0 && a >= b && (a - b) % 3 === 0);
    if (row.dpr === 1.5 && spacing === 1.13098) assert.equal(a, b);
    if (row.dpr === 1.5 && spacing === 2.46154) assert.ok(a > b);
  }
}
console.log('Pixel comparisons', sum(pixels, r => r.passed), 'fewer fills', sum(pixels, r => r.merged));

assert.deepEqual(zoom.map(r => r.version), ['pre', 'rev']);
for (const z of zoom) {
  assert.ok(!z.issue && !z.exceptions && z.focus && z.cleared);
  assert.deepEqual(z.initial, ['1m', '5m', '15m', '30m'].map(k => [k, 5, 8, 'connected', 'live']));
  assert.deepEqual(z.steps.map(s => s.delta), [-105, -105, -105, 105, 105, 105, 0]);
  checkCounters(z.counters, z.dates, z.cursors);
  let span = 480;
  for (const s of z.steps) {
    assert.deepEqual(s.check, labels);
    assert.deepEqual(s.error, [0, 0, 0, 0]);
    assert.equal(Math.sign(s.spans[0] - span), Math.sign(s.delta));
    span = s.spans[0];
  }
}
assert.deepEqual(styles.map(r => r.version), ['pre', 'rev']);
for (const s of styles) {
  assert.equal(s.exceptions, 0);
  assert.deepEqual(s.results.map(p => p.type),
    ['candlestick', 'hollow-candlestick', 'line', 'candlestick', 'candlestick']);
  for (const p of s.results) {
    assert.equal(p.type, p.actual);
    assert.equal(p.api, p.type === 'line' ? 'Line' : 'Candlestick');
    assert.ok(p.ok && p.focus && p.n > 500 && p.draw === 8 && p.labels === 5 && p.paneCount === 3);
    assert.ok(p.px.every(v => v > 40));
    if (p.api === 'Candlestick') assert.equal(p.border, true);
    if (p.type === 'hollow-candlestick') assert.ok(p.empty > 0);
    if (p.custom) assert.deepEqual([p.up, p.down], ['#2986E9', '#D16283']);
  }
  assert.equal(s.results[0].up, s.results.at(-1).up);
  assert.equal(s.results[0].down, s.results.at(-1).down);
}
console.log('Zoom and style checks', sum(zoom, z => z.steps.length), sum(styles, s => s.results.length));

const traced = rows.filter(r => r.trace);
assert.equal(traced.length, 58);
assert.equal(sum(rows, r => r.moves), 46016);
assert.equal(sum(rows, r => r.frames.length), 51780);
assert.ok(rows.every(r => r.ws['1m'] > 0));
assert.equal(profiles.length, 18);
for (const { tag, samples, batches } of profiles) {
  const r = traced.find(r => r.tag === tag);
  assert.ok(samples > 0 && /^(profile|sample)/.test(tag));
  for (const b of batches) {
    assert.ok(r.trace.batches.some(a => a[0] === b[0] && a[1] === b[1] && a[2] === 55));
  }
}
for (const { tag, timeline } of incidents) {
  const r = traced.find(r => r.tag === tag);
  assert.ok(timeline.length > 0);
  const [peak] = r.trace.peaks;
  assert.ok(peak.gap === Math.max(...r.frames) / 10);
  for (const [start, ms] of timeline) assert.ok(start < peak.gap && start + ms > 0);
  console.log(tag, 'gap', peak.gap, 'main', peak.main, 'raster', peak.raster, 'GC', peak.gc);
}
const count55 = data => {
  const events = data.flatMap(r => r.trace.batches);
  const recent = events.filter(x => x[3] !== null);
  return { events: events.length, median: median(events.map(a => a[1])),
    max: Math.max(...events.map(a => a[1])), within1ms: recent.filter(x => x[3] <= 1).length,
    within30ms: recent.filter(x => x[3] <= 30).length };
};
console.log('Microtask groups of size 55', count55(traced));
assert.ok(backfill.overlap.length <= backfill.total);
for (const [tag, at, max] of backfill.overlap) {
  const r = rows.find(r => r.tag === tag);
  assert.ok(at >= 0 && at <= r.ms + 1);
  assert.equal(max, Math.max(...r.frames) / 10);
}
console.log('Backfill warnings', backfill);

const { ownership, sharing } = additional;
for (const sample of [ownership, sharing]) {
  assert.equal(sample.exceptions, 0);
  assert.ok(sample.gate <= 18 && sample.press.length === 6);
  for (const [period, indicators, drawings, size, status, ws, focus] of [sample.initial, sample.last]) {
    assert.ok(period === '1m' && indicators === 5 && drawings === 8 && size >= 1500);
    assert.ok(status === 'connected' && ws === 'live' && focus);
  }
}
const copyDurations = [];
for (const items of Object.values(Object.groupBy(ownership.rows, row => row[0]))) {
  const lines = items[0][3];
  assert.ok((lines === 1 && items.length === 3) || (lines === 3 && items.length === 2));
  for (const [, , ms, count, points, series, frozen, arrayFrozen, projected, shared] of items) {
    assert.ok(count === lines && series === lines && points === projected && frozen && arrayFrozen && ms >= 0);
    assert.equal(shared, lines === 1 ? 1 : 0);
  }
  if (lines === 3) copyDurations.push(round(sum(items, x => x[2])));
}
assert.equal(sharing.samples.length, 20);
for (const [, lines, comparisons] of sharing.details) {
  assert.equal(comparisons.length, lines);
  for (const [left, right, sameArray, pointsEqual, jsonEqual, fieldsA, fieldsB, sameTitle] of comparisons) {
    assert.ok(left === right && pointsEqual && jsonEqual && fieldsA === 2 && fieldsB === 2 && sameTitle);
    assert.equal(sameArray, lines === 1);
  }
}
for (const [, a, b] of sharing.samples) {
  for (const [compare, clone, freeze, total] of [a, b]) assert.equal(round(compare + clone + freeze), total);
}
console.log('Two three-line results', { observedCloneMs: median(copyDurations),
  fixedBaseline: median(sharing.samples.map(x => x[1][3])),
  fixedShared: median(sharing.samples.map(x => x[2][3])),
  faster: sharing.samples.filter(([, a, b]) => a[3] > b[3]).length });

const fixed = readFileSync(new URL('./fixed.ndjson', import.meta.url), 'utf8').trim().split(/\r?\n/).map(JSON.parse);
const steady = [];
assert.equal(fixed.length, 120);
for (const [width, span] of [[486, 480], [544, 480], [544, 160]]) {
  for (const action of ['drag', 'paneDrag']) {
    const both = fixed.filter(x => x.width === width && x.span === span && x.action === action);
    const sides = ['before', 'after'].map(version => both.filter(x => x.version === version));
    const [a, b] = sides;
    assert.equal(a.length, 10);
    assert.equal(a.length, b.length);
    for (const [i, row] of a.entries()) {
      const next = b[i];
      assert.ok(row.pair === next.pair && row.pair === i + 1);
      for (const key of ['range', 'indicatorValues', 'sourceTime', 'width', 'barSpacing', 'priceTags']) {
        assert.deepEqual(row[key], next[key], key);
      }
      for (const r of [row, next]) {
        assert.ok(r.idleCpuPct <= 16 && r.count === 4 && r.dpr === 1.5);
        assert.ok(r.linked.events === 174 && r.linked.published === r.linked.completed);
        assert.equal(r.targetCalls, 3 * r.linked.completed);
        assert.ok(r.indicatorValues.length === 4 && r.frames > 0);
      }
    }
    for (const set of sides) {
      const med = key => median(set.map(r => r[key]));
      steady.push({ width, span, action, version: set[0].version, pairs: set.length,
        cpu: med('cpuPct'), hz: med('actualHz'), thread: med('threadMs'), p99: med('frameP99'),
        linkedP99: median(set.map(r => r.linked.p99)), max: Math.max(...set.map(r => r.frameMax)),
        completed: sum(set, r => r.linked.completed) });
    }
  }
}
console.table(steady);

assert.equal(rows.filter(r => r.bars[0] < 1500).length, 13);
const comparable = [];
for (const scenario of ['bare', 'quietMain', 'quietSub', 'sixtySingle', 'sixtyMain', 'sixtySub']) {
  const data = group(scenario);
  const same = data.filter(r =>
    data.filter(v => pair(v) === pair(r)).every(y => y.bars.every(count => count >= 1500)));
  for (const v of ['pre', 'rev']) comparable.push(measure(scenario + '_' + v, same.filter(r => tag(r) === v)));
}
console.table(comparable);
const profileBatches = profiles.flatMap(r => r.batches);
assert.equal(profileBatches.length, 47);
const totalWeight = sum(profileBatches, x => x[2]);
for (const key of ['indicatorResultManager.ts#119', 'indicatorResultManager.ts#34', 'indicatorResultCacheStore.ts#117']) {
  const weight = sum(profileBatches, x => x[3].find(([where]) => where.endsWith(key))?.[1] || 0);
  const first = profileBatches.filter(x => x[3][0]?.[0].endsWith(key)).length;
  console.log(key, 'weight', round(weight * 100 / totalWeight), 'first', first);
}

const warm = readFileSync(new URL('./warm.ndjson', import.meta.url), 'utf8').trim().split(/\r?\n/).map(JSON.parse);
assert.equal(warm.length, 80);
assert.equal(new Set(warm.map(r => r.nav)).size, 1);
assert.equal(new Set(warm.map(r => r.entry)).size, 1);
const warmScores = [];
for (const stem of ['warmMain', 'warmSub', 'loadedMain', 'loadedSub', 'warmSingle']) {
  for (const v of ['pre', 'rev']) {
    const data = warm.filter(r => r.tag.startsWith(stem + '_' + v + '_'));
    assert.deepEqual(data.map(pair), [1, 2, 3, 4, 5, 6, 7, 8]);
    warmScores.push(measure(stem + '_' + v, data));
    for (const r of data) {
      assert.ok(r.connected && r.focus && r.visible && !r.exceptions && r.atStart <= 16);
      assert.equal(r.moves, 176);
      assert.equal(r.target, 60);
      assert.deepEqual(r.size, [1702, 1009, 1.5]);
      assert.ok(r.frames.length && r.frames.every(x => Number.isSafeInteger(x) && x > 0));
      assert.ok(r.tally[Number(v === 'rev')] > 30 && r.tally[Number(v === 'pre')] === 0);
      assert.equal(r.pane, stem.endsWith('Sub') ? 1 : 0);
      for (const observed of r.live) {
        assert.equal(observed.length, stem === 'warmSingle' ? 1 : 4);
        for (const [period, n, studies, drawings, conn, ws, spacing] of observed) {
          assert.ok(period.endsWith('m') && n >= 500 && studies === 5 && drawings === 8 && spacing > 0);
          assert.ok(conn === 'connected' && ws === 'live');
        }
        if (stem.startsWith('loaded')) assert.ok(observed[0][1] >= 1500);
        if (stem === 'warmMain' || stem === 'warmSub') assert.ok(observed[0][1] < 600);
      }
      if (r.charts === 1) {
        assert.ok(r.liveSingle.complete && !r.liveSingle.issue && r.liveSingle.observed === r.moves);
      } else {
        const l = r.follow;
        assert.ok(l.complete && l.focus && !l.issue && l.visibility === 'visible');
        assert.equal(l.observed, r.moves);
        assert.equal(l.matched, l.total);
        assert.equal(l.worst, 0);
        assert.equal(l.total, l.all);
        assert.deepEqual(l.finalDiff, [0, 0, 0, 0]);
        assert.deepEqual(l.check, labels);
        checkCounters(l.counters, l.all, l.cursors);
      }
    }
  }
}
console.table(warmScores);
console.log('One-page comparison', {
  moves: sum(warm, r => r.moves), frames: sum(warm, r => r.frames.length),
  dates: sum(warm, r => r.follow?.total || 0), cursors: sum(warm, r => r.follow?.cursors || 0),
});

function updateTiming(data, offsets) {
  const bins = ['before', 'early', 'middle', 'late'];
  const at = delta => delta == null ? 0 : delta < 400 ? 1 : delta < 1000 ? 2 : 3;
  const results = bins.map(bin => ({ bin, frames: 0, ms: 0, long: 0, over50: 0, batches: 0, gaps: [] }));
  const peaks = [];
  for (const r of data) {
    const updates = offsets[r.tag];
    const delay = timestamp => {
      const message = updates.findLast(([, time]) => time <= timestamp);
      return message ? Math.round((timestamp - message[1]) * 100) / 100 : null;
    };
    for (const batch of r.trace?.batches || []) results[at(delay(batch[0]))].batches++;
    let start = Math.round(r.first * 10);
    for (const gap of r.frames) {
      const lag = delay(start / 10);
      const row = results[at(lag)];
      row.frames++;
      row.ms += gap / 10;
      row.gaps.push(gap);
      if (gap > 10000 / 30) row.long++;
      if (gap > 500) {
        row.over50++;
        peaks.push([r.tag, gap / 10, lag]);
      }
      start += gap;
    }
  }
  return {
    results: results.map(({ gaps, ...row }) => ({
      ...row, ms: +row.ms.toFixed(1),
      over33Pct: +(100 * row.long / row.frames).toFixed(3),
      p99: gaps.toSorted((a, b) => a - b)[Math.ceil(gaps.length * 0.99) - 1] / 10,
    })), peaks,
  };
}
const stamps = readFileSync(new URL('./updates.ndjson', import.meta.url), 'utf8').trim().split(/\r?\n/).map(JSON.parse);
const offsets = Object.fromEntries(stamps);
assert.equal(stamps.length, rows.length + warm.length);
for (const r of [...rows, ...warm]) {
  const received = offsets[r.tag];
  assert.equal(received.length, sum(Object.keys(r.ws).filter(k => /^\d+m$/.test(k)), k => r.ws[k]));
  let last = 0;
  for (const [interval, timestamp] of received) {
    assert.ok(r.ws[interval] && timestamp >= last && timestamp <= r.ms + 0.01);
    last = timestamp;
  }
}
for (const [name, collection] of [
  ['First session excluding artificial pressure', rows.filter(r => !r.tag.startsWith('heavy_'))],
  ['First session, four charts', rows.filter(r => r.charts === 4)],
  ['Same page, four charts', warm.filter(r => r.charts === 4)],
]) {
  const { results, peaks } = updateTiming(collection, offsets);
  console.log(name, peaks);
  console.table(results);
}
