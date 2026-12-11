const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");

function readProcessTable(platform = process.platform) {
  return platform === "win32"
    ? execFileSync("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command",
      "Get-CimInstance Win32_Process | Where-Object CreationDate | ForEach-Object { '{0} {1} {2} {3}' -f $_.ProcessId,$_.ParentProcessId,$_.CreationDate.ToFileTimeUtc(),$_.Name }"],
    { encoding: "utf8" })
    : execFileSync("ps", ["-axo", "pid=,ppid=,lstart=,comm="], {
      encoding: "utf8", env: { ...process.env, LC_ALL: "C" },
    });
}

function parseProcessTable(output, platform = process.platform) {
  const windows = platform === "win32";
  return output.trim().split("\n").flatMap(line => {
    const match = line.trim().match(windows ? /^(\d+)\s+(\d+)\s+(\d+)\s+(.+)$/ : /^(\d+)\s+(\d+)\s+(.{24})\s+(.+)$/);
    if (!match) return [];
    const [, pid, parent, started, name] = match;
    return [{ pid: Number(pid), parent: Number(parent), started, name }];
  });
}

function trackInstalledProcesses(rootPid, {
  platform = process.platform,
  processTable = () => parseProcessTable(readProcessTable(platform), platform),
} = {}) {
  // Process IDs can be reused between enumerations, especially by the
  // Windows process that takes the snapshot itself.
  //
  // Windows also keeps a process's parent ID after that parent exits, so a
  // tracked process that reuses the ID looks like the parent of older,
  // unrelated processes. A real child is never seen before its owner, and
  // such an orphan always predates the owner, so the snapshot each process
  // was first seen in orders them without the clock. Only when both first
  // appear in the same snapshot does Windows compare start times (FILETIME,
  // which a backward clock step can reorder). macOS and Linux reparent
  // orphans, so a parent ID there always names a live parent.
  const windows = platform === "win32";
  const firstSeen = new Map();
  let snapshots = 0;
  const seen = process => firstSeen.get(`${process.pid} ${process.started}`);
  const startedSince = (process, owner) => seen(process) > seen(owner)
    || (seen(process) === seen(owner) && (!windows || BigInt(process.started) >= BigInt(owner.started)));
  const tracked = new Map();
  function observe() {
    const all = processTable();
    snapshots++;
    for (const process of all) {
      const key = `${process.pid} ${process.started}`;
      if (!firstSeen.has(key)) firstSeen.set(key, snapshots);
    }
    const current = new Map(all.map(process => [process.pid, process]));
    if (!tracked.size) {
      const root = current.get(rootPid);
      assert.ok(root, "packaged app process is missing");
      tracked.set(rootPid, root);
    }
    for (let level = 0; level < 10; level++) {
      for (const process of all) {
        const owner = tracked.get(process.parent);
        if (owner && current.get(owner.pid)?.started === owner.started && startedSince(process, owner)) {
          tracked.set(process.pid, process);
        }
      }
    }
  }
  observe();
  return {
    observe,
    remaining: () => processTable().filter(process => tracked.get(process.pid)?.started === process.started),
    get size() { return tracked.size; },
  };
}

module.exports = { trackInstalledProcesses, parseProcessTable };
