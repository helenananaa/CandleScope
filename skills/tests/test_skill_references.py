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


# A group registration starts at `{ id: "<group>", title: ...` (or `chart:${cellId}`),
# or at a builder's default `id = "<group>"`; its commands follow until the next one.
GROUP_ID = re.compile(r'\bid:\s*(?:`([a-z][a-z-]*)(?::|`)|"([a-z][a-z-]*)(?::|"))[^\n]{0,80}?,\s*title:|\bid\s*=\s*"([a-z][a-z-]*)"')
COMMAND = re.compile(r'command\(\s*"([A-Za-z0-9_]+)"')
# Recipe lines that name a group once, then list its commands.
LISTED = {
    "plugins": {"refresh", "surface", "invoke", "readSettings", "writeSettings", "detail", "marketplaceStatus",
                "refreshMarketplace", "prepareMarketplace", "paperKillSwitch", "applyMarketplace", "activateMarketplace",
                "livePreview", "liveConfirm", "liveExecute", "liveKill"},
    "export": {"open", "options", "save"},
}
NOT_COMMANDS = {"download"}  # the CLI's download, named in the Export recipe


def groups_in(text):
    """Map each group-id prefix (`chart` for `chart:<cellId>`) to the commands of its own registrations in one file."""
    groups = {}
    starts = list(GROUP_ID.finditer(text))
    commands = list(COMMAND.finditer(text))
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        names = {match.group(1) for match in commands if start.end() <= match.start() < end}
        groups.setdefault(next(part for part in start.groups() if part), set()).update(names)
    return groups


def registered_groups():
    groups = {}
    for path in [*FRONTEND.glob("**/*.ts"), *FRONTEND.glob("**/*.tsx")]:
        if ".test." not in path.name:
            for group, names in groups_in(path.read_text(encoding="utf-8")).items():
                groups.setdefault(group, set()).update(names)
    return groups


def recipe_section(recipes, title):
    return recipes.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


class GroupParsing(unittest.TestCase):
    def test_commands_bind_to_their_own_registration(self):
        text = ('useControlCommands(() => ({ id: "research", title: "Source", commands: [command("selectDataset", "d", s, f)] }));\n'
                'useControlCommands(() => ({ id: `research-panels:${scope}`, title: "Panels", commands: [command("history", "d", s, f)] }));\n'
                'export function settingsCommands(runtime, id = "settings") { return { id, commands: [command("appearance", "d", s, f)] }; }\n')
        self.assertEqual(groups_in(text), {"research": {"selectDataset"}, "research-panels": {"history"}, "settings": {"appearance"}})
        moved = text.replace('command("selectDataset", "d", s, f)', "").replace('command("history"', 'command("selectDataset", "d", s, f), command("history"')
        self.assertNotIn("selectDataset", groups_in(moved)["research"])


class SkillStructure(unittest.TestCase):
    def test_frontmatter_and_links(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: candlescope-local-assistant\n"))
        self.assertIn('version: "0.2.1"', text)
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
        cls.groups = registered_groups()
        cls.tools = set(re.findall(r'register\("([a-z_]+)"', ADAPTER.read_text(encoding="utf-8")))
        cls.docs = "\n".join(p.read_text(encoding="utf-8") for p in [SKILL / "SKILL.md", *(SKILL / "references").glob("*.md")])

    def test_mcp_tools_exist(self):
        named = set(re.findall(r"`((?:app|workspace|request|chart|file)_[a-z]+)`", self.docs))
        self.assertTrue(named)
        self.assertEqual(named - self.tools, set())

    def test_recipe_commands_are_registered_in_their_group(self):
        recipes = (SKILL / "references/recipes.md").read_text(encoding="utf-8")
        pairs = set(re.findall(r"`([a-z-]+)(?::<[^>]+>)?` `([A-Za-z]+)[ `]", recipes))
        self.assertGreater(len(pairs), 15)
        pairs |= {(group, command) for group, commands in LISTED.items() for command in commands}
        missing = sorted(f"{group} {command}" for group, command in pairs
                         if command != "inspect" and command not in self.groups.get(group, set()))
        self.assertEqual(missing, [])

    def test_listed_recipe_commands_are_all_in_the_table(self):
        recipes = (SKILL / "references/recipes.md").read_text(encoding="utf-8")
        paired = {command for _, command in re.findall(r"`([a-z-]+)(?::<[^>]+>)?` `([A-Za-z]+)[ `]", recipes)}
        for title, group in [("Plugins", "plugins"), ("Export", "export")]:
            named = set(re.findall(r"`([a-z][A-Za-z]+)`", recipe_section(recipes, title)))
            self.assertEqual(named - paired - NOT_COMMANDS, LISTED[group], title)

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
