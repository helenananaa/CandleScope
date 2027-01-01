// Offline numerical and interaction checks. Requires Node.js 24.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = name => readFileSync(new URL(name, import.meta.url), 'utf8').trim();
const lines = name => read(name).split(/\r?\n/).map(JSON.parse);
const rows = lines('runs.ndjson');
const details = JSON.parse(read('checks.json'));
const total = (a, f = x => x) => a.reduce((s, x) => s + f(x), 0);
const round = x => +x.toFixed(3);
const sort = a => a.toSorted((x, y) => x - y);
const quantile = (a, p) => sort(a)[Math.ceil(a.length * p) - 1];
const median = a => {
  const sorted = sort(a);
  return a.length ? round((sorted[(a.length - 1) >> 1] + sorted[a.length >> 1]) / 2) : null;
};
const tag = r => r.tag.split('_')[0];
const version = r => r.tag.split('_')[1];
const pair = r => Number(r.tag.split('_')[2]);
const p99 = r => quantile(r.frames, .99) / 10;
const sections = Object.groupBy(rows, tag);
const resultRows = [];
const comparisons = [];
const overhead = [];
const expected = {
  ambientMain: 4,
  ambientSub: 4,
  busyTraceMain: 2,
  busyTraceSub: 2,
  warmMain: 10,
  warmSub: 10,
  warmFastMain: 8,
  warmFastSub: 8,
  warmBurstMain: 6,
  warmBurstSub: 6,
  warmSingle: 6,
  liveMain: 12,
  liveSub: 12,
  fastMain: 10,
  fastSub: 10,
  burstMain: 12,
  burstSub: 12,
  sampleMain: 4,
  sampleSub: 4,
  checkMain: 3,
  checkSub: 3,
  checkFastMain: 2,
  checkFastSub: 2,
  liveSingle: 6,
  streamTraceMain: 4,
  streamTraceSub: 4,
  steadyMain: 10,
  repeatMain: 8,
  freshSingle: 4,
  alignedMain: 8,
  alignedSub: 8
};

function measure(name, data) {
  const frames = data.flatMap(r => r.frames);
  const med = f => median(data.map(f));
  return {
    name, n: data.length, moves: total(data, r => r.moves), frames: frames.length,
    start: med(r => r.atStart), cpu: med(r => r.cpu), hz: med(r => r.actual), thread: med(r => r.thread),
    p95: med(r => quantile(r.frames, .95) / 10), p99: med(p99), max: Math.max(...frames) / 10,
    over33: frames.filter(x => x > 10000 / 30).length, over50: frames.filter(x => x > 500).length,
    input99: med(r => r.input[0]),
    deliveredHz: med(r => r.moves * 1000 / r.ms),
    depth: data.every(r => r.issued) ? med(r => r.issued[1]) : null,
    ack99: data.every(r => r.issued) ? med(r => r.issued[2]) : null,
    follow99: data.every(r => r.links) ? med(r => quantile(r.links.lag.filter(Number.isFinite), .99) / 10) : null,
  };
}

function work(name, data) {
  const events = data.flatMap(r => r.owned?.events ?? []);
  const writes = data.flatMap(r => r.owned?.snap ?? []);
  const three = events.filter(e => e[3] >= 3);
  const batches = data.flatMap(r => r.trace?.batches ?? []);
  const scaled = a => a.length ? round(2 * total(a, e => e[1]) / a.length) : null;
  return {
    name, events: events.length, writes: writes.length, publish20: scaled(events), store20: scaled(writes),
    total20: events.length ? round(2 * (total(events, e => e[1]) + total(writes, e => e[1])) / events.length) : null,
    threeLine: three.length ? round(total(three, e => e[1]) / (10 * three.length)) : null,
    groups55: batches.length, microMs: median(batches.map(b => b[1])),
    gcPerSecond: data.every(r => r.trace) ? median(data.map(r => r.trace.slices.gc * 1000 / r.ms)) : null,
  };
}

const labelCheck = [60, 300, 900, 1800].map(slot => [slot, true, 9, 0]);
function delivery(l, origin = 0) {
  assert.ok(l.complete && l.focus && !l.issue && l.visibility === 'visible');
  assert.deepEqual(l.periods, ['1m', '5m', '15m', '30m']);
  assert.deepEqual(l.indicators, [5, 5, 5, 5]);
  assert.equal(l.active, origin);
  assert.deepEqual(l.finalDiff, [0, 0, 0, 0]);
  assert.deepEqual(l.sources, [origin]);
  assert.deepEqual(l.check, labelCheck);
  counters(l);
}

