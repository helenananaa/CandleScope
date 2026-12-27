import { createHash } from "node:crypto";
import { createReadStream } from "node:fs";
import { mkdir, open, readdir, rename, stat, unlink } from "node:fs/promises";
import path from "node:path";
import { blocks, planDelta } from "./blockmap.mjs";
import { MANIFEST, MAX_MANIFEST, setupName, stable, verifyManifest } from "./manifest.mjs";

export const installerPath = (directory, version) => path.join(directory, setupName(version));
const hosts = new Set(["github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com", "github-releases.githubusercontent.com"]);

export async function matches(file, descriptor, signal) {
  if ((await stat(file)).size !== descriptor.size) return false;
  const digest = createHash("sha256");
  for await (const bytes of createReadStream(file, { signal, highWaterMark: 1024 * 1024 })) digest.update(bytes);
  return digest.digest("hex") === descriptor.sha256;
}

// Use the desktop network stack (including system proxy), without cookies or auth.
// The only paths we fetch are derived from a stable CandleScope release tag.
async function* asset(client, version, name, size, range = null) {
  if (!stable(version)) throw new Error("Invalid version");
  const url = "https://github.com/helenananaa/CandleScope/releases/download/v" + version + "/" + name;
  const signal = AbortSignal.any([client.signal, AbortSignal.timeout(name.endsWith(".exe") ? 15 * 60_000 : 25_000)]);
  const span = range ? range.offset + "-" + (range.offset + range.length - 1) : null;
  const response = await client.fetch(url, {
    credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer", signal,
    headers: span ? { Range: "bytes=" + span } : {},
  });
  try {
    const target = new URL(response.url || url);
    if (target.protocol !== "https:" || !hosts.has(target.hostname) || target.port
      || response.status !== (range ? 206 : 200) || !response.body
      || (span && response.headers.get("content-range") !== "bytes " + span + "/" + size)) {
      throw new Error("Unexpected release response");
    }
    const limit = range?.length ?? size;
    let count = 0;
    for await (const bytes of response.body) {
      signal.throwIfAborted();
      count += bytes.length;
      if (count > limit) throw new Error("Release exceeds expected size");
      yield bytes;
    }
    if (name !== MANIFEST && count !== limit) throw new Error("Truncated release");
  } finally {
    if (!response.body?.locked) await response.body?.cancel().catch(() => {});
  }
}

export async function fetchManifest(client, version) {
  const chunks = [];
  for await (const bytes of asset(client, version, MANIFEST, MAX_MANIFEST)) chunks.push(bytes);
  return verifyManifest(Buffer.concat(chunks), version, client.publicKeys);
}

async function loadMap(client, manifest) {
  const { version, installer, blockmap } = manifest;
  const chunks = [];
  for await (const bytes of asset(client, version, setupName(version) + ".blockmap", blockmap.size)) chunks.push(bytes);
  const bytes = Buffer.concat(chunks);
  if (createHash("sha256").update(bytes).digest("hex") !== blockmap.sha256) throw new Error("Invalid block map hash");
  return blocks(bytes, installer.size);
}

async function delta(client, target) {
  const { cache, current, signal } = client;
  if (!cache || !(await stat(cache)).isFile()) return null;
  const previous = await fetchManifest(client, current);
  if (!await matches(cache, previous.installer, signal)) return null;
  const before = await loadMap(client, previous);
  return planDelta(before, await loadMap(client, target));
}

async function assemble(client, target, file, diff, progress) {
  const { signal } = client;
  const { version, installer } = target;
  const total = diff ? diff.bytes : installer.size;
  let received = 0;
  let last = 0;
  const kind = diff ? "delta" : "full";
  progress(kind, 0, total);
  const dest = await open(file, "wx");
  try {
    for (const run of diff?.plan ?? [null]) {
      signal.throwIfAborted();
      const source = run?.local
        ? createReadStream(client.cache, { start: run.offset, end: run.offset + run.length - 1, signal, highWaterMark: 1024 * 1024 })
        : asset(client, version, setupName(version), installer.size, run);
      for await (const bytes of source) {
        let offset = 0;
        while (offset < bytes.length) {
          const { bytesWritten } = await dest.write(bytes, offset, bytes.length - offset);
          if (!bytesWritten) throw new Error("Update write failed");
          offset += bytesWritten;
        }
        if (!run?.local) {
          received += bytes.length;
          if (Date.now() - last >= 150 || received === total) {
            last = Date.now();
            progress(kind, received, total);
          }
        }
      }
    }
    await dest.sync();
  } finally { await dest.close(); }
  progress("verifying", received, total);
  if (!await matches(file, installer, signal)) throw new Error("Update digest mismatch");
}

async function remove(file) {
  try { await unlink(file); } catch (error) { if (error.code !== "ENOENT") throw error; }
}

// Single writer, owned by the app main process. A partial file is never executable.
export async function download(client, target, progress) {
  const { directory, signal } = client;
  await mkdir(directory, { recursive: true });
  const saved = installerPath(directory, target.version);
  const part = path.join(directory, "installer.part");
  await remove(part);
  // A newer release supersedes e.g. a previously skipped 350 MB download.
  for (const item of await readdir(directory, { withFileTypes: true })) {
    const prior = /^CandleScope-(\d+\.\d+\.\d+)-windows-x64-setup\.exe$/.exec(item.name)?.[1];
    if (item.isFile() && stable(prior) && prior !== target.version) {
      await remove(installerPath(directory, prior));
    }
  }
  if (await matches(saved, target.installer, signal).catch(() => false)) return saved;
  signal.throwIfAborted();
  await remove(saved);
  try {
    let assembled = false;
    try {
      const diff = await delta(client, target);
      if (diff) {
        await assemble(client, target, part, diff, progress);
        assembled = true;
      }
    } catch (error) {
      signal.throwIfAborted();
      if (["ENOSPC", "EACCES", "EPERM", "EROFS"].includes(error.code)) throw error;
      await remove(part);
    }
    if (!assembled) await assemble(client, target, part, null, progress);
    signal.throwIfAborted();
    await rename(part, saved);
    return saved;
  } finally { await remove(part); }
}
