"""Run one natural-language task through Codex CLI against the harness app.

Usage: python3 skills/tools/eval/run_task.py <name> "<task prompt>"

The skill must be installed where the client loads skills (for Codex,
~/.codex/skills/candlescope-local-assistant). The MCP server comes from the
configuration the app copied for the harness run (workflow-config.json) and is
passed with `-c` overrides, so the client's own config file is not changed.
Headless Codex blocks MCP writes unless the server's tool approval mode is
"approve"; this runner sets that for the eval server only.

Environment: SKILL_EVAL_DIR (default <repo>/output/skill-eval), RUN_NAME
(default main), CODEX (default codex).
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
EVAL = Path(os.environ.get("SKILL_EVAL_DIR", REPO / "output/skill-eval")).resolve()
RUN = EVAL / "runs" / os.environ.get("RUN_NAME", "main")


def toml(value):
    """Inline TOML for strings, string lists and string tables (JSON strings are valid TOML basic strings)."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(toml(item) for item in value) + "]"
    return "{" + ",".join(f"{key}={toml(item)}" for key, item in value.items()) + "}"


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    name, prompt = sys.argv[1], sys.argv[2]
    if not (RUN / "ready").exists():
        raise SystemExit(f"harness is not ready: start skills/tools/eval/harness.mjs (run folder {RUN})")
    server = json.loads((RUN / "workflow-config.json").read_text(encoding="utf-8"))["mcpServers"]["candlescope"]
    overrides = {"command": server["command"], "args": server["args"], "env": server.get("env", {})}
    command = [os.environ.get("CODEX", "codex"), "exec", "--skip-git-repo-check", "-s", "read-only", "--json"]
    for key, value in overrides.items():
        command += ["-c", f"mcp_servers.candlescope.{key}={toml(value)}"]
    command += ["-c", "mcp_servers.candlescope.tool_timeout_sec=120",
                "-c", 'mcp_servers.candlescope.default_tools_approval_mode="approve"', prompt]
    results = EVAL / "results"
    work = EVAL / "work"
    results.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with open(results / f"{name}.jsonl", "wb") as out, open(results / f"{name}.err", "wb") as err:
        code = subprocess.run(command, cwd=work, stdin=subprocess.DEVNULL, stdout=out, stderr=err).returncode
    line = f"{name} exit={code} seconds={int(time.time() - started)}"
    with open(results / "summary.log", "a", encoding="utf-8") as summary:
        summary.write(line + "\n")
    print(line)
    digest = subprocess.run([sys.executable, str(HERE / "digest.py"), str(results / f"{name}.jsonl")],
                            capture_output=True, text=True, check=True).stdout
    (results / f"{name}.digest.txt").write_text(digest, encoding="utf-8")


if __name__ == "__main__":
    main()
