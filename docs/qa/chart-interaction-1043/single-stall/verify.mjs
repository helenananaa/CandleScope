// Node.js 24. Offline. Uses only the sanitized timing arrays next to this file.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { inspectTrace } from './inspect-trace.mjs';
const contents = name => readFileSync(new URL(name, import.meta.url), 'utf8').trim();
const lines = name => contents(name).split(/\r?\n/).map(s => JSON.parse(s));
const old = lines('../optimized/runs.ndjson');
const incident = JSON.parse(contents('./incident.json'));
const prev = old.find(r => r.tag === incident.tag);
const max = xs => Math.max(...xs);
const round = x => +x.toFixed(3);
const sum = (xs, f = x => x) => xs.reduce((a, x) => a + f(x), 0);
const med = xs => {
  const a = xs.toSorted((a, b) => a - b);
  return a.length ? round((a[(a.length - 1) >> 1] + a[a.length >> 1]) / 2) : null;
};
const q = (xs, p) => xs.toSorted((a, b) => a - b)[Math.ceil(xs.length * p) - 1];
const gap = incident.dt.slice(1).map(([cb, frame, k], i) => {
  const [last, prior] = incident.dt[i];
  const [received, event] = incident.moves[k - 1] ?? [];
  return {
    start: last, end: cb, duration: round(cb - last), advance: round(frame - prior),
    late: round(cb - frame), eventWait: round(received - event), after: round(cb - received),
  };
});
assert.equal(incident.moves.length, prev.events);
assert.deepEqual(gap.map(x => x.duration), prev.frames);
const peaks = gap.filter(x => x.duration > 50);
const recovered = gap.filter(p => p.start >= 947).map(p => p.duration);
assert.deepEqual([recovered.length, q(recovered, .99), max(recovered)], [228, 26, 33.8]);
assert.equal(peaks.length, 7);
assert.equal(peaks.at(-1).duration, 103.6);
assert.equal(peaks.at(-1).advance, 104.1);
assert.equal(peaks.at(-1).late, 2.7);
assert.equal(peaks.at(-1).eventWait, 102);
assert.ok(peaks[0].end < prev.klines[0][0]);
assert.equal(incident.history.length, sum(old, r => r.frames.filter(t => t > 50).length));
for (const [tag, start, ms] of incident.history) {
  assert.ok(old.find(r => r.tag === tag).slow.some(([t, dt]) => t === start && dt === ms));
}
assert.equal(incident.animation.length, 7);
assert.equal(incident.animation.filter(a => !a[5].length).length, 4);
assert.ok(incident.animation.every(a => a[2] === 0));
const maxScript = max(incident.animation.flatMap(a => a[5]));
assert.equal(maxScript, 9.7);
const cpu = incident.cpu.filter(r => r[0] >= 500 && r[0] <= incident.activeMs);
assert.deepEqual(cpu.map(r => [r[1], round(sum(r.slice(2)))]), prev.load);
assert.deepEqual(incident.longTasks, []);
assert.deepEqual(incident.messages.filter(x => x[1] === '1m').map(x => x.slice(0, 2)), prev.klines);
const spike = peaks.at(-1);
const within = t => t >= spike.start && t < spike.end;
assert.deepEqual(incident.messages.filter(x => within(x[0])).map(x => x[1]), ['order-book']);
assert.deepEqual(peaks.map(p => [p.start, p.duration, p.eventWait, p.after]), prev.slow.filter(x => x[1] > 50));
assert.deepEqual(incident.history.filter(x => x[0] === prev.tag).map(x => x.slice(1)),
  peaks.map(p => [p.start, p.duration, p.advance, p.late]));
const control = old.find(r => r.tag === 'fixed_quad_pre_3');
assert.equal(sum(control.loops[0][2], s => s[0]), 99);
assert.ok(incident.history.some(([tag,, ms, step, late]) =>
  tag === control.tag && ms === 109.1 && step === 16.6 && late === 95.5));
assert.deepEqual(incident.cpu.find(r => r[0] === 909).slice(1, 4), [28.55, 1.69, 1.3]);
console.log('Original sample', prev.tag, { kline: prev.klines[0][0], maxScript, otherEvents: incident.messages.length });
console.table(peaks);

