// Node 24. No network calls or dependencies. Recalculate from the drag intervals.
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";

const read = name => readFileSync(new URL(name, import.meta.url), "utf8").trim();
const rows = read("./runs.ndjson").split(/\r?\n/).map(line => JSON.parse(line));
const round = n => +n.toFixed(3);
const sum = (items, get = x => x) => items.reduce((n, item) => n + get(item), 0);
const med = items => {
  const a = items.toSorted((x, y) => x - y);
  return a.length ? round((a[(a.length - 1) >> 1] + a[a.length >> 1]) / 2) : null;
};
const q = (items, k) => items.toSorted((x, y) => x - y)[Math.ceil(items.length * k) - 1];
const streams = row => sum(Object.values(row.ws));
const builds = {
  pre: { stock: "live-DLML6RgM.js", observe: "live-DNbRzjNE.js" },
  post: { stock: "live-ghFokTAf.js", observe: "live-Cir3Yrj4.js" },
};

const sizes = {
  fixed_single: 12, fixed_quad: 6, fixed_macd: 6, quiet_single: 6, fixed_single40: 4,
  obs_fast: 6, obs_equal: 6, obs_macd: 4, cold_main: 2, cold_macd: 2,
};
const groups = new Map();
const ids = new Set(rows.map(r => r.tag));
assert.equal(rows.length, 108);
assert.equal(sum(rows, r => r.events), 26400);
assert.equal(sum(rows, r => r.frames.length), 33688);
assert.equal(ids.size, rows.length);
for (const row of rows) {
  const [, scenario, version, pair] = row.tag.match(/^(.+)_(pre|post)_(\d+)$/);
  assert.ok(Object.hasOwn(sizes, scenario) && Number(pair) >= 1 && Number(pair) <= sizes[scenario]);
  const peer = scenario + "_" + (version === "pre" ? "post" : "pre") + "_" + pair;
  assert.ok(ids.has(peer), "unpaired run " + row.tag);
  const cohort = scenario + "_" + version;
  if (!groups.has(cohort)) groups.set(cohort, []);
  groups.get(cohort).push(row);
  assert.equal(row.version, builds[version][row.links ? "observe" : "stock"]);
  assert.ok(row.connected && row.focus && row.visible, row.tag);
  assert.equal(row.exceptions, 0);
  assert.ok(row.frames.length > 30 && row.frames.every(x => Number.isFinite(x) && x > 0));
  assert.ok(row.idle <= (scenario.startsWith("quiet_") ? 15 : 25) && row.wait >= 1, row.tag);
  assert.equal(row.events, row.input);
  assert.equal(row.charts, scenario.includes("single") ? 1 : 4);
  const paced = scenario === "obs_equal" || scenario === "fixed_single40";
  assert.equal(row.input, paced ? 200 : scenario === "obs_macd" ? 240 : 256);
  assert.equal(row.target, paced ? 40 : 120);
  assert.ok(row.klines.every(([at]) => at >= 0 && at <= row.duration));
  assert.ok(row.load.length && row.load.every(([cpu, app]) => cpu >= 0 && cpu <= 100 && app >= 0));
  assert.equal(row.klines.filter(([, bucket]) => /^\d+m$/.test(bucket)).length, streams(row));
  assert.equal(row.slow.length, row.frames.filter(t => t > 1000 / 30).length);
  assert.ok(streams(row) > 0, row.tag);
  assert.equal(row.pane, scenario.endsWith("macd") ? 1 : 0);
  assert.ok(row.thread > 0 && row.duration > 0);
  if (row.links) {
    assert.equal(row.noreset, scenario.startsWith("cold_"));
    assert.deepEqual(row.startSpans, row.noreset ? [480, 480, 7560, 15120] : [480, 480, 480, 480]);
    assert.deepEqual(row.periods, ["1m", "5m", "15m", "30m"]);
    assert.ok(row.ind.every(n => n === 5) && row.draw.every(n => n === 8));
    assert.ok(row.bars.every(n => n >= 500));
    assert.equal(row.charts, 4);
    assert.equal(row.links.miss.length, 0, row.tag);
    assert.equal(row.links.sent, row.links.complete);
    assert.equal(row.counts.dateRangePublishes, row.links.sent);
    assert.equal(row.counts.viewportTargetDeliveries, 3 * row.links.sent);
    assert.equal(row.counts.crosshairTargetDeliveries, 3 * row.links.cursor);
    assert.equal(row.links.hits.length, row.links.dispatch.length);
    assert.ok(row.links.hits.length <= row.links.complete);
    assert.ok(row.links.sent > 0 && row.links.cursor > 0 && row.links.hits.length > 0);
    assert.ok(!row.issue && !row.counts.viewportTargetFailures && !row.counts.crosshairTargetFailures);
    assert.ok(row.diff.length === 3 && row.diff.every(x => x <= 0.001));
    assert.deepEqual(row.checked, [60, 300, 900, 1800].map(slot => [slot, true, 9, 0]), row.tag);
  } else {
    assert.deepEqual(row.size, [1702, 1009, 1.5]);
    const source = row.ranges.find(r => r[0] === "1m");
    assert.equal(source[1], row.charts === 1 ? 2.46154 : 1.13098, row.tag);
    assert.equal(source[2], 24, row.tag);
    assert.equal(row.ranges.length, row.charts);
    if (row.charts === 4) assert.deepEqual(row.ranges.map(r => r[1]), [1.13098, 5.60825, 1.07723, 1.07723]);
    assert.ok(row.endPixels.every(n => n > 0));
    assert.ok(row.names.length === row.charts && row.names.every(n => n === 5));
    assert.ok(row.pixels.length === row.charts && row.pixels.every(([drawing, macd, rsi]) =>
      drawing > 35 && macd >= 40 && rsi >= 40));
  }
}
function summarize(group, data) {
  const frames = data.flatMap(r => r.frames);
  const single = get => med(data.map(get));
  const slow = threshold => frames.filter(x => x > threshold).length;
  const intervals = (r, k) => q(r.frames, k);
  const follow = r => q(r.links.hits, .99);
  assert.ok(sum(data, streams) > 0, group);
  return {
    group, runs: data.length, moves: sum(data, r => r.events),
    idle: single(r => r.idle), cpu: single(r => r.cpu), hz: single(r => r.hz),
    thread: single(r => r.thread), p95: single(r => intervals(r, .95)), p99: single(r => intervals(r, .99)),
    max: Math.max(...frames), over33: slow(1000 / 30), over50: slow(50), n: frames.length,
    rate33: round(100 * slow(1000 / 30) / frames.length), rate50: round(100 * slow(50) / frames.length),
    ws: sum(data, streams), follow99: data[0].links ? single(follow) : null,
  };
}
console.table([...groups].map(([name, data]) => summarize(name, data)));
const tracked = rows.filter(r => r.links);
const sent = sum(tracked, r => r.links.sent);
assert.equal(sent, 8620);
assert.equal(tracked.length, 40);
assert.equal(sum(tracked, r => r.counts.crosshairTargetDeliveries), 28563);
console.log({
  runs: rows.length, inputEvents: sum(rows, r => r.events), klineMessages: sum(rows, streams),
  idleRange: [Math.min(...rows.map(r => r.idle)), Math.max(...rows.map(r => r.idle))],
  crosshairDeliveries: sum(tracked, r => r.counts.crosshairTargetDeliveries),
  sent, matchedTargets: sum(tracked, r => r.links.complete * 3),
  candlesChecked: sum(tracked, r => r.checked.length),
  outputsChecked: sum(tracked, r => sum(r.checked, x => x[2])),
});

