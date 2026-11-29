"""The packaging script and eval kit must run from any checkout: reproducible, no machine paths."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile

SKILLS = Path(__file__).resolve().parents[1]
TOOLS = SKILLS / "tools"


class EvalKitTests(unittest.TestCase):
    def test_package_is_reproducible_and_contains_only_the_skill(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            for out in (first, second):
                subprocess.run([sys.executable, "-B", str(TOOLS / "package_skill.py"), out], check=True, capture_output=True)
            manifests = [json.loads((Path(out) / "bundle-manifest.json").read_text(encoding="utf-8")) for out in (first, second)]
            self.assertEqual(manifests[0], manifests[1])
            manifest = manifests[0]
            with zipfile.ZipFile(Path(first) / manifest["zip"]["name"]) as archive:
                names = archive.namelist()
            self.assertEqual(names, [f"candlescope-local-assistant/{entry['path']}" for entry in manifest["files"]])
            self.assertIn("candlescope-local-assistant/SKILL.md", names)

    def test_kit_names_no_machine_paths(self):
        pattern = re.compile(r"/Users/|/home/[a-z]|[A-Z]:\\\\Users|output/local-assistant-skill")
        for path in [*SKILLS.rglob("*.py"), *SKILLS.rglob("*.mjs"), *SKILLS.rglob("*.js"), *SKILLS.rglob("*.md"), *SKILLS.rglob("*.yaml")]:
            if "__pycache__" in path.parts or path == Path(__file__).resolve():
                continue
            self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")), path)

    def test_fixture_matches_the_import_task(self):
        with tempfile.TemporaryDirectory() as out:
            target = Path(out) / "fixture.csv"
            subprocess.run([sys.executable, "-B", str(TOOLS / "eval/make_fixture.py"), str(target)], check=True, capture_output=True)
            lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "time,open,high,low,close,volume")
        self.assertEqual(len(lines), 2001)
        times = [int(line.split(",")[0]) for line in lines[1:]]
        self.assertEqual(times, list(range(times[0], times[0] + 60_000 * 2000, 60_000)))

    def test_digest_masks_the_home_folder_and_memory_searches(self):
        events = [{"type": "item.completed", "item": {"type": "command_execution", "command": "rg -n theme ~/.codex/memories/MEMORY.md"}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": f"saved to {Path.home()}/x.png"}}]
        with tempfile.TemporaryDirectory() as out:
            transcript = Path(out) / "t.jsonl"
            transcript.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
            digest = subprocess.run([sys.executable, "-B", str(TOOLS / "eval/digest.py"), str(transcript)],
                                    check=True, capture_output=True, text=True).stdout
        self.assertIn("saved to ~/x.png", digest)
        self.assertNotIn(str(Path.home()), digest)
        self.assertNotIn("memories", digest)
        self.assertIn("command redacted", digest)


if __name__ == "__main__":
    unittest.main()