const runs = lines('./runs.ndjson');
const group = key => runs.filter(r => r.tag.slice(0, r.tag.lastIndexOf('_')) === key);
const id = tag => runs.find(r => r.tag === tag);
const intervals = r => r.spacing.map(v => v / 10);
const p99 = r => q(intervals(r), .99);
const slow = r => r.over50.length;
const sameTiming = ([, ms, elapsed, late]) => ms > 50 && late >= 0 && late <= 8.34 && Math.abs(ms - elapsed) <= 8.34;
const stats = rows => ({
  runs: rows.length, inputs: sum(rows, r => r.input), frames: sum(rows, r => r.spacing.length),
  cpu: med(rows.map(r => r.cpu)), p99: med(rows.map(p99)), max: max(rows.map(r => r.peak[1])),
  over50: sum(rows, slow), similar: sum(rows, r => r.similar),
  klineRuns: rows.filter(r => r.klines.length > 0).length,
});
assert.equal(incident.history.filter(r => sameTiming(r.slice(1))).length, 9);
assert.equal(new Set(runs.map(r => r.tag)).size, runs.length);
for (const r of runs) {
  assert.equal(r.build, /^(audit|fast)_/.test(r.tag) ? 'live-Bgk852kI.js' : 'live-ghFokTAf.js');
  assert.ok(!r.exceptions && r.connected && r.visible && r.focus && !r.lost, r.tag);
  assert.ok(r.layers[0] > 35 && r.layers[1] > 40 && r.layers[2] > 40);
  assert.ok(r.changes.every(([, , focused, visible]) => focused && visible === 'visible'));
  assert.deepEqual(r.size, [1702, 1009]);
  assert.equal(r.input, r.tag.startsWith('sustain_') ? 1024 : /^(building|twoDrag)_/.test(r.tag) ? 512 : 256);
  assert.equal(r.target, 120);
  assert.equal(r.ws['1m'] ?? 0, r.klines.length);
  if (r.chartCanvas) assert.deepEqual(r.chartCanvas, Array(6).fill(+r.tag.startsWith('canvasCPU_')));
  if (/^(canvasBase|canvasCPU|repeat)_/.test(r.tag)) assert.ok(r.chartCanvas);
  assert.equal(r.peak[1], max(intervals(r)));
  assert.deepEqual(r.over50.map(p => p[1]), intervals(r).filter(ms => ms > 50));
  assert.equal(r.similar, r.over50.filter(sameTiming).length);
  if (r.hot) {
    assert.ok(Math.abs(r.hot.markUs) < 250, r.tag);
    assert.equal(round(r.hot.end - r.hot.begin), r.peak[1]);
    const start = r.firstMs + sum(r.spacing.slice(0, r.hot.id - 1)) / 10;
    assert.equal(round(start), r.hot.begin);
    assert.equal(r.spacing[r.hot.id - 1] / 10, r.peak[1]);
  }
}
const groups = Array.from(new Set(runs.map(r => r.tag.slice(0, r.tag.lastIndexOf('_')))));
console.table(groups.map(name => ({ name, ...stats(group(name)) })));
const unchanged = [...group('normal'), ...group('trace'), ...group('series')];
assert.equal(unchanged.length, 44);
assert.ok(unchanged.every(r => r.dpr === 1.5 && r.peak[1] < 1000 / 30));
console.log('Original gestures', stats(unchanged));
console.log('Longer gestures', stats([...group('sustain'), ...group('twoDrag')]));
for (const r of group('building')) {
  assert.equal(r.buildWork[0], 0);
  assert.ok(r.buildWork[1] < 0 && r.buildWork[2] > r.ms);
}
for (const key of ['audit', 'fast']) {
  const data = group(key);
  assert.ok(data.length === 6 && data.every(r => r.capture.misses === 0));
  console.log(key, {
    reads: sum(data, r => r.capture.calls), matches: sum(data, r => r.capture.hits),
    msPerMove: med(data.map(r => r.capture.elapsed / r.input)),
    mainPerMove: med(data.map(r => r.thread)), maxCapture: max(data.map(r => r.capture.biggest)),
  });
}


