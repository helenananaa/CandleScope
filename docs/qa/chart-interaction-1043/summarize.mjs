// Read one complete comparison. Medians give each gesture equal
// weight. Count frames over budget separately, since wheel gestures can
// span a different number of animation frames across versions.
import assert from "node:assert/strict";
import fs from "node:fs";

const median = values => {
  const v = values.toSorted((a, b) => a - b);
  return (v[Math.floor((v.length - 1) / 2)] + v[Math.floor(v.length / 2)]) / 2;
};
const total = (rows, key) => rows.reduce((sum, row) => sum + row[key], 0);
const summarize = rows => {
  const medians = Object.fromEntries(["threadMs", "scriptMs", "frameP95", "frameP99", "firstFrameMax", "ackP99", "layouts", "cpuPct"]
    .map(key => [key, median(rows.map(row => row[key]))]));
  return {
    ...medians, max: Math.max(...rows.map(r => r.frameMax)), frames: total(rows, "frames"),
    over8: total(rows, "frameOver8"), over16: total(rows, "frameOver16"),
  };
};
const isolated = process.argv[3] === "isolated";
const rows = fs.readFileSync(process.argv[2], "utf8").trim().split(/\r?\n/).map(line => JSON.parse(line));
const scenarios = Object.groupBy(rows, row => row.count + "-" + row.action);
const rounds = Math.max(...rows.map(row => row.pair));
const focus = rows[0].action === "blur";
const wheel = rows.every(r => r.count === 1 && r.action === "zoom" && r.wheel);
const paced = rows.every(r => r.count === 4 && r.action === "drag" && r.linked);
const oneCase = focus || wheel || rows.every(r => r.count === 1 && r.action === "hover")
  || rows.every(r => r.count === 4 && r.action === "drag");
assert.equal(Object.keys(scenarios).length, oneCase ? 1 : 7);
assert.equal(rows.length, rounds * (oneCase ? 2 : 14));
const background = rows.filter(row => isolated || row.version === "before").map(row => row.idleCpuPct);
console.log(JSON.stringify({
  rounds, idleMin: Math.min(...background), idleMedian: median(background), idleMax: Math.max(...background),
  activeBefore: median(rows.filter(r => r.version === "before").map(r => r.cpuPct)),
  activeAfter: median(rows.filter(r => r.version === "after").map(r => r.cpuPct)),
}));
for (const [key, gestures] of Object.entries(scenarios)) {
  const arm = version => gestures.filter(r => r.version === version).sort((a, b) => a.pair - b.pair);
  const before = arm("before"), after = arm("after");
  assert.equal(before.length, rounds);
  assert.equal(after.length, rounds);
  for (let i = 0; i < rounds; i++) {
    const a = before[i], b = after[i];
    assert.equal(a.pair, i + 1);
    if (focus) {
      assert.equal(a.blurs, 1);
      assert.equal(b.blurs, 1);
    } else {
      assert.equal(a.indicatorValues.length, a.count === 4 ? 4 : 0);
      assert.equal(a.priceTags.length, a.count);
    }
    for (const row of [a, b]) {
      const id = key + " pair " + row.pair + " " + row.version;
      if (paced) {
        assert.equal(row.linked.events, row.steps, id + " input count");
        assert.ok(row.linked.published > 0, id + " missing viewport changes");
        assert.equal(row.linked.completed, row.linked.published, id + " unconfirmed viewport changes");
        assert.equal(row.targetCalls, row.linked.published * (row.count - 1), id + " target calls");
      }
      if (wheel) assert.equal(row.wheel.events, row.steps, id + " wheel count");
    }
    assert.equal(a.startTime < b.startTime, a.pair % 2 === 1);
    if (!isolated) assert.equal(a.idleCpuPct, b.idleCpuPct);
    for (const field of ["browser", "level", "periods", "steps", "mode", "pair",
      "sourceTime", "range", "indicatorValues", "priceTags", "width"]) {
      assert.deepEqual(a[field], b[field], key + " pair " + a.pair + " " + field);
    }
  }
  if (focus) {
    const stats = arm => ({
      threadMs: median(arm.map(r => r.threadMs)),
      frameMax: median(arm.map(r => r.frameMax)), worst: Math.max(...arm.map(r => r.frameMax)),
      over16: total(arm, "frameOver16"),
    });
    console.log(JSON.stringify({ key, before: stats(before), after: stats(after),
      faster: before.filter((row, i) => row.threadMs > after[i].threadMs).length,
    }));
    continue;
  }
  const a = summarize(before), b = summarize(after);
  if (paced) {
    for (const [arm, summary] of [[before, a], [after, b]]) {
      const samples = arm.map(r => r.linked);
      summary.linked = {
        events: total(samples, "events"), published: total(samples, "published"), completed: total(samples, "completed"),
        hz: median(arm.map(r => r.actualHz)), max: Math.max(...samples.map(x => x.max)),
        ...Object.fromEntries(["p50", "p95", "p99", "includingDispatchP99"].map(k => [k, median(samples.map(x => x[k]))])),
      };
    }
  }
  if (wheel) {
    for (const [arm, summary] of [[before, a], [after, b]]) {
      const samples = arm.map(r => r.wheel);
      summary.wheel = {
        events: total(samples, "events"), paints: total(samples, "paints"),
        ...Object.fromEntries(["p50", "p95", "p99", "includingDispatchP99"].map(k => [k, median(samples.map(x => x[k]))])),
      };
    }
  }
  console.log(JSON.stringify({ key, before: a, after: b,
    threadPct: +((b.threadMs / a.threadMs - 1) * 100).toFixed(1),
    faster: before.filter((row, i) => row.threadMs > after[i].threadMs).length,
    pairedMedianMs: +median(before.map((row, i) => after[i].threadMs - row.threadMs)).toFixed(4),
    lowerP99: before.filter((row, i) => row.frameP99 > after[i].frameP99).length,
  }));
}