function counters(l) {
  assert.ok(l.all > 0 && l.cursors > 0);
  assert.deepEqual(l.counters, {
    crosshairPublishes: l.cursors, crosshairTargetAttempts: 3 * l.cursors,
    crosshairTargetDeliveries: 3 * l.cursors, crosshairTargetFailures: 0,
    dateRangePublishes: l.all, timeAnchorPublishes: 0,
    viewportTargetAttempts: 3 * l.all, viewportTargetDeliveries: 3 * l.all, viewportTargetFailures: 0,
  });
}

function checkRecord(r) {
  assert.ok(r.frames.length > 0 && r.frames.every(x => Number.isSafeInteger(x) && x > 0));
  assert.ok(r.atStart <= r.gate && r.wait >= 1 && r.first >= 0 && r.thread > 0 && r.actual > 0, r.tag);
  assert.ok(r.first + total(r.frames) / 10 <= r.ms + .1);
  if (r.issued) {
    const [count, depth, ack99, maxAck, spacing99, maxSpacing, drain, duration] = r.issued;
    assert.equal(count, r.steps);
    assert.ok(r.moves > 0 && r.moves <= count && depth >= 1 && depth <= count);
    assert.ok(ack99 > 0 && ack99 <= maxAck && spacing99 > 0 && spacing99 <= maxSpacing);
    assert.ok(drain >= 0 && Math.abs(count * 1000 / duration - r.actual) < .002);
  } else assert.equal(r.moves, r.steps);
  assert.equal(r.pane, tag(r).endsWith('Sub') ? 1 : 0);
  assert.equal(r.charts, tag(r).endsWith('Single') ? 1 : 4);
  assert.ok(r.focus && r.visible && !r.exceptions, r.tag);
  const lost = details.disconnected.find(s => s.tag === r.tag);
  assert.equal(r.connected, !lost, r.tag);
  if (lost) {
    assert.ok(lost.before && !lost.after && !r.ticks.length);
    assert.deepEqual(r.bars, [501, 501]);
  }
  if (/^(aligned|fresh)/.test(r.tag)) {
    assert.ok(r.alignment.rows >= 1450 && r.alignment.steps === 64 && r.atStart <= 12);
    assert.ok(r.alignment.spread < .00101);
    const expectedPitch = r.charts === 1 ? [2.46154] : [1.13098, 5.60825, 16.48485, 32];
    assert.deepEqual(r.alignment.pitch, expectedPitch);
    assert.deepEqual(r.timed.toSorted((a, b) => parseInt(a[0]) - parseInt(b[0])).map(a => a[1]), expectedPitch);
    assert.ok(r.bars.every(count => count >= 1450));
    assert.ok(r.connected && r.ws['order-book'] && r.ws.prices);
    if (r.charts === 1) assert.ok(r.ws['1m']);
  }
  assert.deepEqual(r.size, [1702, 1009, 1.5]);
  assert.equal(r.canvas.length, 6 * r.charts);
  assert.ok(r.canvas.every(([w, h, readback]) => w > 200 && h > 45 && !readback));
  assert.ok(r.labels.length === r.charts && r.labels.every(n => n === 3));
  assert.ok(r.px.length === r.charts && r.px.every(([draw, macd, rsi]) => draw > 35 && macd > 40 && rsi > 40));
  assert.equal(r.ticks.length, total(Object.keys(r.ws).filter(k => /^\d+m$/.test(k)), k => r.ws[k]));
  assert.ok(r.ticks.every(([p, at]) => [1, 5, 15, 30].includes(p) && at >= 0 && at <= r.ms + .01));
  assert.equal(r.tasks, r.longTasks?.length ?? 0);
  assert.equal(r.loaf, r.longFrames?.length ?? 0);
  assert.equal(r.peaks[0][2], Math.max(...r.frames) / 10);
  assert.equal(r.peaks.filter(z => z[2] > 50).length, r.frames.filter(x => x > 500).length);
  for (const [i, at, ms] of r.peaks) {
    assert.equal(ms, r.frames[i] / 10);
    assert.equal(at, round(r.first + total(r.frames.slice(0, i)) / 10));
  }
  if (r.trace) {
    assert.ok(r.trace.score.raster[1] > 0 && !r.trace.lost);
    assert.equal(r.trace.dispatch.moves, r.moves);
    assert.deepEqual(r.trace.peaks.map(p => p.gap), r.peaks.map(p => p[2]));
    for (const p of r.trace.peaks) {
      assert.ok(p.work.length === 5 && p.work.every(cost => cost >= 0 && cost <= p.gap + .002));
      if (p.flush) assert.ok(p.flush[3] <= p.gap + .002 && p.flush[3] <= p.flush[1] + .002);
    }
    assert.ok(r.trace.batches.every(b => b[2] === 55));
  }
  if (r.links) {
    const l = r.links;
    delivery(l);
    assert.deepEqual(l.drawings, [8, 8, 8, 8]);
    assert.deepEqual(l.source, [0]);
    assert.equal(l.observed, r.moves);
    assert.equal(l.sent, l.all);
    assert.equal(l.worst, 0);
    assert.equal(l.sent, l.lag.length);
    assert.equal(l.matched, l.lag.filter(Number.isFinite).length);
  }
  if (r.single) assert.ok(r.single.complete && !r.single.issue && r.single.observed === r.moves);
  if (r.owned) {
    assert.equal(r.owned.errors, 0);
    const fast = version(r) === 'rev';
    for (const group of r.full) {
      assert.equal(group.length, r.charts);
      for (const [period, bars, studies, drawings, conn, ws] of group) {
        assert.ok(period.endsWith('m') && bars >= 500 && studies === 5 && drawings === 8);
        assert.ok(conn === 'connected' && ws === 'live');
      }
    }
    const check = (at, elapsed, period, indicator, count, shared, colors, commonColors) => {
      assert.ok(at >= 0 && at <= r.ms * 10 + 1 && elapsed >= 0);
      assert.ok(period >= 0 && period < r.charts && indicator >= 0 && indicator < 5);
      assert.equal(count, indicator >= 3 ? 3 : 1);
      assert.ok(shared <= count && commonColors <= colors);
      if (fast) {
        assert.equal(shared, count);
        assert.equal(colors, commonColors);
      }
    };
    for (const [at, ms, p, k, length, flag, n, shared, colors, common, points] of r.owned.events) {
      assert.equal(flag, Number(fast));
      assert.ok(length > 0 && points > 0);
      check(at, ms, p, k, n, shared, colors, common);
    }
    for (const s of r.owned.snap) {
      check(...s);
      if (!fast) assert.ok(s[5] === 0 && s[7] === 0);
    }
  }
}

