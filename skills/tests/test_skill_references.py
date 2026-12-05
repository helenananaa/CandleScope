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
PAIR = re.compile(r"`([a-z-]+)(?::<[^>]+>)?` `([A-Za-z]+)[ `]")
# One recipe token: a group span (`chart:<cellId>`, `watchlist`) or a command span, bare or with
# arguments (`addSymbol {…}`).
TOKEN = re.compile(r"`([a-z][a-z-]*)((?::<[^>]+>)*)`|`([a-z][A-Za-z]+)(?:`| [{(])")
NAME_SPAN = re.compile(r"`([a-z][A-Za-z]+)(?:`| [{(])")
# Recipe identifiers that are fields, states, payload values or CLI verbs, not commands.
# Any other identifier must be a command of a group its section names. A name that is also a
# registered command goes in PAYLOAD_VALUES under its section instead, so it is not skipped elsewhere.
FIELDS = {
    "active", "allowedMutations", "applied", "axisLineType", "backtest", "barCount", "baseInterval", "busy", "canSubmit",
    "channels", "columns", "computing", "controlPending", "cooldownMode", "cross", "download", "entities",
    "equity", "error", "evaluation", "exchange", "expiresMode", "fileRef", "final", "graphics", "id", "importing",
    "initialEquity", "integrityMode", "left", "lineType", "loading", "marketReady", "marketType",
    "maxTriggerMode", "orders", "paneId", "params", "pine", "presets", "profit",
    "ready", "realtime", "requestedStartMs", "revision", "rules", "runStatus", "safe", "scope", "scopeKey", "strategy",
    "submitted", "symbol", "time", "timeDisclosurePolicy", "total", "tracks", "trades", "triggerOn", "vertical", "viewer",
    # host-strategy-result: summary fields, report sections and result tabs
    "summary", "totalReturn", "maxDrawdown", "netPnl", "realizedNetPnl", "tradeCount", "winRate", "quoteAsset",
    "stale", "fills", "rejectedOrders", "overview", "details", "tabs",
    # native report: the run a report page belongs to
    "runId",
}
# Bare spans with these names are commands in a recipe list, never group switches, although a
# group of the same name exists (`source` on `host-strategy`, `export` on `watchlist`). Fixed
# here so a removed command cannot turn into a silent group switch.
COMMANDS_NAMED_LIKE_GROUPS = {"export", "history", "settings", "source"}
# Payload values a section uses (drawing edit types, replay actions and dispositions); kept per
# section so that, say, a removed Alerts `delete` command is still caught.
PAYLOAD_VALUES = {
    "Drawings": {"move", "resize", "delete"},
    "Replay training": {"advance", "end", "pause", "play", "cancel", "preserve", "displayInterval"},
    "Strategies and backtests": {"bars", "fees"},  # a report section and a summary field there
    "Indicators": {"research", "indicators"},  # a Pine security mode; the chart snapshot's indicator list
    "Data: CSV import": {"datasets"},  # the data-library snapshot's dataset list
}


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


def unbound_commands(section, groups, values=frozenset()):
    """Commands a recipe section names that are not registered in the group named before them.

    A `group` `command` pair sets the group for the commands after it (the pair itself is
    checked on its own). A `group:<…>` span, or a bare group span not in
    COMMANDS_NAMED_LIKE_GROUPS, switches the group. Fields and payload values are skipped.
    """
    pairs = list(re.finditer(r"`([a-z-]+)(?::<[^>]+>)?` (`[A-Za-z]+[ `])", section))
    pair_groups = {match.start(): match.group(1) for match in pairs}
    paired = {match.start(2) for match in pairs}
    current, unbound = None, []
    for match in TOKEN.finditer(section):
        group, suffix, name = match.group(1), match.group(2), match.group(3)
        word = group or name
        if match.start() in pair_groups:
            current = pair_groups[match.start()] if pair_groups[match.start()] in groups else current
            continue
        if match.start() in paired or word == "inspect" or word in FIELDS or word in values:
            continue
        if group in groups and (suffix or group not in COMMANDS_NAMED_LIKE_GROUPS):
            current = group
            continue
        if group and group not in groups and ("-" in group or suffix):
            continue  # a value such as `main-window` or `line-ray`
        if current is None or word not in groups[current]:
            unbound.append(f"{current} {word}")
    return unbound