const standard = [...unchanged, ...group('repeat'), ...group('twoDrag'), ...group('sustain')];
assert.equal(standard.length, 101);
assert.ok(standard.every(r => r.peak[1] < 1000 / 30 && r.dpr === 1.5));
assert.ok(unchanged.every(r => r.range.length === 1 && r.range[0][1] === 2.46154 && r.range[0][2] === 24));
assert.ok(group('repeat').every(r => r.trace && r.pulses > 0));
assert.equal(sum(standard, r => r.klines.length), 180);
assert.equal(sum(standard, r => r.spacing.length), 31727);
assert.equal(sum(standard, r => r.input), 31232);
assert.equal(max(standard.map(r => r.peak[1])), 31.4);
assert.equal(group('repeat').filter(r => r.cpu >= 27).length, 9);
assert.equal(sum(runs, r => r.klines.length), 353);
assert.equal(runs.filter(r => r.hot).length, 67);
assert.equal(sum(runs, r => r.input), 55808);
assert.equal(sum(runs, r => r.spacing.length), 56748);
assert.equal(sum(runs, slow), 214);
assert.ok(runs.filter(r => slow(r)).every(r =>
  r.tag.startsWith('cpuSlow_') ? !r.similar : r.tag.startsWith('shared') && r.similar === slow(r)));
const bounds = xs => [Math.min(...xs), med(xs), max(xs)];
const half = rows => {
  const ready = rows.filter(r => r.half);
  const field = i => ready.map(r => r.half[i]).filter(Number.isFinite);
  return {
    runs: ready.length, span: bounds(field(0)), hostCpu: bounds(field(1)),
    renderer: bounds(field(2)), gpu: bounds(field(3)), threadRuns: field(4).length,
    gpuThread: bounds(field(4)),
  };
};
assert.equal(half(standard).runs, 97);
assert.equal(half(standard).threadRuns, 86);
assert.equal(standard.filter(r => r.half?.[4] > 90).length, 84);
assert.deepEqual(half(group('shared40')).gpu, [4.272, 4.573, 4.673]);
console.log('Unmodified workspace', stats(standard), half(standard));
for (const name of ['shared40', 'cpuSlow', 'canvasCPU']) console.log(name, half(group(name)));

const cpuStress = ['cpu4', 'cpu5', 'steadyCPU', 'combined'].flatMap(group);
const independent3D = ['gpu2', 'gpu6', 'gpu12'].flatMap(group);
const zoom = ['scale100', 'scale200', 'scale250'].flatMap(group);
console.log('CPU load and combined', stats(cpuStress));
console.log('Independent WebGL', stats(independent3D));
console.log('Other scales', stats(zoom));
console.log('Same window, repeated', stats(group('repeat')));
console.log('All trial conditions', stats(runs));
const byCanvas = ['canvasBase', 'canvasCPU'].map(series => {
  const a = group(series);
  assert.equal(a.length, 6);
  return { series, ...stats(a), thread: med(a.map(r => r.thread)) };
});
console.table(byCanvas);
for (let i = 1; i <= 6; i++) {
  const a = id('canvasBase_' + i), b = id('canvasCPU_' + i);
  assert.ok(b.thread > a.thread && p99(b) > p99(a));
}
for (const name of ['shared40', 'isolated40', 'software40']) {
  const a = group(name);
  assert.equal(a.length, 4);
  for (const r of a) {
    assert.ok(r.hot && r.trace && r.pressure);
    if (name === 'isolated40') assert.ok(r.load > 0);
    else assert.ok(r.load[0] === 40 && r.load[1] > 0 && !r.load[4]);
  }
  console.log(name, {
    ...stats(a), peaks: a.map(r => r.peak[1]),
    workIterations: a.map(r => Array.isArray(r.load) ? r.load[1] : r.load),
    pressureCpu: med(a.map(r => r.pressure.cpu)),
    hotMainWall: med(a.map(r => r.hot.mainWall)),
    hotGraphicsWall: med(a.map(r => r.hot.graphicsWall)),
  });
}
assert.equal(sum(group('shared40'), slow), 46);
assert.equal(sum([...group('isolated40'), ...group('software40')], slow), 0);
for (let i = 1; i <= 4; i++) {
  const shared = id('shared40_' + i);
  for (const alt of ['isolated40', 'software40']) {
    assert.ok(p99(shared) > p99(id(alt + '_' + i)));
  }
}
assert.equal(sum(group('cpuSlow'), r => r.similar), 0);