assert.equal(new Set(rows.map(r => r.tag)).size, rows.length);
assert.deepEqual(Object.fromEntries(Object.entries(sections).map(([k, a]) => [k, a.length / 2])), expected);
for (const r of rows) checkRecord(r);
for (const [name, data] of Object.entries(sections)) {
  const side = v => data.filter(r => version(r) === v).toSorted((a, b) => pair(a) - pair(b));
  const a = side('pre'), b = side('rev');
  assert.deepEqual(a.map(pair), Array.from({ length: expected[name] }, (_, i) => i + 1));
  assert.deepEqual(a.map(pair), b.map(pair));
  for (const [i, r] of a.entries()) {
    const peer = b[i];
    assert.equal(r.gate, peer.gate);
    assert.equal(r.target, peer.target);
    assert.equal(r.steps, peer.steps);
    assert.equal(!!r.issued, !!peer.issued);
    assert.equal(!!r.trace, !!peer.trace);
    assert.equal(!!r.owned, !!peer.owned);
    assert.equal(!!r.owned, r.entry === peer.entry);
    if (r.owned) assert.equal(r.nav, peer.nav);
    assert.equal(data.indexOf(r) < data.indexOf(peer), !!(pair(r) % 2));
  }
  for (const [version, set] of [['pre', a], ['rev', b]]) {
    const key = name + '_' + version;
    resultRows.push(measure(key, set));
    if (data[0].owned || data[0].trace) overhead.push(work(key, set));
  }
  const wins = fn => b.filter((r, i) => fn(r) < fn(a[i])).length;
  comparisons.push({ name, pairs: a.length, p99: wins(p99),
    cost: wins(x => x.thread), fasterInput: wins(x => -x.actual), peak: wins(x => Math.max(...x.frames)) });
}
console.table(resultRows);
console.table(comparisons);
console.table(overhead);
const linked = rows.filter(r => r.links);
console.log('Gestures', rows.length, 'moves', total(rows, r => r.moves), 'intervals', total(rows, r => r.frames.length));
console.log('Linked gestures', linked.length, 'published', total(linked, r => r.links.all),
  'without a matching draw', total(linked, r => r.links.all - r.links.matched), 'crosshairs', total(linked, r => r.links.cursors));

