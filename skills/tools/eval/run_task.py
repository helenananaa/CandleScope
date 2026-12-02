"""Run one natural-language task through Codex CLI against the harness app.

Usage: python3 skills/tools/eval/run_task.py <name> "<task prompt>"

The skill must be installed where Codex loads skills
($CODEX_HOME/skills/candlescope-local-assistant, by default ~/.codex).

Isolation: Codex runs with --ignore-user-config, so the user's config.toml (its
MCP servers, plugins such as computer use, model and approval settings) is not
loaded, and with the `apps` (account-connected apps) and `memories` features
off; the only MCP server is the harness app, and only after the adapter's
--connection path is checked to be this run's live connection file. HOME is the
harness's sandbox home and the working directory is the run's work folder;
sign-in and skills still come from the real CODEX_HOME. Codex's read-only
sandbox does not hide the rest of the disk from absolute-path reads, so run
evals under an OS account without personal files when that matters.

The harness MCP server comes from the configuration the app copied for the run
(workflow-config.json). Headless Codex blocks MCP writes unless the server's
tool approval mode is "approve"; this runner sets that for the eval server only.

Results go to <run folder>/results/<name>.*; the task's working directory is
<run folder>/work. Exits with Codex's exit status.

Codex gets an allowlisted environment (EVAL_ENV_ALLOW below, plus HOME and
CODEX_HOME), not the caller's shell: tokens, proxy passwords or exchange keys in
the shell stay out of the evaluated agent and its transcripts. Name anything
else it needs, such as OPENAI_API_KEY for API-key sign-in or HTTPS_PROXY, in
EVAL_PASS_ENV (comma-separated). Codex also loads $CODEX_HOME/.env at startup,
so the runner refuses a Codex home that has one; point EVAL_CODEX_HOME at a
dedicated folder instead (sign in there yourself with `CODEX_HOME=<folder> codex
login` and install the skill under <folder>/skills), or set
EVAL_ALLOW_CODEX_DOTENV=1 to accept it.

Environment: SKILL_EVAL_DIR (default <repo>/output/skill-eval), RUN_NAME
(default main), CODEX (default codex), CODEX_MODEL (optional model id),
EVAL_PASS_ENV, EVAL_CODEX_HOME, EVAL_ALLOW_CODEX_DOTENV (optional).
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
EVAL = Path(os.environ.get("SKILL_EVAL_DIR", REPO / "output/skill-eval")).resolve()
RUN_NAME = os.environ.get("RUN_NAME", "main")
RUN = EVAL / "runs" / RUN_NAME
EXPECTED_SCOPES = ["observe", "workspace.edit", "app.edit"]
TASK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
EVAL_ENV_ALLOW = ("PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME", "SHELL")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# The bearer token goes only to the loopback endpoint: no proxies, no redirects.
LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def toml(value):
    """Inline TOML for strings, string lists and string tables (JSON strings are valid TOML basic strings)."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(toml(item) for item in value) + "]"
    return "{" + ",".join(f"{key}={toml(item)}" for key, item in value.items()) + "}"


def codex_command(server, prompt, codex="codex", model=None):
    command = [codex, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "--json",
               "-c", "features.apps=false", "-c", "features.memories=false"]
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
        url = urllib.parse.urlsplit(connection["endpoint"])
        if ((url.scheme, url.hostname, url.query, url.fragment, url.username) != ("http", "127.0.0.1", "", "", None)
                or url.path not in ("", "/") or not url.port):
            raise SystemExit("connection file does not name a loopback endpoint; not sending the token")
        request = urllib.request.Request(f"http://127.0.0.1:{url.port}/call", method="POST",
                                         data=json.dumps({"method": "app.capabilities", "params": {}}).encode(),
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + connection["token"]})
        with LOOPBACK.open(request, timeout=10) as response:
            reply = json.loads(response.read())
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"harness app is not reachable for run {run.name} ({type(error).__name__}); start skills/tools/eval/harness.mjs")
    result = reply.get("result") or {}
    if not reply.get("ok") or result.get("instanceId") != connection.get("instanceId"):
        raise SystemExit("harness connection answered for a different app instance; restart the harness")
    if result.get("scopes") != EXPECTED_SCOPES:
        raise SystemExit(f"unexpected grant {result.get('scopes')}; the eval expects {EXPECTED_SCOPES}")


def eval_env(run, source=None):
    """The environment Codex runs with: an allowlist, the sandbox HOME, the real CODEX_HOME, and EVAL_PASS_ENV names."""
    source = os.environ if source is None else source
    passed = [name.strip() for name in source.get("EVAL_PASS_ENV", "").split(",") if name.strip()]
    env = {name: source[name] for name in (*EVAL_ENV_ALLOW, *passed) if name in source}
    env["HOME"] = str(run / "home")
    # Absolute, so the .env check and Codex (started from the run's work folder) see the same folder.
    env["CODEX_HOME"] = str(Path(source.get("EVAL_CODEX_HOME") or source.get("CODEX_HOME") or Path.home() / ".codex").resolve())
    if (Path(env["CODEX_HOME"]) / ".env").exists() and source.get("EVAL_ALLOW_CODEX_DOTENV") != "1":
        raise SystemExit(f"{env['CODEX_HOME']}/.env exists and Codex would load it into the evaluated agent; "
                         "use EVAL_CODEX_HOME=<dedicated folder> or set EVAL_ALLOW_CODEX_DOTENV=1")
    return env


def check_adapter_target(server, run):
    """The MCP adapter Codex will start must use the connection file check_live verified."""
    args = server.get("args", [])
    target = args[args.index("--connection") + 1] if "--connection" in args[:-1] else None
    expected = (run / "profile/control/connection.json").resolve()
    # Codex starts the adapter from the run's work folder with the argument as written, so only an
    # absolute path means the same file here and there.
    if target is None or not Path(target).is_absolute() or Path(target).resolve() != expected:
        raise SystemExit(f"workflow-config.json does not point at this run's connection file ({expected.name} under {run.name}); restart the harness")


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    name, prompt = sys.argv[1], sys.argv[2]
    if not TASK_NAME.fullmatch(name):
        raise SystemExit("task name must be a plain file name: letters, digits, '.', '_' or '-'")
    check_live(RUN)
    server = json.loads((RUN / "workflow-config.json").read_text(encoding="utf-8"))["mcpServers"]["candlescope"]
    check_adapter_target(server, RUN)
    command = codex_command(server, prompt, os.environ.get("CODEX", "codex"), os.environ.get("CODEX_MODEL"))
    results = RUN / "results"
    work = RUN / "work"
    results.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    env = eval_env(RUN)
    started = time.time()
    with open(results / f"{name}.jsonl", "wb") as out, open(results / f"{name}.err", "wb") as err:
        code = subprocess.run(command, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err).returncode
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
