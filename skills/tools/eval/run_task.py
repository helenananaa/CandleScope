"""Run one natural-language task through Codex CLI against the harness app.

Usage: python3 skills/tools/eval/run_task.py <name> "<task prompt>"

The skill must be installed where Codex loads skills
($CODEX_HOME/skills/candlescope-local-assistant, by default under ~/.codex).
Codex runs with --ignore-user-config, so the user's own config.toml (its MCP
servers, plugins such as computer use, memories, model and approval settings)
is not loaded: the model under test reaches only the harness app. Sign-in
still comes from CODEX_HOME. The harness MCP server comes from the
configuration the app copied for the run (workflow-config.json). Headless
Codex blocks MCP writes unless the server's tool approval mode is "approve";
this runner sets that for the eval server only.

Results go to <run folder>/results/<name>.*; the task's working directory is
<run folder>/work. Exits with Codex's exit status.

Environment: SKILL_EVAL_DIR (default <repo>/output/skill-eval), RUN_NAME
(default main), CODEX (default codex), CODEX_MODEL (optional model id).
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
EVAL = Path(os.environ.get("SKILL_EVAL_DIR", REPO / "output/skill-eval")).resolve()
RUN_NAME = os.environ.get("RUN_NAME", "main")
RUN = EVAL / "runs" / RUN_NAME
EXPECTED_SCOPES = ["observe", "workspace.edit", "app.edit"]


def toml(value):
    """Inline TOML for strings, string lists and string tables (JSON strings are valid TOML basic strings)."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(toml(item) for item in value) + "]"
    return "{" + ",".join(f"{key}={toml(item)}" for key, item in value.items()) + "}"


def codex_command(server, prompt, codex="codex", model=None):
    command = [codex, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "--json"]
    if model:
        command += ["-m", model]
    for key in ("command", "args", "env"):
        command += ["-c", f"mcp_servers.candlescope.{key}={toml(server.get(key, {}))}"]
    return command + ["-c", "mcp_servers.candlescope.tool_timeout_sec=120",
                      "-c", 'mcp_servers.candlescope.default_tools_approval_mode="approve"', prompt]


def check_live(run):
    """The harness app must still answer on its connection, with exactly the eval grant."""
    try:
        connection = json.loads((run / "profile/control/connection.json").read_text(encoding="utf-8"))
        request = urllib.request.Request(connection["endpoint"] + "/call", method="POST",
                                         data=json.dumps({"method": "app.capabilities", "params": {}}).encode(),
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + connection["token"]})
        with urllib.request.urlopen(request, timeout=10) as response:
            reply = json.loads(response.read())
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"harness app is not reachable for run {run.name} ({type(error).__name__}); start skills/tools/eval/harness.mjs")
    result = reply.get("result") or {}
    if not reply.get("ok") or result.get("instanceId") != connection.get("instanceId"):
        raise SystemExit("harness connection answered for a different app instance; restart the harness")
    if result.get("scopes") != EXPECTED_SCOPES:
        raise SystemExit(f"unexpected grant {result.get('scopes')}; the eval expects {EXPECTED_SCOPES}")


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    name, prompt = sys.argv[1], sys.argv[2]
    check_live(RUN)
    server = json.loads((RUN / "workflow-config.json").read_text(encoding="utf-8"))["mcpServers"]["candlescope"]
    command = codex_command(server, prompt, os.environ.get("CODEX", "codex"), os.environ.get("CODEX_MODEL"))
    results = RUN / "results"
    work = RUN / "work"
    results.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with open(results / f"{name}.jsonl", "wb") as out, open(results / f"{name}.err", "wb") as err:
        code = subprocess.run(command, cwd=work, stdin=subprocess.DEVNULL, stdout=out, stderr=err).returncode
    line = f"{RUN_NAME}/{name} exit={code} seconds={int(time.time() - started)}"
    with open(results / "summary.log", "a", encoding="utf-8") as summary:
        summary.write(line + "\n")
    print(line)
    digest = subprocess.run([sys.executable, str(HERE / "digest.py"), str(results / f"{name}.jsonl")],
                            capture_output=True, text=True, check=True).stdout
    (results / f"{name}.digest.txt").write_text(digest, encoding="utf-8")
    sys.exit(code)


if __name__ == "__main__":
    main()
