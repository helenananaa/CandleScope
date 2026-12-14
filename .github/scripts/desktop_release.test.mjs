import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { publishDraft } from "./desktop_release_publish.mjs";
import { absoluteLinks, assembleRelease, checkRelease, EXPECTED_PACKAGES, releaseBody, releaseNotesSection } from "./desktop_release.mjs";

const NOTES = `# Release notes

## 1.0.0 (2026-11-30)

### First public release

See [the macOS guide](docs/MACOS_DESKTOP.md) and [below](#going-back).

## Unreleased draft

Not this one.
`;

test("a release notes section is found by version, with or without a v or a date", () => {
  assert.match(releaseNotesSection(NOTES, "1.0.0"), /^### First public release/);
  assert.match(releaseNotesSection("## v1.0.0\n\nText\n", "1.0.0"), /^Text$/);
  assert.equal(releaseNotesSection(NOTES, "1.0"), null);
  assert.equal(releaseNotesSection(NOTES, "1.0.0-rc.1"), null);
  assert.equal(releaseNotesSection(NOTES, "Unreleased"), "Not this one.");
});

test("a tag must equal v plus the app version, which both version files share", () => {
  const ok = checkRelease({ tag: "v1.0.0", versions: { pkg: "1.0.0", backend: "1.0.0" }, notes: NOTES });
  assert.deepEqual(ok, { errors: [], version: "1.0.0", prerelease: false });
  assert.equal(checkRelease({ tag: "v1.0.1", versions: { pkg: "1.0.0", backend: "1.0.0" }, notes: NOTES }).errors.length, 1);
  assert.equal(checkRelease({ tag: "", versions: { pkg: "1.0.0", backend: "0.3.0" }, notes: NOTES }).errors.length, 1);
  // Without a tag (a dry run) the release notes section is not required yet.
  assert.deepEqual(checkRelease({ tag: "", versions: { pkg: "0.3.0", backend: "0.3.0" }, notes: NOTES }).errors, []);
  const missingNotes = checkRelease({ tag: "v0.3.0", versions: { pkg: "0.3.0", backend: "0.3.0" }, notes: NOTES });
  assert.match(missingNotes.errors.join(), /RELEASE_NOTES.md needs a "## 0.3.0" section/);
  assert.equal(checkRelease({ tag: "v1.1.0-rc.1", versions: { pkg: "1.1.0-rc.1", backend: "1.1.0-rc.1" }, notes: "## 1.1.0-rc.1\n\nx" }).prerelease, true);
});

test("repository links point at the tagged source; anchors and web links stay", () => {
  assert.equal(
    absoluteLinks("[a](docs/A.md#x) [b](#here) [c](https://example.com/y)", "owner/repo", "v1.0.0"),
    "[a](https://github.com/owner/repo/blob/v1.0.0/docs/A.md#x) [b](#here) [c](https://example.com/y)",
  );
});

function fakeBuilds(root, version, commit, change = () => {}) {
  for (const item of EXPECTED_PACKAGES) {
    const dir = path.join(root, `CandleScope-${item.platform}-${item.arch}-${commit}`);
    mkdirSync(dir, { recursive: true });
    const lines = item.files(version).map((name) => {
      const bytes = Buffer.from(`${name} bytes`);
      writeFileSync(path.join(dir, name), bytes);
      return `${createHash("sha256").update(bytes).digest("hex")}  ${name}\n`;
    });
    const manifest = { schemaVersion: 1, commit, platform: item.platform, arch: item.arch, artifacts: [] };
    change(item, dir, manifest, lines);
    writeFileSync(path.join(dir, "SHA256SUMS"), lines.join(""));
    writeFileSync(path.join(dir, "build-manifest.json"), JSON.stringify(manifest));
  }
}

test("assembling verifies each build and writes one checksum list", () => {
  const root = mkdtempSync(path.join(tmpdir(), "desktop-release-"));
  fakeBuilds(path.join(root, "in"), "1.0.0", "abc");
  const { files } = assembleRelease({ input: path.join(root, "in"), output: path.join(root, "out"), version: "1.0.0", commit: "abc" });
  assert.equal(files.length, 6);
  const sums = readFileSync(path.join(root, "out", "SHA256SUMS"), "utf8").trim().split("\n");
  assert.deepEqual(sums.map((line) => line.slice(66)), [
    "CandleScope-1.0.0-macos-arm64.dmg", "CandleScope-1.0.0-macos-arm64.zip",
    "CandleScope-1.0.0-macos-x64.dmg", "CandleScope-1.0.0-macos-x64.zip",
    "CandleScope-1.0.0-windows-x64-setup.exe", "CandleScope-1.0.0-windows-x64.zip",
  ]);
  assert.equal(JSON.parse(readFileSync(path.join(root, "out", "build-manifests.json"), "utf8")).length, 3);
});

test("assembling refuses a build from another commit, a changed file or a missing platform", () => {
  const cases = [
    [(item, dir, manifest) => { if (item.platform === "win32") manifest.commit = "other"; }, /built from other, not abc/],
    [(item, dir) => { if (item.arch === "x64" && item.platform === "darwin") writeFileSync(path.join(dir, "CandleScope-1.0.0-macos-x64.zip"), "changed"); }, /Checksum mismatch/],
    [(item, dir, manifest) => { if (item.platform === "win32") manifest.platform = "linux"; }, /Expected one win32-x64 build, found 0/],
    [(item, dir, manifest, lines) => { if (item.platform === "win32") lines.push(`${"0".repeat(64)}  extra.exe\n`); }, /must contain exactly/],
    // A Windows build that recorded only its installer is incomplete.
    [(item, dir, manifest, lines) => { if (item.platform === "win32") lines.pop(); }, /must contain exactly/],
  ];
  for (const [change, error] of cases) {
    const root = mkdtempSync(path.join(tmpdir(), "desktop-release-"));
    fakeBuilds(path.join(root, "in"), "1.0.0", "abc", change);
    assert.throws(() => assembleRelease({ input: path.join(root, "in"), output: path.join(root, "out"), version: "1.0.0", commit: "abc" }), error);
  }
});

test("the release body lists every package, the first-launch steps and the version's notes", () => {
  const body = releaseBody({ version: "1.0.0", notes: NOTES, repository: "owner/repo", ref: "v1.0.0", dryRun: false });
  for (const item of EXPECTED_PACKAGES) for (const name of item.files("1.0.0")) assert.ok(body.includes(name), name);
  assert.match(body, /Open Anyway/);
  assert.match(body, /More info → Run anyway/);
  assert.match(body, /extract the ZIP to a folder and run `CandleScope\.exe`/);
  assert.match(body, /\| Windows 10 and 11 \(x64\) \| `CandleScope-1\.0\.0-windows-x64-setup\.exe` or `CandleScope-1\.0\.0-windows-x64\.zip` \|/);
  assert.match(body, /### First public release/);
  assert.match(body, /blob\/v1\.0\.0\/docs\/MACOS_DESKTOP\.md/);
  assert.doesNotMatch(body, /Dry run/);
  const dry = releaseBody({ version: "0.3.0", notes: NOTES, repository: "owner/repo", ref: "abc", dryRun: true });
  assert.match(dry, /^> Dry run/);
  assert.match(dry, /Not this one\./);
});


function mockDraft({ existing = true, extra = false, annotated = false, published = false } = {}) {
  const root = mkdtempSync(path.join(tmpdir(), "desktop-publish-"));
  const version = "1.2.3", commit = "a".repeat(40), tag = "v" + version;
  fakeBuilds(path.join(root, "in"), version, commit);
  const directory = path.join(root, "out");
  assembleRelease({ input: path.join(root, "in"), output: directory, version, commit });
  writeFileSync(path.join(directory, "release-notes.md"), "mock release");
  const state = {
    writes: [], commit, extra, existing, uploaded: [], afterUpload: () => {},
    gh(...args) {
      const [command, action] = args;
      if (command === "api") {
        if (action.endsWith("/git/ref/tags/" + tag)) return JSON.stringify({ ref: "refs/tags/" + tag,
          object: annotated ? { type: "tag", sha: "b".repeat(40) } : { type: "commit", sha: state.commit } });
        if (action.endsWith("/git/tags/" + "b".repeat(40))) return JSON.stringify({ object: { type: "commit", sha: state.commit } });
        assert.ok(args.includes("--paginate") && args.includes("--slurp"));
        if (action.endsWith("/releases?per_page=100")) return JSON.stringify([[], state.existing
          ? [{ id: 7, tag_name: tag, draft: !published, html_url: "fixture" }] : []]);
        if (action.endsWith("/releases/7/assets?per_page=100")) return JSON.stringify([state.uploaded,
          state.extra ? [{ name: "unverified.exe" }] : []]);
      }
      assert.equal(command, "release");
      assert.ok(["create", "upload", "edit"].includes(action));
      state.writes.push(action);
      if (action === "edit") return;
      if (action === "create") {
        assert.ok(args.includes("--draft") && args.includes("--verify-tag"));
        state.existing = true;
      }
      state.uploaded = args.filter(file => path.dirname(file) === directory && !file.endsWith("release-notes.md"))
        .map(file => ({ name: path.basename(file), state: "uploaded",
          digest: "sha256:" + createHash("sha256").update(readFileSync(file)).digest("hex") }));
      state.afterUpload();
    },
    publish() { return publishDraft({ version, tag, commit, directory, gh: state.gh }); },
  };
  return state;
}

test("publication refuses moved lightweight and annotated tags before either draft write", () => {
  for (const existing of [false, true]) for (const annotated of [false, true]) {
    const mock = mockDraft({ existing, annotated });
    mock.commit = "f".repeat(40);
    assert.throws(() => mock.publish(), /tag.*commit/i);
    assert.deepEqual(mock.writes, []);
  }
});

test("draft refresh refuses unlisted assets, including on another page, and never replaces a published release", () => {
  for (const options of [{ extra: true }, { published: true }]) {
    const mock = mockDraft(options);
    assert.throws(() => mock.publish(), /unexpected asset|published/i);
    assert.deepEqual(mock.writes, []);
  }
});

test("create and refresh require the exact verified draft and an unchanged tag after upload", () => {
  for (const existing of [false, true]) {
    const mock = mockDraft({ existing, annotated: true });
    assert.equal(mock.publish(), "fixture");
    assert.equal(mock.uploaded.length, 8);
    assert.deepEqual(mock.writes, existing ? ["upload", "edit"] : ["create"]);
  }
  for (const change of [
    m => { m.extra = true; }, m => { m.commit = "f".repeat(40); },
    m => { m.uploaded.pop(); }, m => { m.uploaded[0].digest = "sha256:tampered"; },
  ]) {
    const mock = mockDraft();
    mock.afterUpload = () => change(mock);
    assert.throws(() => mock.publish(), /tag.*commit|asset/i);
    assert.deepEqual(mock.writes, ["upload"]);
  }
});

test("publish runs the verifier from the assembled commit, behind the tag-push gate", () => {
  const workflow = readFileSync(new URL("../workflows/desktop-release.yml", import.meta.url), "utf8");
  const publish = workflow.split("\n  publish:")[1];
  assert.match(publish, /if: github.event_name == 'push' && github.ref_type == 'tag'/);
  assert.match(publish, /ref: \$\{\{ needs.version.outputs.commit \}\}/);
  assert.match(publish, /COMMIT: \$\{\{ needs.version.outputs.commit \}\}/);
  assert.match(publish, /node \.github\/scripts\/desktop_release_publish\.mjs/);
  assert.doesNotMatch(publish, /gh release (?:upload|edit|create)/);
});


test("a changed local package is refused even when the draft has not been created", () => {
  const root = mkdtempSync(path.join(tmpdir(), "desktop-publish-"));
  const version = "1.2.3", commit = "a".repeat(40), directory = path.join(root, "out");
  fakeBuilds(path.join(root, "in"), version, commit);
  const { files } = assembleRelease({ input: path.join(root, "in"), output: directory, version, commit });
  writeFileSync(path.join(directory, files[0]), "changed after assembly");
  assert.throws(() => publishDraft({ version, commit, directory, tag: "v" + version,
    gh: () => assert.fail("unexpected release access") }), /checksum mismatch/i);
});
