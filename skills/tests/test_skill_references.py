"""Keep the skill's instructions in step with the app's registered control commands.

The skill tells agents to rely on live discovery, but its recipes name groups,
commands and payload values. When the app renames or removes one, this test
fails so the skill is updated in the same change.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills/candlescope-local-assistant"
FRONTEND = ROOT / "frontend/src"
ADAPTER = ROOT / "packages/candlescope-control/server.mjs"


def source_text(*globs):
    return "\n".join(p.read_text(encoding="utf-8") for g in globs for p in FRONTEND.glob(g)
                     if ".test." not in p.name)


class SkillStructure(unittest.TestCase):
    def test_frontmatter_and_links(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: candlescope-local-assistant\n"))
        self.assertIn('version: "0.2.0"', text)
        for doc in [SKILL / "SKILL.md", *sorted((SKILL / "references").glob("*.md"))]:
            for link in re.findall(r"\]\(([^)#]+)\)", doc.read_text(encoding="utf-8")):
                if "://" in link:
                    continue
                self.assertTrue((doc.parent / link).exists(), f"{doc.name} links missing {link}")

    def test_no_marketplace_or_secret_text(self):
        for path in SKILL.rglob("*"):
            if path.is_file() and path.suffix in {".md", ".yaml", ".py"}:
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("Agensi", text, path)
                self.assertIsNone(re.search(r"Bearer [A-Za-z0-9_-]{20,}", text), path)
                self.assertIsNone(re.search(r"\b[a-f0-9]{64}\b", text), path)


@unittest.skipUnless(FRONTEND.exists() and ADAPTER.exists(), "needs the CandleScope source tree")
class SkillMatchesApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.commands = set(re.findall(r'command\(\s*"([A-Za-z0-9_]+)"', source_text("**/*.ts", "**/*.tsx")))
        cls.tools = set(re.findall(r'register\("([a-z_]+)"', ADAPTER.read_text(encoding="utf-8")))
        cls.docs = "\n".join(p.read_text(encoding="utf-8") for p in [SKILL / "SKILL.md", *(SKILL / "references").glob("*.md")])

    def test_mcp_tools_exist(self):
        named = set(re.findall(r"`((?:app|workspace|request|chart|file)_[a-z]+)`", self.docs))
        self.assertTrue(named)
        self.assertEqual(named - self.tools, set())

    def test_recipe_commands_are_registered(self):
        recipes = (SKILL / "references/recipes.md").read_text(encoding="utf-8")
        pairs = re.findall(r"`([a-z-]+(?::<[^>]+>)?)` `([A-Za-z]+)[ `]", recipes)
        self.assertGreater(len(pairs), 20)
        missing = sorted({command for _group, command in pairs if command not in self.commands and command != "inspect"})
        self.assertEqual(missing, [])

    def test_replay_payload_types_exist(self):
        replay = (FRONTEND / "features/app-control/replayCommands.ts").read_text(encoding="utf-8")
        for name in ["acquire_controller", "takeover_controller", "pause", "play", "set_speed", "step_base", "step_display",
                     "advance", "end", "place_order", "cancel_order", "cancel_orders", "close_position",
                     "set_position_protection", "set_position_leverage"]:
            self.assertIn(f'"{name}"', replay)
        order = (FRONTEND / "features/replay/replayV2Types.ts").read_text(encoding="utf-8")
        for field in ["client_order_id", "side", "order_type", "quantity", "reduce_only", "limit_price", "stop_price"]:
            self.assertIn(f"readonly {field}", order)

    def test_drawing_kinds_exist(self):
        types = (FRONTEND / "features/drawings/drawingTypes.ts").read_text(encoding="utf-8")
        self.assertIn('export type AxisLineType = "horizontal" | "vertical" | "cross"', types)
        self.assertIn('export type BasicLineToolId = "line-segment" | "line-ray" | "line-infinite"', types)


if __name__ == "__main__":
    unittest.main()
