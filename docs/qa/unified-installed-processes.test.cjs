const assert = require("node:assert/strict");
const test = require("node:test");
const { parseProcessTable, trackInstalledProcesses } = require("./unified-installed-processes.cjs");

// A replaceable fake for the process table the tracker enumerates.
function fakeTable(rows) {
  const table = { rows };
  table.read = () => table.rows.map(row => ({ ...row }));
  return table;
}

const pids = rows => rows.map(row => row.pid).sort((a, b) => a - b);
const win = (pid, parent, started, name) => ({ pid, parent, started: String(started), name });

// PR #804 run 48731923597: a tracked process got PID 728, which a boot-time
// smss.exe held before it exited. Its orphans still name 728 as parent.
const boot = 134080000000000000n;
const app = 134090000000000000n;
const bootProcesses = (started = boot) => [
  win(4, 0, started, "System"),
  win(736, 728, started + 10n, "csrss.exe"),
  win(860, 728, started + 20n, "wininit.exe"),
  win(952, 860, started + 30n, "services.exe"),
  win(812, 952, started + 40n, "svchost.exe"),
];

test("Windows orphans of a reused parent ID stay untracked when the reuse comes later", () => {
  // Their start times are later than the app's, as after a backward clock
  // step: being seen first is enough to keep them out.
  const table = fakeTable([...bootProcesses(app + 100n), win(4000, 3900, app, "CandleScope.exe")]);
  const tree = trackInstalledProcesses(4000, { platform: "win32", processTable: table.read });
  table.rows.push(
    win(728, 4000, app + 5n, "python.exe"),
    win(5100, 728, app + 7n, "python.exe"),
    win(5200, 5100, app + 9n, "conhost.exe"),
  );
  tree.observe();
  assert.deepEqual(pids(tree.remaining()), [728, 4000, 5100, 5200]);
  assert.equal(tree.size, 4);
});

test("Windows orphans of a reused parent ID stay untracked when the reuse is already there", () => {
  const table = fakeTable([
    ...bootProcesses(),
    win(4000, 3900, app, "CandleScope.exe"),
    win(728, 4000, app + 5n, "python.exe"),
    win(5100, 728, app + 7n, "python.exe"),
  ]);
  const tree = trackInstalledProcesses(4000, { platform: "win32", processTable: table.read });
  assert.deepEqual(pids(tree.remaining()), [728, 4000, 5100]);
});

test("a Windows child created after a backward clock step is tracked", () => {
  const table = fakeTable([win(4000, 3900, app, "CandleScope.exe")]);
  const tree = trackInstalledProcesses(4000, { platform: "win32", processTable: table.read });
  table.rows.push(win(4100, 4000, app - 50_000_000n, "python.exe"));
  tree.observe();
  table.rows.push(win(4200, 4100, app - 49_000_000n, "python.exe"));
  tree.observe();
  table.rows = table.rows.filter(row => row.pid !== 4000);
  assert.deepEqual(pids(tree.remaining()), [4100, 4200]);
});

test("a Windows child created in its owner's own tick is tracked", () => {
  const table = fakeTable([win(10, 1, app, "CandleScope.exe"), win(11, 10, app, "python.exe")]);
  assert.equal(trackInstalledProcesses(10, { platform: "win32", processTable: table.read }).size, 2);
});

test("macOS and Linux children are tracked even when a clock step makes them look older", () => {
  // These kernels reparent orphans, so a parent ID always names a live
  // parent; `lstart` is wall-clock time and is not compared.
  for (const platform of ["darwin", "linux"]) {
    const table = fakeTable([
      { pid: 10, parent: 1, started: "Fri Dec 11 09:05:03 2026", name: "CandleScope" },
      { pid: 11, parent: 10, started: "Fri Dec 11 09:04:10 2026", name: "python3" },
    ]);
    const tree = trackInstalledProcesses(10, { platform, processTable: table.read });
    table.rows.push({ pid: 12, parent: 11, started: "Fri Dec 11 09:04:00 2026", name: "python3" });
    tree.observe();
    assert.deepEqual(pids(tree.remaining()), [10, 11, 12], platform);
  }
});

test("a snapshot process that reuses a tracked ID is not reported or adopted", () => {
  const table = fakeTable([win(4000, 3900, app, "CandleScope.exe"), win(4100, 4000, app + 100n, "python.exe")]);
  const tree = trackInstalledProcesses(4000, { platform: "win32", processTable: table.read });
  assert.equal(tree.size, 2);
  table.rows = [win(4100, 3800, app + 900_000n, "powershell.exe"), win(4200, 4100, app + 900_100n, "conhost.exe")];
  tree.observe();
  assert.deepEqual(tree.remaining(), []);
  assert.equal(tree.size, 2);
});

test("a missing root fails loudly", () => {
  assert.throws(() => trackInstalledProcesses(1, { platform: "win32", processTable: () => [] }),
    /packaged app process is missing/);
});

test("both process table formats parse, including CRLF and spaced names", () => {
  assert.deepEqual(parseProcessTable(
    "4000 3900 134090000000000000 CandleScope.exe\r\n4100 4000 134090000000000100 Code Helper.exe\r\n",
    "win32",
  ), [
    { pid: 4000, parent: 3900, started: "134090000000000000", name: "CandleScope.exe" },
    { pid: 4100, parent: 4000, started: "134090000000000100", name: "Code Helper.exe" },
  ]);
  assert.deepEqual(parseProcessTable(
    "  101     1 Fri Dec  4 09:05:03 2026     /Applications/CandleScope.app/Contents/MacOS/CandleScope\n"
      + "  102   101 Fri Dec  4 09:05:04 2026     CandleScope Helper (Renderer)\n",
    "darwin",
  ), [
    { pid: 101, parent: 1, started: "Fri Dec  4 09:05:03 2026",
      name: "/Applications/CandleScope.app/Contents/MacOS/CandleScope" },
    { pid: 102, parent: 101, started: "Fri Dec  4 09:05:04 2026", name: "CandleScope Helper (Renderer)" },
  ]);
});

test("the live process table tracks this test process", () => {
  const tree = trackInstalledProcesses(process.pid);
  assert.ok(tree.remaining().some(row => row.pid === process.pid));
});