// No price history is saved. The independent check records number of points,
// number outside tolerance and maximum absolute error for each indicator line.
function checkNumbers(data, alternate = false, deviations = null) {
  assert.equal(data.length, 4);
  for (const [i, d] of data.entries()) {
    assert.equal(d.position, i);
    assert.equal(d.interval, ['1m', '5m', '15m', '30m'][i]);
    const eth = alternate && i === 1;
    assert.equal(d.symbol, eth ? 'ETHUSDT' : 'BTCUSDT');
    assert.ok(d.connected && !d.duplicates && d.closed === 120 && d.rows >= 500);
    assert.equal(d.draw, eth ? 0 : 8);
    assert.equal(d.checks.length, 9);
    for (const [line, [checked, errors, max]] of d.checks.entries()) {
      assert.equal(checked, d.closed);
      if (deviations && errors) {
        deviations.push([d.interval, line, errors, max]);
        continue;
      }
      assert.equal(errors, 0);
      assert.ok(max >= 0 && max <= 1e-6);
    }
  }
}
checkNumbers(details.independent);
assert.deepEqual(details.switches.map(s => s.fast), [false, false, true, true]);
for (const [i, s] of details.switches.entries()) {
  const eth = i % 2 === 0;
  assert.equal(s.symbol, eth ? 'ETHUSDT' : 'BTCUSDT');
  checkNumbers(s.before, eth);
  checkNumbers(s.after, eth);
  assert.ok(!s.exceptions && s.events === s.links.all && !s.miss);
  delivery(s.links);
}
console.log('Symbol-switch value checks', details.switches.length * 2 * 4 * 9 * 120);

assert.deepEqual(details.audits.map(a => a.fast), [false, true]);
for (const a of details.audits) {
  const counts = collection => [0, 1, 2, 3, 4].map(i => total(Object.values(collection), line => line[i]));
  assert.deepEqual(counts(a.publication), [120, 216, a.fast ? 216 : 72, 24, a.fast ? 24 : 0]);
  assert.deepEqual(counts(a.cache), [120, 216, a.fast ? 216 : 0, 24, a.fast ? 24 : 0]);
  assert.ok(a.fail === 0 && !a.errors.length && a.checked === a.stores);
  assert.ok(a.points > 0 && a.values === a.points && a.colors > 0);
  assert.equal(Object.keys(a.publication).length, 20);
  assert.equal(Object.keys(a.cache).length, 20);
  for (const [key, data] of Object.entries(a.publication)) {
    const [count, lines, shared, colors, common] = data;
    const cache = a.cache[key];
    assert.equal(cache[0], count);
    assert.equal(cache[1], lines);
    assert.equal(cache[2], a.fast ? lines : 0);
    assert.equal(cache[3], colors);
    assert.equal(cache[4], a.fast ? colors : 0);
    if (a.fast) assert.ok(shared === lines && common === colors);
  }
  assert.equal(total(Object.values(a.publication), group => group[0]), a.checked);
  console.log(a.fast ? 'After' : 'Before', 'published', a.checked, 'verified points', a.points);
}

// At an interval's start, group by time since the most recent recorded
// K-line message. Initial intervals have no known preceding message.
function timeBins(data) {
  const bins = Array.from({ length: 4 }, () => []);
  for (const r of data) {
    let at = Math.round(r.first * 10);
    for (const dt of r.frames) {
      const tick = r.ticks.findLast(([, time]) => time <= at / 10);
      const age = tick && at / 10 - tick[1];
      bins[!tick ? 0 : age < 400 ? 1 : age < 1000 ? 2 : 3].push(dt);
      at += dt;
    }
  }
  return bins.map(list => {
    const over33 = list.filter(dt => dt > 10000 / 30).length;
    return { frames: list.length, over33, rate: round(100 * over33 / list.length),
      over50: list.filter(dt => dt > 500).length, p99: quantile(list, .99) / 10 };
  });
}

const binData = [];
for (const [key, filter] of [['stock', /^(live|fast)(Main|Sub)$/], ['warm', /^warm(Fast)?(Main|Sub)$/],
  ['burst', /^burst(Main|Sub)$/], ['warmBurst', /^warmBurst(Main|Sub)$/],
  ['busy', /^ambient(Main|Sub)$/]]) {
  for (const v of ['pre', 'rev']) {
    const samples = rows.filter(r => filter.test(tag(r)) && version(r) === v);
    if (samples.length === 0) continue;
    for (const [bin, stats] of timeBins(samples).entries()) binData.push({ key, version: v, bin, ...stats });
  }
}
console.table(binData);
const micro = lines('bench.ndjson');
for (const { key, results } of micro) {
  assert.equal(results.length, 20);
  for (const [i, r] of results.entries()) {
    assert.equal(r.pair, i + 1);
    assert.ok(r.idle <= r.gate);
    for (const [x, y, z] of [r.pre, r.rev]) assert.ok(Math.abs(x + y - z) < .0002);
  }
  console.log('Fixed data', key, 'pre', median(results.map(x => x.pre[2])),
    'rev', median(results.map(x => x.rev[2])), 'faster', results.filter(x => x.pre[2] > x.rev[2]).length);
}

