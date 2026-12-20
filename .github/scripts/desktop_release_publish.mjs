// Only the tag-push publish job calls this entry point. Local tests supply a
// fake gh transport, including for tag resolution and paginated asset reads.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { appendFileSync, closeSync, openSync, readFileSync, readSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { EXPECTED_PACKAGES } from "./desktop_release.mjs";

function digest(file) {
  const hash = createHash("sha256");
  const buffer = Buffer.alloc(1024 * 1024);
  const fd = openSync(file, "r");
  try {
    for (;;) {
      const length = readSync(fd, buffer);
      if (!length) return "sha256:" + hash.digest("hex");
      hash.update(buffer.subarray(0, length));
    }
  } finally { closeSync(fd); }
}

function verifiedAssets(directory, version, commit) {
  const sums = readFileSync(path.join(directory, "SHA256SUMS"), "utf8").trim().split(/\r?\n/);
  const manifests = JSON.parse(readFileSync(path.join(directory, "build-manifests.json"), "utf8"));
  const expected = new Map();
  for (const platform of EXPECTED_PACKAGES) {
    const matches = manifests.filter(m => m.platform === platform.platform && m.arch === platform.arch);
    if (matches.length !== 1 || matches[0].commit !== commit) throw new Error("Build manifest commit mismatch");
    for (const name of platform.files(version)) {
      const hash = digest(path.join(directory, name));
      if (!sums.includes(hash.slice(7) + "  " + name)) throw new Error("Package checksum mismatch: " + name);
      expected.set(name, hash);
    }
  }
  if (sums.length !== expected.size || manifests.length !== EXPECTED_PACKAGES.length) {
    throw new Error("Unexpected release manifest entries");
  }
  for (const name of ["SHA256SUMS", "build-manifests.json"]) expected.set(name, digest(path.join(directory, name)));
  return expected;
}

export function publishDraft({ version, tag, commit, prerelease = false, directory, gh }) {
  if (!/^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$/.test(version) || tag !== "v" + version
    || !/^[0-9a-f]{40}$/.test(commit)) throw new Error("Invalid release identity");
  const expected = verifiedAssets(directory, version, commit);
  const files = [...expected.keys()].map(name => path.join(directory, name));
  const metadata = ["--title", "CandleScope " + version, "--notes-file", path.join(directory, "release-notes.md")];
  const api = (route, ...flags) => JSON.parse(gh("api", "repos/{owner}/{repo}/" + route, ...flags));
  const list = route => api(route + "?per_page=100", "--paginate", "--slurp").flat();

  function requireTag() {
    const ref = api("git/ref/tags/" + tag);
    let object = ref.object;
    for (let n = 0; object.type === "tag" && n < 8; n++) {
      if (!/^[0-9a-f]{40}$/.test(object.sha)) throw new Error("Invalid annotated tag");
      object = api("git/tags/" + object.sha).object;
    }
    if (ref.ref !== "refs/tags/" + tag || object.type !== "commit" || object.sha !== commit) {
      throw new Error("Release tag no longer points to the assembled commit");
    }
  }

  function inspectDraft(complete, id) {
    const matches = list("releases").filter(item => item.tag_name === tag);
    if (!matches.length && !complete) return null;
    const draft = matches[0];
    if (matches.length !== 1 || draft.draft !== true || (id !== undefined && draft.id !== id)) {
      throw new Error("Release was published, replaced or is unavailable");
    }
    const remaining = new Map(expected);
    for (const asset of list("releases/" + draft.id + "/assets")) {
      const hash = remaining.get(asset.name);
      // Refuse the refresh rather than deleting a maintainer's extra file.
      if (!hash) throw new Error("Unexpected asset in release draft: " + JSON.stringify(asset.name));
      if (complete && (asset.state !== "uploaded" || asset.digest !== hash)) {
        throw new Error("Draft asset failed verification: " + asset.name);
      }
      remaining.delete(asset.name);
    }
    if (complete && remaining.size) throw new Error("Draft assets missing: " + [...remaining.keys()].join(", "));
    return draft;
  }

  const current = inspectDraft(false);
  requireTag();
  if (current) {
    gh("release", "upload", tag, ...files, "--clobber");
    inspectDraft(true, current.id);
    requireTag();
    gh("release", "edit", tag, ...metadata);
  } else {
    gh("release", "create", tag, "--draft", "--verify-tag", ...metadata, ...(prerelease ? ["--prerelease"] : []), ...files);
  }
  const verified = inspectDraft(true, current?.id);
  requireTag();
  return verified.html_url;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { VERSION, TAG, COMMIT, PRERELEASE, GITHUB_STEP_SUMMARY } = process.env;
  const url = publishDraft({
    directory: "release", version: VERSION, tag: TAG, commit: COMMIT, prerelease: PRERELEASE === "true",
    gh: (...args) => execFileSync("gh", args, { encoding: "utf8", maxBuffer: 32 * 1024 * 1024 }),
  });
  appendFileSync(GITHUB_STEP_SUMMARY, "Draft release " + TAG + " is ready for review: " + url + "\n");
}