const entry = JSON.parse(read("./batch.json"));
assert.equal(entry.verified, 240);
for (const charts of [1, 4]) {
  const data = entry.results.filter(r => r.charts === charts);
  assert.equal(data.length, 6);
  assert.ok(data.every(r => r.idle <= 25 && r.pairs.length === 6));
  const pairs = data.flatMap(r => r.pairs);
  const ms = [0, 1].map(i => med(pairs.map(p => p[i])));
  console.log("Queue timing", { charts, pairs: pairs.length, ms, faster: pairs.filter(([a, b]) => b < a).length });
}

function pairsFor(name, lowOnly = false) {
  const old = groups.get(name + "_pre");
  const newer = groups.get(name + "_post");
  assert.equal(old.length, newer.length);
  return old.map(a => [a, newer.find(r => r.tag === a.tag.replace("_pre_", "_post_"))])
    .filter(([a, b]) => !lowOnly || Math.max(a.cpu, b.cpu) <= 25);
}

for (const name of new Set([...groups.keys()].map(k => k.replace(/_(pre|post)$/, "")))) {
  const pairs = pairsFor(name);
  assert.equal(pairs.length, sizes[name]);
  const quiet = pairsFor(name, true);
  const p99 = r => q(r.frames, .99);
  const improved = pairs.filter(([a, b]) => p99(b) < p99(a)).length;
  const peaks = pairs.map(pair => pair.map(r => Math.max(...r.frames)));
  console.log(name, {
    pairs: pairs.length,
    improved, peakImproved: peaks.filter(([a, b]) => b < a).length,
    medianPeak: [0, 1].map(i => med(peaks.map(p => p[i]))),
    bothAtMost25Percent: quiet.length,
    quietP99: [0, 1].map(i => med(quiet.map(p => p99(p[i])))),
  });
}