function verifyGesture(r) {
  assert.deepEqual(r.sources, [r.origin]);
  assert.equal(r.links.observed, 96);
  assert.deepEqual(r.links.drawings, [8, 8, 8, 8]);
  assert.equal(r.links.all, 90);
  assert.ok(!r.error && !r.exceptions);
  delivery(r.links, r.origin);
}
const sequence = [3, 2, 1, 0].flatMap(i => [[i, 0], [i, 1]]);
const bothVersions = ['pre', 'rev'].flatMap(v => sequence.map(([i, p]) => [v, i, p]));
const identity = r => [r.version, r.origin, r.pane];
const reverse = details.reverse;
assert.deepEqual(reverse.map(identity), bothVersions);
const unsettled = [];
const unobserved = [];
for (const r of reverse) {
  verifyGesture(r);
  if (r.matched !== r.links.all) unobserved.push([...identity(r), r.links.all - r.matched]);
  const deviations = [];
  checkNumbers(r.checks, false, deviations);
  if (deviations.length) unsettled.push([...identity(r), ...deviations]);
}
// Keep the original anomalies and check the follow-up samples separately.
assert.deepEqual(unsettled, [['pre', 1, 0, ['5m', 0, 120, 0.0001497050398029387]]]);
assert.deepEqual(unobserved, [['rev', 2, 1, 1]]);
console.log('Initial observations outside tolerance and missing redraws', unsettled, unobserved);
const { rows: followup, transition } = details.transitions;
assert.deepEqual(followup.map(r => [r.version, r.pass, r.origin, r.pane]),
  ['pre', 'rev'].flatMap(v => ['loading', 'settled'].flatMap(p => sequence.map(t => [v, p, ...t]))));
for (const r of followup) {
  verifyGesture(r);
  checkNumbers(r.checks);
  assert.equal(r.matched, r.links.all);
  assert.equal(r.observed.count, r.links.all);
  // The immediate read predates the next render. Keep these observations
  // separate from the comparison at the follower's first matching draw.
  assert.equal(r.observed.errors, r.links.all);
  assert.deepEqual(r.observed.missed, []);
}
assert.equal(transition.length, 8);
for (const t of transition) {
  checkNumbers(t.stable);
  if (t.origin === 0) continue;
  const changed = t.observed.find(x => x[1] > t.prior[0] && x[4] > 0);
  const ready = t.observed.find(x => x[0] > changed[0] && x[4] === 0);
  assert.deepEqual(t.prior, [501, 452]);
  assert.ok(changed[1] === 1501 && changed[2] === 452 && changed[3] === 120);
  assert.ok(changed[6] === 120 && changed[7] === 120 && !changed[8]);
  assert.ok(ready[1] === 1501 && ready[2] === 1452 && ready[3] === 120 && !ready[8]);
  assert.equal(changed[5], transition.find(s => s.origin === t.origin && t.version !== s.version).observed[1][5]);
  console.log(t.version, t.origin, 'EMA transition', changed[4], 'outside tolerance, max', changed[5],
    'ms between samples', round(ready[0] - changed[0]));
}

const { rows: targeted, controls } = details.targets;
assert.deepEqual(targeted.map(identity), bothVersions);
function verifyDelivery(receipts, count) {
  assert.deepEqual(receipts, {
    broadcasts: count, received: 3 * count, accepted: 3 * count, wrongPeer: 0,
    max: 0, mismatch: 0, immediateOld: 3 * count, immediateNew: 0, other: 0,
  });
}
for (const r of targeted) {
  verifyGesture(r);
  checkNumbers(r.checks);
  verifyDelivery(r.receipts, r.links.all);
  assert.equal(r.matched, r.links.all);
  assert.deepEqual(r.missed, []);
}
assert.deepEqual(controls.map(c => c.version), ['pre', 'rev']);
for (const control of controls) {
  verifyDelivery(control.receipts, 3);
  assert.deepEqual(control.transmitted, [true, true, true]);
  assert.deepEqual(control.observed, [[false, false, false], [false, false, false], [true, true, true]]);
  assert.deepEqual(control.diff, [0, 0, 0, 0]);
  assert.ok(!control.issue && !control.exceptions);
}
for (const group of [reverse, followup, targeted]) console.log('All directions', group.length,
  'dates', total(group, r => r.links.all), 'matched', total(group, r => r.matched),
  'cursor publications', total(group, r => r.links.cursors));