// Only the controlled incident has a thread trace. Timestamp zero is the
// preceding animation callback. Clip each RunTask to this interval.
const capture = JSON.parse(contents('./pipeline.json'));
const row = id(capture.tag), frame = capture.frame;
assert.equal(capture.tag, 'shared40_3');
assert.equal(row.hot.id, frame.i);
assert.equal(row.hot.markUs, capture.baseErrorUs);
assert.deepEqual(row.peak.slice(0, 7),
  [frame.begin, frame.gap, frame.tsGap, frame.rafFromTick, frame.lag, frame.after, frame.pulses]);
assert.equal(frame.gap, 103.1);
assert.equal(frame.pulses, capture.pulses.length);
assert.equal(frame.pulses, 13);
const diffs = xs => xs.slice(1).map((x, i) => round(x - xs[i]));
assert.equal(max(diffs([0, ...capture.pulses, frame.gap])), frame.maxTimer);
const track = (thread, name) => capture.events.filter(e => e[3] === thread && e[4] === name);
const during = events => events.filter(e => e[0] >= 0 && e[0] < frame.gap);
const clipped = ([t, dt]) => Math.max(0, Math.min(t + dt, frame.gap) - Math.max(t, 0));
const busy = (thread, name = 'RunTask') => round(sum(track(thread, name), clipped));
const dispatch = during(track('CrBrowserMain', 'RenderWidgetHostImpl::ForwardMouseEvent'));
const sends = track('Compositor', 'ProxyImpl::ScheduledActionSendBeginMainFrame');
const moves = during(track('CrRendererMain', 'EventDispatch')).filter(e => e[5] === 'mousemove');
const beat = during(track('GpuVSyncThread', 'WinVSyncProvider::GetVSyncIntervalIfAvailable'));
const pending = track('VizCompositorThread', 'DisplayScheduler:pending_swaps');
const presents = track('CrGpuMain', 'DXGISwapChainImageBacking::Present');
assert.deepEqual([dispatch[0][0], sends[0][0], sends[1][0], moves[0][0]], [.244, -1.912, 100.918, 101.693]);
assert.deepEqual([pending[1][0], pending[1][5], pending[2][0], pending[2][5]], [-1.687, 'b', 89.869, 'e']);
assert.ok(during(track('VizCompositorThread', 'Swap throttled')).length > 0);
assert.equal(beat.length, 24);
assert.equal(round(presents[1][0] - presents[0][0]), 91.881);
assert.equal(row.hot.mainWall, busy('CrRendererMain'));
assert.equal(row.hot.graphicsWall, busy('CrGpuMain'));
assert.equal(row.hot.flow.send[1], round(sends[1][0] - sends[0][0]));
console.log('Controlled 103.1 ms interval', {
  forwarded: dispatch[0][0], sent: sends[1][0], move: moves[0][0],
  vsyncSamples: beat.length, maxVsyncSampleGap: max(diffs(beat.map(e => e[0]))),
  gpuProcessTaskWall: row.hot.graphicsWall, rendererTaskWall: row.hot.mainWall,
  rasterWall: busy('CrGpuMain', 'RasterDecoderImpl::DoRasterCHROMIUM'),
});
// Exercise the standalone reader with the saved trace slice. The outer
// down/up events delimit a test gesture only. This slice has two mousemoves.
const names = [...new Set(capture.events.map(e => e[3]))];
const metadata = names.map((name, tid) => ({
  name: 'thread_name', tid, pid: ['CrRendererMain', 'Compositor'].includes(name) ? 2 : 1, args: { name },
}));
const events = capture.events.map(([start, duration,, thread, name, type]) => {
  const tid = names.indexOf(thread);
  return { name, pid: metadata[tid].pid, tid, ts: Math.round(start * 1000),
    dur: Math.round(duration * 1000), args: { data: { type } } };
});
const button = (type, ts) => ({
  pid: 2, tid: names.indexOf('CrRendererMain'), name: 'EventDispatch', ts, args: { data: { type } },
});
const slice = [...metadata, button('mousedown', -3000), ...events, button('mouseup', 108000)];
const [move] = inspectTrace({ traceEvents: slice });
assert.deepEqual([move.moves, move.gapsAbove50, move.dispatchGapMs], [2, 1, 103.017]);
assert.deepEqual([move.mainTaskMs, move.graphicsTaskMs, move.rasterMs], [6.176, 102.994, 90.874]);
assert.deepEqual([move.firstForwardMs, move.lastBeginRequestMs], [1.568, 102.242]);
assert.equal(inspectTrace(slice.slice(0, -1)).length, 0);
assert.equal(inspectTrace(slice.filter(e => e.pid === 2))[0].graphicsTaskMs, null);
assert.equal(inspectTrace([...slice, ...events].reverse())[0].mainTaskMs, move.mainTaskMs);
assert.throws(() => inspectTrace({}), /trace events/);

