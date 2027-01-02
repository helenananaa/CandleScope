// Run with Node 24. Only reads the local, aggregate QA evidence. No market access.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const rows = readFileSync(new URL("./runs.ndjson", import.meta.url), "utf8")
  .trim().split(/\r?\n/).map(line => JSON.parse(line));
const median = data => {
  const sorted = data.filter(Number.isFinite).toSorted((a, b) => a - b);
  if (!sorted.length) return null;
  return +((sorted[(sorted.length - 1) >> 1] + sorted[sorted.length >> 1]) / 2).toFixed(4);
};
const quantile = (values, p) => values.toSorted((a, b) => a - b)[Math.ceil(values.length * p) - 1];
const sum = (items, f) => items.reduce((n, item) => n + f(item), 0);
assert.equal(rows.length, 130);
assert.equal(new Set(rows.map(row => row.tag)).size, rows.length);
const checked = JSON.parse(readFileSync(new URL("./key-checks.json", import.meta.url), "utf8"));
assert.equal(sum(checked, row => row.compared), 910);
assert.ok(checked.every(row => row.compared === row.keys && row.mismatch === 0 && row.serials === 1));
const profiles = JSON.parse(readFileSync(new URL("./profiles.json", import.meta.url), "utf8"));
for (const profile of profiles) {
  const trial = rows.find(row => row.tag === profile.tag);
  assert.ok(trial.trace && trial.profile && Math.abs(profile.perfAlignmentMs) < 1);
  assert.equal(trial.ms.max, profile.slow[0].gap);
}
const official = rows.filter(r => r.cohort === "release");
assert.equal(official.length, 13);
assert.equal(sum(official, r => r.events), 3328);
assert.equal(sum(official, r => r.klines.length), 80);
const longFrames = official.flatMap(r => r.loops);
assert.equal(longFrames.length, 24);
assert.equal(longFrames.filter(f => f[2].some(task => task[1].includes("indicatorComputeController"))).length, 23);
const tracked = rows.filter(r => r.cohort === "linkedExperiment" || r.cohort === "fixedDuration");
assert.equal(tracked.length, 24);
assert.equal(sum(tracked, row => row.controls.all), 4952);
assert.equal(sum(tracked, row => sum(row.legend, cell => cell.checks)), 864);
for (const r of rows) {
  assert.equal(r.exceptions, 0, r.tag);
  assert.equal(r.focus, true, r.tag);
  assert.equal(r.events, r.idle ? 0 : r.steps, r.tag);
  assert.equal(r.frames.length, r.ms.n, r.tag);
  for (const [key, p] of [["med", .5], ["p95", .95], ["p99", .99], ["max", 1]]) {
    assert.ok(Math.abs(quantile(r.frames, p) - r.ms[key]) < .011, r.tag + " " + key);
  }
  assert.equal(r.frames.filter(t => t > 1000 / 30).length, r.ms.over33, r.tag);
  assert.equal(r.frames.filter(t => t > 50).length, r.ms.over50, r.tag);
  assert.equal(r.ms.over33, r.slow.length, r.tag);
  if (r.stock) {
    for (const k of r.charts === 4 ? ["1m","5m","15m","30m"] : ["1m"]) assert.ok(r.ws[k] > 0, r.tag);
    if (r.cohort === "orderbook") {
      assert.ok(r.clean.plotWidths.every(w => w === 544));
      assert.equal(Boolean(r.ws["order-book"]), r.condition === "bookOn");
    }
    assert.ok(r.clean.connectedBefore && r.clean.connectedAfter, r.tag);
    assert.equal(r.clean.plots.length, r.charts);
    assert.ok(r.clean.paneNames.flat().every(Boolean), r.tag);
    for (const plots of r.clean.plots) {
      assert.equal(plots.length, 3);
      assert.ok(plots[0][1] > 35 && plots[1][0] > 40 && plots[2][0] > 40);
    }
    continue;
  }
  assert.ok(r.online && !r.issue && (r.idle || r.changed), r.tag);
  assert.equal(r.delta.viewportTargetFailures + r.delta.crosshairTargetFailures, 0, r.tag);
  if (r.delta.dateRangePublishes > 0) {
    assert.ok(r.finalDiff.every(value => value <= .00101), r.tag);
    assert.equal(r.delta.viewportTargetDeliveries, r.delta.dateRangePublishes * 3, r.tag);
  }
  if (r.ind === 5) assert.ok(r.ends.every(e => e[3] === 5 && e[4].join(",") === "3,1"), r.tag);
  if (/^qF(?:ixed)?_/.test(r.tag)) {
    assert.equal(r.controls.count, r.controls.broadcasts, r.tag);
    assert.equal(r.controls.all, r.controls.broadcasts, r.tag);
    assert.equal(r.legend.length, 4, r.tag);
    assert.ok(r.legend.every(x => x.ok && x.checks === 9 && !x.errors.length), r.tag);
    for (const p of r.paneTimes) {
      assert.equal(Boolean(p[4]), /_(pane|both)_/.test(r.tag) && Boolean(p[3]), r.tag);
    }
  }
  if (/^[sq]F(?:ixed)?_/.test(r.tag)) {
    for (const d of r.demands) {
      assert.equal(d[3], 10, r.tag);
      assert.equal(d[4], /_(keys|both)_/.test(r.tag) ? 1 : 10, r.tag);
    }
  }
}
const cohorts = Object.groupBy(rows, r => r.cohort);
for (const [cohort, items] of Object.entries(cohorts)) {
  if (cohort === "exploration") continue;
  if (cohort === "quiet") assert.ok(items.every(r => r.idleCpu <= 17));
  if (cohort !== "policies") assert.ok(items.every(r => r.idleCpu <= 25), cohort);
  const byVariant = Object.groupBy(items, r => r.condition);
  const result = Object.entries(byVariant).map(([condition, series]) => {
    const costs = series.flatMap(r => r.demands);
    const displayed = series.flatMap(r => r.displays).filter(e => e[2] === "tick");
    const slow = series.flatMap(r => r.slow);
    const over50 = slow.filter(e => e[1] > 50);
    const linked = series.filter(r => r.controls && r.delta.dateRangePublishes);
    return {
      condition, runs: series.length, inputs: sum(series, r => r.events),
      idle: median(series.map(r => r.idleCpu)), load: median(series.map(r => r.cpu)),
      hz: median(series.map(r => r.actualHz)), cpuMs: median(series.map(r => r.cpuMs)),
      interval: median(series.map(r => r.ms.med)), p95: median(series.map(r => r.ms.p95)),
      p99: median(series.map(r => r.ms.p99)), max: Math.max(...series.map(r => r.ms.max)),
      frames: sum(series, r => r.frames.length), over33: slow.length, over50: over50.length,
      demand50: series[0].stock ? null : over50.filter(e => e[2] >= 5).length,
      display50: series[0].stock ? null : over50.filter(e => e[3] >= 5).length,
      mainKey: median(costs.filter(e => e[1] === "1m").map(e => e[5])),
      peerKey: median(costs.filter(e => e[1] !== "1m").map(e => e[5])),
      peerTick: median(displayed.filter(e => e[1] !== "cell-1").map(e => e[3])),
      published: linked.length ? sum(linked, r => r.controls.count) : null,
      confirmed: linked.length ? sum(linked, r => r.controls.all) : null,
      linkP99: median(linked.map(r => r.controls.received.p99)),
    };
  });
  console.log(cohort, JSON.stringify(result));
}
console.log("Verified", rows.length, "runs.");