assert.deepEqual(details.zoom.map(r => r.version), ['pre', 'rev']);
for (const z of details.zoom) {
  assert.ok(z.focus && z.cleared && !z.issue && !z.exceptions);
  assert.deepEqual(z.initial, ['1m', '5m', '15m', '30m'].map(period => [period, 5, 8, 'connected', 'live']));
  assert.deepEqual(z.steps.map(s => s.delta), [-105, -105, -105, 105, 105, 105, 0]);
  counters({ ...z, all: z.dates });
  let previous = 480;
  for (const step of z.steps) {
    assert.deepEqual(step.check, labelCheck);
    assert.deepEqual(step.error, [0, 0, 0, 0]);
    assert.equal(Math.sign(step.spans[0] - previous), Math.sign(step.delta));
    previous = step.spans[0];
  }
}
console.log('Zoom / hover samples', total(details.zoom, z => z.steps.length));

// The main tables retain every trial. Rerun both sides of the comparison
// without affected pairs, including changes to the amount of history.
function affectedPairs(rows, detail) {
  const warnings = new Set(detail.backfill.during.map(w => w[0]));
  const key = r => tag(r) + '_' + pair(r);
  const lacksUpdate = r => r.charts === 4
    ? ['1m','5m','15m','30m'].some(k => !r.ws[k]) : !r.ws['1m'];
  const flagged = rows.filter(r => lacksUpdate(r) || warnings.has(r.tag) || !r.connected || r.bars.some(n => n < 1450));
  const affected = new Set(flagged.map(key));
  return { flagged, keep: rows.filter(r => !affected.has(key(r))) };
}
const { flagged, keep } = affectedPairs(rows, details);
const onlyFeed = rows.filter(r => !flagged.some(q => tag(q) === tag(r) && pair(q) === pair(r) &&
  (!q.connected || !q.ticks.length || details.backfill.during.some(w => w[0] === q.tag))));
console.log('Trials in a flagged pair (triggering side)', flagged.map(r => r.tag));
const primary = r => /^(liveMain|liveSub|fastMain|fastSub|steadyMain|burstMain|burstSub)$/.test(tag(r));
const firstPass = r => pair(r) <= (tag(r).startsWith('live') ? 10 : tag(r).startsWith('burst') ? 6 : 8);
const sensitivity = [];
for (const [label, data] of [['first', rows.filter(firstPass)], ['second', rows.filter(r => !firstPass(r))], ['complete', rows], ['feed only filter', onlyFeed], ['steady feed', keep]]) {
  const original = data.filter(r => primary(r) && version(r) === 'pre');
  for (const id of [...new Set(original.map(tag)), 'all']) {
    const pre = original.filter(r => id === 'all' || tag(r) === id);
    const rev = pre.map(r => data.find(q => q.tag === r.tag.replace('_pre_', '_rev_')));
    const [left, right] = [measure('pre', pre), measure('rev', rev)];
    sensitivity.push({
      label, id, n: pre.length, pre: left.p99, rev: right.p99,
      delta: median(rev.map((r, i) => p99(r) - p99(pre[i]))),
      lower: rev.filter((r, i) => p99(r) < p99(pre[i])).length,
      over33Pre: left.over33, over33Rev: right.over33, over50Pre: left.over50, over50Rev: right.over50,
      per1kPre: round(1000 * left.over33 / left.frames), per1kRev: round(1000 * right.over33 / right.frames),
    });
  }
}
console.table(sensitivity);

for (const [label, filter] of [
  ['First drag at 60, then MACD', /^(liveMain|liveSub)$/],
  ['First drag at 120, then MACD', /^(fastMain|fastSub)$/],
  ['Already linked', /^steadyMain$/],
  ['Unblocked 125', /^burst(Main|Sub)$/],
  ['Same page', /^warm(Fast|Burst)?(Main|Sub)$/],
  ['Higher load', /^ambient(Main|Sub)$/],
]) {
  const group = rows.filter(r => filter.test(tag(r)));
  for (const v of ['pre', 'rev']) {
    const side = group.filter(r => version(r) === v);
    const aggregate = measure(label + ' ' + v, side);
    const work20 = side[0].owned ? work(label, side).total20 : null;
    console.log(label, v, 'n', side.length, 'median p99', aggregate.p99,
      'over 33/50', aggregate.over33, aggregate.over50, 'max', aggregate.max, 'per 20', work20);
  }
}
const pre = rows.filter(r => version(r) === 'pre' && primary(r));
const post = rows.filter(r => version(r) === 'rev' && primary(r));
const deliveries = data => ['pre','rev'].map(v => measure(v, data.filter(r => version(r) === v)));
console.table([measure('independent pre', pre), measure('independent rev', post),
  ...deliveries(keep.filter(primary)).map(x => ({ ...x, name: 'clean ' + x.name }))]);
console.log('K-line messages', total(rows, r => r.ticks.length), 'sent', total(rows, r => r.steps),
  'missing a 1m update', rows.filter(r => !r.ws['1m']).map(r => r.tag));