// The optional drawing experiments used an isolated second desktop session.
const render = [...lines('./render.ndjson'), ...lines('./further.ndjson')];
const scene = name => render.filter(r => r.tag.startsWith(name + '_'));
const rowNo = r => +r.tag.split('_')[1];
const medOf = (rows, fn) => med(rows.map(fn));
const report = (name, rows) => {
  const field = fn => medOf(rows, r => fn(r.stats));
  const perStep = key => medOf(rows, r => r.score[key][1] / r.stats.events);
  return {
    name, runs: rows.length, inputs: sum(rows, r => r.stats.events),
    cpu: field(v => v.cpu), idle: field(v => v.idleCpu), hz: field(v => v.actualHz),
    thread: field(v => v.cpuMs), gpuTask: perStep('graphics'), raster: perStep('raster'),
    p95: field(v => v.ms.p95), p99: field(v => v.ms.p99),
    peak: max(rows.map(r => r.stats.ms.max)), slow: sum(rows, r => r.stats.ms.over50),
  };
};
assert.equal(new Set(render.map(r => r.tag)).size, render.length);
const opt = { base: [], macd: [2], rsi: [4], both: [2, 4] };
for (const r of render) {
  const v = r.stats, [name] = r.tag.split('_');
  const split = Object.hasOwn(opt, name);
  const native = name.startsWith('actual');
  const revised = /^(standard|merged)(Load)?$/.test(name);
  assert.equal(r.entry, split || native ? prev.version : revised ? 'live-CAUxN_Ia.js' : 'live-BY8tGV88.js');
  assert.ok(r.visible === 'visible' && r.connected && v.focus && !v.lost && !v.exceptions);
  assert.ok(r.canvas[0] > 35 && r.canvas.slice(1).every(x => x > 40));
  if (native) {
    const dpr = Number(name.slice(6)) / 100;
    assert.equal(r.size[2], dpr);
    assert.ok(Math.abs(r.size[0] - 1702) <= 2 && Math.abs(r.size[1] - 1009) <= 2);
    assert.equal(r.dims.length, 2);
    for (const list of r.dims) {
      assert.equal(list.length, 6);
      for (const [w, h, x, y, ratio] of list) {
        assert.equal(ratio, dpr);
        assert.ok(Math.abs(w - x * dpr) <= 1.1 && Math.abs(h - y * dpr) <= 1.1);
      }
    }
  } else {
    assert.deepEqual(r.range, ['1m', 2.46154, 24]);
    assert.deepEqual(r.size, [1702, 1009, 1.5]);
  }
  assert.equal(v.events, 256);
  assert.equal(v.hz, 120);
  assert.equal(v.charts, 1);
  assert.equal(r.tag, v.tag);
  assert.equal(v.ms.n, r.spacing.length);
  assert.equal(v.ms.p99, p99(r));
  assert.equal(v.ms.max, max(intervals(r)));
  assert.equal(v.ms.over50, intervals(r).filter(x => x > 50).length);
  assert.ok(r.score.raster[1] > 0 && r.score.raster[1] <= r.score.graphics[1]);
  assert.equal(v.ms.p95, q(intervals(r), .95));
  assert.equal(v.ms.over33, intervals(r).filter(ms => ms > 1000 / 30).length);
  assert.deepEqual(r.mode, Array.from({ length: 6 }, (_, i) => +(opt[name] ?? []).includes(i)));
  if (split) {
    if (rowNo(r) >= 5) assert.ok(v.idleCpu <= 15);
  } else if (!native) {
    assert.ok(revised || /^(outline|solid)(Load)?$/.test(name));
    for (const s of r.opt) {
      assert.equal(s.outline, revised || name.startsWith('outline'));
      if (revised) {
        assert.equal(s.guard, name.startsWith('merged'));
        assert.equal(r.opt[1].merged > 0, s.guard);
      }
      assert.equal(s.type, 'Candlestick');
      assert.equal(s.custom, 0);
      assert.equal(s.colors[0], s.colors[1]);
      assert.equal(s.colors[2], s.colors[3]);
      assert.ok(s.length >= 1400 && Math.abs(s.spacing - 1184 / 481) < 0.001);
    }
    if (name.endsWith('Load')) {
      assert.ok(r.work[0] === 40 && r.work[1] > 0 && !r.work[4]);
      assert.deepEqual(r.pressure.long.map(x => x[1]), intervals(r).filter(g => g > 50));
      assert.equal(r.pressure.peak[1], v.ms.max);
      assert.ok(r.pressure.main <= v.ms.max && r.pressure.graphics <= v.ms.max);
    }
  }
}
assert.equal(render.filter(r => r.dims).length, 6);
assert.ok(scene('base').length === 10 && scene('both').length === 10);
assert.equal(scene('outline').length, 6);
assert.equal(scene('outlineLoad').length, 4);
assert.equal(render.length, 74);
assert.equal(sum(render, r => r.stats.ms.over50), 176);
assert.ok(render.every(r => r.stats.ms.over50 === 0 || r.tag.includes('Load_')));
assert.equal(runs.length + render.length, 268);
assert.equal(sum(render, r => r.stats.events) + sum(runs, r => r.input), 74752);
assert.equal(sum([...render, ...runs], r => r.spacing.length), 76015);
assert.equal(sum(render, r => r.stats.ws['1m'] ?? 0) + sum(runs, r => r.klines.length), 465);
const testSet = (name, predicate) => report(name, scene(name).filter(predicate));
console.table(Object.keys(opt).map(k => testSet(k, r => rowNo(r) <= 4)));
console.table(['base', 'both'].map(k => testSet(k, r => rowNo(r) >= 5)));
console.table(['base', 'both'].map(k => testSet(k, r => rowNo(r) >= 5 && rowNo(r) !== 7)));
console.table(['outline', 'solid', 'outlineLoad', 'solidLoad', 'standard', 'merged', 'standardLoad', 'mergedLoad', 'actual100', 'actual200', 'actual250'].map(k => report(k, scene(k))));
for (const [a, b] of [['outline', 'solid'], ['outlineLoad', 'solidLoad'], ['standard', 'merged'], ['standardLoad', 'mergedLoad']]) {
  const earlier = scene(a), later = scene(b);
  assert.deepEqual(earlier.map(rowNo), later.map(rowNo));
  const lower = fn => sum(earlier, (r) => Number(fn(later.find(z => rowNo(z) === rowNo(r))) < fn(r)));
  console.log(b, { pairs: earlier.length, lowerP99: lower(p99), lowerCPU: lower(r => r.stats.cpuMs),
    lowerRaster: lower(r => r.score.raster[1]), higherThroughput: lower(r => -r.stats.actualHz) });
}
console.log('Drawing tests', { runs: render.length, frames: sum(render, r => r.spacing.length),
  inputs: sum(render, r => r.stats.events), klines: sum(render, r => r.stats.ws['1m'] ?? 0) });

