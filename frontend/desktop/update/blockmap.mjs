import { gunzip } from "node:zlib";
import { promisify } from "node:util";

const unzip = promisify(gunzip);

// electron-builder's NSIS v2 maps describe one continuous file. Block hashes are
// only reuse hints. A signed whole-installer digest is mandatory after assembly.
export async function blocks(bytes, expectedSize) {
  const map = JSON.parse((await unzip(bytes, { maxOutputLength: 16 * 1024 * 1024 })).toString("utf8"));
  const file = map.files?.[0];
  if (map.version !== "2" || map.files?.length !== 1 || file?.offset !== 0
    || !Array.isArray(file.sizes) || !Array.isArray(file.checksums)
    || file.sizes.length > 260000 || file.sizes.length !== file.checksums.length) {
    throw new Error("Unsupported NSIS block map");
  }
  let offset = 0;
  const result = file.sizes.map((length, i) => {
    const hash = file.checksums[i];
    if (!Number.isSafeInteger(length) || length <= 0 || typeof hash !== "string" || !/^[a-zA-Z0-9+/]{24}$/.test(hash)) {
      throw new Error("Invalid NSIS block");
    }
    const start = offset;
    offset += length;
    return { start, length, hash };
  });
  if (offset !== expectedSize) throw new Error("Incomplete NSIS block map");
  return result;
}

// Offsets are in the old installer for copy operations, the new one for downloads.
// Coalesce changes separated by small runs of reused bytes to limit range requests.
export function planDelta(before, after) {
  const old = new Map(before.map(block => [block.hash, block]));
  const runs = [];
  for (const { start, length, hash } of after) {
    const previous = old.get(hash);
    const local = previous?.length === length;
    const offset = local ? previous.start : start;
    const last = runs.at(-1);
    if (last?.local === local && last.offset + last.length === offset) last.length += length;
    else runs.push({ local, offset, length });
  }
  const plan = [];
  let download = null;
  for (const run of runs) {
    if (!run.local) {
      if (download && run.offset - download.offset - download.length <= 256 * 1024) {
        download.length = run.offset + run.length - download.offset;
        while (plan.at(-1) !== download) plan.pop();
        continue;
      }
      download = run;
    }
    plan.push(run);
  }
  const remote = plan.filter(run => !run.local);
  const bytes = remote.reduce((n, run) => n + run.length, 0);
  const total = after.at(-1).start + after.at(-1).length;
  return remote.length <= 64 && bytes < total * 0.9 ? { plan, bytes } : null;
}