// Intersect each measured operation with the observed rAF intervals. Timing
// is wall time, rounded to tenths of a millisecond. Do not infer a cause
// from overlap alone.
function copyOverlap(data) {
  const timing = [];
  for (const r of data) {
    const tasks = [...r.owned.events, ...r.owned.snap];
    let at = Math.round(r.first * 10);
    const costs = r.frames.map((dt, i) => {
      const end = at + dt;
      const coincident = tasks.filter(([start]) => start >= at && start < end).length;
      const time = tasks.reduce((sum, [start, elapsed]) =>
        sum + Math.max(0, Math.min(start + elapsed, end) - Math.max(start, at)), 0);
      at = end;
      return { dt: dt / 10, i, time: time / 10, coincident };
    });
    timing.push({
      key: r.tag, maximum: Math.max(...costs.map(x => x.time)),
      costs, worst: costs.reduce((w, x) => x.dt > w.dt ? x : w),
    });
  }
  return timing;
}
function windowStats(data) {
  const timing = copyOverlap(data);
  const all = timing.flatMap(t => t.costs);
  const long = all.filter(z => z.dt > 1000 / 30);
  const severe = all.filter(z => z.dt > 50);
  const any = all.filter(z => z.coincident);
  return {
    gestures: timing.length, maxPerDrag: median(timing.map(t => t.maximum)),
    activeIntervals: any.length, p99Active: any.length ? quantile(any.map(z => z.dt), .99) : null,
    peakOverlap: median(timing.map(t => t.worst.time)),
    maxCost: Math.max(...all.map(t => t.time)),
    costAtLeast5: all.filter(t => t.time >= 5).length,
    long: long.length, longWithWork: long.filter(z => z.time > 0).length,
    severe: severe.length, severeWithWork: severe.filter(z => z.time > 0).length,
    maxSevereWork: Math.max(0, ...severe.map(z => z.time)),
  };
}
const overlaps = [];
for (const [key, re] of [['combined', /^warm(Fast|Burst)?(Main|Sub)$/], ['warm', /^warm(Fast)?(Main|Sub)$/], ['stream', /^warmBurst(Main|Sub)$/],
  ['busy', /^ambient(Main|Sub)$/], ['busyTrace', /^busyTrace(Main|Sub)$/]]) {
  for (const v of ['pre', 'rev']) {
    const data = rows.filter(r => re.test(tag(r)) && version(r) === v);
    if (data.length) overlaps.push({ key, v, ...windowStats(data) });
  }
}
console.table(overlaps);

const costly = rows.find(r => r.tag === 'warmFastSub_pre_4');
const peak = copyOverlap([costly])[0].costs[250];
assert.equal(peak.dt, 43.6);
assert.equal(peak.time, 24);
const at = Math.round(costly.first * 10) + total(costly.frames.slice(0, peak.i));
const within = e => e[0] >= at && e[0] < at + peak.dt * 10;
assert.deepEqual(costly.owned.events.filter(within).map(e => e.slice(1, 4)), [[108, 0, 3], [116, 0, 4]]);
assert.deepEqual(costly.owned.snap.filter(within).map(e => e.slice(1, 4)), [[9, 0, 3], [7, 0, 4]]);

// Additional timing samples aligned to the start of an outlying frame.
const anomaly = details.spike;
const specific = rows.find(r => r.tag === anomaly.tag);
assert.equal(specific.frames[anomaly.index], 1007);
assert.deepEqual(specific.peaks[0].slice(2, 6), [100.7, 83.4, 20.2, 99.4]);
assert.ok(!specific.trace && specific.tasks === 0 && specific.longFrames.length === 1);
assert.equal(anomaly.callbacks.find(x => x[2] === 151)[0], 100.7);
assert.ok(anomaly.ack > 100 && anomaly.ack < 102);
for (const addition of details.warmDelays) {
  const r = rows.find(q => q.tag === addition.tag);
  assert.equal(r.frames[addition.i] / 10, addition.dt);
  assert.equal(copyOverlap([r])[0].costs[addition.i].time, addition.work);
}
for (const diagnostic of details.graphics) {
  const r = rows.find(q => q.tag === diagnostic.tag);
  const p = r.trace.peaks[0];
  const flush = diagnostic.threads.gpu.filter(q => q[3] === 'CommandBuffer::Flush')
    .sort((x,y) => y[1] - x[1])[0];
  assert.equal(flush[1], p.flush[1]);
  assert.equal(flush[2], p.flush[2]);
}
const incidents = [];
for (const r of rows.filter(r => r.trace && !r.owned)) {
  for (const p of r.trace.peaks.filter(q => q.gap > 50)) {
    incidents.push({ tag: r.tag, dt: p.gap, wait: p.wait, main: p.main, micro: p.work[0],
      callback: p.work[1], timer: p.work[2], gc: p.gc, gpu: p.graphics, raster: p.raster,
      flush: p.flush?.[3], flushCPU: p.flush?.[2] });
  }
}
console.table(incidents);