const images = JSON.parse(contents('./pixels.json'));
assert.equal(images.replay.length, 3);
for (const [i, sample] of images.replay.entries()) {
  assert.deepEqual(sample.map(p => p.pane), [0, 2, 4]);
  for (const pane of sample) {
    assert.equal(pane.restores, 0);
    assert.ok(pane.ops > 500 && pane.stats.lineTo && pane.stats.fillRect);
    assert.ok(pane.vs.count > 0 && pane.vs.peak <= (pane.pane ? 3 : 5));
    assert.equal(pane.vs.over8, 0);
    assert.equal((i < 2 ? pane.control : pane.cpu).count, 0);
    assert.deepEqual(pane.vs, i < 2 ? pane.cpu : pane.control);
  }
}
for (const panel of [0, 2, 4]) {
  const stats = images.replay.flat().filter(r => r.pane === panel);
  console.log('Canvas replay', panel, bounds(stats.map(r => r.vs.count)), max(stats.map(r => r.vs.peak)));
}
const matches = images.borders.filter(r => r.stable);
for (const row of matches) {
  assert.ok(row.bars > 10 && row.position >= row.layout[4] && row.position <= row.layout[5]);
  assert.deepEqual(row.control, [0, 0, 0]);
  assert.deepEqual(row.diff, row.recheck);
  assert.ok(row.layout[0] > 900 && row.layout[1] > 300);
}
const byScale = [...new Set(images.borders.map(r => r.dpr))];
for (const dpr of byScale) {
  const checked = matches.filter(r => r.dpr === dpr);
  const style = name => checked.filter(r => r.colors === name);
  const normal = style('normal');
  const different = group => group.filter(r => r.diff[0]).length;
  assert.equal(new Set(checked.map(r => r.colors + '-' + r.spacing)).size, checked.length);
  assert.ok(different(style('different')) > 0, 'negative control failed at ' + dpr);
  console.log('Border versus fill', {
    dpr, stable: checked.length, solid: normal.length,
    mismatches: different(normal), hollow: different(style('hollow')),
    translucent: different(style('alpha')), otherBorder: different(style('different')),
  });
}

