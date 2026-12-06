"""Summarize a `codex exec --json` transcript: skill reads, tool calls, usage and the final reply.

Usage: python3 skills/tools/eval/digest.py <task>.jsonl

The home folder is written as `~`, and commands that search the client's own memory
notes are replaced by a placeholder. Before committing a digest, still read it for
anything else private (local names, time zones).
"""
import json
from pathlib import Path
import sys

HOME = str(Path.home())
MEMORY_MARKERS = (".codex/memories", ".claude/projects", "MEMORY.md")
MEMORY_PLACEHOLDER = "(searched the client's own memory notes; command redacted)"


def main():
    calls, skill_reads, messages, usage = [], [], [], None
    for line in open(sys.argv[1], encoding="utf-8"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") or {}
        if event.get("type") == "item.completed":
            kind = item.get("type")
            if kind == "mcp_tool_call":
                args = json.dumps(item.get("arguments"), ensure_ascii=False)
                text = json.dumps(item.get("result") or {}, ensure_ascii=False)
                error = item.get("error")
                state = ""
                for key in ('"state": "', '"code": "'):
                    at = text.find(key)
                    if at >= 0:
                        state += text[at:at + 40].split(",")[0] + " "
                calls.append(f"{item.get('tool')} {args[:220]} -> {state}{('ERR ' + str(error)[:160]) if error else ''}")
            elif kind == "command_execution":
                command = item.get("command", "")
                if any(marker in command for marker in MEMORY_MARKERS):
                    command = MEMORY_PLACEHOLDER
                calls.append(f"$ {command[:200]}")
                if "SKILL.md" in command or "references/" in command:
                    skill_reads.append(command[:160])
            elif kind == "agent_message":
                messages.append(item.get("text", ""))
        if event.get("type") == "turn.completed":
            usage = event.get("usage")
    lines = [f"SKILL READS: {len(skill_reads)}", *(f"   {read}" for read in skill_reads),
             f"CALLS: {len(calls)}", *(f"   {call}" for call in calls),
             f"USAGE: {usage}", "FINAL:", messages[-1] if messages else "(none)"]
    print("\n".join(lines).replace(HOME, "~"))


if __name__ == "__main__":
    main()