function callbackStats(data, type) {
  const a = data.flatMap(r => r.trace.callbacks[type]);
  if (!a.length) return { n: 0 };
  const durations = a.map(e => e[1]);
  return {
    n: a.length, lines: [...new Set(a.map(e => e[3]))].join(','),
    p50: median(durations), p95: quantile(durations, .95), p99: quantile(durations, .99),
    max: Math.max(...durations), over5: durations.filter(t => t >= 5).length,
    perSecond: round(1000 * total(durations) / total(data, r => r.ms)),
  };
}
const callbacks = [];
for (const [kind, select] of [['stock', r => r.trace && !r.owned], ['busy', r => r.trace && r.owned]]) {
  for (const v of ['pre', 'rev']) {
    const trial = rows.filter(r => select(r) && version(r) === v);
    for (const type of ['hydrate', 'broker', 'controller']) callbacks.push({ kind, v, type, ...callbackStats(trial, type) });
  }
}
console.table(callbacks);
const streams = rows.filter(r => /^burst(Main|Sub)$/.test(tag(r))).flatMap(r => r.peaks
  .filter(q => q[2] > 50).map(q => [r.tag, q[0], q[2]]));
assert.deepEqual(streams, details.bursts.map(r => [r.tag, r.i, r.dt]));
assert.equal(details.bursts.filter(r => r.ticks.some(t => t[1] > 0 && t[1] < r.dt)).length, 1);
for (const record of details.streamStock) {
  const r = rows.find(x => x.tag === record.tag);
  const frame = r.trace.peaks[record.index ?? 0];
  assert.ok(frame.gap > 50 && record.top.every(e => e[1] > 4));
}

const longCallback = details.hydrateCallback;
const trace = rows.find(r => r.tag === longCallback.tag);
assert.ok(trace.trace.callbacks.hydrate.some(a => JSON.stringify(a) === JSON.stringify(longCallback.callback)));
assert.equal(longCallback.gc, 11.225);
assert.equal(longCallback.frame[2], trace.frames[longCallback.frame[0] - 1] / 10);
console.log('Single chart pair with a missing connection status', details.disconnected);

// Independent second workspace. The latency and the number of callbacks
// depend on the warm-up and system load, so keep this comparison separate.
const late = r => /^(freshSingle|alignedMain|alignedSub)$/.test(tag(r));
for (const id of ['freshSingle', 'alignedMain', 'alignedSub']) {
  const data = rows.filter(r => tag(r) === id);
  const eligible = keep.filter(r => tag(r) === id);
  const validRuns = { freshSingle: 8, alignedMain: 16, alignedSub: 14 };
  assert.equal(eligible.length, validRuns[id]);
  console.log('Aligned, all and both sides with fresh updates', id);
  console.table([...deliveries(data), ...deliveries(eligible).map(s => ({ ...s, name: 'clean ' + s.name }))]);
}
const count = xs => ({
  gestures: xs.length, moves: total(xs, r => r.moves), frames: total(xs, r => r.frames.length),
  bars: total(xs, r => r.ticks.length), max: Math.max(...xs.map(r => r.peaks[0][2])),
  disconnected: xs.filter(r => !r.connected).map(r => r.tag),
  noUpdates: xs.filter(r => !r.ticks.length).map(r => r.tag),
});
console.log('First desktop',count(rows.filter(r => !late(r))));
console.log('Second desktop',count(rows.filter(late)));
assert.equal(rows.length, 408);
assert.equal(total(rows, r => r.steps), 133568);
assert.equal(total(rows, r => r.moves), 110825);
assert.equal(total(rows, r => r.frames.length), 118788);
assert.equal(total(rows, r => r.ticks.length), 3245);
assert.equal(total(linked, r => r.links.all), 30817);
assert.equal(total(linked, r => r.links.cursors), 34008);
assert.equal(total(linked, r => r.links.matched), 30817);
assert.equal(rows.filter(r => r.trace).length, 56);
assert.equal(rows.filter(r => r.owned).length, 132);
assert.equal(pre.length, 78);
assert.equal(keep.filter(primary).length, 148);
assert.deepEqual(rows.filter(r => !r.ticks.length).map(r => r.tag),
  ['fastSub_rev_4', 'sampleSub_pre_3', 'checkFastSub_pre_1', 'liveSingle_pre_4', 'alignedSub_rev_2']);
console.log('All archived measurements verified. Exceptions are reported above.');