assert.equal(matches.length, 105);
assert.equal(matches.filter(r => r.colors === 'normal' && r.diff[0]).length, 20);
const guarded = images.guard.filter(r => r.stable);
const checks = guarded.filter(r => r.colors !== 'negative');
const negative = guarded.filter(r => r.colors === 'negative');
assert.equal(checks.length, 105);
assert.equal(negative.length, 10);
assert.equal(checks.filter(r => r.merged[1] > 0).length, 55);
for (const dpr of [1, 1.25, 1.5, 2, 2.5]) {
  const rows = checks.filter(r => r.dpr === dpr);
  const key = r => r.colors + '-' + r.spacing;
  assert.equal(rows.length, 21);
  assert.deepEqual(rows.map(key).sort(), matches.filter(r => r.dpr === dpr).map(key).sort());
  assert.equal(negative.filter(r => r.dpr === dpr && r.diff[0] > 0).length, 2);
}
for (const r of guarded) {
  assert.ok(r.bars > 10 && r.position >= r.layout[4] && r.position <= r.layout[5]);
  assert.ok(Math.abs(r.layout[2] - r.spacing) < 1e-5);
  assert.ok(Math.abs(r.layout[0] / r.dpr - 1184) <= 2);
  assert.deepEqual(r.control, [0, 0, 0]);
  assert.deepEqual(r.diff, r.recheck);
  assert.equal(r.merged[0] + r.merged[2], 0);
  if (r.colors !== 'negative') assert.deepEqual(r.diff, [0, 0, 0]);
  if (['different', 'alpha', 'negative'].includes(r.colors)) assert.equal(r.merged[1], 0);
}
console.log('Preserving original edges', {
  stable: checks.length, exercised: checks.filter(r => r.merged[1]).length,
  negativeControls: negative.length, retries: images.guard.length - guarded.length,
});
// Reconcile a second, independent metric with the animation callback data.
// These are per-run maxima over different windows, not matched event pairs.
const dispatchRuns = lines('./dispatch.ndjson');
const recorded = [...runs.filter(r => r.hot), ...render];
assert.equal(dispatchRuns.length, 141);
assert.deepEqual(dispatchRuns.map(r => r.tag).sort(), recorded.map(r => r.tag).sort());
assert.equal(sum(dispatchRuns, r => r.moves), 37120);
assert.equal(dispatchRuns.filter(r => r.dispatchGapMs > 50).length, 27);
for (const r of dispatchRuns) {
  const source = recorded.find(s => s.tag === r.tag);
  assert.equal(r.moves, source.input ?? source.stats.events);
  assert.equal(r.peak, max(intervals(source)));
  assert.equal(r.dispatchGapMs > 50, r.peak > 50);
  assert.ok(Number.isFinite(r.mainTaskMs) && Number.isFinite(r.graphicsTaskMs));
  assert.ok(Number.isFinite(r.rasterMs) && r.rasterMs <= r.graphicsTaskMs);
}
const inspected = dispatchRuns.find(r => r.tag === capture.tag);
for (const field of ['dispatchGapMs', 'mainTaskMs', 'graphicsTaskMs', 'rasterMs', 'firstForwardMs', 'lastBeginRequestMs']) {
  assert.equal(inspected[field], move[field]);
}
console.log('Timing checks passed.');