def registered_groups():
    groups = {}
    for path in [*FRONTEND.glob("**/*.ts"), *FRONTEND.glob("**/*.tsx")]:
        if ".test." not in path.name:
            for group, names in groups_in(path.read_text(encoding="utf-8")).items():
                groups.setdefault(group, set()).update(names)
    return groups


class GroupParsing(unittest.TestCase):
    def test_commands_bind_to_their_own_registration(self):
        text = ('useControlCommands(() => ({ id: "research", title: "Source", commands: [command("selectDataset", "d", s, f)] }));\n'
                'useControlCommands(() => ({ id: `research-panels:${scope}`, title: "Panels", commands: [command("history", "d", s, f)] }));\n'
                'export function settingsCommands(runtime, id = "settings") { return { id, commands: [command("appearance", "d", s, f)] }; }\n')
        self.assertEqual(groups_in(text), {"research": {"selectDataset"}, "research-panels": {"history"}, "settings": {"appearance"}})
        moved = text.replace('command("selectDataset", "d", s, f)', "").replace('command("history"', 'command("selectDataset", "d", s, f), command("history"')
        self.assertNotIn("selectDataset", groups_in(moved)["research"])


    def test_listed_commands_bind_to_the_group_before_them(self):
        groups = {"host-strategy": {"source", "configure", "run"}, "native": {"run", "configure", "exportReport"},
                  "source": set(), "chart": {"bars"}}
        section = ("`host-strategy:<scope>` gives `source`, `configure`, `run`.\n"
                   "`app_query` `native:<scope>` `inspect`, then `run` and `exportReport`.")
        self.assertEqual(unbound_commands(section, groups), [])
        groups["host-strategy"].discard("run")  # another group still has `run`: the recipe's own group must
        self.assertEqual(unbound_commands(section, groups), ["host-strategy run"])
        groups["native"].discard("exportReport")
        self.assertEqual(unbound_commands(section, groups), ["host-strategy run", "native exportReport"])

    def test_a_removed_command_named_like_a_group_is_not_a_group_switch(self):
        groups = {"host-strategy": {"configure", "run", "source"}, "source": set()}
        section = "`host-strategy:<scope>` gives `configure`, `run`, `source`."
        self.assertEqual(unbound_commands(section, groups), [])
        groups["host-strategy"].discard("source")
        self.assertEqual(unbound_commands(section, groups), ["host-strategy source"])


class SkillStructure(unittest.TestCase):
    def test_frontmatter_and_links(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: candlescope-local-assistant\n"))
        self.assertIn('version: "0.2.2"', text)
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
        pairs = set(PAIR.findall(recipes))
        self.assertGreater(len(pairs), 15)
        missing = sorted(f"{group} {command}" for group, command in pairs
                         if command != "inspect" and command not in self.groups.get(group, set()))
        self.assertEqual(missing, [])

    def test_listed_recipe_commands_belong_to_the_group_before_them(self):
        recipes = (SKILL / "references/recipes.md").read_text(encoding="utf-8")
        unknown = []
        for section in recipes.split("\n## ")[1:]:
            title = section.split("\n", 1)[0]
            values = set().union(*(names for prefix, names in PAYLOAD_VALUES.items() if title.startswith(prefix)))
            unknown += [f"{title}: {where}" for where in unbound_commands(section, self.groups, values)]
        self.assertEqual(sorted(unknown), [])
        self.assertEqual(FIELDS - set(NAME_SPAN.findall(recipes)), set(), "stale FIELDS entries")
        commands = set().union(*self.groups.values())
        self.assertEqual(FIELDS & commands, set(), "FIELDS names a real command: scope it in PAYLOAD_VALUES")
        self.assertEqual(COMMANDS_NAMED_LIKE_GROUPS - set(self.groups), set(), "COMMANDS_NAMED_LIKE_GROUPS names no group")
        for prefix, names in PAYLOAD_VALUES.items():
            section = next(part for part in recipes.split("\n## ")[1:] if part.startswith(prefix))
            self.assertEqual(names - set(NAME_SPAN.findall(section)), set(), f"stale PAYLOAD_VALUES[{prefix!r}]")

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
